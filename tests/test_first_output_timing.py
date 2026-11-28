# SPDX-License-Identifier: Apache-2.0
"""First-output capture is distinct from whole-generation time and gate proof."""

# Standard
import copy
from enum import Enum
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

# First Party
from kvprobe.first_output_timing import (
    FirstOutputError,
    capture_first_output,
    read_first_output,
)


class Kind(Enum):
    """Public sampling-mode stand-in; tests do not import a serving framework."""

    CUMULATIVE = 0
    FINAL_ONLY = 2


def params(**overrides: Any) -> SimpleNamespace:
    """Construct a declared two-token serial streaming sample."""
    return SimpleNamespace(
        **dict(n=1, max_tokens=2, ignore_eos=True, output_kind=Kind.CUMULATIVE)
        | overrides
    )


def event(ids: list[int], finished: bool, request: str = "external") -> Any:
    """Return a public-shaped output, with a single cumulative completion."""
    return SimpleNamespace(
        request_id=request,
        finished=finished,
        outputs=[SimpleNamespace(token_ids=ids)],
    )


class Engine:
    """Serial public engine contract, with explicit frames and failure controls."""

    def __init__(self, frames: list[list[Any]] | None = None) -> None:
        self.frames = (
            frames
            if frames is not None
            else [[event([5], False)], [event([5, 6], True)]]
        )
        self.index = 0
        self.added: list[tuple[str, Any]] = []
        self.aborted: list[str] = []
        self.busy = False
        self.step_error: Exception | None = None

    def has_unfinished_requests(self) -> bool:
        """Report outstanding frames after submission, or a preexisting request."""
        return self.busy or bool(self.added and self.index < len(self.frames))

    def add_request(self, request_id: str, prompt: Any, params: Any) -> str:
        """Record submission and return an independently named internal ID."""
        self.added.append((request_id, prompt))
        return "internal"

    def step(self) -> list[Any]:
        """Return one frame or simulate a runtime exception."""
        if self.step_error is not None:
            raise self.step_error
        frame = self.frames[self.index]
        self.index += 1
        return frame

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Retain the exact internal IDs selected for bounded failure cleanup."""
        if not internal:
            raise ValueError("test expects internal abort IDs")
        self.aborted.extend(request_ids)
        self.index = len(self.frames)
        self.busy = False


class FirstOutputTimingTests(unittest.TestCase):
    """Validate the raw public interface; no GPU/NFS operation is performed."""

    def test_first_token_and_total_are_distinct_observations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timing.json"
            with patch(
                "kvprobe.first_output_timing.time.monotonic_ns",
                side_effect=itertools.count(100, 100),
            ):
                raw, final = capture_first_output(
                    Engine(), "external", [1, 2], params(), path
                )
            result = read_first_output(path)
            self.assertIsNotNone(final)
            self.assertEqual(raw["status"], "observed")
            self.assertLess(result["ttft_ns"], result["total_ns"])
            self.assertEqual(result["gate2"], "not_assessed")
            self.assertEqual(result["serving_verification"], "not_assessed")
            self.assertNotIn("first_token_time", result)

    def test_internal_request_id_mapping_is_retained(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timing.json"
            capture_first_output(
                Engine(
                    [[event([5], False, "internal")], [event([5, 6], True, "internal")]]
                ),
                "external",
                [1],
                params(),
                path,
            )
            result = read_first_output(path)
            self.assertEqual(result["internal_request_id"], "internal")
            self.assertGreater(result["ttft_ns"], 0)

    def test_empty_iteration_is_not_a_first_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timing.json"
            engine = Engine(
                [[], [event([], False)], [event([5], False)], [event([5, 6], True)]]
            )
            capture_first_output(engine, "external", [1], params(), path)
            self.assertEqual(len(read_first_output(path)["events"]), 2)

    def test_final_only_sampling_is_refused_before_submission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = Engine()
            with self.assertRaises(FirstOutputError):
                capture_first_output(
                    engine,
                    "external",
                    [1],
                    params(output_kind=Kind.FINAL_ONLY),
                    Path(tmp) / "t.json",
                )
            self.assertEqual(engine.added, [])

    def test_existing_output_and_busy_engine_submit_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            path.write_text("original")
            engine = Engine()
            with self.assertRaises(FileExistsError):
                capture_first_output(engine, "external", [1], params(), path)
            self.assertEqual(path.read_text(), "original")
            self.assertEqual(engine.added, [])
            engine.busy = True
            with self.assertRaises(FirstOutputError):
                capture_first_output(
                    engine, "external", [1], params(), Path(tmp) / "other.json"
                )

    def test_failed_observations_retain_no_derived_ttft(self) -> None:
        cases = [
            [[event([5, 6], True)]],
            [[event([5], False, "someone-else")]],
            [[event([5], False)], [event([7, 6], True)]],
            [[event([5], False)]],
            [[event([], True)]],
            [[event([5], False)], [event([5, 6], True), event([5, 6], False)]],
        ]
        for frames in cases:
            with self.subTest(frames=frames), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "t.json"
                engine = Engine(frames)
                raw, final = capture_first_output(
                    engine, "external", [1], params(), path
                )
                self.assertEqual(raw["status"], "incomplete")
                self.assertIsNone(final)
                self.assertEqual(engine.aborted, ["internal"])
                self.assertIsNone(read_first_output(path)["ttft_ns"])

    def test_runtime_error_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = Engine()
            engine.step_error = RuntimeError("synthetic backend failure")
            path = Path(tmp) / "t.json"
            capture_first_output(engine, "external", [1], params(), path)
            result = read_first_output(path)
            self.assertEqual(result["error"]["message"], "synthetic backend failure")
            self.assertIsNone(result["total_ns"])

    def test_step_and_time_limits_are_not_success(self) -> None:
        for timeout, steps in ((60, 1), (0.000000001, 100)):
            with self.subTest(timeout=timeout), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "t.json"
                with patch(
                    "kvprobe.first_output_timing.time.monotonic_ns",
                    side_effect=itertools.count(100, 100),
                ):
                    capture_first_output(
                        Engine(),
                        "external",
                        [1],
                        params(),
                        path,
                        timeout_seconds=timeout,
                        max_steps=steps,
                    )
                self.assertEqual(read_first_output(path)["status"], "incomplete")

    def test_backwards_recorded_clock_is_not_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            # submission, loop, first step, loop, final step, completion, error receipt
            with patch(
                "kvprobe.first_output_timing.time.monotonic_ns",
                side_effect=[100, 101, 120, 121, 140, 139, 145],
            ):
                capture_first_output(Engine(), "external", [1], params(), path)
            self.assertEqual(read_first_output(path)["status"], "incomplete")

    def test_observed_receipt_rejects_semantic_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            raw, _ = capture_first_output(Engine(), "external", [1], params(), path)
            for field, bad in [
                ("clock", "wall"),
                ("submitted_ns", True),
                ("status", []),
                ("gate2", "PASS"),
                ("input_sha256", "bad"),
                ("max_tokens", True),
            ]:
                with self.subTest(field=field):
                    value = copy.deepcopy(raw)
                    value[field] = bad
                    path.write_text(json.dumps(value))
                    with self.assertRaises(FirstOutputError):
                        read_first_output(path)
            for action in ("wrong-id", "wrong-time", "final-first", "changed-token"):
                value = copy.deepcopy(raw)
                if action == "wrong-id":
                    value["events"][0]["request_id"] = "other"
                if action == "wrong-time":
                    value["events"][0]["observed_ns"] = value["completed_ns"] + 1
                if action == "final-first":
                    value["events"][0]["finished"] = True
                if action == "changed-token":
                    value["events"][1]["token_ids"] = [7, 6]
                path.write_text(json.dumps(value))
                with self.assertRaises(FirstOutputError):
                    read_first_output(path)

    def test_malformed_and_duplicate_json_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.json"
            for text in ('{"x":1,"x":2}', '{"x":NaN}', "{broken", "[]"):
                path.write_text(text)
                with self.assertRaises(FirstOutputError):
                    read_first_output(path)

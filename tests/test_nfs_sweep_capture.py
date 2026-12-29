# SPDX-License-Identifier: Apache-2.0
"""Synthetic engine/proc tests; no storage or serving measurements are made."""

# Standard
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

# First Party
from kvprobe.nfs_observation import NfsObservationError
from kvprobe.nfs_sweep_capture import (
    NfsSweepCaptureError,
    capture_sweep_operation,
    replay_sweep_operation,
)
from kvprobe.nfs_sweep_plan import write_sweep_plan
from tests.test_nfs_sweep_plan import specification
from tests.test_nfs_write_observation import MOUNT, proc


def encoded(value: Any) -> bytes:
    """Encode fixtures with the documented canonical JSON byte representation."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def params(**overrides: Any) -> SimpleNamespace:
    """Return public-shaped synthetic sampling parameters."""
    values = {"n": 1, "max_tokens": 2, "ignore_eos": True,
              "output_kind": SimpleNamespace(name="CUMULATIVE")}
    return SimpleNamespace(**(values | overrides))


class Engine:
    """One public engine submits the whole batch before returning step outputs."""

    def __init__(self, state: dict[str, Any], fault: str = "") -> None:
        self.state = state
        self.fault = fault
        self.pending: list[str] = []
        self.added: list[str] = []
        self.aborted: list[str] = []
        self.frames = 0

    def has_unfinished_requests(self) -> bool:
        """Report the synthetic queue."""
        return bool(self.pending)

    def add_request(self, request_id: str, prompt: Any, sampling: Any) -> str:
        """Retain submission; optionally fail during a partial batch."""
        if self.fault == "submit" and self.added:
            raise RuntimeError("synthetic submission failure")
        internal = "internal-" + request_id
        self.added.append(request_id)
        self.pending.append(internal)
        return internal

    def step(self) -> list[Any]:
        """Return cumulative output for every queued request, or fail explicitly."""
        self.frames += 1
        self.state["payload"] = self.state.get("payload", 0) + 4096
        self.state["operations"] = self.state.get("operations", 0) + 1
        if self.fault == "step":
            raise RuntimeError("synthetic step failure")
        finished = self.frames == 2
        tokens = [5, 6] if finished else [5]
        requests = list(self.pending)
        if self.fault == "unknown":
            requests = ["unplanned"]
        if self.fault == "missing":
            requests = requests[:1]
        result = [SimpleNamespace(
            request_id=identity, finished=finished,
            outputs=[SimpleNamespace(token_ids=tokens)],
        ) for identity in requests]
        if finished:
            self.pending.clear()
        return result

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Retain public abort calls made after observation failure."""
        if not internal:
            raise AssertionError("expected internal IDs")
        self.aborted.extend(request_ids)
        self.pending.clear()
        if self.fault == "abort":
            raise RuntimeError("synthetic abort failure")


def prepare(root: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Freeze a synthetic plan whose prompt/family declarations match the inputs."""
    source = specification()
    family = {"scope": "synthetic fixture, not runtime evidence"}
    inputs = {
        "entry-a": {"prompt_token_ids": list(range(33))},
        "entry-b": {"prompt_token_ids": list(range(40, 73))},
    }
    source["configuration_family_sha256"] = sha256(encoded(family)).hexdigest()
    for entry in source["entries"]:
        entry["prompt_sha256"] = sha256(encoded(inputs[entry["entry_id"]])).hexdigest()
    return write_sweep_plan(root / "plan.json", source), family, inputs


def capture(root: Path, fault: str = "", **kwargs: Any) -> tuple[Path, Engine]:
    """Exercise the public producer against synthetic counters and real files."""
    plan, family, inputs = prepare(root)
    state: dict[str, Any] = {}
    engine = Engine(state, fault)
    output = root / "operation"
    with proc(state):
        capture_sweep_operation(
            output, MOUNT, plan, {"kind": "envelope", "batch_id": "parallel"},
            family, inputs, engine, params(), **kwargs,
        )
    return output, engine


def rewrite(root: Path, filename: str, value: Any) -> None:
    """Reseal synthetic fixtures to exercise semantic checks beyond raw hashes."""
    target = root / filename
    target.write_bytes(encoded(value))
    manifest = json.loads((root / "manifest.json").read_bytes())
    if filename == "manifest.json":
        return
    digest = sha256(target.read_bytes()).hexdigest()

    def update(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("path") == filename and "sha256" in value:
                value["sha256"] = digest
            for child in value.values():
                update(child)
        elif isinstance(value, list):
            for child in value:
                update(child)

    update(manifest)
    (root / "manifest.json").write_bytes(encoded(manifest))


class SweepCaptureTests(unittest.TestCase):
    """Test capture/replay availability independently from serving qualification."""

    def test_batch_roundtrip_is_offline_and_retains_each_request(self) -> None:
        """Raw output/timing and batch counters replay without live proc or PASS."""
        with tempfile.TemporaryDirectory() as tmp:
            root, engine = capture(Path(tmp))
            original_readlink = os.readlink

            def offline_link(path: Any, *args: Any, **kwargs: Any) -> str:
                if str(path).startswith("/proc/"):
                    raise AssertionError("live proc access")
                return original_readlink(path, *args, **kwargs)

            with patch("os.readlink", side_effect=offline_link):
                result = replay_sweep_operation(root)
            self.assertEqual(result["status"], "observed")
            self.assertEqual(engine.added, ["r2", "r3"])
            self.assertEqual(
                [row["request_id"] for row in result["timing"]["requests"]],
                engine.added,
            )
            for row in result["timing"]["requests"]:
                self.assertEqual(row["events"][-1]["token_ids"], [5, 6])
            self.assertEqual(
                result["windows"][1]["counter_delta"]["server_write_payload_bytes"],
                8192,
            )
            self.assertEqual(
                result["windows"][0]["counter_delta"]["server_write_payload_bytes"], 0
            )
            self.assertEqual(result["gate4"], "not_assessed")
            self.assertEqual(result["gate5"], "not_assessed")
            self.assertEqual(result["serving_verification"], "not_assessed")
            self.assertNotIn("performance_claims", result)

    def test_capacity_store_and_retrieve_have_distinct_membership(self) -> None:
        """One selected entry has a separate operation and original set per role."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan, family, inputs = prepare(root)
            for role in ("capacity_store", "capacity_retrieve"):
                state: dict[str, Any] = {}
                output = root / role
                with proc(state):
                    capture_sweep_operation(
                        output, MOUNT, plan,
                        {"kind": role, "point_id": "small", "entry_id": "entry-a"},
                        family, {"entry-a": inputs["entry-a"]}, Engine(state), params(),
                    )
                result = replay_sweep_operation(output)
                self.assertEqual(result["status"], "observed")
                self.assertEqual(result["selection"]["kind"], role)
                self.assertEqual(len(result["timing"]["requests"]), 1)

    def test_partial_submission_step_and_missing_output_keep_all_attempts(self) -> None:
        """Failure retains every planned row and never becomes observed service."""
        for fault in ("submit", "step", "unknown", "missing"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root, engine = capture(Path(tmp), fault)
                result = replay_sweep_operation(root)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(len(result["timing"]["requests"]), 2)
                self.assertIsNotNone(result["timing"]["error"])
                self.assertTrue(engine.aborted)
                self.assertEqual(result["windows"][1]["status"], "callback_error")

    def test_settle_failure_does_not_erase_completed_request_originals(self) -> None:
        """Collection failure stays separate from completed generation timings."""
        def fail() -> None:
            raise RuntimeError("synthetic completion-wait failure")

        with tempfile.TemporaryDirectory() as tmp:
            root, _ = capture(Path(tmp), settle=fail)
            result = replay_sweep_operation(root)
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["timing"]["error"])
            self.assertTrue(all(
                row["completed_ns"] is not None for row in result["timing"]["requests"]
            ))
            self.assertIn(
                "completion-wait failure", result["windows"][1]["callback_error"]
            )

    def test_missing_initial_counter_seals_failure_without_submission(self) -> None:
        """Unavailable counters create retained partial originals, not zero bytes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan, family, inputs = prepare(root)
            state: dict[str, Any] = {"write_missing": True}
            engine = Engine(state)
            with proc(state):
                capture_sweep_operation(
                    root / "operation", MOUNT, plan,
                    {"kind": "envelope", "batch_id": "parallel"}, family,
                    inputs, engine, params(),
                )
            result = replay_sweep_operation(root / "operation")
            self.assertEqual(engine.added, [])
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNotNone(result["capture_error"])
            self.assertIsNone(result["timing"])
            self.assertEqual(result["windows"], [])

    def test_step_bound_and_abort_failure_preserve_incomplete_outcomes(self) -> None:
        """The observation loop is bounded; cleanup failure cannot erase the error."""
        with tempfile.TemporaryDirectory() as tmp:
            root, engine = capture(Path(tmp), "abort", max_steps=1)
            result = replay_sweep_operation(root)
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(engine.frames, 1)
            self.assertIn("step limit", result["timing"]["error"])
            self.assertIn("abort failure", result["timing"]["abort_error"])
            self.assertIn("request_observation_incomplete", result["reasons"])

    def test_plan_clock_mismatch_prevents_engine_submission(self) -> None:
        """A plan from another clock domain cannot acquire a new operation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan, family, inputs = prepare(root)
            plan["clock_domain"]["time_namespace"] = "time:[999]"
            engine = Engine({})
            with proc({}):
                manifest = capture_sweep_operation(
                    root / "operation", MOUNT, plan,
                    {"kind": "envelope", "batch_id": "parallel"},
                    family, inputs, engine, params(),
                )
            self.assertEqual(engine.added, [])
            self.assertIn("clock domain", manifest["capture_error"])
            with self.assertRaises(NfsSweepCaptureError):
                replay_sweep_operation(root / "operation")

    def test_timing_outside_counter_bracket_is_refused_even_after_reseal(self) -> None:
        """A valid token sequence cannot borrow unrelated counter timestamps."""
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = capture(Path(tmp))
            manifest = json.loads((root / "manifest.json").read_bytes())
            operation = json.loads(
                (root / manifest["windows"]["operation"]["path"]).read_bytes()
            )
            timing = json.loads((root / "timing.json").read_bytes())
            timing["started_ns"] = operation["operation_interval_ns"][0] - 1
            rewrite(root, "timing.json", timing)
            with self.assertRaises(NfsSweepCaptureError):
                replay_sweep_operation(root)

    def test_invalid_inputs_scope_and_overwrite_submit_no_request(self) -> None:
        """Refuse malformed plans/inputs and unsafe output before engine mutation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan, family, inputs = prepare(root)
            engine = Engine({})
            calls = {
                "output": root / "unused", "mountpoint": MOUNT, "plan": plan,
                "selection": {"kind": "envelope", "batch_id": "parallel"},
                "family": family, "inputs": inputs, "engine": engine,
                "params": params(),
            }
            for change in (
                {"family": {}}, {"inputs": {}},
                {"selection": {"kind": "envelope", "batch_id": "unknown"}},
                {"selection": {
                    "kind": "capacity_store", "point_id": "small", "entry_id": "entry-b"
                }},
                {"inputs": {**inputs, "entry-a": {"prompt_token_ids": [999] * 33}}},
                {"params": params(n=2)}, {"timeout_seconds": True},
                {"max_steps": 0}, {"mountpoint": "relative"},
                {"mountpoint": str(root)},
            ):
                with (
                    self.subTest(change=change),
                    self.assertRaises(NfsSweepCaptureError),
                ):
                    capture_sweep_operation(**(calls | change))
                self.assertFalse((root / "unused").exists())
            (root / "unused").mkdir()
            with self.assertRaises(FileExistsError):
                capture_sweep_operation(**calls)
            self.assertEqual(engine.added, [])

    def test_inventory_hash_extra_missing_and_symlink_are_refused(self) -> None:
        """Raw artifacts cannot change, disappear, grow extra files or alias outside."""
        for fault in ("change", "missing", "extra", "symlink"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root, _ = capture(Path(tmp))
                if fault == "change":
                    (root / "timing.json").write_bytes(b"changed")
                elif fault == "missing":
                    (root / "timing.json").unlink()
                elif fault == "extra":
                    (root / "extra.txt").write_text("extra attempt")
                else:
                    source = root.parent / "outside.txt"
                    source.write_text("outside")
                    (root / "alias.txt").symlink_to(source)
                with self.assertRaises(NfsSweepCaptureError):
                    replay_sweep_operation(root)

    def test_resealed_semantic_changes_are_not_trusted(self) -> None:
        """Rehashing altered membership/clock/output does not make it acceptable."""
        faults = (
            "request", "missing", "entry", "event", "event-request", "clock",
            "family", "plan",
        )
        for fault in faults:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root, _ = capture(Path(tmp))
                timing = json.loads((root / "timing.json").read_bytes())
                if fault == "request":
                    timing["requests"][0]["request_id"] = "unplanned"
                elif fault == "missing":
                    timing["requests"].pop()
                elif fault == "entry":
                    timing["requests"][0]["entry_id"] = "entry-b"
                elif fault == "event":
                    timing["requests"][0]["events"][0]["token_ids"] = [99, 100]
                elif fault == "event-request":
                    timing["requests"][0]["events"][0]["request_id"] = "unplanned"
                elif fault == "clock":
                    timing["ended_ns"] = timing["started_ns"]
                elif fault == "family":
                    rewrite(root, "family.json", {"changed": True})
                else:
                    plan = json.loads((root / "plan.json").read_bytes())
                    plan["upper_tier_capacity_bytes"] += 1
                    rewrite(root, "plan.json", plan)
                if fault not in ("family", "plan"):
                    rewrite(root, "timing.json", timing)
                with self.assertRaises(NfsSweepCaptureError):
                    replay_sweep_operation(root)

    def test_duplicate_json_and_unknown_manifest_version_are_refused(self) -> None:
        """No parser fallback or stored verdict field can override raw replay."""
        with tempfile.TemporaryDirectory() as tmp:
            root, _ = capture(Path(tmp))
            manifest = json.loads((root / "manifest.json").read_bytes())
            for change in (
                {"nfs_sweep_capture_version": "99.0.0"}, {"gate5": "PASS"},
                {"plan": {"path": "../escape", "sha256": "a" * 64}},
            ):
                rewrite(root, "manifest.json", manifest | change)
                with self.assertRaises((NfsSweepCaptureError, NfsObservationError)):
                    replay_sweep_operation(root)
            (root / "manifest.json").write_bytes(b'{"x":1,"x":2}')
            with self.assertRaises(NfsSweepCaptureError):
                replay_sweep_operation(root)


if __name__ == "__main__":
    unittest.main()

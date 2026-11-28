# SPDX-License-Identifier: Apache-2.0
"""Experimental serial first-output observation; no Gate 1 or Gate 2 verdict."""

# Standard
from collections.abc import Sequence
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Protocol


class StepEngine(Protocol):
    """Public synchronous engine methods used by the bounded prototype."""

    def has_unfinished_requests(self) -> bool:
        """Return whether the engine still has queued or executing requests."""
        ...

    def add_request(self, request_id: str, prompt: Any, params: Any) -> str:
        """Submit one request and return its internal request ID."""
        ...

    def step(self) -> list[Any]:
        """Return newly visible outputs after one engine iteration."""
        ...

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Abort the selected internal request after a failed observation."""
        ...


class FirstOutputError(ValueError):
    """The prototype input or retained timing receipt is invalid."""


def _tokens(value: Any) -> list[int]:
    if (
        not isinstance(value, (list, tuple))
        or not value
        or any(type(x) is not int or x < 0 for x in value)
    ):
        raise FirstOutputError("token IDs must be nonempty nonnegative integers")
    return list(value)


def _identity(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FirstOutputError(label + " must be nonempty text")
    return value


def capture_first_output(
    engine: StepEngine,
    request_id: str,
    prompt_token_ids: Sequence[int],
    params: Any,
    output: Path,
    *,
    timeout_seconds: float = 60,
    max_steps: int = 4096,
) -> tuple[dict[str, Any], Any | None]:
    """Retain serial application-observed first-token and completion timestamps.

    Args:
        engine: Idle public engine implementing add_request/step/abort_request.
        request_id: External request ID; the returned internal ID is also retained.
        prompt_token_ids: Exact token IDs. Their canonical TokensPrompt is hashed.
        params: Sampling object with n=1, max_tokens>=2, ignore_eos=True and
            output_kind.name=CUMULATIVE. No vLLM dependency is imported here.
        output: Exclusive JSON output outside the measured filesystem. The caller
            owns source/configuration/NFS bindings and the outer process timeout.
        timeout_seconds: Positive loop deadline up to 600 seconds. A blocking
            step cannot be interrupted here; use a bounded parent supervisor.
        max_steps: Positive iteration limit, up to 100000.

    Returns:
        Raw timing receipt and the final public RequestOutput, or None on failure.
        Failed attempts retain error and observed events. No serving verdict or
        Gate 2 PASS is produced. Timing includes engine and observation overhead.

    Raises:
        FirstOutputError: Invalid inputs/settings or a non-idle engine, before
            submission. Runtime observation errors are retained in the receipt.
        OSError: Existing/unwritable output. No request is submitted on overwrite.
    """
    _identity(request_id, "request ID")
    tokens = _tokens(list(prompt_token_ids))
    maximum = getattr(params, "max_tokens", None)
    if (
        type(maximum) is not int
        or not 2 <= maximum <= 64
        or type(getattr(params, "n", None)) is not int
        or params.n != 1
        or getattr(params, "ignore_eos", None) is not True
        or getattr(getattr(params, "output_kind", None), "name", None) != "CUMULATIVE"
    ):
        raise FirstOutputError("requires n=1, 2-64 tokens, ignore_eos and CUMULATIVE")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 600
        or type(max_steps) is not int
        or not 1 <= max_steps <= 100000
    ):
        raise FirstOutputError("invalid deadline or step limit")
    if engine.has_unfinished_requests():
        raise FirstOutputError("the prototype requires an idle serial engine")
    encoded = json.dumps(
        {"prompt_token_ids": tokens}, sort_keys=True, separators=(",", ":")
    ).encode()
    record: dict[str, Any] = {
        "first_output_timing_version": "0.1.0-experimental",
        "metric": "application_observed_first_output",
        "clock": "CLOCK_MONOTONIC",
        "request_id": request_id,
        "internal_request_id": None,
        "input_sha256": sha256(encoded).hexdigest(),
        "producer_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "output_kind": "CUMULATIVE",
        "max_tokens": maximum,
        "submitted_ns": None,
        "completed_ns": None,
        "events": [],
        "status": "incomplete",
        "error": None,
        "abort_error": None,
        "serving_verification": "not_assessed",
        "gate2": "not_assessed",
    }
    final = None
    # Reserve the artifact before submission; never replace a previous attempt.
    with output.open("x", encoding="utf-8") as stream:
        try:
            started = time.monotonic_ns()
            record["submitted_ns"] = started
            internal = engine.add_request(
                request_id, {"prompt_token_ids": tokens}, params
            )
            record["internal_request_id"] = _identity(internal, "internal request ID")
            steps = 0
            previous: list[int] = []
            previous_ns = started
            while engine.has_unfinished_requests():
                if steps >= max_steps:
                    raise FirstOutputError("step limit exceeded")
                if time.monotonic_ns() - started > timeout_seconds * 1e9:
                    raise FirstOutputError("observation deadline exceeded")
                outputs = engine.step()
                seen = time.monotonic_ns()  # Before inspecting the returned outputs.
                if seen < previous_ns:
                    raise FirstOutputError("monotonic clock moved backwards")
                previous_ns = seen
                steps += 1
                for item in outputs:
                    if final is not None:
                        raise FirstOutputError("output arrived after completion")
                    if getattr(item, "request_id", None) not in {request_id, internal}:
                        raise FirstOutputError("output belongs to another request")
                    finished = getattr(item, "finished", None)
                    choices = getattr(item, "outputs", None)
                    if type(finished) is not bool or not isinstance(choices, list):
                        raise FirstOutputError("unsupported engine output")
                    if len(choices) != 1:
                        raise FirstOutputError("requires one completion choice")
                    ids = list(getattr(choices[0], "token_ids", []))
                    if not ids:
                        if finished:
                            raise FirstOutputError("finished without a token")
                        continue
                    ids = _tokens(ids)
                    if ids[: len(previous)] != previous or len(ids) > maximum:
                        raise FirstOutputError(
                            "cumulative tokens changed or exceeded limit"
                        )
                    record["events"].append(
                        {
                            "observed_ns": seen,
                            "request_id": item.request_id,
                            "token_ids": ids,
                            "finished": finished,
                        }
                    )
                    previous = ids
                    if len(record["events"]) == 1 and (finished or len(ids) != 1):
                        raise FirstOutputError(
                            "first observation was not one intermediate token"
                        )
                    if finished:
                        if final is not None:
                            raise FirstOutputError("duplicate final output")
                        final = item
            record["completed_ns"] = time.monotonic_ns()
            if final is None or len(previous) != maximum:
                raise FirstOutputError("missing complete final output")
            if not (
                started
                < record["events"][0]["observed_ns"]
                <= previous_ns
                <= record["completed_ns"]
            ):
                raise FirstOutputError(
                    "first output is outside the observation interval"
                )
            record["status"] = "observed"
        except Exception as exc:
            record["error"] = {"type": type(exc).__name__, "message": str(exc)}
            record["completed_ns"] = time.monotonic_ns()
            internal = record["internal_request_id"]
            if internal is not None:
                try:
                    engine.abort_request([internal], internal=True)
                except Exception as cleanup:
                    record["abort_error"] = {
                        "type": type(cleanup).__name__,
                        "message": str(cleanup),
                    }
            final = None
        json.dump(record, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return record, final


def read_first_output(path: Path) -> dict[str, Any]:
    """Read an experimental receipt and derive timing only for observed captures.

    Args:
        path: Retained JSON receipt from capture_first_output.

    Returns:
        Raw receipt plus ttft_ns and total_ns, or null durations for an incomplete
        attempt. These are observations; gate2 and serving_verification stay
        not_assessed. Source and deployment qualification remain caller duties.

    Raises:
        FirstOutputError: Malformed, duplicate/nonfinite or inconsistent receipt.
        OSError: Input cannot be read.
    """

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in items:
            if key in result:
                raise FirstOutputError("duplicate timing JSON key")
            result[key] = value
        return result

    def constant(value: str) -> None:
        raise FirstOutputError("nonfinite timing value: " + value)

    try:
        record = json.loads(
            path.read_bytes(), object_pairs_hook=pairs, parse_constant=constant
        )
    except (ValueError, UnicodeError) as exc:
        raise FirstOutputError(str(exc)) from exc
    return validate_first_output(record)


def validate_first_output(record: Any) -> dict[str, Any]:
    """Validate a parsed first-output receipt without reading or changing files.

    Args:
        record: Parsed raw receipt, without derived duration fields.

    Returns:
        A new mapping with derived durations, or null durations for incomplete capture.

    Raises:
        FirstOutputError: The receipt contradicts the raw observation contract.
    """
    fields = {
        "first_output_timing_version",
        "metric",
        "clock",
        "request_id",
        "internal_request_id",
        "input_sha256",
        "producer_sha256",
        "output_kind",
        "max_tokens",
        "submitted_ns",
        "completed_ns",
        "events",
        "status",
        "error",
        "abort_error",
        "serving_verification",
        "gate2",
    }
    if (
        not isinstance(record, dict)
        or set(record) != fields
        or (
            record.get("first_output_timing_version") != "0.1.0-experimental"
            or record.get("clock") != "CLOCK_MONOTONIC"
            or record.get("metric") != "application_observed_first_output"
            or record.get("serving_verification") != "not_assessed"
            or record.get("gate2") != "not_assessed"
            or not isinstance(record.get("status"), str)
            or record["status"] not in {"observed", "incomplete"}
        )
    ):
        raise FirstOutputError("unsupported timing receipt")
    _identity(record["request_id"], "request ID")
    for name in ("input_sha256", "producer_sha256"):
        if not isinstance(record[name], str) or not re.fullmatch(
            r"[0-9a-f]{64}", record[name]
        ):
            raise FirstOutputError("malformed timing hash")
    if (
        type(record["max_tokens"]) is not int
        or not 2 <= record["max_tokens"] <= 64
        or record["output_kind"] != "CUMULATIVE"
        or not isinstance(record["events"], list)
    ):
        raise FirstOutputError("unsupported timing sampling or events")
    if record["status"] == "incomplete":
        if not isinstance(record.get("error"), dict):
            raise FirstOutputError("incomplete capture needs its original error")
        return {**record, "ttft_ns": None, "total_ns": None}
    _identity(record.get("request_id"), "request ID")
    internal = _identity(record.get("internal_request_id"), "internal request ID")
    if record.get("error") is not None or record.get("abort_error") is not None:
        raise FirstOutputError("observed capture cannot contain an error")
    start, end, events = (
        record.get(k) for k in ("submitted_ns", "completed_ns", "events")
    )
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 <= start < end
        or not isinstance(events, list)
        or len(events) < 2
    ):
        raise FirstOutputError("missing or malformed timing bounds/events")
    prior = start
    tokens: list[int] = []
    for index, event in enumerate(events):
        if not isinstance(event, dict) or set(event) != {
            "observed_ns",
            "request_id",
            "token_ids",
            "finished",
        }:
            raise FirstOutputError("malformed output event")
        when = event["observed_ns"]
        ids = _tokens(event["token_ids"])
        _identity(event["request_id"], "output request ID")
        if (
            type(when) is not int
            or not start < when <= end
            or when < prior
            or event["request_id"] not in {record["request_id"], internal}
            or type(event["finished"]) is not bool
            or event["finished"] != (index == len(events) - 1)
            or ids[: len(tokens)] != tokens
        ):
            raise FirstOutputError("inconsistent output timeline/identity/tokens")
        if index == 0 and len(ids) != 1:
            raise FirstOutputError("first output was not an intermediate token")
        prior, tokens = when, ids
    if (
        len(tokens) != record.get("max_tokens")
        or record.get("output_kind") != "CUMULATIVE"
    ):
        raise FirstOutputError("output contract mismatch")
    return {
        **record,
        "ttft_ns": events[0]["observed_ns"] - start,
        "total_ns": end - start,
    }

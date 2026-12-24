# SPDX-License-Identifier: Apache-2.0
"""Plan-bound raw NFS sweep operations; no serving or performance verdict."""

# Standard
from collections.abc import Callable
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import time
from typing import Any

# Local
from .first_output_timing import StepEngine
from .nfs_bundle import read_artifact, read_snapshot
from .nfs_sweep_plan import NfsSweepPlanError, sweep_plan_sha256, validate_sweep_plan
from .nfs_write_observation import capture_write_window, replay_write_window


class NfsSweepCaptureError(ValueError):
    """The raw operation's plan, membership, originals or interval is invalid."""


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (ValueError, TypeError) as exc:
        raise NfsSweepCaptureError("non-JSON sweep input") from exc


def _keys(value: Any, fields: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsSweepCaptureError("unexpected or missing " + label + " fields")


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise NfsSweepCaptureError("duplicate sweep JSON key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise NfsSweepCaptureError("nonfinite sweep JSON value: " + value)


def _decode(data: bytes) -> Any:
    try:
        return json.loads(data, object_pairs_hook=_pairs, parse_constant=_constant)
    except (ValueError, UnicodeError) as exc:
        raise NfsSweepCaptureError("unreadable sweep original: " + str(exc)) from exc


def _save(root: Path, name: str, value: Any) -> dict[str, str]:
    data = _encoded(value)
    with (root / name).open("xb") as stream:
        stream.write(data)
    return {"path": name, "sha256": sha256(data).hexdigest()}


def _plan(value: Any) -> dict[str, Any]:
    try:
        return validate_sweep_plan(value)
    except NfsSweepPlanError as exc:
        raise NfsSweepCaptureError("invalid sweep plan: " + str(exc)) from exc


def _requests(plan: dict[str, Any], selection: Any) -> list[dict[str, str]]:
    if not isinstance(selection, dict):
        raise NfsSweepCaptureError("selection must be an object")
    if selection.get("kind") == "envelope":
        _keys(selection, {"kind", "batch_id"}, "selection")
        for batch in plan["envelope_batches"]:
            if batch["batch_id"] == selection["batch_id"]:
                return batch["requests"]
    elif selection.get("kind") in ("capacity_store", "capacity_retrieve"):
        _keys(selection, {"kind", "point_id", "entry_id"}, "selection")
        for point_index, point in enumerate(plan["capacity_points"]):
            if point["point_id"] != selection["point_id"]:
                continue
            for entry_index, entry_id in enumerate(point["entry_ids"]):
                if entry_id == selection["entry_id"]:
                    role = "store" if selection["kind"] == "capacity_store" else "read"
                    return [{
                        "request_id": f"{role}-{point_index}-{entry_index}",
                        "entry_id": entry_id,
                    }]
    raise NfsSweepCaptureError("operation is not in the retained plan")


def _inputs(
    plan: dict[str, Any], requests: list[dict[str, str]], inputs: Any
) -> None:
    required = {row["entry_id"] for row in requests}
    if not isinstance(inputs, dict) or set(inputs) != required:
        raise NfsSweepCaptureError("inputs must cover exactly the selected entries")
    entries = {row["entry_id"]: row for row in plan["entries"]}
    for entry_id in required:
        prompt = inputs[entry_id]
        _keys(prompt, {"prompt_token_ids"}, "prompt")
        tokens = prompt["prompt_token_ids"]
        if (
            not isinstance(tokens, list)
            or len(tokens) != entries[entry_id]["context_tokens"]
            or any(type(token) is not int or token < 0 for token in tokens)
            or sha256(_encoded(prompt)).hexdigest()
            != entries[entry_id]["prompt_sha256"]
        ):
            raise NfsSweepCaptureError("prompt differs from its planned entry")


def _sampling(params: Any, timeout_seconds: float, max_steps: int) -> int:
    maximum = getattr(params, "max_tokens", None)
    if (
        type(maximum) is not int or not 2 <= maximum <= 64
        or type(getattr(params, "n", None)) is not int or params.n != 1
        or getattr(params, "ignore_eos", None) is not True
        or getattr(getattr(params, "output_kind", None), "name", None) != "CUMULATIVE"
    ):
        raise NfsSweepCaptureError("requires n=1, 2-64 tokens, ignore_eos, CUMULATIVE")
    if (
        type(timeout_seconds) not in (int, float)
        or not 0 < timeout_seconds <= 600 or not math.isfinite(timeout_seconds)
        or type(max_steps) is not int or not 1 <= max_steps <= 100000
    ):
        raise NfsSweepCaptureError("invalid observation deadline or step limit")
    return maximum


def _observe(
    root: Path, engine: StepEngine, requests: list[dict[str, str]],
    inputs: dict[str, Any], params: Any, maximum: int,
    timeout_seconds: float, max_steps: int,
) -> dict[str, str]:
    rows = [
        {**row, "internal_request_id": None, "submitted_ns": None,
         "completed_ns": None, "events": []}
        for row in requests
    ]
    record: dict[str, Any] = {
        "started_ns": time.monotonic_ns(), "ended_ns": None,
        "max_tokens": maximum, "requests": rows, "error": None,
        "abort_error": None, "step_count": 0,
    }
    aliases: dict[str, dict[str, Any]] = {}
    externals = {row["request_id"] for row in rows}
    submitted: list[str] = []
    previous_ns = record["started_ns"]
    try:
        for row in rows:
            now = time.monotonic_ns()
            if now < previous_ns or now - record["started_ns"] > timeout_seconds * 1e9:
                raise NfsSweepCaptureError("submission clock or deadline violated")
            previous_ns = now
            row["submitted_ns"] = now
            internal = engine.add_request(
                row["request_id"], inputs[row["entry_id"]], params
            )
            if isinstance(internal, str) and internal:
                submitted.append(internal)
                row["internal_request_id"] = internal
            if (
                not isinstance(internal, str) or not internal.strip()
                or internal in aliases
                or (internal in externals and internal != row["request_id"])
            ):
                raise NfsSweepCaptureError("ambiguous internal request mapping")
            aliases[internal] = row
            aliases[row["request_id"]] = row
        while engine.has_unfinished_requests():
            if record["step_count"] >= max_steps:
                raise NfsSweepCaptureError("step limit exceeded")
            if time.monotonic_ns() - record["started_ns"] > timeout_seconds * 1e9:
                raise NfsSweepCaptureError("observation deadline exceeded")
            record["step_count"] += 1
            outputs = engine.step()
            seen = time.monotonic_ns()
            if (
                seen < previous_ns
                or seen - record["started_ns"] > timeout_seconds * 1e9
            ):
                raise NfsSweepCaptureError("observation clock or deadline violated")
            previous_ns = seen
            if not isinstance(outputs, list):
                raise NfsSweepCaptureError("unsupported engine frame")
            for item in outputs:
                identity = getattr(item, "request_id", None)
                row = aliases.get(identity) if isinstance(identity, str) else None
                if row is None or row["completed_ns"] is not None:
                    raise NfsSweepCaptureError(
                        "unknown request or output after completion"
                    )
                choices = getattr(item, "outputs", None)
                finished = getattr(item, "finished", None)
                if (
                    not isinstance(choices, list) or len(choices) != 1
                    or type(finished) is not bool
                ):
                    raise NfsSweepCaptureError("unsupported completion shape")
                tokens = list(getattr(choices[0], "token_ids", []))
                if not tokens and not finished:
                    continue
                prior = row["events"][-1]["token_ids"] if row["events"] else []
                if (
                    not tokens
                    or any(type(token) is not int or token < 0 for token in tokens)
                    or tokens[:len(prior)] != prior or len(tokens) > maximum
                    or (not prior and (len(tokens) != 1 or finished))
                    or (finished and len(tokens) != maximum)
                ):
                    raise NfsSweepCaptureError(
                        "invalid cumulative first-output sequence"
                    )
                row["events"].append({
                    "observed_ns": seen, "request_id": identity,
                    "token_ids": tokens, "finished": finished,
                })
                if finished:
                    row["completed_ns"] = seen
        if any(row["completed_ns"] is None for row in rows):
            raise NfsSweepCaptureError("planned request has no complete output")
    except Exception as exc:
        record["error"] = type(exc).__name__ + ": " + str(exc)
        try:
            if submitted:
                engine.abort_request(list(dict.fromkeys(submitted)), internal=True)
        except Exception as cleanup:
            record["abort_error"] = type(cleanup).__name__ + ": " + str(cleanup)
    record["ended_ns"] = time.monotonic_ns()
    if record["error"] is None and (
        record["ended_ns"] < previous_ns
        or record["ended_ns"] - record["started_ns"] > timeout_seconds * 1e9
    ):
        record["error"] = "observation clock or deadline violated at completion"
    return _save(root, "timing.json", record)


def _inventory(root: Path) -> list[dict[str, str]]:
    refs = []
    for path in sorted(root.iterdir()):
        if path.name == "manifest.json":
            continue
        if path.is_symlink() or not path.is_file():
            raise NfsSweepCaptureError("operation originals must be regular flat files")
        refs.append({
            "path": path.name, "sha256": sha256(path.read_bytes()).hexdigest()
        })
    return refs


def capture_sweep_operation(
    output: Path, mountpoint: str, plan: dict[str, Any], selection: dict[str, str],
    family: dict[str, Any], inputs: dict[str, Any], engine: StepEngine, params: Any,
    *, settle: Callable[[], None] | None = None,
    timeout_seconds: float = 60, max_steps: int = 4096,
) -> dict[str, Any]:
    """Capture one planned store, retrieval or distinct-entry request batch.

    Args:
        output: New flat operation directory outside the measured mount.
        mountpoint: Exact Linux NFS/RDMA mountpoint.
        plan: Valid retained schedule, created before this operation.
        selection: ``kind=envelope, batch_id`` or ``kind=capacity_store`` /
            ``capacity_retrieve, point_id, entry_id`` from that plan.
        family: Caller-retained common configuration object matching the plan
            digest; this helper does not authenticate actual runtime settings.
        inputs: Selected entry ID to exact ``prompt_token_ids`` object.
        engine: Idle public synchronous engine. All batch requests are submitted
            before stepping; actual execution overlap remains unqualified.
        params: n=1, 2-64 output tokens, ignore_eos, CUMULATIVE sampling.
        settle: Optional completion waiter inside the operation counter bracket.
            Its return grants no store-ready/source proof. Retain that separately.
        timeout_seconds: Observation-loop bound, up to 600 seconds.
        max_steps: Step-loop bound, up to 100000.

    Returns:
        Manifest referencing raw snapshots, inputs, timings, plan and inventory.
        Ordinary failures are retained; availability is independent of service.

    Raises:
        NfsSweepCaptureError: Invalid plan/input/scope, busy engine or inventory.
        OSError: Existing output, unavailable proc data or failed artifact write.

    Notes:
        Use a bounded parent process: a blocked engine/settle cannot be interrupted
        by loop limits. No warmup, cache mutation, comparison or gate is automatic.
        Abrupt interruption can leave partial files without a complete manifest.
    """
    frozen = _decode(_encoded(_plan(plan)))
    selection = _decode(_encoded(selection))
    requests = _requests(frozen, selection)
    family, inputs = _decode(_encoded(family)), _decode(_encoded(inputs))
    if (
        not isinstance(family, dict)
        or sha256(_encoded(family)).hexdigest()
        != frozen["configuration_family_sha256"]
    ):
        raise NfsSweepCaptureError("configuration family digest mismatch")
    _inputs(frozen, requests, inputs)
    maximum = _sampling(params, timeout_seconds, max_steps)
    root = Path(output).absolute()
    if (
        not isinstance(mountpoint, str) or not mountpoint.startswith("/")
        or root.resolve().is_relative_to(Path(mountpoint).resolve())
        or (settle is not None and not callable(settle))
    ):
        raise NfsSweepCaptureError(
            "unsafe output/mountpoint or invalid settle callback"
        )
    if engine.has_unfinished_requests():
        raise NfsSweepCaptureError("operation requires an idle engine")
    root.mkdir()
    source = Path(__file__).read_bytes()
    with (root / "producer.py").open("xb") as stream:
        stream.write(source)
    manifest: dict[str, Any] = {
        "nfs_sweep_capture_version": "0.1.0-experimental",
        "plan": _save(root, "plan.json", frozen),
        "plan_sha256": sweep_plan_sha256(frozen), "selection": selection,
        "family": _save(root, "family.json", family),
        "inputs": _save(root, "inputs.json", inputs),
        "observer": {
            "pid": os.getpid(),
            "source": {"path": "producer.py", "sha256": sha256(source).hexdigest()},
        },
        "settings": {
            "max_tokens": maximum, "n": 1, "ignore_eos": True,
            "output_kind": "CUMULATIVE", "timeout_seconds": timeout_seconds,
            "max_steps": max_steps,
        },
        "timing": None, "windows": {}, "capture_error": None,
    }
    try:
        quiet = capture_write_window(root, mountpoint, "quiet-before", lambda: None)
        manifest["windows"]["quiet_before"] = quiet
        before = replay_write_window(root, quiet)
        if (
            before["clock_domain"] != frozen["clock_domain"]
            or before["capture_interval_ns"][0] <= frozen["created_ns"]
        ):
            raise NfsSweepCaptureError("plan clock domain or creation order mismatch")

        def observe() -> None:
            manifest["timing"] = _observe(
                root, engine, requests, inputs, params, maximum,
                timeout_seconds, max_steps,
            )
            timing = _decode(read_artifact(root, manifest["timing"]))
            if timing["error"] is not None:
                raise NfsSweepCaptureError(timing["error"])
            if settle is not None and settle() is not None:
                raise NfsSweepCaptureError("settle callback must return None")

        manifest["windows"]["operation"] = capture_write_window(
            root, mountpoint, "operation", observe,
        )
        manifest["windows"]["quiet_after"] = capture_write_window(
            root, mountpoint, "quiet-after", lambda: None,
        )
    except Exception as exc:
        manifest["capture_error"] = type(exc).__name__ + ": " + str(exc)
    manifest["inventory"] = _inventory(root)
    _save(root, "manifest.json", manifest)
    return manifest


def _timing(record: Any, requests: list[dict[str, str]]) -> bool:
    _keys(
        record,
        {"started_ns", "ended_ns", "max_tokens", "requests", "error", "abort_error",
         "step_count"},
        "timing",
    )
    for name in ("started_ns", "ended_ns"):
        if type(record[name]) is not int or record[name] < 0:
            raise NfsSweepCaptureError("invalid timing interval")
    if record["started_ns"] >= record["ended_ns"]:
        raise NfsSweepCaptureError("invalid timing interval")
    maximum = record["max_tokens"]
    if type(maximum) is not int or not 2 <= maximum <= 64:
        raise NfsSweepCaptureError("invalid output-token count")
    if type(record["step_count"]) is not int or not 0 <= record["step_count"] <= 100000:
        raise NfsSweepCaptureError("invalid observation step count")
    for field in ("error", "abort_error"):
        if record[field] is not None and (
            not isinstance(record[field], str) or not record[field]
        ):
            raise NfsSweepCaptureError("invalid timing error")
    rows = record["requests"]
    if not isinstance(rows, list) or len(rows) != len(requests):
        raise NfsSweepCaptureError("timing omits planned requests")
    complete = True
    internal_ids: set[str] = set()
    submits = []
    first_events = []
    not_submitted = False
    externals = {row["request_id"] for row in requests}
    for row, expected in zip(rows, requests):
        _keys(
            row,
            {"request_id", "entry_id", "internal_request_id", "submitted_ns",
             "completed_ns", "events"},
            "request timing",
        )
        if any(row[key] != value for key, value in expected.items()):
            raise NfsSweepCaptureError("timing request membership/order mismatch")
        submitted, finished = row["submitted_ns"], row["completed_ns"]
        internal = row["internal_request_id"]
        if internal is not None:
            if (not isinstance(internal, str) or not internal.strip()
                or internal in internal_ids
                or (internal in externals and internal != row["request_id"])):
                raise NfsSweepCaptureError("invalid internal request mapping")
            internal_ids.add(internal)
        if submitted is not None:
            if not_submitted:
                raise NfsSweepCaptureError("submission skipped a planned request")
            if (
                type(submitted) is not int
                or not record["started_ns"] <= submitted <= record["ended_ns"]
            ):
                raise NfsSweepCaptureError("invalid submission time")
            submits.append(submitted)
        else:
            not_submitted = True
            if internal is not None or finished is not None:
                raise NfsSweepCaptureError("unsubmitted request has execution metadata")
        events = row["events"]
        if not isinstance(events, list):
            raise NfsSweepCaptureError("events must be a list")
        prior: list[int] = []
        previous = submitted
        terminal = False
        for event in events:
            _keys(
                event, {"observed_ns", "request_id", "token_ids", "finished"}, "event"
            )
            stamp = event["observed_ns"]
            tokens = event["token_ids"]
            terminal_flag = event["finished"]
            if (
                submitted is None or internal is None or terminal
                or not isinstance(event["request_id"], str)
                or event["request_id"] not in (row["request_id"], internal)
                or type(stamp) is not int or type(terminal_flag) is not bool
                or not previous <= stamp <= record["ended_ns"]
                or (not prior and stamp <= submitted)
                or not isinstance(tokens, list) or not tokens
                or any(type(token) is not int or token < 0 for token in tokens)
                or tokens[:len(prior)] != prior or len(tokens) > maximum
                or (not prior and (len(tokens) != 1 or terminal_flag))
                or (terminal_flag and len(tokens) != maximum)
            ):
                raise NfsSweepCaptureError("invalid retained output sequence")
            if not prior:
                first_events.append(stamp)
            prior, previous, terminal = tokens, stamp, terminal_flag
        if finished is not None:
            if type(finished) is not int or not terminal or finished != previous:
                raise NfsSweepCaptureError("invalid request completion")
        elif terminal:
            raise NfsSweepCaptureError("terminal event lacks completion")
        complete = complete and finished is not None and internal is not None
    if submits != sorted(submits) or (
        submits and first_events and max(submits) >= min(first_events)
    ):
        raise NfsSweepCaptureError("batch output precedes complete submission")
    if record["error"] is None and (not complete or record["abort_error"] is not None):
        raise NfsSweepCaptureError("incomplete requests have no observation error")
    return complete and record["error"] is None


def replay_sweep_operation(bundle_dir: Path) -> dict[str, Any]:
    """Recompute one operation from retained originals without live proc access.

    Args:
        bundle_dir: Flat extracted operation directory; archives are not extracted.

    Returns:
        Observation availability, per-request raw timings and recomputed NFS
        deltas/quiet controls. Complete collection is not service qualification,
        correctness, actual concurrency, capacity or a Gate 4/5 verdict.

    Raises:
        NfsSweepCaptureError: Malformed, tampered, incomplete inventory or binding.
        NfsObservationError: Invalid snapshots, counters, namespaces or references.
        OSError: Required originals unavailable.
    """
    root = Path(bundle_dir).resolve(strict=True)
    path = root / "manifest.json"
    if path.is_symlink() or not path.is_file():
        raise NfsSweepCaptureError("manifest must be a regular file")
    manifest = _decode(path.read_bytes())
    _keys(
        manifest,
        {"nfs_sweep_capture_version", "plan", "plan_sha256", "selection", "family",
         "inputs", "observer", "settings", "timing", "windows", "capture_error",
         "inventory"},
        "capture manifest",
    )
    if manifest["nfs_sweep_capture_version"] != "0.1.0-experimental":
        raise NfsSweepCaptureError("unsupported sweep capture version")
    inventory = _inventory(root)
    if inventory != manifest["inventory"]:
        raise NfsSweepCaptureError("operation inventory changed or is incomplete")
    observer = manifest["observer"]
    _keys(observer, {"pid", "source"}, "observer")
    if type(observer["pid"]) is not int or observer["pid"] <= 0:
        raise NfsSweepCaptureError("invalid observer PID")
    read_artifact(root, observer["source"])
    settings = manifest["settings"]
    _keys(
        settings,
        {"max_tokens", "n", "ignore_eos", "output_kind", "timeout_seconds",
         "max_steps"},
        "settings",
    )
    if (
        type(settings["n"]) is not int or settings["n"] != 1
        or settings["ignore_eos"] is not True
        or settings["output_kind"] != "CUMULATIVE"
        or type(settings["max_tokens"]) is not int
        or not 2 <= settings["max_tokens"] <= 64
        or type(settings["timeout_seconds"]) not in (int, float)
        or not 0 < settings["timeout_seconds"] <= 600
        or not math.isfinite(settings["timeout_seconds"])
        or type(settings["max_steps"]) is not int
        or not 1 <= settings["max_steps"] <= 100000
    ):
        raise NfsSweepCaptureError("unsupported retained observer settings")
    plan = _plan(_decode(read_artifact(root, manifest["plan"])))
    if sweep_plan_sha256(plan) != manifest["plan_sha256"]:
        raise NfsSweepCaptureError("canonical plan hash mismatch")
    requests = _requests(plan, manifest["selection"])
    inputs = _decode(read_artifact(root, manifest["inputs"]))
    _inputs(plan, requests, inputs)
    family = _decode(read_artifact(root, manifest["family"]))
    if (
        not isinstance(family, dict)
        or sha256(_encoded(family)).hexdigest()
        != plan["configuration_family_sha256"]
    ):
        raise NfsSweepCaptureError("retained family digest mismatch")
    error = manifest["capture_error"]
    if error is not None and (not isinstance(error, str) or not error):
        raise NfsSweepCaptureError("invalid capture error")
    windows = manifest["windows"]
    names = ["quiet_before", "operation", "quiet_after"]
    # JSON object-key order is not an execution-order proof.
    if (
        not isinstance(windows, dict)
        or set(windows) not in [set(names[:n]) for n in range(4)]
    ):
        raise NfsSweepCaptureError("unknown or skipped capture window")
    observations = []
    scope = None
    end = plan["created_ns"]
    for name in names:
        if name not in windows:
            break
        raw = _decode(read_artifact(root, windows[name]))
        expected_id = name.replace("_", "-")
        if not isinstance(raw, dict) or raw.get("request_id") != expected_id:
            raise NfsSweepCaptureError("capture window identity mismatch")
        item = replay_write_window(root, windows[name])
        before = read_snapshot(root, raw["before"])
        identity = (
            item["clock_domain"], item["mount_namespace"], item["identity"],
            before["mountpoint"], before["counters"].options,
        )
        if (
            item["clock_domain"] != plan["clock_domain"]
            or item["capture_interval_ns"][0] <= end
        ):
            raise NfsSweepCaptureError("plan/window clock or ordering mismatch")
        if scope is not None and identity != scope:
            raise NfsSweepCaptureError("scope changed between sweep windows")
        scope, end = identity, item["capture_interval_ns"][1]
        observations.append(item)
    timing = None
    completed = False
    if manifest["timing"] is not None:
        timing = _decode(read_artifact(root, manifest["timing"]))
        completed = _timing(timing, requests)
        if timing["max_tokens"] != settings["max_tokens"]:
            raise NfsSweepCaptureError("timing contradicts retained settings")
        if timing["error"] is None and (
            not 1 <= timing["step_count"] <= settings["max_steps"]
            or timing["ended_ns"] - timing["started_ns"]
            > settings["timeout_seconds"] * 1e9
        ):
            raise NfsSweepCaptureError("successful timing exceeded its declared bounds")
        if len(observations) >= 2:
            start, finish = observations[1]["operation_interval_ns"]
            if not start <= timing["started_ns"] < timing["ended_ns"] <= finish:
                raise NfsSweepCaptureError("request timing escapes counter bracket")
    observed = (
        error is None and completed and len(observations) == 3
        and all(item["status"] == "observed" for item in observations)
    )
    reasons = []
    if error is not None:
        reasons.append("capture_error")
    if len(observations) != 3:
        reasons.append("capture_windows_incomplete")
    if not completed:
        reasons.append("request_observation_incomplete")
    if any(item["status"] != "observed" for item in observations):
        reasons.append("window_callback_error")
    return {
        "status": "observed" if observed else "incomplete",
        "reasons": reasons,
        "selection": manifest["selection"], "plan_sha256": manifest["plan_sha256"],
        "timing": timing, "windows": observations, "capture_error": error,
        "serving_verification": "not_assessed", "gate4": "not_assessed",
        "gate5": "not_assessed",
    }

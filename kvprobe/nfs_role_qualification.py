# SPDX-License-Identifier: Apache-2.0
"""Experimental CPU-cache-on G1-G3 role qualification (integration step 2).

Offline reader for campaigns written by ``kvprobe.nfs_role_producer`` under a
frozen family contract and a role plan. It is a separate path: evidence
0.4.0/0.5.0/0.6.0, the CPU-cache-off NFS client qualification and the G5
envelope are not used or changed.

* G1: every planned NFS-hit request is served from NFS **after an explicit
  upper-tier clear**, with a completed direct read of exactly the expected
  bytes, the stored bytes, and output equal to a separate cache-disabled
  recompute.
* G2: each planned pair compares application first output of that recompute
  and of the NFS hit. Both arms use the same planned input, the contract's
  sampling and warmup, and GPU/process snapshots taken before and after the
  request. A slower or equal retrieval is a valid result.
* G3: store-S cost against recompute-S and every planned reuse-R against its
  recompute-R, inside the cost boundary fixed in the plan. ``expected_reuses``
  is the contract's ex-ante assumption; the measured reuse count is reported
  separately. An unfavourable result is kept.

A Gate decision is written to ``gateN`` only for ``controlled_capture`` role
plans; synthetic plans report ``synthetic_decision``. Other Gates and overall
stay ``not_assessed``; earlier results are never inherited.
"""

# Standard
from hashlib import sha256
import json
import os
from pathlib import Path
import statistics
from typing import Any

# Local
from .first_output_timing import read_first_output
from .nfs_envelope_adapter import witness_specification_from_sources
from .nfs_envelope_producer import check_seal
from .nfs_family_contract import (
    SERVING_FIELDS,
    family_contract_sha256,
    validate_family_contract,
)
from .nfs_role_plan import (
    NFS_ROLES,
    RECOMPUTE_ROLES,
    STORE_ROLES,
    derived_sweep_specification,
    role_plan_sha256,
    validate_role_plan,
)
from .nfs_sweep_capture import replay_sweep_operation
from .nfs_sweep_plan import validate_sweep_plan

O_DIRECT = 0o40000  # Linux value; the offline reader may run elsewhere.
ATTEMPT_FIELDS = {
    "nfs_role_attempt_version",
    "attempt_id",
    "role",
    "entry_id",
    "group_id",
    "status",
    "error",
    "process_kind",
    "timing_receipt",
    "gpu",
    "store",
    "read_buffer_sha256",
    "clear_interval_ns",
}
PROCESS_RECORD_FIELDS = {
    "nfs_role_process_version",
    "kind",
    "pid",
    "start_ticks",
    "started_ns",
    "ended_ns",
    "cache_disabled",
    "runtime",
    "sampling",
    "warmup",
}


class NfsRoleQualificationError(ValueError):
    """Role originals are malformed or contradict the plan or contract."""


def _keys(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsRoleQualificationError("unexpected or missing " + label + " fields")
    return value


def _read(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    return json.loads(path.read_bytes())


def _ref(root: Path, ref: Any, label: str) -> Path:
    """Resolve a ``{path, sha256}`` reference inside root and check its hash."""
    _keys(ref, {"path", "sha256"}, label + " reference")
    rel = Path(ref["path"])
    if rel.is_absolute() or ".." in rel.parts:
        raise NfsRoleQualificationError(label + " reference escapes the campaign")
    path = root / rel
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    if sha256(path.read_bytes()).hexdigest() != ref["sha256"]:
        raise NfsRoleQualificationError(label + " hash mismatch: " + ref["path"])
    return path


def _latency(timing: dict[str, Any]) -> int | None:
    if timing is None or timing.get("first_output_ns") is None:
        return None
    return timing["first_output_ns"] - timing["submitted_ns"]


def receipt_timing(
    root: Path, ref: Any, expected_input_sha256: str, max_tokens: int
) -> tuple[dict[str, Any] | None, list[str]]:
    """Re-read one first-output receipt and return its timing facts.

    Args:
        root: Campaign directory.
        ref: ``{path, sha256}`` of a ``capture_first_output`` receipt, or None.
        expected_input_sha256: Planned prompt digest for the attempt.
        max_tokens: Contract sampling ``max_tokens``.

    Returns:
        ``({submitted_ns, first_output_ns, completed_ns, token_ids}, [])`` for
        a complete receipt, otherwise ``(None or partial, reasons)``. The first
        output time is the first event, never the completion time.

    Raises:
        NfsRoleQualificationError: Hash mismatch, foreign input or settings.
    """
    if ref is None:
        return None, ["timing_receipt_missing"]
    receipt = read_first_output(_ref(root, ref, "timing receipt"))
    if receipt["input_sha256"] != expected_input_sha256:
        raise NfsRoleQualificationError("timing receipt input differs from the plan")
    if receipt["max_tokens"] != max_tokens:
        raise NfsRoleQualificationError("timing receipt sampling differs")
    if receipt["status"] != "observed" or not receipt["events"]:
        return None, ["timing_receipt_incomplete"]
    return {
        "submitted_ns": receipt["submitted_ns"],
        "first_output_ns": receipt["events"][0]["observed_ns"],
        "completed_ns": receipt["completed_ns"],
        "token_ids": receipt["events"][-1]["token_ids"],
    }, []


def check_process(
    root: Path, record: Any, kind: str, contract: dict[str, Any]
) -> list[str]:
    """Check one process record (serving or recompute) against the contract.

    Args:
        root: Campaign directory (warmup receipts are relative to it).
        record: ``nfs_role_process_version`` record or None.
        kind: ``serving`` or ``recompute``.
        contract: Frozen family contract.

    Returns:
        UNPROVEN reasons; empty when the process matches the family: serving
        runtime equal to the contract (CPU cache on, direct I/O, TP=1,
        allocator equal to the upper tier), recompute observed cache-disabled,
        contract sampling, and every contract warmup receipt complete with the
        contract warmup input.

    Raises:
        NfsRoleQualificationError: Malformed or foreign record, or an observed
            value that contradicts the contract.
    """
    if record is None:
        return [kind + "_process_record_missing"]
    _keys(record, PROCESS_RECORD_FIELDS, kind + " process record")
    if (
        record["nfs_role_process_version"] != "0.1.0-experimental"
        or record["kind"] != kind
    ):
        raise NfsRoleQualificationError("unsupported or foreign process record")
    reasons = []
    if None in (record["pid"], record["start_ticks"], record["started_ns"]):
        reasons.append(kind + "_process_identity_unknown")
    if record["ended_ns"] is None:
        reasons.append(kind + "_process_end_unobserved")
    if kind == "serving":
        runtime = record["runtime"]
        if runtime is None:
            reasons.append("serving_runtime_missing")
        elif {k: runtime.get(k) for k in SERVING_FIELDS} != contract["common"][
            "serving_runtime"
        ]:
            raise NfsRoleQualificationError("serving runtime differs from the family")
    elif record["cache_disabled"] is not True:
        reasons.append("recompute_cache_disabled_not_observed")
    if record["sampling"] is None:
        reasons.append(kind + "_sampling_missing")
    elif record["sampling"] != contract["common"]["sampling"]:
        raise NfsRoleQualificationError(kind + " sampling differs from the family")
    warmup = contract["common"]["warmup"]
    refs = record["warmup"]
    if refs is None:
        reasons.append(kind + "_warmup_missing")
    elif not isinstance(refs, list) or len(refs) != warmup["count"]:
        raise NfsRoleQualificationError(kind + " warmup count differs from the family")
    else:
        previous = None
        for ref in refs:
            receipt = read_first_output(_ref(root, ref, "warmup receipt"))
            if receipt["input_sha256"] != warmup["prompt_token_ids_sha256"]:
                raise NfsRoleQualificationError(kind + " warmup input differs")
            if receipt["status"] != "observed":
                reasons.append(kind + "_warmup_incomplete")
            elif previous is not None and receipt["submitted_ns"] <= previous:
                raise NfsRoleQualificationError("warmup receipts out of order")
            else:
                previous = receipt["completed_ns"]
    return reasons


def _window(replay: dict[str, Any], name: str) -> dict[str, Any]:
    rows = [w for w in replay["windows"] if w["request_id"] == name]
    if len(rows) != 1:
        raise NfsRoleQualificationError("raw capture lacks window " + name)
    return rows[0]


def qualify_nfs_hit(
    contract: dict[str, Any],
    attempt_id: str,
    replay: dict[str, Any],
    spec: dict[str, Any],
    serving: dict[str, int] | None,
    store: dict[str, Any] | None,
    read_buffer_sha256: str | None,
    reference_tokens: list[int] | None,
    reference_valid: bool,
) -> dict[str, Any]:
    """Qualify one NFS-hit request served after an explicit clear.

    Args:
        contract: Frozen family contract.
        attempt_id: Planned attempt (also the sweep batch/request ID).
        replay: ``replay_sweep_operation`` of the attempt's raw capture.
        spec: ``witness_specification_from_sources`` for its M1/M2/M4/M5.
        serving: Serving process ``{pid, start_ticks}`` or None.
        store: Checked store facts ``{path, buffer_sha256, ready_ns}`` of the
            entry's preceding store, or None when the store is unproven.
        read_buffer_sha256: Digest of the buffer the read filled, or None.
        reference_tokens: Final tokens of the matching recompute, or None.
        reference_valid: The recompute is complete, separate and cache-disabled.

    Returns:
        ``status`` QUALIFIED only when every condition holds: complete raw
        capture; quiet windows at least the contract quiet duration with no
        payload and no READ RPC; batch READ payload exactly one entry, no
        write payload, no RPC error, timeout or retransmission; CPU cache on
        with the contract upper tier; the clear completed after the store was
        ready and before the batch; one returned direct read of exactly the
        entry bytes, by the serving process, on the measured filesystem, of
        the stored file, inside the request; the read buffer equal to the
        stored buffer; complete scope frames listing only owner and server;
        output equal to the valid recompute. FAILED when the output differs
        from a valid recompute. Otherwise UNPROVEN with every reason.

    Raises:
        NfsRoleQualificationError: Contradictory originals (foreign request,
            entry or process, non-direct descriptor).
    """
    expected = contract["common"]["entry"]["expected_kv_bytes"]
    quiet_min = contract["common"]["measurement"]["quiet_min_ns"]
    reasons: list[str] = []
    row: dict[str, Any] = {
        "attempt_id": attempt_id,
        "status": "UNPROVEN",
        "reasons": reasons,
        "timing": None,
        "completed_read_bytes": None,
        "correctness": "unknown",
        "service": "unknown",
    }
    if replay.get("selection") != {"kind": "envelope", "batch_id": attempt_id}:
        raise NfsRoleQualificationError("raw capture is not this attempt")
    if replay["status"] != "observed":
        reasons.extend(["raw_capture_incomplete"] + list(replay.get("reasons", [])))
        return row
    before, operation, after = (
        _window(replay, n) for n in ("quiet-before", "operation", "quiet-after")
    )
    epoch = (before["capture_interval_ns"][0], after["capture_interval_ns"][1])
    device = operation["identity"]["major_minor"]
    (request,) = replay["timing"]["requests"]
    if request["request_id"] != attempt_id:
        raise NfsRoleQualificationError("raw request differs from the attempt")
    row["timing"] = {
        "submitted_ns": request["submitted_ns"],
        "first_output_ns": request["events"][0]["observed_ns"],
        "completed_ns": request["completed_ns"],
        "token_ids": request["events"][-1]["token_ids"],
    }
    for name, window in (("before", before), ("after", after)):
        delta = window["counter_delta"]
        start, end = window["operation_interval_ns"]
        if end - start < quiet_min:
            reasons.append("quiet_" + name + "_below_family_duration")
        if delta["server_read_payload_bytes"] or delta["server_write_payload_bytes"]:
            reasons.append("quiet_" + name + "_payload")
        if delta["read_rpc_operations"] or delta["read_rpc_transmissions"]:
            reasons.append("quiet_" + name + "_read_rpc_activity")
    for window in (before, operation, after):
        if any(
            v != 0
            for k, v in window["counter_delta"].items()
            if k.endswith(("_errors", "_timeouts"))
        ):
            reasons.append("rpc_error_or_timeout")
    delta = operation["counter_delta"]
    if delta["read_rpc_transmissions"] != delta["read_rpc_operations"]:
        reasons.append("read_rpc_retransmission")
    if delta["server_write_payload_bytes"]:
        reasons.append("write_payload_during_request")
    payload = delta["server_read_payload_bytes"]
    if payload != expected:
        reasons.append(
            "zero_target_payload"
            if payload == 0
            else "partial_payload"
            if payload < expected
            else "excess_payload"
        )
    runtime = spec["runtime"]
    for key, want in (
        ("local_cpu", True),
        ("io_mode", "direct"),
        ("tensor_parallel_size", 1),
        ("upper_tier_capacity_bytes", contract["common"]["upper_tier_bytes"]),
    ):
        if runtime[key] is None:
            reasons.append("runtime_" + key + "_unknown")
        elif runtime[key] != want:
            raise NfsRoleQualificationError("runtime " + key + " differs from family")
    clear = spec["upper_tier_preparation"]
    if clear["cleared"] is not True or clear["completed_ns"] is None:
        reasons.append("explicit_clear_not_established")
    elif clear["completed_ns"] >= epoch[0]:
        reasons.append("clear_not_before_request")
    elif store is not None and clear["completed_ns"] <= store["ready_ns"]:
        reasons.append("clear_before_store_ready")
    (member,) = spec["members"]
    if member["request_id"] != attempt_id:
        raise NfsRoleQualificationError("member differs from the attempt")
    for field in ("process", "worker_id", "internal_request_id"):
        if member[field] is None:
            reasons.append("member_" + field + "_unknown")
    if (
        member["internal_request_id"] is not None
        and member["internal_request_id"] != request["internal_request_id"]
    ):
        raise NfsRoleQualificationError("engine request ID differs from raw timing")
    if serving is None:
        reasons.append("serving_process_unknown")
    elif member["process"] is not None and member["process"] != serving:
        raise NfsRoleQualificationError("member process is not the serving process")
    for role, refs in spec["sources"].items():
        if role != "m3" and refs is None:
            reasons.append("source_role_missing:" + role)
    reasons.extend("source_gap:" + g for g in spec["source_gaps"])
    ledger = spec["read_ledger"]
    calls = []
    if ledger is None:
        reasons.append("read_ledger_missing")
    else:
        if ledger["complete"] is not True:
            reasons.append("read_ledger_completeness_unknown")
        if (
            not ledger["interval_ns"][0]
            < epoch[0]
            < epoch[1]
            < ledger["interval_ns"][1]
        ):
            reasons.append("read_ledger_does_not_cover_request")
        for call in ledger["calls"]:
            if call["fd_flags"] & O_DIRECT == 0 or (
                call["fd_flags"] & os.O_ACCMODE != os.O_RDONLY
            ):
                raise NfsRoleQualificationError(
                    "read descriptor is not direct read-only"
                )
            if call["file_major_minor"] != device:
                reasons.append("contamination:read_outside_measured_filesystem")
            elif call["request_id"] != attempt_id:
                reasons.append("contamination:unattributed_read")
            else:
                calls.append(call)
    if ledger is not None and len(calls) != 1:
        reasons.append("completed_read_not_single" if calls else "no_completed_read")
    elif calls:
        (call,) = calls
        if call["entry_id"] != member["entry_id"]:
            raise NfsRoleQualificationError("read entry differs from the attempt")
        if call["outcome"] != "returned":
            reasons.append("read_incomplete")
        elif call["completed_bytes"] is None:
            reasons.append("completed_read_count_missing")
        elif call["completed_bytes"] != expected:
            reasons.append("partial_or_excess_completed_read")
        else:
            row["completed_read_bytes"] = call["completed_bytes"]
        if serving is not None and call["process"] != serving:
            reasons.append("contamination:read_by_other_process")
        if (
            not request["submitted_ns"]
            <= call["started_ns"]
            < call["ended_ns"]
            <= (request["completed_ns"])
        ):
            reasons.append("contamination:read_outside_request")
        if store is None:
            reasons.append("store_not_established")
        else:
            if call["path"] != store["path"]:
                reasons.append("read_path_differs_from_store")
            if read_buffer_sha256 is None:
                reasons.append("read_buffer_digest_missing")
            elif read_buffer_sha256 != store["buffer_sha256"]:
                reasons.append("read_bytes_differ_from_store")
    scope = spec["scope"]
    allowed = {(p["pid"], p["start_ticks"]) for p in (scope["owner"], serving) if p}
    if scope["owner"] is None:
        reasons.append("scope_owner_unknown")
    for name, frame in (("before", scope["before"]), ("after", scope["after"])):
        if frame is None:
            reasons.append("scope_" + name + "_missing")
            continue
        if frame["collection_errors"]:
            reasons.append("scope_" + name + "_collection_incomplete")
        stamp = frame["observed_ns"]
        if (name == "before" and stamp >= epoch[0]) or (
            name == "after" and stamp <= epoch[1]
        ):
            reasons.append("scope_" + name + "_does_not_bracket")
        if any((p["pid"], p["start_ticks"]) not in allowed for p in frame["processes"]):
            reasons.append("contamination:foreign_process_in_scope_" + name)
    tokens = row["timing"]["token_ids"]
    if reference_tokens is None or not reference_valid:
        reasons.append("recompute_reference_not_valid")
        row["correctness"] = "unknown"
    elif reference_tokens == tokens:
        row["correctness"] = "matches_recompute"
    else:
        row["correctness"] = "differs_from_recompute"
    row["reasons"] = sorted(set(reasons))
    if row["correctness"] == "differs_from_recompute":
        row["status"] = "FAILED"
    elif not row["reasons"]:
        row["status"] = "QUALIFIED"
        row["service"] = "nfs_after_explicit_clear"
    return row


def check_store(
    record: dict[str, Any], expected_bytes: int, timing: dict[str, Any] | None
) -> tuple[dict[str, Any] | None, list[str]]:
    """Check a store attempt's completed write and readiness.

    Args:
        record: Attempt record with ``store``.
        expected_bytes: Contract entry bytes.
        timing: Re-read store request timing, or None.

    Returns:
        ``({path, buffer_sha256, ready_ns}, [])`` when exactly one write
        returned the entry bytes and readiness followed it, else
        ``(None, reasons)``. A readiness callback alone is not completed I/O.

    Raises:
        NfsRoleQualificationError: Malformed store facts.
    """
    store = record["store"]
    if store is None:
        return None, ["store_record_missing"]
    _keys(store, {"write_calls", "ready_ns"}, "store")
    calls = store["write_calls"]
    if not isinstance(calls, list):
        raise NfsRoleQualificationError("write calls must be a list")
    for call in calls:
        _keys(
            call,
            {
                "path",
                "requested_bytes",
                "completed_bytes",
                "outcome",
                "buffer_sha256",
                "started_ns",
                "ended_ns",
            },
            "write call",
        )
    reasons = []
    if len(calls) != 1:
        reasons.append("store_write_not_single" if calls else "store_write_missing")
        return None, reasons
    (call,) = calls
    if call["outcome"] != "returned" or call["completed_bytes"] != expected_bytes:
        reasons.append("store_write_incomplete")
    if call["buffer_sha256"] is None:
        reasons.append("store_buffer_digest_missing")
    if store["ready_ns"] is None:
        reasons.append("store_ready_missing")
    elif store["ready_ns"] < call["ended_ns"]:
        raise NfsRoleQualificationError("store ready precedes its write")
    if timing is not None and not timing["submitted_ns"] <= call["started_ns"]:
        raise NfsRoleQualificationError("store write precedes its request")
    if reasons:
        return None, reasons
    return {
        "path": call["path"],
        "buffer_sha256": call["buffer_sha256"],
        "ready_ns": store["ready_ns"],
    }, []


def _gpu(
    record: dict[str, Any], pid: int | None, timing: dict[str, Any] | None
) -> list[str]:
    gpu = record["gpu"]
    if gpu is None:
        return ["gpu_snapshots_missing"]
    _keys(gpu, {"before", "after"}, "gpu")
    reasons = []
    for name in ("before", "after"):
        snap = gpu[name]
        if snap is None:
            reasons.append("gpu_" + name + "_missing")
            continue
        _keys(snap, {"observed_ns", "pids"}, "gpu snapshot")
        if pid is None or snap["pids"] != [pid]:
            reasons.append("gpu_" + name + "_not_exclusive_to_attempt_process")
    if not reasons:
        t = timing
        if t is None:
            reasons.append("gpu_bracket_unknown_without_timing")
        elif not (
            gpu["before"]["observed_ns"] < t["submitted_ns"]
            and t["completed_ns"] < gpu["after"]["observed_ns"]
        ):
            reasons.append("gpu_snapshots_do_not_bracket_request")
    return reasons


def _label(plan: dict[str, Any], decision: str) -> dict[str, Any]:
    gate = "gate" + plan["gate"][1:]
    out: dict[str, Any] = {
        g: "not_assessed" for g in ("gate1", "gate2", "gate3", "gate4", "gate5")
    }
    out["overall"] = "not_assessed"
    if plan["provenance"] == "controlled_capture":
        out[gate] = decision
    else:
        out["synthetic_decision"] = decision
    return out


def assess_role_campaign(campaign: Path, seal_sha256: str) -> dict[str, Any]:
    """Re-read a sealed G1-G3 role campaign and assess its Gate.

    Args:
        campaign: Retrieved sealed campaign (never modified).
        seal_sha256: Digest of its ``seal.json`` recorded outside it.

    Returns:
        Report with every planned attempt (unrecorded ones as
        ``not_recorded``), per-group results, the decision and, for G2/G3,
        measured comparison or cost results. ``numeric_performance_claims``
        stays ``suppressed``; ``prior_results`` is ``not_inherited``.

    Raises:
        NfsRoleQualificationError: Seal, contract, plan or original conflict.
        OSError: An existing original is unreadable.
    """
    root = Path(campaign)
    try:
        check_seal(root, seal_sha256)
    except ValueError as exc:
        raise NfsRoleQualificationError("seal check failed: " + str(exc)) from exc
    contract = _read(root / "family-contract.json")
    validate_family_contract(contract)
    plan = _read(root / "role-plan.json")
    validate_role_plan(plan, contract)
    sweep = validate_sweep_plan(_read(root / "sweep-plan.json"))
    derived = derived_sweep_specification(
        plan, contract, sweep["clock_domain"], sweep["configuration_family_sha256"]
    )
    if any(sweep[k] != v for k, v in derived.items()):
        raise NfsRoleQualificationError("sweep plan differs from the role plan")
    expected = contract["common"]["entry"]["expected_kv_bytes"]
    max_tokens = contract["common"]["sampling"]["max_tokens"]
    prompts = {e["entry_id"]: e["prompt_sha256"] for e in plan["entries"]}
    processes = {}
    reasons_by_kind = {}
    for kind in ("serving", "recompute"):
        path = root / ("process-" + kind + ".json")
        record = _read(path) if path.exists() else None
        reasons_by_kind[kind] = check_process(root, record, kind, contract)
        processes[kind] = record
    order = plan["process_order"]
    first, second = (processes[k] for k in order)
    order_reasons = []
    if first and second and None not in (first["ended_ns"], second["started_ns"]):
        if not first["ended_ns"] < second["started_ns"]:
            order_reasons.append("process_order_not_observed")
    else:
        order_reasons.append("process_order_unknown")
    identity = {
        k: (
            {"pid": p["pid"], "start_ticks": p["start_ticks"]}
            if p and None not in (p["pid"], p["start_ticks"])
            else None
        )
        for k, p in processes.items()
    }
    if identity["serving"] and identity["serving"] == identity["recompute"]:
        raise NfsRoleQualificationError("recompute shares the serving process")
    rows: dict[str, dict[str, Any]] = {}
    for attempt in plan["attempts"]:
        aid = attempt["attempt_id"]
        path = root / "attempts" / (aid + ".json")
        row: dict[str, Any] = {**attempt, "status": "UNPROVEN", "reasons": []}
        rows[aid] = row
        if not path.exists():
            row.update(recorded="not_recorded", reasons=["attempt_not_recorded"])
            continue
        record = _keys(_read(path), ATTEMPT_FIELDS, "attempt record")
        if record["nfs_role_attempt_version"] != "0.1.0-experimental" or any(
            record[k] != attempt[k]
            for k in ("attempt_id", "role", "entry_id", "group_id")
        ):
            raise NfsRoleQualificationError("attempt record differs from the plan")
        kind = "recompute" if attempt["role"] in RECOMPUTE_ROLES else "serving"
        if record["process_kind"] != kind:
            raise NfsRoleQualificationError("attempt ran in the wrong process kind")
        row["recorded"] = record["status"]
        row["record"] = record
        if record["status"] != "completed":
            row["reasons"] = ["attempt_" + record["status"]]
            if record["error"]:
                row["error"] = record["error"]
            continue
        row["reasons"] = list(reasons_by_kind[kind])
        if attempt["role"] in NFS_ROLES:
            continue  # qualified below, after its store is known
        timing, problems = receipt_timing(
            root, record["timing_receipt"], prompts[attempt["entry_id"]], max_tokens
        )
        row["timing"] = timing
        row["reasons"] += problems
        if attempt["role"] in STORE_ROLES:
            store, problems = check_store(record, expected, timing)
            row["store"] = store
            row["reasons"] += problems
        if plan["gate"] == "G2" and attempt["role"] == "recompute":
            pid = identity["recompute"]["pid"] if identity["recompute"] else None
            row["reasons"] += _gpu(record, pid, timing)
        row["reasons"] = sorted(set(row["reasons"]))
        if not row["reasons"]:
            row["status"] = "QUALIFIED"
    groups: dict[str, list[dict[str, Any]]] = {}
    for attempt in plan["attempts"]:
        groups.setdefault(attempt["group_id"], []).append(rows[attempt["attempt_id"]])
    for members in groups.values():
        store = next(
            (r.get("store") for r in members if r["role"] in STORE_ROLES), None
        )
        for row in members:
            if row["role"] not in NFS_ROLES or row.get("recorded") != "completed":
                continue
            record = row["record"]
            index = row["attempt_id"].rsplit("-", 1)[-1]
            ref_role = "recompute" if row["role"] == "nfs_hit" else "recompute_r"
            reference = next(
                (
                    r
                    for r in members
                    if r["role"] == ref_role
                    and (
                        ref_role == "recompute" or r["attempt_id"].endswith("-" + index)
                    )
                ),
                None,
            )
            ref_timing = reference.get("timing") if reference else None
            batch = root / "batches" / row["attempt_id"] / "operation"
            if not (batch / "manifest.json").exists():
                row["reasons"] = sorted(set(row["reasons"] + ["raw_capture_missing"]))
                continue
            replay = replay_sweep_operation(batch)
            refs = {}
            for role in ("m1", "m2", "m4", "m5"):
                source = root / "sources" / row["attempt_id"] / (role + ".json")
                refs[role] = (
                    [
                        {
                            "path": row["attempt_id"] + "/" + role + ".json",
                            "sha256": sha256(source.read_bytes()).hexdigest(),
                            "profile": {
                                "m1": "completed_direct_read_ledger",
                                "m2": "batch_scope_frames",
                                "m4": "runtime_membership",
                                "m5": "upper_tier_clear",
                            }[role],
                        }
                    ]
                    if source.exists()
                    else None
                )
            refs["m3"] = None
            spec = witness_specification_from_sources(
                sweep, row["attempt_id"], root / "sources", refs
            )
            result = qualify_nfs_hit(
                contract,
                row["attempt_id"],
                replay,
                spec,
                identity["serving"],
                store,
                record["read_buffer_sha256"],
                ref_timing["token_ids"] if ref_timing else None,
                reference is not None and reference["status"] == "QUALIFIED",
            )
            row["timing"] = result["timing"]
            row["correctness"] = result["correctness"]
            row["completed_read_bytes"] = result["completed_read_bytes"]
            row["clear_interval_ns"] = record["clear_interval_ns"]
            reasons = row["reasons"] + result["reasons"]
            if plan["gate"] == "G2":
                pid = identity["serving"]["pid"] if identity["serving"] else None
                reasons += _gpu(record, pid, result["timing"])
            row["reasons"] = sorted(set(reasons))
            row["status"] = (
                "FAILED"
                if result["status"] == "FAILED"
                else "QUALIFIED"
                if not row["reasons"]
                else "UNPROVEN"
            )
    for row in rows.values():
        row.pop("record", None)
    statuses = [r["status"] for r in rows.values()]
    if "FAILED" in statuses:
        decision = "FAIL"
    elif all(s == "QUALIFIED" for s in statuses) and not order_reasons:
        decision = "PASS"
    else:
        decision = "UNPROVEN"
    report: dict[str, Any] = {
        "nfs_role_assessment_version": "0.1.0-experimental",
        "gate": plan["gate"],
        "evidence_provenance": plan["provenance"],
        "family_contract_sha256": family_contract_sha256(contract),
        "role_plan_sha256": role_plan_sha256(plan, contract),
        "decision": decision,
        "process_order_reasons": order_reasons,
        "attempts": list(rows.values()),
        "result": None,
        "service_wording": "NFS service after the explicit upper-tier clear",
        "numeric_performance_claims": "suppressed",
        "prior_results": "not_inherited",
        **_label(plan, decision),
    }
    if plan["gate"] == "G2":
        report["pairs"] = g2_pairs(groups)
    if plan["gate"] == "G3":
        report["admission"] = g3_admission(plan, groups)
    if decision == "PASS" and plan["gate"] == "G2":
        report["result"] = g2_result(report["pairs"])
    if decision == "PASS" and plan["gate"] == "G3":
        report["result"] = report["admission"]["economics"]
    return report


def g2_pairs(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Return one row per planned pair with both arms' first-output latency.

    Args:
        groups: Assessed attempt rows grouped by pair.

    Returns:
        Rows with ``valid`` (both arms QUALIFIED), recompute and retrieval
        first-output latency (first event minus submission), and
        ``retrieval_faster``. Invalid pairs keep their values but no
        comparison.
    """
    pairs = []
    for group, members in groups.items():
        by = {r["role"]: r for r in members}
        valid = all(r["status"] == "QUALIFIED" for r in members)
        recompute = _latency(by["recompute"].get("timing"))
        retrieval = _latency(by["nfs_hit"].get("timing"))
        pairs.append(
            {
                "pair_id": group,
                "valid": valid,
                "recompute_first_output_ns": recompute,
                "retrieval_first_output_ns": retrieval,
                "retrieval_faster": (retrieval < recompute) if valid else None,
            }
        )
    return pairs


def g2_result(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize valid pairs; a slower or equal retrieval is reported as such.

    Args:
        pairs: Rows from ``g2_pairs``; all valid when called.

    Returns:
        Pair count, how many retrievals were faster, and the medians.
    """
    return {
        "pairs": len(pairs),
        "retrieval_faster_pairs": sum(1 for p in pairs if p["retrieval_faster"]),
        "median_recompute_first_output_ns": statistics.median(
            p["recompute_first_output_ns"] for p in pairs
        ),
        "median_retrieval_first_output_ns": statistics.median(
            p["retrieval_first_output_ns"] for p in pairs
        ),
        "observation": "application_first_output",
    }


def _store_metric(row: dict[str, Any], end: str) -> int | None:
    timing = row.get("timing")
    if timing is None:
        return None
    if end == "first_output":
        return _latency(timing)
    if end == "completion":
        return timing["completed_ns"] - timing["submitted_ns"]
    store = row.get("store")
    return None if store is None else store["ready_ns"] - timing["submitted_ns"]


def g3_admission(
    plan: dict[str, Any], groups: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    """Compute store cost and reuse saving inside the plan's cost boundary.

    Args:
        plan: Written G3 role plan.
        groups: Assessed attempt rows grouped by entry.

    Returns:
        Per entry: store cost (store-S metric minus recompute-S first output)
        and each reuse's saving (recompute-R minus reuse-R first output, minus
        the clear interval when the boundary includes it). ``economics``
        compares ``expected_reuses`` (ex-ante assumption) with the reuses
        needed to repay the store cost; it is computed from qualified rows
        only and is kept even when not economical. ``measured_reuse_attempts``
        counts qualified reuse-R rows and is reported separately.
    """
    boundary = plan["workload"]["cost_boundary"]
    entries, costs, savings, missing_clear = [], [], [], False
    for group, members in groups.items():
        by = {r["role"]: r for r in members if r["role"] in ("recompute_s", "store_s")}
        cost = None
        if all(by[k]["status"] == "QUALIFIED" for k in by) and len(by) == 2:
            metric = _store_metric(by["store_s"], boundary["store_end"])
            base = _latency(by["recompute_s"].get("timing"))
            if metric is not None and base is not None:
                cost = metric - base
                costs.append(cost)
        reuses = []
        for row in members:
            if row["role"] != "reuse_r":
                continue
            index = row["attempt_id"].rsplit("-", 1)[-1]
            ref = next(
                r
                for r in members
                if r["role"] == "recompute_r" and r["attempt_id"].endswith("-" + index)
            )
            saving = None
            if row["status"] == "QUALIFIED" and ref["status"] == "QUALIFIED":
                saving = _latency(ref["timing"]) - _latency(row["timing"])
                if boundary["clear"] == "included":
                    interval = row.get("clear_interval_ns")
                    if interval is None:
                        missing_clear = True
                        saving = None
                    else:
                        saving -= interval[1] - interval[0]
                if saving is not None:
                    savings.append(saving)
            reuses.append({"attempt_id": row["attempt_id"], "saving_ns": saving})
        entries.append({"group_id": group, "store_cost_ns": cost, "reuses": reuses})
    expected = plan["workload"]["expected_reuses"]
    economics: dict[str, Any] = {
        "expected_reuses": expected,
        "expected_reuses_kind": "ex_ante_workload_assumption",
        "measured_reuse_attempts": len(savings),
        "planned_reuse_attempts": plan["workload"]["entry_count"]
        * plan["workload"]["reuse_attempts_per_entry"],
        "cost_boundary": boundary,
        "mean_store_cost_ns": statistics.fmean(costs) if costs else None,
        "mean_reuse_saving_ns": statistics.fmean(savings) if savings else None,
        "reuses_to_repay": None,
        "outcome": None,
    }
    if missing_clear:
        economics["outcome"] = "clear_interval_missing"
    elif costs and savings:
        cost, saving = (
            economics["mean_store_cost_ns"],
            economics["mean_reuse_saving_ns"],
        )
        if saving <= 0:
            economics["outcome"] = "not_economical"
        else:
            repay = max(cost, 0) / saving
            economics["reuses_to_repay"] = repay
            economics["outcome"] = (
                "economical" if expected >= repay else "not_economical"
            )
    return {"entries": entries, "economics": economics}

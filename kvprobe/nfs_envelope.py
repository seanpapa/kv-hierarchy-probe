# SPDX-License-Identifier: Apache-2.0
"""Experimental NFS Gate 5 batch qualification and ordered operating envelope.

This module is a new, separate qualification path. It does not read or change
evidence 0.4.0/0.5.0/0.6.0, the NFS reference client or its serial-only
qualification. It consumes a frozen sweep plan, an ex-ante envelope policy,
raw batch operations from ``nfs_sweep_capture`` and one batch witness per
planned envelope batch.
"""

# Standard
import copy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any

# Local
from .nfs_sweep_capture import replay_sweep_operation
from .nfs_sweep_plan import NfsSweepPlanError, sweep_plan_sha256, validate_sweep_plan

MAX_JSON_BYTES = 8 * 1024 * 1024
O_DIRECT = 0o40000  # Linux value; the offline reader may run on another OS.
COUNTER_FIELDS = (
    "server_read_payload_bytes",
    "server_write_payload_bytes",
    "read_rpc_operations",
    "read_rpc_transmissions",
    "read_rpc_timeouts",
    "read_rpc_errors",
)
DIAGNOSTIC_ROLE = "diagnostic_only_never_qualifies"
PROVENANCES = ("synthetic", "controlled_capture", "retained_replay")
# retained_replay is only for replaying campaigns captured without an ex-ante G5
# policy (Andy decision N1, 2026-12-21). Such a policy never qualifies a batch
# and never sets gate5; it is written only by write_retained_replay_policy.
RETAINED_REPLAY = "retained_replay"
# Andy decisions D3, D5 and D11 (2026-12-21) fix the first controlled run: c1 then
# c2, zero byte allowances and the G4 tiny geometry. Widening any of these needs
# a separate decision after that run.
FIRST_CONTROLLED_LEVELS = [1, 2]
FIRST_CONTROLLED_UPPER_TIER_BYTES = 16384
FIRST_CONTROLLED_ENTRY_BYTES = 8192
# Source roles M1-M5 and the record profiles accepted for each. A legacy sweep
# I/O call lacks completed bytes, FD flags, file device and request attribution.
ROLE_PROFILES = {
    "m1": ("completed_direct_read_ledger", "legacy_sweep_io_call"),
    "m2": ("batch_scope_frames",),
    "m3": ("recompute_baselines",),
    "m4": ("runtime_membership",),
    "m5": ("upper_tier_clear",),
}


class NfsEnvelopeError(ValueError):
    """Policy, witness or raw batch originals are malformed or contradictory."""


def _keys(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsEnvelopeError("unexpected or missing " + label + " fields")
    return value


def _integer(value: Any, label: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise NfsEnvelopeError("invalid " + label)
    return value


def _optional_integer(value: Any, label: str, minimum: int = 0) -> int | None:
    return None if value is None else _integer(value, label, minimum)


def _optional_bool(value: Any, label: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise NfsEnvelopeError("invalid " + label)
    return value


def _digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise NfsEnvelopeError(label + " must be a lowercase SHA-256 digest")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise NfsEnvelopeError("invalid " + label)
    return value


def _optional_text(value: Any, label: str) -> str | None:
    return None if value is None else _text(value, label)


def _finite(value: Any, label: str, low: float, high: float) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not low < value <= high
    ):
        raise NfsEnvelopeError("invalid " + label)
    return float(value)


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise NfsEnvelopeError("non-JSON envelope input") from exc


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise NfsEnvelopeError("duplicate envelope JSON key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise NfsEnvelopeError("nonfinite envelope JSON value: " + value)


def _read_json(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise NfsEnvelopeError("envelope original must be a regular file: " + path.name)
    data = path.read_bytes()
    if len(data) > MAX_JSON_BYTES:
        raise NfsEnvelopeError("envelope original exceeds 8 MiB: " + path.name)
    try:
        return json.loads(data, object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, NfsEnvelopeError):
            raise
        raise NfsEnvelopeError("unreadable envelope original: " + path.name) from exc


def _plan(plan: Any) -> dict[str, Any]:
    try:
        return validate_sweep_plan(plan)
    except NfsSweepPlanError as exc:
        raise NfsEnvelopeError("invalid sweep plan: " + str(exc)) from exc


def _process(value: Any, label: str) -> dict[str, int] | None:
    if value is None:
        return None
    _keys(value, {"pid", "start_ticks"}, label)
    return {
        "pid": _integer(value["pid"], label + " PID", 1),
        "start_ticks": _integer(value["start_ticks"], label + " start ticks", 1),
    }


def _identity(process: dict[str, int]) -> tuple[int, int]:
    return process["pid"], process["start_ticks"]


def _batches(plan: dict[str, Any]) -> list[dict[str, Any]]:
    batches = plan["envelope_batches"]
    if not batches:
        raise NfsEnvelopeError("plan schedules no envelope batch")
    previous = 0
    for batch in batches:
        if batch["concurrency"] < previous:
            raise NfsEnvelopeError(
                "envelope batches are not in nondecreasing level order"
            )
        previous = batch["concurrency"]
    return batches


def _envelope_entries(plan: dict[str, Any]) -> set[str]:
    return {r["entry_id"] for b in plan["envelope_batches"] for r in b["requests"]}


def validate_envelope_policy(policy: Any, plan: Any) -> dict[str, Any]:
    """Validate an ex-ante G5 policy against the sweep plan it is bound to.

    Args:
        policy: Parsed policy written by ``write_envelope_policy``.
        plan: The retained sweep plan the policy names by canonical hash.

    Returns:
        The unchanged policy.

    Raises:
        NfsEnvelopeError: Unknown fields/version, a plan without envelope
            batches or with decreasing levels, non-direct I/O, a level list
            that does not start at 1 and increase, an expected-byte mapping that
            differs from the plan, a zero expected size or capacity, negative
            allowances, nonpositive quiet duration or invalid diagnostic values.

    Notes:
        ``diagnostic_candidates`` (for example 0.95 of expected bytes and 0.5x
        recompute first output) are reported as diagnostics only. They never
        qualify a batch. Qualification uses the exact expected mapping, the
        shortfall/excess allowances, quiet duration and zero error rules.
        ``controlled_capture`` is limited to the first measured profile: plan
        levels and required levels exactly [1, 2] in that order, zero shortfall
        and excess allowances, a 16,384 B upper tier and 8,192 B per entry.
        ``retained_replay`` marks a policy written after capture; it never
        qualifies a batch and never sets ``gate5``.
    """
    plan = _plan(plan)
    _batches(plan)
    _keys(
        policy,
        {
            "nfs_envelope_policy_version",
            "created_ns",
            "clock",
            "plan_sha256",
            "provenance",
            "io_mode",
            "required_levels",
            "byte_policy",
            "quiet_min_ns",
            "diagnostic_candidates",
        },
        "envelope policy",
    )
    if (
        policy["nfs_envelope_policy_version"] != "0.1.0-experimental"
        or policy["clock"] != "CLOCK_MONOTONIC"
    ):
        raise NfsEnvelopeError("unsupported envelope policy version or clock")
    created = _integer(policy["created_ns"], "policy creation time")
    if policy["provenance"] not in PROVENANCES:
        raise NfsEnvelopeError("unsupported envelope provenance")
    # A retained replay policy may be written on another host; its monotonic
    # clock is not comparable and the policy never qualifies anything.
    if created <= plan["created_ns"] and policy["provenance"] != "retained_replay":
        raise NfsEnvelopeError("policy does not follow its plan")
    if _digest(policy["plan_sha256"], "policy plan digest") != sweep_plan_sha256(plan):
        raise NfsEnvelopeError("policy is bound to a different plan")
    if policy["io_mode"] != "direct":
        raise NfsEnvelopeError("only direct I/O is supported by this qualification")
    levels = policy["required_levels"]
    if (
        not isinstance(levels, list)
        or not 1 <= len(levels) <= 64
        or any(type(level) is not int for level in levels)
        or levels[0] != 1
        or any(b <= a for a, b in zip(levels, levels[1:], strict=False))
        or levels[-1] > 64
    ):
        raise NfsEnvelopeError("required levels must start at 1 and strictly increase")
    byte_policy = _keys(
        policy["byte_policy"],
        {
            "name",
            "expected_read_bytes",
            "allowed_shortfall_bytes",
            "allowed_excess_bytes",
        },
        "byte policy",
    )
    if byte_policy["name"] != "expected_entry_mapping_v1":
        raise NfsEnvelopeError("unsupported byte policy")
    mapping = byte_policy["expected_read_bytes"]
    declared = {e["entry_id"]: e["expected_kv_bytes"] for e in plan["entries"]}
    if not isinstance(mapping, dict) or set(mapping) != _envelope_entries(plan):
        raise NfsEnvelopeError("expected mapping must cover exactly the batch entries")
    for entry_id, size in mapping.items():
        if _integer(size, "expected entry bytes", 1) != declared[entry_id]:
            raise NfsEnvelopeError("expected mapping differs from the plan")
    _integer(byte_policy["allowed_shortfall_bytes"], "allowed shortfall")
    _integer(byte_policy["allowed_excess_bytes"], "allowed excess")
    if min(mapping.values()) <= byte_policy["allowed_shortfall_bytes"]:
        raise NfsEnvelopeError("shortfall allowance would accept a zero-byte batch")
    _integer(policy["quiet_min_ns"], "quiet duration", 1)
    candidates = _keys(
        policy["diagnostic_candidates"],
        {"min_expected_fraction", "max_recompute_first_output_ratio"},
        "diagnostic candidates",
    )
    _finite(candidates["min_expected_fraction"], "expected fraction", 0.0, 1.0)
    _finite(candidates["max_recompute_first_output_ratio"], "recompute ratio", 0.0, 1.0)
    if policy["provenance"] == "controlled_capture":
        if (
            levels != FIRST_CONTROLLED_LEVELS
            or [b["concurrency"] for b in plan["envelope_batches"]]
            != FIRST_CONTROLLED_LEVELS
        ):
            raise NfsEnvelopeError("first controlled run is limited to c1 then c2")
        if (
            byte_policy["allowed_shortfall_bytes"]
            or byte_policy["allowed_excess_bytes"]
        ):
            raise NfsEnvelopeError("first controlled run requires zero byte allowances")
        if plan[
            "upper_tier_capacity_bytes"
        ] != FIRST_CONTROLLED_UPPER_TIER_BYTES or any(
            size != FIRST_CONTROLLED_ENTRY_BYTES for size in mapping.values()
        ):
            raise NfsEnvelopeError("first controlled run uses the G4 tiny geometry")
    return policy


def envelope_policy_sha256(policy: dict[str, Any]) -> str:
    """Fingerprint a policy with canonical JSON.

    Args:
        policy: Policy accepted by ``validate_envelope_policy``.

    Returns:
        SHA-256 of sorted-key compact UTF-8 JSON. The hash identifies bytes;
        it does not authenticate the author or prove creation order.

    Raises:
        NfsEnvelopeError: The policy is not JSON-serializable.
    """
    return sha256(_encoded(policy)).hexdigest()


def write_envelope_policy(
    output: Path, plan: dict[str, Any], specification: dict[str, Any]
) -> dict[str, Any]:
    """Exclusively freeze a G5 policy before the first batch is captured.

    Args:
        output: New JSON path outside the measured filesystem.
        plan: Validated retained sweep plan.
        specification: ``provenance`` (``synthetic`` or ``controlled_capture``),
            ``required_levels``, ``byte_policy``, ``quiet_min_ns`` and
            ``diagnostic_candidates``. Version, clock, creation time, plan
            digest and ``io_mode=direct`` are assigned here.

    Returns:
        The validated policy as written.

    Raises:
        NfsEnvelopeError: Invalid specification, including ``retained_replay``,
            which only ``write_retained_replay_policy`` writes.
        OSError: Output exists or cannot be written.
    """
    _keys(
        specification,
        {
            "provenance",
            "required_levels",
            "byte_policy",
            "quiet_min_ns",
            "diagnostic_candidates",
        },
        "envelope policy specification",
    )
    if specification["provenance"] == RETAINED_REPLAY:
        raise NfsEnvelopeError(
            "retained_replay policies are written only by write_retained_replay_policy"
        )
    return _write_policy(output, plan, specification)


def write_retained_replay_policy(
    output: Path, plan: dict[str, Any], specification: dict[str, Any]
) -> dict[str, Any]:
    """Write a post-capture policy used only to replay a retained campaign.

    Args:
        output: New JSON path outside the retained campaign.
        plan: The retained campaign's sweep plan.
        specification: ``required_levels``, ``byte_policy``, ``quiet_min_ns``
            and ``diagnostic_candidates``. Provenance is fixed to
            ``retained_replay``.

    Returns:
        The validated policy as written.

    Raises:
        NfsEnvelopeError: Invalid specification, or one that names a provenance.
        OSError: Output exists or cannot be written.

    Notes:
        Retained replay only. Every batch assessed under this policy gets
        ``policy_post_capture_not_ex_ante`` and stays UNPROVEN, and the report
        keeps ``gate5=not_assessed``. It is never a substitute for a
        ``controlled_capture`` policy frozen before a measured run.
    """
    _keys(
        specification,
        {"required_levels", "byte_policy", "quiet_min_ns", "diagnostic_candidates"},
        "retained replay policy specification",
    )
    return _write_policy(
        output, plan, {**copy.deepcopy(specification), "provenance": RETAINED_REPLAY}
    )


def _write_policy(
    output: Path, plan: dict[str, Any], specification: dict[str, Any]
) -> dict[str, Any]:
    policy = validate_envelope_policy(
        {
            **copy.deepcopy(specification),
            "nfs_envelope_policy_version": "0.1.0-experimental",
            "created_ns": time.monotonic_ns(),
            "clock": "CLOCK_MONOTONIC",
            "plan_sha256": sweep_plan_sha256(_plan(plan)),
            "io_mode": "direct",
        },
        plan,
    )
    with Path(output).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(policy, indent=2, allow_nan=False) + "\n")
    return policy


def _frame(value: Any, label: str) -> dict[str, Any] | None:
    if value is None:
        return None
    _keys(value, {"observed_ns", "processes", "collection_errors"}, label)
    _integer(value["observed_ns"], label + " time", 1)
    processes = value["processes"]
    if not isinstance(processes, list) or len(processes) > 256:
        raise NfsEnvelopeError("invalid " + label + " process list")
    for process in processes:
        if _process(process, label + " process") is None:
            raise NfsEnvelopeError("scope process identity cannot be null")
    errors = value["collection_errors"]
    if not isinstance(errors, list) or any(
        not isinstance(e, str) or not e for e in errors
    ):
        raise NfsEnvelopeError("invalid " + label + " collection errors")
    return value


def _validate_witness_body(
    witness: dict[str, Any], plan: dict[str, Any], batch: dict[str, Any]
) -> None:
    runtime = _keys(
        witness["runtime"],
        {
            "io_mode",
            "tensor_parallel_size",
            "local_cpu",
            "upper_tier_capacity_bytes",
            "max_num_seqs",
        },
        "runtime",
    )
    if runtime["io_mode"] not in (None, "direct"):
        raise NfsEnvelopeError("runtime I/O mode is not direct")
    tp = _optional_integer(runtime["tensor_parallel_size"], "tensor parallel size", 1)
    if tp not in (None, 1):
        raise NfsEnvelopeError("only tensor parallel size 1 is supported")
    local_cpu = _optional_bool(runtime["local_cpu"], "local CPU flag")
    capacity = _optional_integer(runtime["upper_tier_capacity_bytes"], "capacity")
    if capacity == 0 and local_cpu is True:
        raise NfsEnvelopeError("enabled upper tier reports zero capacity")
    if capacity is not None and capacity != plan["upper_tier_capacity_bytes"]:
        if not (capacity == 0 and local_cpu is False):
            raise NfsEnvelopeError("actual upper-tier capacity differs from the plan")
    seqs = _optional_integer(runtime["max_num_seqs"], "max_num_seqs", 1)
    if seqs is not None and seqs < batch["concurrency"]:
        raise NfsEnvelopeError("runtime max_num_seqs is below the planned concurrency")
    preparation = _keys(
        witness["upper_tier_preparation"], {"cleared", "completed_ns"}, "preparation"
    )
    _optional_bool(preparation["cleared"], "upper-tier clear flag")
    _optional_integer(preparation["completed_ns"], "upper-tier clear time", 1)
    members = witness["members"]
    if not isinstance(members, list) or len(members) != batch["concurrency"]:
        raise NfsEnvelopeError("member count differs from planned concurrency")
    for member, planned in zip(members, batch["requests"], strict=True):
        _keys(
            member,
            {"request_id", "entry_id", "internal_request_id", "process", "worker_id"},
            "member",
        )
        if (member["request_id"], member["entry_id"]) != (
            planned["request_id"],
            planned["entry_id"],
        ):
            raise NfsEnvelopeError("member population or order differs from the plan")
        _optional_text(member["internal_request_id"], "internal request ID")
        _process(member["process"], "member")
        _optional_text(member["worker_id"], "worker ID")
    _validate_sources(witness["sources"], witness["source_gaps"])
    if witness["read_ledger"] is None:
        calls: list[Any] = []
    else:
        calls = _validate_ledger(witness["read_ledger"])
    for call in calls:
        _validate_call(call)
    scope = _keys(witness["scope"], {"owner", "before", "after"}, "scope")
    _process(scope["owner"], "scope owner")
    _frame(scope["before"], "scope before")
    _frame(scope["after"], "scope after")
    if (
        scope["before"] is not None
        and scope["after"] is not None
        and scope["before"]["observed_ns"] >= scope["after"]["observed_ns"]
    ):
        raise NfsEnvelopeError("scope frames are out of order")
    _validate_baselines(witness["baselines"], batch)


def _validate_sources(sources: Any, gaps: Any) -> None:
    _keys(sources, set(ROLE_PROFILES), "sources")
    for role, refs in sources.items():
        if refs is None:
            continue
        if not isinstance(refs, list) or not 1 <= len(refs) <= 256:
            raise NfsEnvelopeError("invalid " + role + " source references")
        if role != "m1" and len(refs) != 1:
            raise NfsEnvelopeError(role + " accepts exactly one source record")
        profiles = set()
        for ref in refs:
            _keys(ref, {"path", "sha256", "profile"}, role + " source reference")
            _text(ref["path"], role + " source path")
            _digest(ref["sha256"], role + " source digest")
            if ref["profile"] not in ROLE_PROFILES[role]:
                raise NfsEnvelopeError("unsupported " + role + " source profile")
            profiles.add(ref["profile"])
        if len(profiles) != 1 or (
            "completed_direct_read_ledger" in profiles and len(refs) != 1
        ):
            raise NfsEnvelopeError("mixed or repeated " + role + " source profiles")
    if not isinstance(gaps, list) or any(
        not isinstance(gap, str) or not gap for gap in gaps
    ):
        raise NfsEnvelopeError("invalid source gaps")


def _validate_ledger(ledger: Any) -> list[Any]:
    _keys(ledger, {"interval_ns", "complete", "calls"}, "read ledger")
    interval = ledger["interval_ns"]
    if (
        not isinstance(interval, list)
        or len(interval) != 2
        or _integer(interval[0], "ledger start", 1)
        >= _integer(interval[1], "ledger end", 1)
    ):
        raise NfsEnvelopeError("invalid read ledger interval")
    _optional_bool(ledger["complete"], "read ledger completeness")
    calls = ledger["calls"]
    if not isinstance(calls, list) or len(calls) > 4096:
        raise NfsEnvelopeError("invalid read ledger calls")
    return calls


def _validate_call(call: Any) -> None:
    _keys(
        call,
        {
            "request_id",
            "entry_id",
            "process",
            "path",
            "fd_flags",
            "file_major_minor",
            "requested_bytes",
            "completed_bytes",
            "outcome",
            "started_ns",
            "ended_ns",
        },
        "read call",
    )
    _optional_text(call["request_id"], "read request ID")
    _optional_text(call["entry_id"], "read entry ID")
    if _process(call["process"], "read") is None:
        raise NfsEnvelopeError("read call process identity cannot be null")
    _text(call["path"], "read path")
    _integer(call["fd_flags"], "FD flags")
    if not isinstance(call["file_major_minor"], str) or not re.fullmatch(
        r"[0-9]+:[0-9]+", call["file_major_minor"]
    ):
        raise NfsEnvelopeError("invalid read file device")
    _integer(call["requested_bytes"], "requested bytes", 1)
    _optional_integer(call["completed_bytes"], "completed bytes")
    if call["outcome"] not in ("returned", "raised", "incomplete"):
        raise NfsEnvelopeError("unsupported read outcome")
    if call["outcome"] != "returned" and call["completed_bytes"] is not None:
        raise NfsEnvelopeError("failed read reports completed bytes")
    if _integer(call["started_ns"], "read start", 1) >= _integer(
        call["ended_ns"], "read end", 1
    ):
        raise NfsEnvelopeError("empty or backwards read interval")


def _validate_baselines(baselines: Any, batch: dict[str, Any]) -> None:
    if not isinstance(baselines, dict) or not set(baselines) <= {
        r["entry_id"] for r in batch["requests"]
    }:
        raise NfsEnvelopeError("baselines name an entry outside the batch")
    for baseline in baselines.values():
        _keys(
            baseline,
            {
                "process",
                "cache_disabled",
                "token_ids",
                "submitted_ns",
                "first_output_ns",
                "completed_ns",
            },
            "baseline",
        )
        _process(baseline["process"], "baseline")
        _optional_bool(baseline["cache_disabled"], "baseline cache flag")
        tokens = baseline["token_ids"]
        if tokens is not None and (
            not isinstance(tokens, list)
            or not tokens
            or any(type(t) is not int or t < 0 for t in tokens)
        ):
            raise NfsEnvelopeError("invalid baseline tokens")
        stamps = [
            _optional_integer(baseline[k], "baseline time", 1)
            for k in ("submitted_ns", "first_output_ns", "completed_ns")
        ]
        known = [s for s in stamps if s is not None]
        if known != sorted(known) or len(set(known)) != len(known):
            raise NfsEnvelopeError("baseline timestamps are out of order")


def validate_batch_witness(
    witness: Any, plan: Any, policy: Any, batch_id: str
) -> dict[str, Any]:
    """Validate the shape and plan/policy binding of one batch witness.

    Args:
        witness: Parsed witness written by ``write_batch_witness``.
        plan: Retained sweep plan.
        policy: Retained envelope policy bound to that plan.
        batch_id: Planned envelope batch the witness must describe.

    Returns:
        The unchanged witness. Null fields stay null; they become UNPROVEN
        reasons during assessment, never zero or success.

    Raises:
        NfsEnvelopeError: Unknown fields, foreign plan/policy/batch, member
            population or concurrency mismatch, non-direct runtime, zero
            capacity with an enabled upper tier, a disabled upper tier in the
            first controlled profile, or malformed originals.
    """
    plan = _plan(plan)
    validate_envelope_policy(policy, plan)
    batch = next((b for b in _batches(plan) if b["batch_id"] == batch_id), None)
    if batch is None:
        raise NfsEnvelopeError("batch is not in the retained plan")
    _keys(
        witness,
        {
            "nfs_envelope_batch_version",
            "plan_sha256",
            "policy_sha256",
            "batch_id",
            "operation_manifest_sha256",
            "runtime",
            "upper_tier_preparation",
            "members",
            "read_ledger",
            "scope",
            "baselines",
            "sources",
            "source_gaps",
        },
        "batch witness",
    )
    if witness["nfs_envelope_batch_version"] != "0.1.0-experimental":
        raise NfsEnvelopeError("unsupported batch witness version")
    if (
        witness["plan_sha256"] != sweep_plan_sha256(plan)
        or witness["policy_sha256"] != envelope_policy_sha256(policy)
        or witness["batch_id"] != batch_id
    ):
        raise NfsEnvelopeError("witness is bound to a different plan, policy or batch")
    _digest(witness["operation_manifest_sha256"], "operation manifest digest")
    _validate_witness_body(witness, plan, batch)
    if (
        policy["provenance"] == "controlled_capture"
        and witness["runtime"]["local_cpu"] is False
    ):
        raise NfsEnvelopeError("first controlled run requires an enabled upper tier")
    return witness


def write_batch_witness(
    batch_dir: Path,
    plan: dict[str, Any],
    policy: dict[str, Any],
    batch_id: str,
    specification: dict[str, Any],
) -> dict[str, Any]:
    """Exclusively write ``witness.json`` beside a captured batch operation.

    Args:
        batch_dir: ``batches/<batch_id>`` directory that already contains the
            ``operation/`` directory written by ``capture_sweep_operation``.
        plan: Retained sweep plan.
        policy: Retained envelope policy.
        batch_id: Planned envelope batch.
        specification: ``runtime``, ``upper_tier_preparation``, ``members``,
            ``read_ledger``, ``scope``, ``baselines``, ``sources`` (M1-M5
            path/hash/profile references) and ``source_gaps``. Normally built
            by ``kvprobe.nfs_envelope_adapter``. Unknown values must be null,
            never guessed.

    Returns:
        The validated witness as written.

    Raises:
        NfsEnvelopeError: Invalid or foreign specification.
        OSError: Missing operation manifest or existing witness.
    """
    _keys(
        specification,
        {
            "runtime",
            "upper_tier_preparation",
            "members",
            "read_ledger",
            "scope",
            "baselines",
            "sources",
            "source_gaps",
        },
        "batch witness specification",
    )
    manifest = Path(batch_dir) / "operation" / "manifest.json"
    if manifest.is_symlink() or not manifest.is_file():
        raise FileNotFoundError(manifest)
    witness = validate_batch_witness(
        {
            **copy.deepcopy(specification),
            "nfs_envelope_batch_version": "0.1.0-experimental",
            "plan_sha256": sweep_plan_sha256(_plan(plan)),
            "policy_sha256": envelope_policy_sha256(policy),
            "batch_id": batch_id,
            "operation_manifest_sha256": sha256(manifest.read_bytes()).hexdigest(),
        },
        plan,
        policy,
        batch_id,
    )
    with (Path(batch_dir) / "witness.json").open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(witness, indent=2, allow_nan=False) + "\n")
    return witness


def _window(replay: dict[str, Any], request_id: str) -> dict[str, Any]:
    matches = [w for w in replay["windows"] if w["request_id"] == request_id]
    if len(matches) != 1:
        raise NfsEnvelopeError("raw batch lacks window " + request_id)
    delta = matches[0]["counter_delta"]
    if not isinstance(delta, dict) or any(
        type(delta.get(field)) is not int for field in COUNTER_FIELDS
    ):
        raise NfsEnvelopeError("raw counter delta omits required counts")
    return matches[0]


def _ratio(numerator: int | None, denominator: int | None) -> float | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return numerator / denominator


def assess_batch(
    plan: dict[str, Any],
    policy: dict[str, Any],
    batch_id: str,
    replay: dict[str, Any],
    witness: dict[str, Any],
    manifest_sha256: str,
) -> dict[str, Any]:
    """Qualify one planned envelope batch from its raw replay and witness.

    Args:
        plan: Retained sweep plan.
        policy: Retained envelope policy bound to the plan.
        batch_id: Planned envelope batch.
        replay: ``replay_sweep_operation`` result for that batch's operation.
        witness: Batch witness accepted by ``validate_batch_witness``.
        manifest_sha256: Digest of the replayed operation's manifest bytes.

    Returns:
        ``QUALIFIED`` only when every planned request is a member with known
        process/worker identity, overlapped in time, completed a direct read of
        exactly its expected bytes on the measured filesystem inside its own
        request interval, and produced the same output as an independent
        cache-disabled recompute; the batch counter payload is within the
        policy range with no write payload, errors, timeouts or retransmissions;
        both quiet controls have zero payload and READ RPC activity and are
        long enough; the scope frames bracket
        the epoch and contain only members and the owner; the read ledger is
        complete; and an enabled upper tier was cleared before the batch.
        ``FAILED`` when a completed request differs from its valid recompute
        output. Otherwise ``UNPROVEN`` with every reason. Requests without a
        verified read keep an inferred classification and confidence but no
        credit. Batch counters are never divided among requests.

    Raises:
        NfsEnvelopeError: Plan/policy/witness/replay binding, membership,
            concurrency, identity, counter-field or interval contradictions.
    """
    plan = _plan(plan)
    validate_batch_witness(witness, plan, policy, batch_id)
    batch = next(b for b in plan["envelope_batches"] if b["batch_id"] == batch_id)
    if witness["operation_manifest_sha256"] != manifest_sha256:
        raise NfsEnvelopeError("witness names a different operation manifest")
    if replay.get("selection") != {
        "kind": "envelope",
        "batch_id": batch_id,
    } or replay.get("plan_sha256") != sweep_plan_sha256(plan):
        raise NfsEnvelopeError("raw operation differs from the planned batch")
    expected = policy["byte_policy"]["expected_read_bytes"]
    candidates = policy["diagnostic_candidates"]
    reasons: list[str] = []
    failures: list[str] = []
    rows: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "batch_id": batch_id,
        "concurrency": batch["concurrency"],
        "status": "UNPROVEN",
        "reasons": reasons,
        "failures": failures,
        "requests": rows,
        "counter_credit_granularity": "batch_only",
    }
    if replay.get("status") != "observed":
        reasons.extend(["raw_batch_incomplete"] + list(replay.get("reasons", [])))
        for member in witness["members"]:
            rows.append(
                {
                    "request_id": member["request_id"],
                    "entry_id": member["entry_id"],
                    "classification": "unknown",
                    "classification_confidence": "none",
                    "credit": "none",
                }
            )
        return result
    quiet_before = _window(replay, "quiet-before")
    operation = _window(replay, "operation")
    quiet_after = _window(replay, "quiet-after")
    epoch = (
        quiet_before["capture_interval_ns"][0],
        quiet_after["capture_interval_ns"][1],
    )
    if policy["provenance"] == RETAINED_REPLAY:
        # Retained replay only: this reason keeps every batch UNPROVEN.
        reasons.append("policy_post_capture_not_ex_ante")
    elif policy["created_ns"] >= epoch[0]:
        raise NfsEnvelopeError("policy does not predate the batch")
    for role, refs in witness["sources"].items():
        if refs is None:
            reasons.append("source_role_missing:" + role)
    reasons.extend("source_gap:" + gap for gap in witness["source_gaps"])
    measured_device = operation["identity"]["major_minor"]
    timing = replay["timing"]["requests"]
    members = witness["members"]
    if [(r["request_id"], r["entry_id"]) for r in timing] != [
        (m["request_id"], m["entry_id"]) for m in members
    ]:
        raise NfsEnvelopeError("raw request timing differs from witness membership")
    known: dict[tuple[int, int], str] = {}
    for member, row in zip(members, timing, strict=True):
        if (
            member["internal_request_id"] is not None
            and row["internal_request_id"] != member["internal_request_id"]
        ):
            raise NfsEnvelopeError("member internal request differs from raw timing")
        if member["internal_request_id"] is None:
            reasons.append("member_internal_request_unknown:" + member["request_id"])
        if member["process"] is None:
            reasons.append("member_process_identity_unknown:" + member["request_id"])
        else:
            known[_identity(member["process"])] = member["request_id"]
        if member["worker_id"] is None:
            reasons.append("member_worker_identity_unknown:" + member["request_id"])
    runtime = witness["runtime"]
    if runtime["io_mode"] is None:
        reasons.append("runtime_io_mode_unknown")
    if runtime["tensor_parallel_size"] is None:
        reasons.append("runtime_tensor_parallel_size_unknown")
    if runtime["local_cpu"] is None:
        reasons.append("runtime_upper_tier_flag_unknown")
    if runtime["max_num_seqs"] is None:
        reasons.append("runtime_max_num_seqs_missing")
    if runtime["local_cpu"] is True:
        if runtime["upper_tier_capacity_bytes"] is None:
            reasons.append("actual_upper_tier_capacity_missing")
        preparation = witness["upper_tier_preparation"]
        if (
            preparation["cleared"] is not True
            or preparation["completed_ns"] is None
            or preparation["completed_ns"] >= epoch[0]
        ):
            reasons.append("upper_tier_clear_before_batch_not_established")
    # Overlap: every request was submitted before any request completed.
    submits = [r["submitted_ns"] for r in timing]
    completes = [r["completed_ns"] for r in timing]
    overlap = max(submits) < min(completes)
    if not overlap:
        reasons.append("planned_concurrency_not_observed")
    # Batch counters and adjacent quiet controls.
    errors = [
        k
        for w in (quiet_before, operation, quiet_after)
        for k, v in w["counter_delta"].items()
        if k.endswith(("_errors", "_timeouts")) and v != 0
    ]
    if errors:
        reasons.append("rpc_error_or_timeout")
    delta = operation["counter_delta"]
    if delta["read_rpc_transmissions"] != delta["read_rpc_operations"]:
        reasons.append("read_rpc_retransmission")
    if delta["server_write_payload_bytes"] != 0:
        reasons.append("write_payload_during_batch")
    batch_expected = sum(expected[m["entry_id"]] for m in members)
    payload = delta["server_read_payload_bytes"]
    low = batch_expected - policy["byte_policy"]["allowed_shortfall_bytes"]
    high = batch_expected + policy["byte_policy"]["allowed_excess_bytes"]
    if payload < low:
        reasons.append("partial_payload" if payload else "zero_target_payload")
    elif payload > high:
        reasons.append("excess_payload")
    for name, window in (("before", quiet_before), ("after", quiet_after)):
        quiet = window["counter_delta"]
        if quiet["server_read_payload_bytes"] or quiet["server_write_payload_bytes"]:
            reasons.append("batch_contamination:quiet_" + name + "_payload")
        if quiet["read_rpc_operations"] or quiet["read_rpc_transmissions"]:
            reasons.append("batch_contamination:quiet_" + name + "_read_rpc_activity")
        if quiet["read_rpc_transmissions"] != quiet["read_rpc_operations"]:
            reasons.append("read_rpc_retransmission:quiet_" + name)
        start, end = window["operation_interval_ns"]
        if end - start < policy["quiet_min_ns"]:
            reasons.append("quiet_" + name + "_below_policy_duration")
    # Scope frames.
    scope = witness["scope"]
    allowed = set(known)
    if scope["owner"] is None:
        reasons.append("scope_owner_unknown")
    else:
        allowed.add(_identity(scope["owner"]))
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
            raise NfsEnvelopeError("scope frame does not bracket the batch epoch")
        if any(_identity(p) not in allowed for p in frame["processes"]):
            reasons.append("batch_contamination:foreign_process_in_scope_" + name)
    # Completed read ledger.
    ledger = witness["read_ledger"]
    if ledger is None:
        reasons.append("read_ledger_missing")
        ledger = {"interval_ns": None, "complete": None, "calls": []}
    elif ledger["complete"] is not True:
        reasons.append("read_ledger_completeness_unknown")
    if ledger["interval_ns"] is not None and not (
        ledger["interval_ns"][0] < epoch[0] < epoch[1] < ledger["interval_ns"][1]
    ):
        reasons.append("read_ledger_does_not_cover_epoch")
    by_request: dict[str, list[dict[str, Any]]] = {}
    member_ids = {m["request_id"]: m for m in members}
    for call in ledger["calls"]:
        flags = call["fd_flags"]
        if flags & O_DIRECT == 0 or flags & os.O_ACCMODE != os.O_RDONLY:
            raise NfsEnvelopeError("read FD is not direct read-only")
        if call["file_major_minor"] != measured_device:
            reasons.append("batch_contamination:read_outside_measured_filesystem")
            continue
        owner = member_ids.get(call["request_id"]) if call["request_id"] else None
        if owner is None:
            reasons.append("batch_contamination:unattributed_read")
            continue
        if call["entry_id"] != owner["entry_id"]:
            raise NfsEnvelopeError("read entry differs from its member request")
        if owner["process"] is not None and _identity(call["process"]) != _identity(
            owner["process"]
        ):
            reasons.append("batch_contamination:read_process_differs_from_member")
            continue
        by_request.setdefault(owner["request_id"], []).append(call)
    for member, row in zip(members, timing, strict=True):
        request_id, entry_id = member["request_id"], member["entry_id"]
        first = row["events"][0]["observed_ns"]
        tokens = row["events"][-1]["token_ids"]
        baseline = witness["baselines"].get(entry_id)
        record: dict[str, Any] = {
            "request_id": request_id,
            "entry_id": entry_id,
            "process": member["process"],
            "worker_id": member["worker_id"],
            "internal_request_id": member["internal_request_id"],
            "submitted_ns": row["submitted_ns"],
            "first_output_ns": first,
            "completed_ns": row["completed_ns"],
            "expected_read_bytes": expected[entry_id],
            "completed_read_bytes": None,
            "correctness": "unknown",
            "classification": "unknown",
            "classification_confidence": "none",
            "credit": "none",
        }
        rows.append(record)
        if baseline is None:
            reasons.append("recompute_baseline_missing:" + entry_id)
        else:
            valid = True
            if baseline["process"] is None:
                reasons.append("recompute_process_unknown:" + entry_id)
                valid = False
            elif _identity(baseline["process"]) in known:
                raise NfsEnvelopeError("recompute baseline shares a serving process")
            if baseline["cache_disabled"] is not True:
                reasons.append("recompute_not_cache_disabled:" + entry_id)
                valid = False
            if baseline["token_ids"] is None:
                reasons.append("recompute_output_missing:" + entry_id)
            elif baseline["token_ids"] == tokens:
                record["correctness"] = (
                    "matches_recompute" if valid else "matches_unqualified_reference"
                )
            elif valid:
                record["correctness"] = "differs_from_recompute"
                failures.append("wrong_output:" + request_id)
            else:
                # An invalid reference cannot prove a wrong output.
                record["correctness"] = "differs_from_unqualified_reference"
        calls = by_request.get(request_id, [])
        if len(calls) > 1:
            reasons.append("multiple_reads_for_request:" + request_id)
        elif len(calls) == 1:
            call = calls[0]
            if call["outcome"] != "returned":
                reasons.append("read_incomplete:" + request_id)
            elif call["completed_bytes"] is None:
                reasons.append("completed_read_count_missing:" + request_id)
            elif call["completed_bytes"] != expected[entry_id]:
                reasons.append(
                    (
                        "partial_completed_read:"
                        if call["completed_bytes"] < expected[entry_id]
                        else "excess_completed_read:"
                    )
                    + request_id
                )
                record["completed_read_bytes"] = call["completed_bytes"]
            elif (
                not row["submitted_ns"]
                <= call["started_ns"]
                < call["ended_ns"]
                <= (row["completed_ns"])
            ):
                reasons.append("batch_contamination:read_outside_request:" + request_id)
            else:
                record.update(
                    completed_read_bytes=call["completed_bytes"],
                    classification="nfs_read_verified",
                    classification_confidence="completed_direct_read_ledger",
                )
                continue
            continue
        # No attributable read: retain an inferred class, never credit.
        ratio = None
        if (
            baseline is not None
            and baseline["submitted_ns"] is not None
            and (baseline["first_output_ns"] is not None)
        ):
            ratio = _ratio(
                first - row["submitted_ns"],
                baseline["first_output_ns"] - baseline["submitted_ns"],
            )
        if ratio is None:
            record["classification"] = "unknown"
        else:
            record["classification"] = (
                "upper_tier_hit_inferred"
                if ratio < candidates["max_recompute_first_output_ratio"]
                else "fallback_inferred"
            )
            record["classification_confidence"] = "inferred_from_first_output_timing"
        reasons.append("request_not_verified_nfs_served:" + request_id)
    # Diagnostics only: candidate rules are reported but never qualify.
    diagnostics: dict[str, Any] = {
        "role": DIAGNOSTIC_ROLE,
        "batch_expected_read_bytes": batch_expected,
        "batch_observed_read_payload_bytes": payload,
        "payload_fraction_of_expected": payload / batch_expected,
        "meets_candidate_expected_fraction": payload / batch_expected
        >= candidates["min_expected_fraction"],
        "first_output_ratio_to_recompute": {},
    }
    for record, row in zip(rows, timing, strict=True):
        baseline = witness["baselines"].get(record["entry_id"])
        ratio = None
        if baseline is not None and None not in (
            baseline["submitted_ns"],
            baseline["first_output_ns"],
        ):
            ratio = _ratio(
                record["first_output_ns"] - row["submitted_ns"],
                baseline["first_output_ns"] - baseline["submitted_ns"],
            )
        diagnostics["first_output_ratio_to_recompute"][record["request_id"]] = ratio
    result["diagnostics"] = diagnostics
    result["observed_overlap"] = overlap
    result["quiet_controls"] = {
        "before": quiet_before["counter_delta"],
        "after": quiet_after["counter_delta"],
    }
    result["batch_counter_delta"] = {k: delta[k] for k in COUNTER_FIELDS}
    result["reasons"] = sorted(set(reasons))
    if failures:
        result["status"] = "FAILED"
    elif not result["reasons"]:
        result["status"] = "QUALIFIED"
        for record in rows:
            record["credit"] = "batch_qualified"
    return result


def assess_envelope(
    plan: dict[str, Any], policy: dict[str, Any], batches: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Derive the ordered, contiguous G5 envelope and decision.

    Args:
        plan: Retained sweep plan with nondecreasing envelope levels.
        policy: Retained envelope policy.
        batches: ``assess_batch`` results keyed by batch ID. A planned batch
            without a result is UNPROVEN, never skipped.

    Returns:
        Level rows in measured order and ``qualified_envelope`` covering the
        contiguous qualified levels starting at level 1, or null. A level is
        QUALIFIED only when all its batches are QUALIFIED; FAILED when any is
        FAILED; a required level absent from the plan is NOT_PLANNED. The walk
        stops at the first non-qualified level, so a later success never
        extends the envelope. ``decision`` is PASS when every required level is
        inside the envelope, FAIL when the first non-qualified level at or
        before the last required level is FAILED, otherwise UNPROVEN.
        ``gate5`` equals the decision only for ``controlled_capture``
        provenance; synthetic inputs report ``synthetic_decision`` and
        retained replays report ``retained_replay_decision``, both keeping
        ``gate5=not_assessed``. G1-G4 and overall stay not_assessed.

    Raises:
        NfsEnvelopeError: Plan/policy contradiction, decreasing levels, a
            result for an unplanned batch, or a QUALIFIED batch under a
            ``retained_replay`` policy.
    """
    plan = _plan(plan)
    validate_envelope_policy(policy, plan)
    planned = _batches(plan)
    names = {b["batch_id"] for b in planned}
    if not isinstance(batches, dict) or not set(batches) <= names:
        raise NfsEnvelopeError("batch result for an unplanned batch")
    levels: dict[int, list[dict[str, Any]]] = {}
    for batch in planned:
        found = batches.get(batch["batch_id"])
        if found is None:
            found = {
                "batch_id": batch["batch_id"],
                "concurrency": batch["concurrency"],
                "status": "UNPROVEN",
                "reasons": ["batch_originals_missing"],
                "failures": [],
                "requests": [],
            }
        elif (
            found.get("batch_id") != batch["batch_id"]
            or found.get("concurrency") != batch["concurrency"]
        ):
            raise NfsEnvelopeError("batch result differs from its planned level")
        levels.setdefault(batch["concurrency"], []).append(found)
        if policy["provenance"] == RETAINED_REPLAY and found["status"] == "QUALIFIED":
            raise NfsEnvelopeError("a retained replay cannot carry a qualified batch")
    required = policy["required_levels"]
    steps = sorted(set(levels) | set(required))
    rows = []
    for level in steps:
        found = levels.get(level)
        if found is None:
            status = "NOT_PLANNED"
        elif any(b["status"] == "FAILED" for b in found):
            status = "FAILED"
        elif all(b["status"] == "QUALIFIED" for b in found):
            status = "QUALIFIED"
        else:
            status = "UNPROVEN"
        rows.append(
            {
                "concurrency": level,
                "required": level in required,
                "status": status,
                "batches": found or [],
            }
        )
    qualified: list[int] = []
    stop = None
    for row in rows:
        if row["status"] != "QUALIFIED":
            stop = row
            break
        qualified.append(row["concurrency"])
    envelope = (
        {"min_concurrency": qualified[0], "max_concurrency": qualified[-1]}
        if qualified and qualified[0] == required[0]
        else None
    )
    gaps = [
        "envelope_level_not_planned:" + str(r["concurrency"])
        for r in rows
        if r["status"] == "NOT_PLANNED"
    ]
    if envelope is not None and envelope["max_concurrency"] >= required[-1]:
        decision = "PASS"
    elif stop is not None and stop["status"] == "FAILED":
        decision = "FAIL"
    else:
        decision = "UNPROVEN"
    if stop is not None and stop["concurrency"] > required[-1]:
        bound = "envelope_bounded_above_required_levels"
    else:
        bound = None
    synthetic = policy["provenance"] != "controlled_capture"
    report: dict[str, Any] = {
        "nfs_envelope_assessment_version": "0.1.0-experimental",
        "plan_sha256": sweep_plan_sha256(plan),
        "policy_sha256": envelope_policy_sha256(policy),
        "evidence_provenance": policy["provenance"],
        "io_mode": "direct",
        "required_levels": list(required),
        "planned_levels": sorted(levels),
        "missing_levels": [n for n in required if n not in levels],
        "levels": rows,
        "qualified_envelope": envelope,
        "first_unqualified_level": None if stop is None else stop["concurrency"],
        "envelope_note": bound,
        "gaps": gaps,
        "decision": decision,
        "gate5": "not_assessed" if synthetic else decision,
        "gate1": "not_assessed",
        "gate2": "not_assessed",
        "gate3": "not_assessed",
        "gate4": "not_assessed",
        "overall": "not_assessed",
        "numeric_performance_claims": "suppressed",
        "counter_credit_granularity": "batch_only",
        "diagnostic_rules": DIAGNOSTIC_ROLE,
    }
    if policy["provenance"] == "synthetic":
        report["synthetic_decision"] = decision
    elif policy["provenance"] == "retained_replay":
        report["retained_replay_decision"] = decision
    return report


def read_envelope(root: Path) -> dict[str, Any]:
    """Replay a retained G5 campaign directory and assess its envelope.

    Args:
        root: Directory with ``plan.json``, ``policy.json`` and
            ``batches/<batch_id>/{operation/,witness.json}``. A batch directory
            may be absent; it is then UNPROVEN. No live proc, GPU or network
            access is performed.

    Returns:
        ``assess_envelope`` output.

    Raises:
        NfsEnvelopeError: Malformed/aliased layout, unplanned batch directory,
            foreign witness or any contradiction found by the assessors.
        NfsSweepCaptureError: The raw operation fails integrity replay.
        OSError: An existing required original is unreadable.
    """
    if Path(root).is_symlink():
        raise NfsEnvelopeError("aliased envelope root")
    base = Path(root).resolve(strict=True)
    plan = _plan(_read_json(base / "plan.json"))
    policy = validate_envelope_policy(_read_json(base / "policy.json"), plan)
    names = {b["batch_id"] for b in _batches(plan)}
    container = base / "batches"
    results: dict[str, dict[str, Any]] = {}
    if container.exists():
        if container.is_symlink() or not container.is_dir():
            raise NfsEnvelopeError("batches must be a regular directory")
        for path in sorted(container.iterdir()):
            if path.name not in names or path.is_symlink() or not path.is_dir():
                raise NfsEnvelopeError("unplanned or aliased batch directory")
        for batch_id in sorted(names):
            directory = container / batch_id
            if not directory.exists():
                continue
            if set(p.name for p in directory.iterdir()) - {"operation", "witness.json"}:
                raise NfsEnvelopeError("unexpected batch member")
            manifest = directory / "operation" / "manifest.json"
            witness_path = directory / "witness.json"
            missing = [
                label
                for label, path in (("operation", manifest), ("witness", witness_path))
                if not path.exists()
            ]
            if missing:
                batch = next(
                    b for b in plan["envelope_batches"] if b["batch_id"] == batch_id
                )
                results[batch_id] = {
                    "batch_id": batch_id,
                    "concurrency": batch["concurrency"],
                    "status": "UNPROVEN",
                    "reasons": ["batch_" + m + "_missing" for m in missing],
                    "failures": [],
                    "requests": [],
                }
                continue
            replay = replay_sweep_operation(directory / "operation")
            results[batch_id] = assess_batch(
                plan,
                policy,
                batch_id,
                replay,
                _read_json(witness_path),
                sha256(manifest.read_bytes()).hexdigest(),
            )
    return assess_envelope(plan, policy, results)

# SPDX-License-Identifier: Apache-2.0
"""Experimental G1-G3 role plans and Gate session separation (integration step 2).

A role plan binds one Gate's attempts to a frozen family contract: which
entries exist, which roles run, the workload sizes and cost boundary decided
before the run, and the bounded budget. The full attempt list is derived from
those values, so an attempt cannot be dropped or added without changing the
plan. An execution plan orders the Gates as the contract requires and names a
fresh session and tier for each. Session records written by the wrapper are
checked against it: a session or tier counts as fresh only from observed
process, time and tier facts, never from the plan.

Nothing here runs a workload or produces a Gate verdict.
"""

# Standard
import copy
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from typing import Any

# Local
from .nfs_family_contract import family_contract_sha256, validate_family_contract

ROLE_GATES = ("G1", "G2", "G3")
PROVENANCES = ("synthetic", "controlled_capture")
PROCESS_ORDERS = (["recompute", "serving"], ["serving", "recompute"])
STORE_ENDS = ("first_output", "completion", "ready")
CLEAR_COSTS = ("excluded", "included")
# Attempt role -> process that runs it and the contract role it fills.
ROLE_INFO = {
    "recompute": ("recompute", "recompute"),
    "store": ("serving", "store"),
    "nfs_hit": ("serving", "nfs_hit_prepared"),
    "recompute_s": ("recompute", "recompute"),
    "recompute_r": ("recompute", "recompute"),
    "store_s": ("serving", "store"),
    "reuse_r": ("serving", "nfs_hit_prepared"),
}
NFS_ROLES = ("nfs_hit", "reuse_r")
STORE_ROLES = ("store", "store_s")
RECOMPUTE_ROLES = ("recompute", "recompute_s", "recompute_r")


class NfsRolePlanError(ValueError):
    """A role plan, execution plan or session record is malformed."""


def _keys(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsRolePlanError("unexpected or missing " + label + " fields")
    return value


def _positive(value: Any, label: str) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise NfsRolePlanError(label + " must be a positive integer")
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value
    ):
        raise NfsRolePlanError(label + " must be a bounded identifier")
    return value


def _digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise NfsRolePlanError(label + " must be a lowercase SHA-256 digest")
    return value


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise NfsRolePlanError("non-JSON role plan value") from exc


def planned_attempts(
    gate: str, entries: list[str], workload: dict[str, Any]
) -> list[dict[str, str]]:
    """Return the complete ordered attempt list for decided workload values.

    Args:
        gate: ``G1``, ``G2`` or ``G3``.
        entries: Entry IDs in plan order.
        workload: Decided workload (no null values).

    Returns:
        Attempts with ``attempt_id``, ``role``, ``entry_id``, ``group_id``.
        G1: per entry recompute, store, nfs_hit. G2: one entry per pair, the
        same three roles. G3: per entry recompute_s, store_s, and for each
        planned reuse attempt k a recompute_r and a reuse_r.

    Raises:
        NfsRolePlanError: Unknown Gate or entry count differing from workload.
    """
    rows: list[dict[str, str]] = []
    if gate in ("G1", "G2"):
        count = workload["entries"] if gate == "G1" else workload["pair_count"]
        if len(entries) != count:
            raise NfsRolePlanError(gate + " entry count differs from the workload")
        prefix = "e" if gate == "G1" else "p"
        for index, entry in enumerate(entries):
            group = f"{prefix}{index:02d}"
            for role in ("recompute", "store", "nfs_hit"):
                rows.append(
                    {
                        "attempt_id": group + "-" + role.replace("_", "-"),
                        "role": role,
                        "entry_id": entry,
                        "group_id": group,
                    }
                )
        return rows
    if gate != "G3":
        raise NfsRolePlanError("role plans cover G1-G3 only")
    if len(entries) != workload["entry_count"]:
        raise NfsRolePlanError("G3 entry count differs from the workload")
    for index, entry in enumerate(entries):
        group = f"a{index:02d}"
        rows.append(
            {
                "attempt_id": group + "-recompute-s",
                "role": "recompute_s",
                "entry_id": entry,
                "group_id": group,
            }
        )
        rows.append(
            {
                "attempt_id": group + "-store-s",
                "role": "store_s",
                "entry_id": entry,
                "group_id": group,
            }
        )
        for k in range(workload["reuse_attempts_per_entry"]):
            for role in ("recompute_r", "reuse_r"):
                rows.append(
                    {
                        "attempt_id": f"{group}-{role.replace('_', '-')}-{k:02d}",
                        "role": role,
                        "entry_id": entry,
                        "group_id": group,
                    }
                )
    return rows


def _workload(
    gate: str, workload: Any, contract: dict[str, Any], pending: list[str]
) -> None:
    axes = contract["gates"][gate]["axes"]
    if gate == "G1":
        _keys(workload, {"entries"}, "G1 workload")
        if workload["entries"] != axes["entries"]:
            raise NfsRolePlanError("G1 entries differ from the family contract")
        return
    if gate == "G2":
        _keys(workload, {"context_tokens", "pair_count"}, "G2 workload")
        if [workload["context_tokens"]] != axes["context_tokens"]:
            raise NfsRolePlanError("G2 context differs from the family contract")
        if workload["pair_count"] is None:
            pending.append("workload.pair_count")
        else:
            _positive(workload["pair_count"], "pair count")
        return
    _keys(
        workload,
        {"expected_reuses", "entry_count", "reuse_attempts_per_entry", "cost_boundary"},
        "G3 workload",
    )
    if workload["expected_reuses"] != axes["expected_reuses"]:
        raise NfsRolePlanError(
            "expected_reuses must equal the contract's ex-ante assumption"
        )
    for name in ("entry_count", "reuse_attempts_per_entry"):
        if workload[name] is None:
            pending.append("workload." + name)
        else:
            _positive(workload[name], name)
    boundary = workload["cost_boundary"]
    if boundary is None:
        pending.append("workload.cost_boundary")
    else:
        _keys(boundary, {"store_end", "clear"}, "cost boundary")
        if boundary["store_end"] not in STORE_ENDS or boundary["clear"] not in (
            CLEAR_COSTS
        ):
            raise NfsRolePlanError("unsupported cost boundary")


def validate_role_plan(
    plan: Any, contract: dict[str, Any], *, draft: bool = False
) -> list[str]:
    """Validate a G1-G3 role plan against the frozen family contract.

    Args:
        plan: Parsed plan, or with ``draft=True`` a specification without
            version/clock/time whose decision fields and attempts may be null.
        contract: Frozen family contract.
        draft: Accept pending decisions.

    Returns:
        Dotted paths of pending decision fields; empty for a written plan.

    Raises:
        NfsRolePlanError: Foreign contract, unknown Gate/provenance, entries
            that differ from the contract geometry or repeat a prompt,
            workload values that contradict the contract, an attempt list that
            omits, adds, reorders or relabels any derived attempt, or a written
            plan with pending decisions.
    """
    validate_family_contract(contract)
    base = {
        "family_contract_sha256",
        "gate",
        "provenance",
        "entries",
        "workload",
        "process_order",
        "budget",
        "attempts",
    }
    if draft:
        _keys(plan, base, "role plan specification")
    else:
        _keys(
            plan, base | {"nfs_role_plan_version", "created_ns", "clock"}, "role plan"
        )
        if (
            plan["nfs_role_plan_version"] != "0.1.0-experimental"
            or plan["clock"] != "CLOCK_MONOTONIC"
            or type(plan["created_ns"]) is not int
            or plan["created_ns"] < 0
        ):
            raise NfsRolePlanError("unsupported role plan version or clock")
    if _digest(plan["family_contract_sha256"], "family digest") != (
        family_contract_sha256(contract)
    ):
        raise NfsRolePlanError("role plan is bound to a different family contract")
    gate = plan["gate"]
    if gate not in ROLE_GATES:
        raise NfsRolePlanError("role plans cover G1-G3 only")
    if plan["provenance"] not in PROVENANCES:
        raise NfsRolePlanError("unsupported role plan provenance")
    entries = plan["entries"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise NfsRolePlanError("entries must be a bounded nonempty list")
    ids, prompts = [], set()
    for entry in entries:
        _keys(entry, {"entry_id", "prompt_sha256", "context_tokens"}, "entry")
        ids.append(_identifier(entry["entry_id"], "entry ID"))
        prompt = _digest(entry["prompt_sha256"], "prompt digest")
        if prompt in prompts:
            raise NfsRolePlanError("two entries share one prompt")
        prompts.add(prompt)
        if entry["context_tokens"] != contract["common"]["entry"]["context_tokens"]:
            raise NfsRolePlanError("entry context differs from the family geometry")
    if len(set(ids)) != len(ids):
        raise NfsRolePlanError("duplicate entry ID")
    pending: list[str] = []
    _workload(gate, plan["workload"], contract, pending)
    if plan["process_order"] is None:
        pending.append("process_order")
    elif plan["process_order"] not in PROCESS_ORDERS:
        raise NfsRolePlanError("process order must list recompute and serving once")
    budget = _keys(
        plan["budget"],
        {"recompute_seconds", "serving_seconds", "retrieval_seconds", "max_retries"},
        "budget",
    )
    for name, value in budget.items():
        if value is None:
            pending.append("budget." + name)
        elif name == "max_retries":
            if type(value) is not int or not 0 <= value <= 10:
                raise NfsRolePlanError("max_retries must be 0-10")
        else:
            _positive(value, name)
    if pending:
        if plan["attempts"] is not None:
            raise NfsRolePlanError("attempts are derived only after all decisions")
        if not draft:
            raise NfsRolePlanError("pending decisions: " + ", ".join(pending))
        return pending
    expected = planned_attempts(gate, ids, plan["workload"])
    if draft and plan["attempts"] is None:
        return []
    if len(expected) > 64:
        raise NfsRolePlanError("more than 64 attempts in one Gate")
    if plan["attempts"] != expected:
        raise NfsRolePlanError(
            "attempt list differs from the attempts derived from the plan"
        )
    return []


def role_plan_sha256(plan: dict[str, Any], contract: dict[str, Any]) -> str:
    """Fingerprint a written role plan with canonical JSON.

    Args:
        plan: Plan accepted by ``validate_role_plan``.
        contract: Its frozen family contract.

    Returns:
        SHA-256 of sorted-key compact UTF-8 JSON.

    Raises:
        NfsRolePlanError: The plan is invalid.
    """
    validate_role_plan(plan, contract)
    return sha256(_encoded(plan)).hexdigest()


def write_role_plan(
    output: Path, specification: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    """Derive the attempt list and freeze a role plan.

    Args:
        output: New JSON path; refuses to overwrite.
        specification: Draft with every decision set and ``attempts`` null.
        contract: Frozen family contract.

    Returns:
        The written plan with the derived attempts.

    Raises:
        NfsRolePlanError: Invalid draft or pending decisions.
        OSError: Output exists or cannot be written.
    """
    pending = validate_role_plan(specification, contract, draft=True)
    if pending:
        raise NfsRolePlanError("pending decisions: " + ", ".join(pending))
    plan = {
        **copy.deepcopy(specification),
        "attempts": planned_attempts(
            specification["gate"],
            [e["entry_id"] for e in specification["entries"]],
            specification["workload"],
        ),
        "nfs_role_plan_version": "0.1.0-experimental",
        "created_ns": time.monotonic_ns(),
        "clock": "CLOCK_MONOTONIC",
    }
    validate_role_plan(plan, contract)
    with Path(output).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(plan, indent=2, allow_nan=False) + "\n")
    return plan


def derived_sweep_specification(
    plan: dict[str, Any],
    contract: dict[str, Any],
    clock_domain: dict[str, str],
    configuration_family_sha256: str,
) -> dict[str, Any]:
    """Return the sweep-plan specification used to capture NFS-hit attempts.

    Each ``nfs_hit``/``reuse_r`` attempt becomes one concurrency-1 envelope
    batch whose batch and request IDs equal the attempt ID, so the existing
    raw capture, replay and M1-M5 adapter apply unchanged.

    Args:
        plan: Written role plan.
        contract: Its frozen family contract.
        clock_domain: Host ``boot_id`` and ``time_namespace``.
        configuration_family_sha256: Digest of the retained family object.

    Returns:
        Specification for ``kvprobe.nfs_sweep_plan.write_sweep_plan``.

    Raises:
        NfsRolePlanError: Invalid plan.
    """
    validate_role_plan(plan, contract)
    return {
        "clock_domain": dict(clock_domain),
        "configuration_family_sha256": configuration_family_sha256,
        "upper_tier_capacity_bytes": contract["common"]["upper_tier_bytes"],
        "entries": [
            {
                "entry_id": e["entry_id"],
                "prompt_sha256": e["prompt_sha256"],
                "context_tokens": e["context_tokens"],
                "expected_kv_bytes": contract["common"]["entry"]["expected_kv_bytes"],
            }
            for e in plan["entries"]
        ],
        "capacity_points": [],
        "envelope_batches": [
            {
                "batch_id": a["attempt_id"],
                "concurrency": 1,
                "requests": [
                    {"request_id": a["attempt_id"], "entry_id": a["entry_id"]}
                ],
            }
            for a in plan["attempts"]
            if a["role"] in NFS_ROLES
        ],
    }


# Gate separation (S5) --------------------------------------------------------


def validate_execution_plan(
    plan: Any, contract: dict[str, Any], *, draft: bool = False
) -> list[str]:
    """Validate the per-Gate execution plan for the frozen contract.

    Args:
        plan: ``family_contract_sha256`` and ``gates``, a list in contract
            execution order of ``{gate, plan_kind, plan_sha256, session_label,
            tier_label}``. Written plans also carry version, clock and time.
        contract: Frozen family contract.
        draft: Allow ``plan_sha256`` to be null (pending).

    Returns:
        Pending entries (``gates.<G>.plan_sha256``).

    Raises:
        NfsRolePlanError: Foreign contract, order differing from the
            contract, a G1-G3 entry not pointing to a role plan, a G4/G5 entry
            not pointing to a sweep plan, or a session/tier label used twice.
    """
    validate_family_contract(contract)
    base = {"family_contract_sha256", "gates"}
    if draft:
        _keys(plan, base, "execution plan specification")
    else:
        _keys(
            plan,
            base | {"nfs_execution_plan_version", "created_ns", "clock"},
            "execution plan",
        )
        if plan["nfs_execution_plan_version"] != "0.1.0-experimental":
            raise NfsRolePlanError("unsupported execution plan version")
    if plan["family_contract_sha256"] != family_contract_sha256(contract):
        raise NfsRolePlanError("execution plan is bound to another family contract")
    rows = plan["gates"]
    if (
        not isinstance(rows, list)
        or [r.get("gate") for r in rows] != contract["execution_order"]
    ):
        raise NfsRolePlanError("Gate order differs from the family contract")
    pending, labels = [], set()
    for row in rows:
        _keys(
            row,
            {"gate", "plan_kind", "plan_sha256", "session_label", "tier_label"},
            "execution plan Gate",
        )
        kind = "role_plan" if row["gate"] in ROLE_GATES else "sweep_plan"
        if row["plan_kind"] != kind:
            raise NfsRolePlanError(row["gate"] + " must reference a " + kind)
        if row["plan_sha256"] is None:
            pending.append("gates." + row["gate"] + ".plan_sha256")
        else:
            _digest(row["plan_sha256"], "Gate plan digest")
        for name in ("session_label", "tier_label"):
            label = _identifier(row[name], name)
            if label in labels:
                raise NfsRolePlanError("session and tier labels must be unique")
            labels.add(label)
    if pending and not draft:
        raise NfsRolePlanError("pending decisions: " + ", ".join(pending))
    return pending


def write_execution_plan(
    output: Path, specification: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    """Freeze the execution plan once every Gate plan digest is known.

    Args:
        output: New JSON path.
        specification: Draft accepted by ``validate_execution_plan`` with no
            pending fields.
        contract: Frozen family contract (not modified).

    Returns:
        The written execution plan.

    Raises:
        NfsRolePlanError: Invalid or pending draft.
        OSError: Output exists or cannot be written.
    """
    if validate_execution_plan(specification, contract, draft=True):
        raise NfsRolePlanError("execution plan has pending Gate plan digests")
    plan = {
        **copy.deepcopy(specification),
        "nfs_execution_plan_version": "0.1.0-experimental",
        "created_ns": time.monotonic_ns(),
        "clock": "CLOCK_MONOTONIC",
    }
    validate_execution_plan(plan, contract)
    with Path(output).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(plan, indent=2, allow_nan=False) + "\n")
    return plan


PROCESS_FIELDS = {
    "pid",
    "start_ticks",
    "started_ns",
    "ended_ns",
    "returncode",
    "timed_out",
    "process_group_empty",
}
#: 0.1.0 holds one ``serving`` process. 0.2.0 replaces it with
#: ``serving_processes``, a list for Gates that run several serving processes
#: (G4 runs one per capacity group). Every other field is the same.
SESSION_V1 = "0.1.0-experimental"  # nfs_gate_session_version with ``serving``
SESSION_V2 = "0.2.0-experimental"  # nfs_gate_session_version, serving_processes
SESSION_VERSIONS = (SESSION_V1, SESSION_V2)
SERVING_PROCESS_EXTRA = {"label", "collection_status", "api_shutdown_status"}
SESSION_FIELDS = {
    "nfs_gate_session_version",
    "gate",
    "session_label",
    "tier_label",
    "plan_sha256",
    "recompute",
    "tier",
    "collection_status",
    "api_shutdown_status",
}


def _process(value: Any, label: str, extra: set[str] = frozenset()) -> dict | None:
    if value is None:
        return None
    _keys(value, PROCESS_FIELDS | set(extra), label)
    return value


def validate_gate_session_record(record: Any) -> dict[str, Any]:
    """Check the shape of one observed Gate session record.

    Args:
        record: ``nfs_gate_session_version`` 0.1.0 (one ``serving`` process
            or null) or 0.2.0 (``serving_processes``: a non-empty list of
            processes, each with a unique ``label`` and its own
            ``collection_status`` and ``api_shutdown_status`` as recorded).

    Returns:
        The record, unchanged.

    Raises:
        NfsRolePlanError: Unsupported version, missing or extra fields, or a
            malformed process, serving list or tier.
    """
    if not isinstance(record, dict):
        raise NfsRolePlanError("Gate session record must be an object")
    version = record.get("nfs_gate_session_version")
    if version not in SESSION_VERSIONS:
        raise NfsRolePlanError("unsupported Gate session record version")
    serving = "serving" if version == SESSION_VERSIONS[0] else "serving_processes"
    _keys(record, SESSION_FIELDS | {serving}, "Gate session record")
    if version == SESSION_VERSIONS[0]:
        _process(record["serving"], "serving")
    else:
        rows = record["serving_processes"]
        if not isinstance(rows, list) or not rows:
            raise NfsRolePlanError("serving_processes must be a non-empty list")
        labels = set()
        for row in rows:
            _process(row, "serving process", SERVING_PROCESS_EXTRA)
            label = _identifier(row["label"], "serving process label")
            if label in labels:
                raise NfsRolePlanError("serving process labels must be unique")
            labels.add(label)
    _process(record["recompute"], "recompute", {"cache_disabled"})
    if record["tier"] is not None:
        _keys(record["tier"], {"device", "inode", "entries_at_start"}, "tier")
    return record


def _serving_processes(record: dict[str, Any]) -> list[tuple[str, dict | None]]:
    if record["nfs_gate_session_version"] == SESSION_VERSIONS[0]:
        return [("serving", record["serving"])]
    return [("serving:" + p["label"], p) for p in record["serving_processes"]]


def verify_gate_separation(
    plan: dict[str, Any], contract: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Check from observed session records that each Gate ran fresh (S5).

    Args:
        plan: Written execution plan.
        contract: Its frozen family contract.
        records: One ``nfs_gate_session_version`` record per executed Gate, as
            written by the wrapper: ``gate``, ``session_label``,
            ``tier_label``, ``plan_sha256``, the serving process observations
            (0.1.0 ``serving``; 0.2.0 ``serving_processes``) and the
            ``recompute`` process (pid, start ticks, start/end time, exit,
            timeout, empty process group; recompute adds ``cache_disabled``),
            ``tier`` (``device``, ``inode``, ``entries_at_start``),
            ``collection_status`` and ``api_shutdown_status``. Versions may
            be mixed.

    Returns:
        ``status``: ``enforced`` when every planned Gate has a record and every
        observation shows a distinct process and tier, an empty tier at start,
        a separate cache-disabled recompute and non-overlapping Gates in plan
        order; ``violated`` when observations show shared processes or tiers,
        overlap or wrong order; otherwise ``not_established`` (missing or
        unknown observations). Every serving process of a 0.2.0 record is
        checked like the single 0.1.0 one; a Gate's interval runs from its
        earliest process start to its latest process end. Reasons for a 0.2.0
        serving process name it ``serving:<label>``. Collection and API
        shutdown status are copied per Gate and do not change separation.
        Times are compared as recorded: all records must come from one clock
        domain, which this function cannot see. No Gate verdict is produced.

    Raises:
        NfsRolePlanError: Malformed records, unplanned or repeated Gates, or a
            record whose labels/plan digest differ from the execution plan.
    """
    validate_execution_plan(plan, contract)
    planned = {row["gate"]: row for row in plan["gates"]}
    by_gate: dict[str, dict[str, Any]] = {}
    for record in records:
        validate_gate_session_record(record)
        gate = record["gate"]
        if gate not in planned or gate in by_gate:
            raise NfsRolePlanError("unplanned or repeated Gate session record")
        row = planned[gate]
        if any(
            record[k] != row[k] for k in ("session_label", "tier_label", "plan_sha256")
        ):
            raise NfsRolePlanError(gate + " session record differs from the plan")
        by_gate[gate] = record
    reasons: list[str] = []
    violations: list[str] = []
    gates: list[dict[str, Any]] = []
    previous_end: int | None = None
    seen_processes: dict[tuple[Any, Any], str] = {}
    seen_tiers: dict[tuple[Any, Any], str] = {}
    for gate in contract["execution_order"]:
        record = by_gate.get(gate)
        if record is None:
            reasons.append("session_record_missing:" + gate)
            previous_end = None
            gates.append({"gate": gate, "collection_status": None})
            continue
        recompute, tier = record["recompute"], record["tier"]
        processes = _serving_processes(record)
        if gate in ROLE_GATES or recompute is not None:
            processes.append(("recompute", recompute))
        for name, proc in processes:
            if proc is None:
                reasons.append(gate + ":" + name + "_process_unobserved")
                continue
            identity = (proc["pid"], proc["start_ticks"])
            if (
                None in identity
                or proc["started_ns"] is None
                or proc["ended_ns"] is None
            ):
                reasons.append(gate + ":" + name + "_process_identity_unknown")
                continue
            if identity in seen_processes:
                violations.append(gate + ":" + name + "_process_reused")
            seen_processes[identity] = gate
            if proc["returncode"] is None or proc["process_group_empty"] is not True:
                reasons.append(gate + ":" + name + "_exit_not_observed")
        if recompute is not None and recompute["cache_disabled"] is not True:
            reasons.append(gate + ":recompute_cache_disabled_not_observed")
        if tier is None or None in (tier["device"], tier["inode"]):
            reasons.append(gate + ":tier_unobserved")
        else:
            key = (tier["device"], tier["inode"])
            if key in seen_tiers:
                violations.append(gate + ":tier_reused")
            seen_tiers[key] = gate
            if tier["entries_at_start"] is None:
                reasons.append(gate + ":tier_emptiness_unobserved")
            elif tier["entries_at_start"] != 0:
                violations.append(gate + ":tier_not_empty_at_start")
        starts = [p["started_ns"] for _, p in processes if p and p["started_ns"]]
        ends = [p["ended_ns"] for _, p in processes if p and p["ended_ns"]]
        if starts and previous_end is not None and min(starts) <= previous_end:
            violations.append(gate + ":overlaps_previous_gate")
        previous_end = max(ends) if ends and len(ends) == len(processes) else None
        gates.append(
            {
                "gate": gate,
                "collection_status": record["collection_status"],
                "api_shutdown_status": record["api_shutdown_status"],
            }
        )
    status = "violated" if violations else "not_established" if reasons else "enforced"
    return {
        "status": status,
        "violations": sorted(set(violations)),
        "reasons": sorted(set(reasons)),
        "gates": gates,
        "gate_verdicts": "not_assessed",
    }

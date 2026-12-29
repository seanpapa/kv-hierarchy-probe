# SPDX-License-Identifier: Apache-2.0
"""Build NFS Gate 5 batch witnesses from M1-M5 source records.

The adapter reads producer records in place, checks each against the caller's
expected SHA-256, and maps them onto the batch witness of
``kvprobe.nfs_envelope``. It never edits a source record. Every source is kept
in the witness as a path, hash and profile. A missing role, or a value a record
explicitly leaves unknown, becomes null in the witness and an UNPROVEN reason
in the assessment. Nothing is inferred from another role.
"""

# Standard
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any

# Local
from .nfs_envelope import (
    ROLE_PROFILES,
    NfsEnvelopeError,
    write_batch_witness,
)
from .nfs_sweep_plan import NfsSweepPlanError, validate_sweep_plan

MAX_SOURCE_BYTES = 8 * 1024 * 1024
LEGACY_CALL_FIELDS = {
    "buffer_sha256",
    "ended_ns",
    "key",
    "operation",
    "outcome",
    "path",
    "phase",
    "pid",
    "requested_bytes",
    "started_ns",
    "thread_id",
    "use_odirect",
}
LEGACY_GAP = (
    "m1_legacy_profile_lacks_completed_bytes_fd_flags_file_device_"
    "and_request_attribution"
)


def _fields(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsEnvelopeError("unexpected or missing " + label + " fields")
    return value


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise NfsEnvelopeError("duplicate source JSON key")
        result[key] = value
    return result


def _nonfinite(value: str) -> None:
    raise NfsEnvelopeError("nonfinite source JSON value: " + value)


def _locate(root: Path, relative: Any) -> Path:
    if not isinstance(relative, str) or not relative:
        raise NfsEnvelopeError("source path must be a nonempty string")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        raise NfsEnvelopeError("source path must be canonical and relative")
    path = root
    for part in pure.parts:
        path = path / part
        if path.is_symlink():
            raise NfsEnvelopeError("source path contains an alias")
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def _load(root: Path, ref: Any, role: str) -> tuple[Any, dict[str, str]]:
    _fields(ref, {"path", "sha256", "profile"}, role + " source reference")
    if ref["profile"] not in ROLE_PROFILES[role]:
        raise NfsEnvelopeError("unsupported " + role + " source profile")
    if not isinstance(ref["sha256"], str) or not re.fullmatch(
        r"[0-9a-f]{64}", ref["sha256"]
    ):
        raise NfsEnvelopeError(role + " source digest must be lowercase SHA-256")
    data = _locate(root, ref["path"]).read_bytes()
    if len(data) > MAX_SOURCE_BYTES:
        raise NfsEnvelopeError(role + " source exceeds 8 MiB")
    if sha256(data).hexdigest() != ref["sha256"]:
        raise NfsEnvelopeError(role + " source hash mismatch: " + ref["path"])
    try:
        value = json.loads(data, object_pairs_hook=_pairs, parse_constant=_nonfinite)
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, NfsEnvelopeError):
            raise
        raise NfsEnvelopeError("unreadable " + role + " source") from exc
    return value, {
        "path": ref["path"],
        "sha256": ref["sha256"],
        "profile": ref["profile"],
    }


def _bound(record: dict[str, Any], role: str, batch_id: str) -> None:
    if record.get("batch_id") != batch_id:
        raise NfsEnvelopeError(role + " source describes another batch")


def _identity(pid: Any, start_ticks: Any, label: str) -> dict[str, Any] | None:
    if pid is None and start_ticks is None:
        return None
    if pid is None or start_ticks is None:
        raise NfsEnvelopeError(label + " process identity is partially recorded")
    return {"pid": pid, "start_ticks": start_ticks}


def _ledger(record: Any, batch_id: str) -> dict[str, Any]:
    _fields(
        record,
        {"role", "batch_id", "interval_ns", "complete", "calls"},
        "M1 read ledger",
    )
    if record["role"] != "m1_read_ledger":
        raise NfsEnvelopeError("M1 record has the wrong role")
    _bound(record, "M1", batch_id)
    if not isinstance(record["calls"], list):
        raise NfsEnvelopeError("M1 calls must be a list")
    calls = []
    seen: set[tuple[Any, ...]] = set()
    for call in record["calls"]:
        _fields(
            call,
            {
                "request_id",
                "entry_id",
                "pid",
                "start_ticks",
                "path",
                "fd_flags",
                "file_major_minor",
                "requested_bytes",
                "completed_bytes",
                "outcome",
                "started_ns",
                "ended_ns",
            },
            "M1 read call",
        )
        identity = (
            call["pid"],
            call["start_ticks"],
            call["path"],
            call["started_ns"],
            call["ended_ns"],
        )
        if identity in seen:
            raise NfsEnvelopeError("one read is attributed more than once")
        seen.add(identity)
        process = _identity(call["pid"], call["start_ticks"], "M1 read")
        calls.append(
            {
                "request_id": call["request_id"],
                "entry_id": call["entry_id"],
                "process": process,
                "path": call["path"],
                "fd_flags": call["fd_flags"],
                "file_major_minor": call["file_major_minor"],
                "requested_bytes": call["requested_bytes"],
                "completed_bytes": call["completed_bytes"],
                "outcome": call["outcome"],
                "started_ns": call["started_ns"],
                "ended_ns": call["ended_ns"],
            }
        )
    return {
        "interval_ns": record["interval_ns"],
        "complete": record["complete"],
        "calls": calls,
    }


def _legacy_call(record: Any) -> None:
    _fields(record, LEGACY_CALL_FIELDS, "legacy sweep I/O call")
    if record["operation"] != "read":
        raise NfsEnvelopeError("legacy M1 source is not a read call")
    start, end = record["started_ns"], record["ended_ns"]
    if type(start) is not int or type(end) is not int or start >= end:
        raise NfsEnvelopeError("legacy read interval is empty or backwards")


def _scope(record: Any, batch_id: str) -> dict[str, Any]:
    _fields(record, {"role", "batch_id", "owner", "before", "after"}, "M2 scope")
    if record["role"] != "m2_scope":
        raise NfsEnvelopeError("M2 record has the wrong role")
    _bound(record, "M2", batch_id)
    return {
        "owner": record["owner"],
        "before": record["before"],
        "after": record["after"],
    }


def _baselines(record: Any, entries: list[str]) -> dict[str, Any]:
    _fields(record, {"role", "entries"}, "M3 recompute baselines")
    if record["role"] != "m3_recompute_baselines" or not isinstance(
        record["entries"], dict
    ):
        raise NfsEnvelopeError("M3 record has the wrong role or entry map")
    result = {}
    for entry_id in entries:
        if entry_id not in record["entries"]:
            continue
        row = _fields(
            record["entries"][entry_id],
            {
                "pid",
                "start_ticks",
                "cache_disabled",
                "token_ids",
                "submitted_ns",
                "first_output_ns",
                "completed_ns",
            },
            "M3 baseline",
        )
        result[entry_id] = {
            "process": _identity(row["pid"], row["start_ticks"], "M3 baseline"),
            "cache_disabled": row["cache_disabled"],
            "token_ids": row["token_ids"],
            "submitted_ns": row["submitted_ns"],
            "first_output_ns": row["first_output_ns"],
            "completed_ns": row["completed_ns"],
        }
    return result


def _runtime(
    record: Any, batch_id: str, requests: list[dict[str, str]]
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    _fields(record, {"role", "batch_id", "runtime", "requests"}, "M4 runtime")
    if record["role"] != "m4_runtime_membership":
        raise NfsEnvelopeError("M4 record has the wrong role")
    _bound(record, "M4", batch_id)
    runtime = _fields(
        record["runtime"],
        {
            "io_mode",
            "tensor_parallel_size",
            "local_cpu",
            "allocator_bytes",
            "max_num_seqs",
        },
        "M4 runtime values",
    )
    planned = {r["request_id"] for r in requests}
    rows: dict[str, dict[str, Any]] = {}
    if not isinstance(record["requests"], list):
        raise NfsEnvelopeError("M4 requests must be a list")
    for row in record["requests"]:
        _fields(
            row,
            {"request_id", "internal_request_id", "pid", "start_ticks", "worker_id"},
            "M4 request",
        )
        if row["request_id"] not in planned:
            raise NfsEnvelopeError("M4 names a request outside the batch")
        if row["request_id"] in rows:
            raise NfsEnvelopeError("M4 records a request more than once")
        rows[row["request_id"]] = row
    return {
        "io_mode": runtime["io_mode"],
        "tensor_parallel_size": runtime["tensor_parallel_size"],
        "local_cpu": runtime["local_cpu"],
        "upper_tier_capacity_bytes": runtime["allocator_bytes"],
        "max_num_seqs": runtime["max_num_seqs"],
    }, rows


def _clear(record: Any, batch_id: str) -> dict[str, Any]:
    _fields(record, {"role", "batch_id", "cleared", "completed_ns"}, "M5 clear")
    if record["role"] != "m5_upper_tier_clear":
        raise NfsEnvelopeError("M5 record has the wrong role")
    _bound(record, "M5", batch_id)
    return {"cleared": record["cleared"], "completed_ns": record["completed_ns"]}


def witness_specification_from_sources(
    plan: dict[str, Any],
    batch_id: str,
    source_root: Path,
    sources: dict[str, Any],
) -> dict[str, Any]:
    """Map M1-M5 source records onto a batch witness specification.

    Args:
        plan: Retained sweep plan.
        batch_id: Planned envelope batch.
        source_root: Directory the source paths are relative to. Records are
            read in place and never modified.
        sources: Exactly the roles ``m1``-``m5``. Each value is null (role not
            supplied) or a list of ``{path, sha256, profile}`` references. M1
            takes one ``completed_direct_read_ledger`` record or one or more
            ``legacy_sweep_io_call`` records; M2-M5 take exactly one record.

    Returns:
        A specification for ``write_batch_witness``: ``runtime``,
        ``upper_tier_preparation``, ``members``, ``read_ledger``, ``scope``,
        ``baselines``, ``sources`` and ``source_gaps``. Missing roles produce
        null fields; legacy M1 records produce a null ledger and a source gap.

    Raises:
        NfsEnvelopeError: Unknown role/profile, hash mismatch, alias or path
            escape, missing/unknown record fields, foreign batch, a read
            attributed twice, an M4 request outside the batch or repeated,
            partially recorded process identity, or a backwards legacy read.
        FileNotFoundError: A referenced source file does not exist.
        OSError: A source file cannot be read.
    """
    try:
        plan = validate_sweep_plan(plan)
    except NfsSweepPlanError as exc:
        raise NfsEnvelopeError("invalid sweep plan: " + str(exc)) from exc
    batch = next(
        (b for b in plan["envelope_batches"] if b["batch_id"] == batch_id), None
    )
    if batch is None:
        raise NfsEnvelopeError("batch is not in the retained plan")
    _fields(sources, set(ROLE_PROFILES), "sources")
    root = Path(source_root)
    if root.is_symlink() or not root.is_dir():
        raise NfsEnvelopeError("source root must be a regular directory")
    loaded: dict[str, list[tuple[Any, dict[str, str]]] | None] = {}
    for role in sorted(ROLE_PROFILES):
        refs = sources[role]
        if refs is None:
            loaded[role] = None
            continue
        if not isinstance(refs, list) or not refs:
            raise NfsEnvelopeError(role + " sources must be null or a nonempty list")
        loaded[role] = [_load(root, ref, role) for ref in refs]
    gaps: list[str] = []
    ledger = None
    m1 = loaded["m1"]
    if m1 is not None:
        profiles = {ref["profile"] for _, ref in m1}
        if profiles == {"completed_direct_read_ledger"} and len(m1) == 1:
            ledger = _ledger(m1[0][0], batch_id)
        elif profiles == {"legacy_sweep_io_call"}:
            for record, _ in m1:
                _legacy_call(record)
            gaps.append(LEGACY_GAP)
        else:
            raise NfsEnvelopeError("mixed or repeated M1 source profiles")
    for role in ("m2", "m3", "m4", "m5"):
        if loaded[role] is not None and len(loaded[role]) != 1:
            raise NfsEnvelopeError(role + " accepts exactly one source record")
    scope = (
        {"owner": None, "before": None, "after": None}
        if loaded["m2"] is None
        else _scope(loaded["m2"][0][0], batch_id)
    )
    entries = [r["entry_id"] for r in batch["requests"]]
    baselines = {} if loaded["m3"] is None else _baselines(loaded["m3"][0][0], entries)
    runtime: dict[str, Any] = {
        "io_mode": None,
        "tensor_parallel_size": None,
        "local_cpu": None,
        "upper_tier_capacity_bytes": None,
        "max_num_seqs": None,
    }
    rows: dict[str, dict[str, Any]] = {}
    if loaded["m4"] is not None:
        runtime, rows = _runtime(loaded["m4"][0][0], batch_id, batch["requests"])
    members = []
    for request in batch["requests"]:
        row = rows.get(request["request_id"])
        members.append(
            {
                "request_id": request["request_id"],
                "entry_id": request["entry_id"],
                "internal_request_id": None
                if row is None
                else row["internal_request_id"],
                "process": None
                if row is None
                else _identity(row["pid"], row["start_ticks"], "M4 member"),
                "worker_id": None if row is None else row["worker_id"],
            }
        )
        if loaded["m4"] is not None and row is None:
            gaps.append("m4_request_not_recorded:" + request["request_id"])
    preparation = (
        {"cleared": None, "completed_ns": None}
        if loaded["m5"] is None
        else _clear(loaded["m5"][0][0], batch_id)
    )
    return {
        "runtime": runtime,
        "upper_tier_preparation": preparation,
        "members": members,
        "read_ledger": ledger,
        "scope": scope,
        "baselines": baselines,
        "sources": {
            role: None if items is None else [ref for _, ref in items]
            for role, items in loaded.items()
        },
        "source_gaps": gaps,
    }


def build_batch_witness(
    batch_dir: Path,
    plan: dict[str, Any],
    policy: dict[str, Any],
    batch_id: str,
    source_root: Path,
    sources: dict[str, Any],
) -> dict[str, Any]:
    """Write ``witness.json`` for one captured batch from its M1-M5 sources.

    Args:
        batch_dir: ``batches/<batch_id>`` directory containing ``operation/``.
        plan: Retained sweep plan.
        policy: Retained envelope policy bound to the plan.
        batch_id: Planned envelope batch.
        source_root: Directory the source paths are relative to.
        sources: Role references as described in
            ``witness_specification_from_sources``.

    Returns:
        The validated witness as written. It records every source's relative
        path, SHA-256 and profile.

    Raises:
        NfsEnvelopeError: Any refusal of the mapping or of witness validation.
        OSError: Missing operation manifest, existing witness or unreadable
            source.
    """
    specification = witness_specification_from_sources(
        plan, batch_id, source_root, sources
    )
    return write_batch_witness(batch_dir, plan, policy, batch_id, specification)


def check_witness_sources(witness: dict[str, Any], source_root: Path) -> None:
    """Recheck that every source a witness names still has its recorded hash.

    Args:
        witness: Witness written by ``build_batch_witness``.
        source_root: Directory the recorded paths are relative to.

    Raises:
        NfsEnvelopeError: A recorded source changed, aliases or escapes.
        FileNotFoundError: A recorded source is gone.
    """
    sources = witness.get("sources")
    if not isinstance(sources, dict) or set(sources) != set(ROLE_PROFILES):
        raise NfsEnvelopeError("witness has no source inventory")
    for role, refs in sources.items():
        for ref in refs or []:
            _load(Path(source_root), ref, role)

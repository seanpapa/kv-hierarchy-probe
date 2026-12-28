# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import re
from collections import Counter
from pathlib import Path
from typing import cast

# Local
from .nfs_capacity_artifacts import (
    check_integrity,
    digest_value,
    file_digest,
    object_value,
    read_object,
)
from .nfs_capacity_capture_profile import tool_profile_recognized
from .nfs_capacity_replay import (
    campaign_groups,
    check_runtime,
    validate_bundle,
    verify_source,
)
from .nfs_capacity_store_binding import (
    PROFILE,
    prepare_store_packet,
    verify_store_binding,
)
from .nfs_sweep_capture import replay_sweep_operation
from .nfs_sweep_plan import sweep_plan_sha256


READ_ASSOCIATION_VERSION = "0.1.0-experimental"


class ReadAssociationError(ValueError):
    """Malformed, contradictory or multiply assigned read association originals."""


class _Unavailable(Exception):
    """No positive component association can be issued from available originals."""


def _selector(
    bundle: dict[str, object], group_id: str, operation_id: str
) -> tuple[dict[str, object], dict[str, object], list[dict[str, str]]]:
    """Expand a whole planned retrieve operation, with no caller row filtering."""
    if not re.fullmatch(r"op-[0-9]{4}", operation_id):
        raise ReadAssociationError("invalid operation selector")
    matches = [g for g in campaign_groups(bundle["plan"]) if g["group_id"] == group_id]
    if len(matches) != 1:
        raise ReadAssociationError("unplanned group")
    group = matches[0]
    index = int(operation_id[3:])
    if index >= len(group["operations"]):
        raise ReadAssociationError("unplanned operation")
    selected = group["operations"][index]
    plan = object_value(bundle["plan"], "plan")
    if selected["kind"] == "capacity_retrieve":
        for point_index, point in enumerate(plan["capacity_points"]):
            if point["point_id"] == selected["point_id"]:
                entry_index = point["entry_ids"].index(selected["entry_id"])
                return (
                    group,
                    selected,
                    [
                        {
                            "request_id": f"read-{point_index}-{entry_index}",
                            "entry_id": selected["entry_id"],
                        }
                    ],
                )
    elif selected["kind"] == "envelope":
        for batch in plan["envelope_batches"]:
            if batch["batch_id"] == selected["batch_id"]:
                return group, selected, batch["requests"]
    raise ReadAssociationError("selector is not a planned retrieve operation")


def _packet(value: object) -> dict[str, object]:
    """Refuse row selectors, assertions, unknown policy and malformed identities."""
    record = object_value(value, "read association packet")
    if set(record) != {
        "read_association_input_version",
        "role_id",
        "kind",
        "policy_binding",
        "campaign_bundle_sha256",
        "campaign_seal_sha256",
        "group_id",
        "operation_id",
    }:
        raise ReadAssociationError("unexpected read association packet fields")
    if (
        record["read_association_input_version"] != READ_ASSOCIATION_VERSION
        or record["kind"] != "operation_read_association"
        or record["policy_binding"] != "post_capture_component_only"
    ):
        raise ReadAssociationError("unsupported read component version/policy")
    for field in ("role_id", "group_id"):
        if not isinstance(record[field], str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", record[field]
        ):
            raise ReadAssociationError("invalid read component identifier")
    if not isinstance(record["operation_id"], str) or not re.fullmatch(
        r"op-[0-9]{4}", record["operation_id"]
    ):
        raise ReadAssociationError("invalid read operation identifier")
    digest_value(record["campaign_bundle_sha256"])
    if record["campaign_seal_sha256"] is not None:
        digest_value(record["campaign_seal_sha256"])
    return record


def prepare_read_packet(
    campaign: Path, group_id: str, operation_id: str
) -> dict[str, object]:
    """Bind one whole operation to campaign bytes without granting a verdict.

    Args:
        campaign: Immutable extracted local campaign with optional external seal.
        group_id: Exact planned group ID.
        operation_id: Canonical op-NNNN retrieve/batch selector, never a row filter.

    Returns:
        The strict packet described in read-association/README.md. All requests
        are derived from the sealed plan later, rather than chosen by the caller.

    Raises:
        ReadAssociationError: Input or selection is malformed/contradictory.
        OSError: Required campaign originals are unavailable/unreadable.
    """
    try:
        bundle = read_object(campaign / "bundle.json")
        validate_bundle(bundle)
        _selector(bundle, group_id, operation_id)
        return _packet(
            {
                "read_association_input_version": READ_ASSOCIATION_VERSION,
                "role_id": "read-" + group_id + "-" + operation_id,
                "kind": "operation_read_association",
                "policy_binding": "post_capture_component_only",
                "campaign_bundle_sha256": file_digest(campaign / "bundle.json"),
                "campaign_seal_sha256": file_digest(campaign / "seal.json")
                if (campaign / "seal.json").exists()
                else None,
                "group_id": group_id,
                "operation_id": operation_id,
            }
        )
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise ReadAssociationError(
            "invalid read component preparation: " + str(exc)
        ) from exc


def _integer(value: object) -> int:
    """Require a nonnegative, nonboolean original integer."""
    if type(value) is not int or value < 0:
        raise ReadAssociationError("invalid original integer")
    return value


def _interval(value: object) -> tuple[int, int]:
    """Require an ordered, nonempty original monotonic interval."""
    if not isinstance(value, list) or len(value) != 2:
        raise ReadAssociationError("invalid original interval")
    start, end = map(_integer, value)
    if start >= end:
        raise ReadAssociationError("backwards/empty original interval")
    return start, end


def _actor(group: Path) -> tuple[int, int]:
    """Read the retained session actor, without consulting live proc."""
    text = (group / "session-ready-stat.bin").read_text()
    pid = int(text[: text.index("(")])
    ticks = int(text[text.rindex(")") + 1 :].split()[19])
    if pid <= 0 or ticks < 0:
        raise ReadAssociationError("invalid retained actor")
    return pid, ticks


def _buffer(group: Path, call_path: Path) -> Path:
    """Derive the reviewed IO wrapper's local buffer member from its call ID."""
    if not re.fullmatch(r"call-[0-9]{4}\.json", call_path.name):
        raise ReadAssociationError("noncanonical call member")
    return group / "io" / ("buffer-" + call_path.stem[5:] + ".bin")


def _loads(
    group: Path, phase: str, pid: int, active: tuple[int, int], planned_phases: set[str]
) -> list[tuple[Path, dict[str, object], bytes]]:
    """Validate the entire phase load population before any content-based join."""
    result = []
    names: set[str] = set()
    for path in sorted((group / "proof").glob("*.json")):
        meta = read_object(path)
        if meta["phase"] not in planned_phases:
            raise ReadAssociationError("unplanned copy phase")
        if meta["phase"] != phase:
            continue
        if meta["stage"] not in ("load-cpu", "load-gpu"):
            raise ReadAssociationError("unexpected copy stage in retrieve phase")
        name = meta["path"]
        if (
            not isinstance(name, str)
            or not name
            or Path(name).name != name
            or name in names
        ):
            raise ReadAssociationError("aliased/duplicated load blob")
        names.add(name)
        shape = meta["shape"]
        if (
            not isinstance(shape, list)
            or any(type(n) is not int for n in shape)
            or shape != [2, 1, 32, 64]
            or _integer(meta["pid"]) != pid
            or type(meta["start"]) is not int
            or meta["start"] != 0
            or type(meta["end"]) is not int
            or meta["end"] != 32
            or meta["reference_copy_control"] is not True
        ):
            raise ReadAssociationError("load shape/range/actor/profile mismatch")
        start, end = _interval(meta["capture_interval_ns"])
        if not active[0] <= start < end <= active[1]:
            raise ReadAssociationError("load copy escapes active interval")
        blob = group / "proof" / name
        if blob.stat().st_size != 8192 or file_digest(blob) != digest_value(
            meta["sha256"]
        ):
            raise ReadAssociationError("load blob size/hash mismatch")
        result.append((path, meta, blob.read_bytes()))
    return result


def _read_row(
    group: Path,
    row: dict[str, object],
    call_path: Path,
    call: dict[str, object],
    stored: dict[str, object],
    store_data: bytes,
    request: dict[str, object],
    pid: int,
    active: tuple[int, int],
) -> bytes:
    """Check one key/path/actor/interval and actual read buffer against its store."""
    if (
        call["path"] != stored["path"]
        or _integer(call["pid"]) != pid
        or call["use_odirect"] is not True
    ):
        raise ReadAssociationError("read path/actor/direct-IO mismatch")
    if call["outcome"] not in ("returned", "raised", "incomplete"):
        raise ReadAssociationError("unsupported read outcome")
    if call["outcome"] != "returned":
        raise _Unavailable("read_invocation_not_returned")
    start, end = _integer(call["started_ns"]), _integer(call["ended_ns"])
    submitted, completed = (
        _integer(request["submitted_ns"]),
        _integer(request["completed_ns"]),
    )
    if not active[0] <= submitted <= start < end <= completed <= active[1]:
        raise ReadAssociationError("read escapes selected request/active interval")
    data_path = _buffer(group, call_path)
    if (
        type(call["requested_bytes"]) is not int
        or call["requested_bytes"] != 8192
        or data_path.stat().st_size != 8192
        or file_digest(data_path) != digest_value(call["buffer_sha256"])
    ):
        raise ReadAssociationError("read buffer size/hash mismatch")
    data = data_path.read_bytes()
    if data != store_data:
        raise ReadAssociationError("read bytes differ from preceding store")
    row["read"] = {
        "member": call_path.name,
        "key": call["key"],
        "path": call["path"],
        "buffer_sha256": call["buffer_sha256"],
        "retained_buffer_bytes": len(data),
        "interval_ns": [start, end],
        "observed_read_request_id": None,
        "join_basis": "plan_entry_prior_store_key_path_content_and_time",
    }
    return data


def verify_read_associations(campaign: Path, packet: object) -> dict[str, object]:
    """Verify all planned requests of one operation using retained originals.

    Args:
        campaign: Immutable extracted campaign; outputs must be stored elsewhere.
        packet: Strict operation packet from prepare_read_packet, with no row filters.

    Returns:
        Operation status MATCHED only when every planned row has a unique matched
        chain; otherwise UNPROVEN with every known planned row preserved. Per-row
        matches never grant source/serving/Gate credit. Actual syscall completion,
        scope, baseline and hardware-counter request attribution remain unavailable.
        No retained code, measured remote path, live proc or hardware is executed.

    Raises:
        ReadAssociationError: Malformed/contradictory originals or foreign/extra reads.
        OSError: Existing files are unreadable. Missing evidence yields UNPROVEN,
            except a lost sealed member is a hard integrity contradiction.
    """
    result: dict[str, object] = {
        "read_association_component_version": READ_ASSOCIATION_VERSION,
        "component_status": "UNPROVEN",
        "reasons": [],
        "population_known": False,
        "rows": [],
        "source_credit": "unavailable",
        "serving_verification": "not_assessed",
        "gate1": "not_assessed",
        "gate4": "not_assessed",
        "gate5": "not_assessed",
        "numeric_claims": "suppressed",
        "completed_io_bytes": None,
        "observed_fd_offset": None,
        "range_basis": "unavailable",
        "chunk_hash_recomputed": False,
        "scope_qualification": "unavailable",
        "baseline_qualification": "unavailable",
        "counter_credit_granularity": "operation_or_batch_only",
        "policy_binding": "post_capture_component_only",
    }
    try:
        record = _packet(packet)
        if campaign.is_symlink():
            raise ReadAssociationError("aliased campaign root")
        root = campaign.resolve(strict=True)
        if file_digest(root / "bundle.json") != record["campaign_bundle_sha256"]:
            raise ReadAssociationError("packet bundle binding mismatch")
        bundle = read_object(root / "bundle.json")
        validate_bundle(bundle)
        specification, selected, requests = _selector(
            bundle, str(record["group_id"]), str(record["operation_id"])
        )
        rows = [
            {
                **r,
                "component_status": "UNPROVEN",
                "reasons": [],
                "source_credit": "unavailable",
            }
            for r in requests
        ]
        result.update(
            population_known=True,
            rows=rows,
            planned_request_count=len(rows),
            selection={
                "group_id": record["group_id"],
                "operation_id": record["operation_id"],
                **selected,
            },
        )
        if (
            check_integrity(root, cast(str | None, record["campaign_seal_sha256"]))[
                "status"
            ]
            != "checked"
        ):
            raise _Unavailable("sealed_campaign_unavailable")
        verify_source(root, bundle)
        sources = bundle["family"]["producer_sources"]
        if not tool_profile_recognized(sources, PROFILE):
            raise _Unavailable("unsupported_capture_source_profile")
        plan = object_value(bundle["plan"], "plan")
        group = root / "groups" / str(record["group_id"])
        phase = str(record["operation_id"])
        if read_object(group / "group-binding.json") != {
            "group": specification,
            "plan_sha256": sweep_plan_sha256(plan),
            "configuration_family_sha256": plan["configuration_family_sha256"],
        }:
            raise ReadAssociationError("group binding differs from campaign")
        check_runtime(
            read_object(group / "actual-runtime.json"),
            plan["upper_tier_capacity_bytes"],
        )
        pid, ticks = _actor(group)
        directory = group / phase
        if not (directory / "manifest.json").exists():
            raise _Unavailable("raw_manifest_missing")
        observed = replay_sweep_operation(directory)
        if (
            observed["selection"] != selected
            or observed["plan_sha256"] != sweep_plan_sha256(plan)
            or read_object(directory / "family.json") != bundle["family"]
            or read_object(directory / "manifest.json")["observer"]["pid"] != pid
        ):
            raise ReadAssociationError("raw operation differs from campaign/actor")
        if observed["status"] != "observed":
            raise _Unavailable("selected_raw_retrieve_incomplete")
        window = next(w for w in observed["windows"] if w["request_id"] == "operation")
        if window["clock_domain"] != plan["clock_domain"]:
            raise ReadAssociationError("retrieve clock differs from plan")
        active = _interval(window["operation_interval_ns"])
        timing = observed["timing"]["requests"]
        if [{k: r[k] for k in ("request_id", "entry_id")} for r in timing] != requests:
            raise ReadAssociationError("raw timing population differs from plan")
        result["actor"] = {
            "pid": pid,
            "start_ticks": ticks,
            "clock_domain": plan["clock_domain"],
        }
        calls = [
            (p, read_object(p)) for p in sorted((group / "io").glob("call-*.json"))
        ]
        phases = {f"op-{i:04d}" for i in range(len(specification["operations"]))}
        if any(
            c["phase"] not in phases or c["operation"] not in ("read", "write")
            for _, c in calls
        ):
            raise ReadAssociationError("unplanned IO phase/operation")
        stores = {}
        for entry in dict.fromkeys(r["entry_id"] for r in requests):
            preceding = [
                f"op-{i:04d}"
                for i, s in enumerate(specification["operations"])
                if i < int(phase[3:])
                and s.get("entry_id") == entry
                and s["kind"] in ("capacity_store", "envelope_prime")
            ]
            if len(preceding) != 1:
                raise ReadAssociationError("ambiguous preceding store membership")
            store_phase = preceding[0]
            stored = verify_store_binding(
                root, prepare_store_packet(root, str(record["group_id"]), store_phase)
            )
            if stored["component_status"] != "MATCHED":
                raise _Unavailable("preceding_store_binding_unavailable:" + entry)
            ready = read_object(group / (store_phase + "-ready.json"))
            if _integer(ready["ended_ns"]) >= active[0]:
                raise ReadAssociationError("store readiness overlaps retrieve")
            write_path = next(
                p
                for p, c in calls
                if c["phase"] == store_phase and c["operation"] == "write"
            )
            stores[entry] = (
                stored["association"],
                _buffer(group, write_path).read_bytes(),
                store_phase,
            )
        keys = {s[0]["key"]: entry for entry, s in stores.items()}
        result["range_basis"] = "recognized_source_profile"
        if len(keys) != len(stores):
            raise ReadAssociationError("ambiguous store key population")
        reads = [
            (p, c) for p, c in calls if c["phase"] == phase and c["operation"] == "read"
        ]
        by_entry = {}
        for path, call in reads:
            key = call["key"]
            if not isinstance(key, str) or key not in keys or keys[key] in by_entry:
                raise ReadAssociationError("foreign/duplicate read in operation")
            by_entry[keys[key]] = (path, call)
        loads = _loads(group, phase, pid, active, phases)
        if any(blob not in [s[1] for s in stores.values()] for _, _, blob in loads):
            raise ReadAssociationError("load content differs from planned stores")
        result["observed_read_calls"] = len(reads)
        result["retained_load_samples"] = len(loads)
        content_counts = Counter(
            c.get("buffer_sha256") for _, c in reads if c["outcome"] == "returned"
        )
        assigned: set[str] = set()
        for row, request in zip(rows, timing, strict=True):
            entry = row["entry_id"]
            association, data, store_phase = stores[entry]
            row["store_operation_id"] = store_phase
            if entry not in by_entry:
                row["reasons"] = ["backend_read_missing"]
                continue
            call_path, call = by_entry[entry]
            try:
                actual = _read_row(
                    group, row, call_path, call, association, data, request, pid, active
                )
                matching = [
                    (p, m, b)
                    for p, m, b in loads
                    if m["sha256"] == call["buffer_sha256"]
                ]
                if content_counts[call["buffer_sha256"]] != 1 or len(matching) > 2:
                    raise _Unavailable("load_copy_join_ambiguous")
                if len(matching) < 2:
                    raise _Unavailable("load_copy_pair_missing")
                matching.sort(
                    key=lambda item: 0 if item[1]["stage"] == "load-cpu" else 1
                )
                if [m["stage"] for _, m, _ in matching] != ["load-cpu", "load-gpu"]:
                    raise ReadAssociationError("invalid load stage pair")
                end = call["ended_ns"]
                for path, meta, blob in matching:
                    start, stop = _interval(meta["capture_interval_ns"])
                    if (
                        path.name in assigned
                        or blob != actual
                        or not end <= start < stop <= request["completed_ns"]
                    ):
                        raise ReadAssociationError(
                            "copy reuse/content/ordering contradiction"
                        )
                    assigned.add(path.name)
                    end = stop
                row.update(
                    component_status="MATCHED",
                    copy_members=[p.name for p, _, _ in matching],
                )
            except (_Unavailable, FileNotFoundError) as exc:
                row["reasons"] = [str(exc)]
        if all(r["component_status"] == "MATCHED" for r in rows):
            if len(assigned) != len(loads):
                raise ReadAssociationError("unassigned extra load copies")
            result["component_status"] = "MATCHED"
        else:
            result["reasons"] = ["planned_read_associations_incomplete"]
        result["unassigned_load_members"] = [
            p.name for p, _, _ in loads if p.name not in assigned
        ]
    except (_Unavailable, FileNotFoundError) as exc:
        result["reasons"] = [str(exc)]
        for row in result["rows"]:
            if not row["reasons"]:
                row["reasons"] = [str(exc)]
    except ReadAssociationError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, StopIteration) as exc:
        raise ReadAssociationError(
            "contradictory read association originals: " + str(exc)
        ) from exc
    return result

# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import re
from pathlib import Path, PurePosixPath
from typing import cast

# Local
from .first_output_timing import read_first_output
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
    replay_ready,
    validate_bundle,
    verify_source,
)
from .nfs_qualification import recognized_layout
from .nfs_sweep_capture import replay_sweep_operation
from .nfs_sweep_plan import sweep_plan_sha256
from .nfs_write_observation import replay_write_window


COMPONENT_VERSION = "0.1.0-experimental"


PROFILE = {
    "sweep_io.py": "58275741dc15389f952c03ae96b4a453e04c1d8f6cdab27ef21493dbc8fd54c9",
    "sweep_copy.py": "b79fd87ddc77ae8257ca26baa5551c433d90a146dbcc64c324a53c4fbada2ceb",
    "sweep_campaign.py": (
        "3e314813d9ca47c47638ac09d3dc775aec79e36032813ae921a094d00812e938"
    ),
    "tiny_session.py": (
        "9a678779124aa230752f68c0276e2aa659fe3e37d2e13100e42ee7e4cbcda194"
    ),
    "sweep_common.py": (
        "56a62e9383dc4eb96f49658cbc41510cb4f36be60fad1c48bdaccef00e295ead"
    ),
}


class StoreBindingError(ValueError):
    """A component packet or retained-original chain is contradictory/invalid."""


class _Unavailable(Exception):
    """Required evidence/profile is unavailable; no association match is issued."""


def _packet(value: object) -> dict[str, object]:
    """Validate the separate, assertion-free component input namespace."""
    record = object_value(value, "store component packet")
    if set(record) != {
        "store_binding_input_version",
        "role_id",
        "kind",
        "policy_binding",
        "campaign_bundle_sha256",
        "campaign_seal_sha256",
        "group_id",
        "operation_id",
        "entry_id",
    }:
        raise StoreBindingError("unexpected component packet fields")
    if (
        record["store_binding_input_version"] != COMPONENT_VERSION
        or record["kind"] != "source_store_binding"
        or record["policy_binding"] != "post_capture_component_only"
    ):
        raise StoreBindingError("unsupported component packet version/policy")
    for field in ("role_id", "group_id", "entry_id"):
        if not isinstance(record[field], str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", record[field]
        ):
            raise StoreBindingError("invalid component identifier: " + field)
    if not isinstance(record["operation_id"], str) or not re.fullmatch(
        r"op-[0-9]{4}", record["operation_id"]
    ):
        raise StoreBindingError("invalid operation selector")
    digest_value(record["campaign_bundle_sha256"])
    if record["campaign_seal_sha256"] is not None:
        digest_value(record["campaign_seal_sha256"])
    return record


def _selection(
    bundle: dict[str, object], group_id: str, operation_id: str
) -> tuple[dict[str, object], dict[str, object]]:
    """Select one planned single-entry store/prime without trusting caller labels."""
    groups = campaign_groups(bundle["plan"])
    selected = [g for g in groups if g["group_id"] == group_id]
    if len(selected) != 1:
        raise StoreBindingError("unplanned group")
    group = cast(dict[str, object], selected[0])
    index = int(operation_id.removeprefix("op-"))
    operations = cast(list[dict[str, object]], group["operations"])
    if index >= len(operations) or operations[index]["kind"] not in (
        "capacity_store",
        "envelope_prime",
    ):
        raise StoreBindingError("selector is not a planned single-entry store/prime")
    return group, operations[index]


def prepare_store_packet(
    campaign: Path, group_id: str, operation_id: str
) -> dict[str, object]:
    """Bind a component selector to existing campaign bytes; issue no verdict.

    Args:
        campaign: Extracted retained campaign, never a measured remote path.
        group_id: Exact planned group ID.
        operation_id: Canonical op-NNNN selector of a store or prime.

    Returns:
        Strict post-capture component packet with derived entry and file hashes.

    Raises:
        StoreBindingError: The selection or input is malformed/contradictory.
        OSError: Core campaign originals are unavailable.
    """
    if not re.fullmatch(r"op-[0-9]{4}", operation_id):
        raise StoreBindingError("invalid operation selector")
    bundle = read_object(campaign / "bundle.json")
    try:
        validate_bundle(bundle)
        _, selection = _selection(bundle, group_id, operation_id)
    except (ValueError, KeyError, TypeError) as exc:
        raise StoreBindingError("invalid campaign or selection") from exc
    return _packet(
        {
            "store_binding_input_version": COMPONENT_VERSION,
            "role_id": "store-" + group_id + "-" + operation_id,
            "kind": "source_store_binding",
            "policy_binding": "post_capture_component_only",
            "campaign_bundle_sha256": file_digest(campaign / "bundle.json"),
            "campaign_seal_sha256": file_digest(campaign / "seal.json")
            if (campaign / "seal.json").exists()
            else None,
            "group_id": group_id,
            "operation_id": operation_id,
            "entry_id": selection["entry_id"],
        }
    )


def _integer(value: object) -> int:
    """Refuse boolean/negative original identities and monotonic timestamps."""
    if type(value) is not int or value < 0:
        raise StoreBindingError("expected nonnegative original integer")
    return value


def _interval(value: object) -> tuple[int, int]:
    """Validate an original strictly positive-width monotonic interval."""
    if not isinstance(value, list) or len(value) != 2:
        raise StoreBindingError("malformed original interval")
    start, end = map(_integer, value)
    if start >= end:
        raise StoreBindingError("empty/backwards original interval")
    return start, end


def _actor(group: Path) -> dict[str, int]:
    """Read retained proc-stat PID/start identity, without consulting live proc."""
    text = (group / "session-ready-stat.bin").read_text()
    pid = int(text[: text.index("(")].strip())
    fields = text[text.rindex(")") + 1 :].split()
    start_ticks = int(fields[19])
    if pid <= 0 or start_ticks < 0:
        raise StoreBindingError("invalid retained actor identity")
    return {"pid": pid, "start_ticks": start_ticks}


def _active(
    group: Path,
    phase: str,
    selected: dict[str, object],
    bundle: dict[str, object],
    pid: int,
) -> tuple[int, int]:
    """Recheck plan/input/clock/timing and obtain the selected active bracket."""
    directory = group / phase
    plan = object_value(bundle["plan"], "plan")
    if selected["kind"] == "capacity_store":
        manifest = read_object(directory / "manifest.json")
        if object_value(manifest["observer"], "observer")["pid"] != pid:
            raise StoreBindingError("raw observer differs from store actor")
        observed = replay_sweep_operation(directory)
        if (
            observed["selection"] != selected
            or observed["plan_sha256"] != sweep_plan_sha256(plan)
            or read_object(directory / "family.json") != bundle["family"]
        ):
            raise StoreBindingError("operation plan/family differs from the campaign")
        if observed["status"] != "observed":
            raise _Unavailable("selected_raw_store_incomplete")
        requests = observed["timing"]["requests"]
        if len(requests) != 1 or requests[0]["entry_id"] != selected["entry_id"]:
            raise StoreBindingError("store is not the selected single-entry request")
        window = next(w for w in observed["windows"] if w["request_id"] == "operation")
        started, completed = requests[0]["submitted_ns"], requests[0]["completed_ns"]
    else:
        prime = read_object(directory / "prime.json")
        if (
            prime.get("selection") != selected
            or prime.get("plan_sha256") != sweep_plan_sha256(plan)
            or prime.get("configuration_family_sha256")
            != plan["configuration_family_sha256"]
        ):
            raise StoreBindingError("prime binding differs from the campaign")
        window = replay_write_window(directory, prime["window"])
        timing = read_first_output(directory / "timing.json")
        if window["status"] != "observed" or timing["status"] != "observed":
            raise _Unavailable("selected_raw_prime_incomplete")
        entry = next(
            e
            for e in cast(list[dict[str, object]], plan["entries"])
            if e["entry_id"] == selected["entry_id"]
        )
        if timing["input_sha256"] != entry["prompt_sha256"]:
            raise StoreBindingError("prime input differs from selected entry")
        started, completed = timing["submitted_ns"], timing["completed_ns"]
    if window["clock_domain"] != plan["clock_domain"]:
        raise StoreBindingError("store window clock differs from the plan")
    start, end = _interval(window["operation_interval_ns"])
    if not start <= _integer(started) < _integer(completed) <= end:
        raise StoreBindingError("request timing escapes the selected active interval")
    return start, end


def _population(
    group: Path, specification: dict[str, object], pid: int
) -> dict[str, dict[str, object]]:
    """Establish complete, unique retained store submission membership."""
    expected = {
        f"op-{i:04d}": s["entry_id"]
        for i, s in enumerate(
            cast(list[dict[str, object]], specification["operations"])
        )
        if s["kind"] in ("capacity_store", "envelope_prime")
    }
    phases: dict[str, dict[str, object]] = {}
    keys: set[str] = set()
    filenames: set[str] = set()
    indices: set[int] = set()
    for path in sorted((group / "io").glob("submit-*.json")):
        row = read_object(path)
        phase, key = row["phase"], row["key"]
        index = _integer(row["index"])
        if (
            path.name != f"submit-{index:04d}.json"
            or index in indices
            or phase not in expected
            or phase in phases
        ):
            raise StoreBindingError("duplicate/unplanned store submission")
        if (
            _integer(row["pid"]) != pid
            or not isinstance(key, str)
            or not key
            or key in keys
        ):
            raise StoreBindingError("ambiguous store key or actor")
        phases[str(phase)] = row
        filename = key.replace("/", "-") + ".pt"
        if filename in filenames or PurePosixPath(filename).name != filename:
            raise StoreBindingError("ambiguous/invalid normalized store filename")
        filenames.add(filename)
        keys.add(key)
        indices.add(index)
    if set(phases) != set(expected):
        raise _Unavailable("planned_store_submission_missing")
    return phases


def _copies(
    group: Path, phase: str, pid: int, active: tuple[int, int], data: bytes
) -> list[dict[str, object]]:
    """Match exactly two distinct, ordered store copy originals to real buffer bytes."""
    samples = [(p, read_object(p)) for p in sorted((group / "proof").glob("*.json"))]
    samples = [(p, m) for p, m in samples if m.get("phase") == phase]
    if len(samples) < 2:
        raise _Unavailable("store_copy_pair_missing")
    if len(samples) != 2 or {m["stage"] for _, m in samples} != {
        "store-gpu",
        "store-cpu",
    }:
        raise StoreBindingError("ambiguous store copy pair")
    samples.sort(key=lambda item: 0 if item[1]["stage"] == "store-gpu" else 1)
    records = []
    blob_names: set[str] = set()
    prior_end = active[0]
    for path, meta in samples:
        name = meta["path"]
        if not isinstance(name, str) or Path(name).name != name or name in blob_names:
            raise StoreBindingError("copy original alias/duplicate")
        blob_names.add(name)
        blob = group / "proof" / name
        shape = meta["shape"]
        if (
            not isinstance(shape, list)
            or any(type(n) is not int for n in shape)
            or shape != [2, 1, 32, 64]
        ):
            raise StoreBindingError("copy shape contradicts the narrow BF16 profile")
        if (
            _integer(meta["pid"]) != pid
            or meta["reference_copy_control"] is not True
            or meta["start"] != 0
            or type(meta["start"]) is not int
            or meta["end"] != 32
            or type(meta["end"]) is not int
        ):
            raise StoreBindingError("copy actor/range/control mismatch")
        start, end = _interval(meta["capture_interval_ns"])
        if not prior_end <= start < end <= active[1]:
            raise StoreBindingError(
                "copy samples overlap or escape the active interval"
            )
        prior_end = end
        if (
            file_digest(blob) != digest_value(meta["sha256"])
            or blob.read_bytes() != data
        ):
            raise StoreBindingError("copy bytes differ from the retained write buffer")
        records.append(
            {
                "metadata": path.name,
                "blob": name,
                "stage": meta["stage"],
                "sha256": meta["sha256"],
            }
        )
    return records


def _store_paths(
    group: Path, submissions: dict[str, dict[str, object]], tier: PurePosixPath
) -> dict[str, tuple[Path, dict[str, object]]]:
    """Refuse repeated/unplanned write paths across the complete store population."""
    writes: dict[str, tuple[Path, dict[str, object]]] = {}
    paths: set[str] = set()
    for path in sorted((group / "io").glob("call-*.json")):
        call = read_object(path)
        if call["operation"] != "write":
            continue
        phase = call["phase"]
        if phase not in submissions or phase in writes:
            raise StoreBindingError("duplicated/unplanned write invocation")
        predicted = str(
            tier / (str(submissions[phase]["key"]).replace("/", "-") + ".pt")
        )
        if call["path"] != predicted or predicted in paths:
            raise StoreBindingError("write path differs from unique store membership")
        paths.add(predicted)
        writes[phase] = (path, call)
    if set(writes) != set(submissions):
        raise _Unavailable("planned_store_write_missing")
    return writes


def verify_store_binding(campaign: Path, packet: object) -> dict[str, object]:
    """Verify one store association under the restricted retained-source profile.

    Args:
        campaign: Immutable extracted campaign, with its external seal copied in.
        packet: Strict component selector/hash packet from prepare_store_packet.

    Returns:
        MATCHED association facts or UNPROVEN with missing/profile reasons. Every
        result keeps source credit unavailable, IO completion unknown and all
        Gate/serving verdicts unassessed. No retained code, live path or hardware
        is executed/accessed; matching does not authenticate producer execution.

    Raises:
        StoreBindingError: Packet, binding or retained originals contradict.
        OSError: Existing files are unreadable; missing files instead give UNPROVEN.
    """
    result: dict[str, object] = {
        "store_binding_component_version": COMPONENT_VERSION,
        "component_status": "UNPROVEN",
        "reasons": [],
        "source_credit": "unavailable",
        "serving_verification": "not_assessed",
        "gate1": "not_assessed",
        "gate4": "not_assessed",
        "gate5": "not_assessed",
        "numeric_claims": "suppressed",
        "policy_binding": "post_capture_component_only",
        "completed_io_bytes": None,
        "scope_qualification": "unavailable",
        "baseline_qualification": "unavailable",
    }
    try:
        record = _packet(packet)
        root = campaign.resolve(strict=True)
        if campaign.is_symlink():
            raise StoreBindingError("campaign root is aliased")
        if file_digest(root / "bundle.json") != record["campaign_bundle_sha256"]:
            raise StoreBindingError("packet bundle binding mismatch")
        integrity = check_integrity(
            root, cast(str | None, record["campaign_seal_sha256"])
        )
        if integrity["status"] != "checked":
            raise _Unavailable("sealed_campaign_unavailable")
        bundle = read_object(root / "bundle.json")
        validate_bundle(bundle)
        verify_source(root, bundle)
        group_spec, selected = _selection(
            bundle, str(record["group_id"]), str(record["operation_id"])
        )
        if selected["entry_id"] != record["entry_id"]:
            raise StoreBindingError("packet entry differs from planned selection")
        family = object_value(bundle["family"], "family")
        sources = object_value(family["producer_sources"], "producer sources")
        if not tool_profile_recognized(sources, PROFILE):
            raise _Unavailable("unsupported_capture_source_profile")
        group = root / "groups" / str(record["group_id"])
        plan = object_value(bundle["plan"], "plan")
        if read_object(group / "group-binding.json") != {
            "group": group_spec,
            "plan_sha256": sweep_plan_sha256(plan),
            "configuration_family_sha256": plan["configuration_family_sha256"],
        }:
            raise StoreBindingError("group binding contradicts the campaign")
        runtime = read_object(group / "actual-runtime.json")
        check_runtime(runtime, cast(int, plan["upper_tier_capacity_bytes"]))
        backend = group / "io/disk-backend.source"
        if (
            file_digest(backend)
            != read_object(group / "io/disk-backend.source.json")["sha256"]
        ):
            raise StoreBindingError("loaded backend source hash mismatch")
        if not recognized_layout(backend.read_bytes()):
            raise _Unavailable("unsupported_backend_layout")
        actor = _actor(group)
        phase = str(record["operation_id"])
        active = _active(group, phase, selected, bundle, actor["pid"])
        submissions = _population(group, group_spec, actor["pid"])
        ready = read_object(group / (phase + "-ready.json"))
        if not isinstance(ready["submissions"], list) or not isinstance(
            ready["completions"], list
        ):
            raise StoreBindingError("malformed ready population")
        if not ready["submissions"] or not ready["completions"] or ready["errors"]:
            raise _Unavailable("store_callback_incomplete")
        if len(ready["submissions"]) != 1 or len(ready["completions"]) != 1:
            raise StoreBindingError("duplicated store callback/submission")
        submission = submissions[phase]
        completion = object_value(ready["completions"][0], "completion")
        if (
            submission != ready["submissions"][0]
            or completion["submission"] != submission
            or completion["callback_key"] != submission["key"]
        ):
            raise StoreBindingError("ready callback/submission association mismatch")
        if _integer(completion["pid"]) != actor["pid"]:
            raise StoreBindingError("callback actor differs from retained process")
        call_path, call = _store_paths(
            group, submissions, PurePosixPath(str(runtime["local_disk"]))
        )[phase]
        if call["outcome"] != "returned":
            raise _Unavailable("write_invocation_not_returned")
        replay_ready(group, phase)
        if (
            _integer(call["pid"]) != actor["pid"]
            or call["key"] is not None
            or call["use_odirect"] is not True
        ):
            raise StoreBindingError(
                "write actor/key/direct-IO contradicts capture profile"
            )
        start, end = _integer(call["started_ns"]), _integer(call["ended_ns"])
        submitted = _integer(submission["submitted_ns"])
        completed = _integer(completion["observed_ns"])
        ready_start, ready_end = (
            _integer(ready["started_ns"]),
            _integer(ready["ended_ns"]),
        )
        if (
            not active[0]
            <= submitted
            <= start
            < end
            <= completed
            <= ready_end
            <= active[1]
            or not active[0] <= ready_start < ready_end
        ):
            raise StoreBindingError(
                "write/callback/ready interval escapes the active store"
            )
        tier = PurePosixPath(str(runtime["local_disk"]))
        tier_root = PurePosixPath(str(read_object(root / "tier-root.json")["path"]))
        mount = PurePosixPath(
            str(object_value(bundle["launch"], "launch")["mountpoint"])
        )
        if (
            not tier.is_absolute()
            or ".." in tier.parts
            or tier != tier_root / str(record["group_id"])
            or tier_root.parent != mount
            or not tier_root.name.startswith("kvprobe-sweep-")
        ):
            raise StoreBindingError("group tier differs from the fresh campaign tier")
        predicted = str(tier / (str(submission["key"]).replace("/", "-") + ".pt"))
        if call["path"] != predicted:
            raise StoreBindingError(
                "write path differs from the recognized key filename"
            )
        data_path = (
            group / "io" / ("buffer-" + call_path.stem.removeprefix("call-") + ".bin")
        )
        if (
            _integer(call["requested_bytes"]) != 8192
            or data_path.stat().st_size != 8192
            or file_digest(data_path) != digest_value(call["buffer_sha256"])
        ):
            raise StoreBindingError(
                "retained write bytes/shape/hash contradict the profile"
            )
        pair = _copies(
            group, phase, actor["pid"], (active[0], start), data_path.read_bytes()
        )
        result.update(
            {
                "component_status": "MATCHED",
                "role_id": record["role_id"],
                "selection": {
                    "group_id": record["group_id"],
                    "operation_id": phase,
                    **selected,
                },
                "actor": {**actor, "clock_domain": plan["clock_domain"]},
                "association": {
                    "key": submission["key"],
                    "path": call["path"],
                    "write_key_basis": "submission_and_recognized_filename_profile",
                    "observed_write_key": None,
                    "chunk_hash_recomputed": False,
                    "retained_buffer_bytes": len(data_path.read_bytes()),
                    "buffer_sha256": call["buffer_sha256"],
                    "copy_pair": pair,
                },
                "range": {
                    "basis": "recognized_source_profile",
                    "offset": 0,
                    "length": 8192,
                    "observed_fd_offset": None,
                },
                "capture_profile": "tiny_reference_store_v1",
            }
        )
    except (_Unavailable, FileNotFoundError) as exc:
        result["reasons"] = [str(exc)]
    except StoreBindingError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, StopIteration) as exc:
        raise StoreBindingError(
            "contradictory store component originals: " + str(exc)
        ) from exc
    return result

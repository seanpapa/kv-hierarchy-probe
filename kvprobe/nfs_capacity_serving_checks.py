# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import os
from dataclasses import dataclass
from pathlib import Path

# Local
from .first_output_timing import read_first_output
from .nfs_capacity_artifacts import object_value, read_object
from .nfs_capacity_collector import assess_collection, source_identity
from .nfs_capacity_policy import CapacityError, Selection
from .nfs_capacity_scope_capture import binding_from_original, recipe_from_original
from .nfs_capacity_serving_contract import (
    VERSION,
    canonical_sha,
    exact,
    integer,
    interval,
    load_reference,
    process_identity,
    snapshot_digest,
)
from .nfs_observation import parse_mountinfo

#: Snapshot path of the first-output timing producer.
TIMING_SOURCE = "kvprobe/first_output_timing.py"


class ServingGap(Exception):
    """Required evidence is genuinely absent or collection did not complete."""


@dataclass(frozen=True)
class Operation:
    """Validated campaign/selection/raw operation context, not a success declaration."""

    campaign: Path
    group: Path
    group_id: str
    bundle: dict[str, object]
    selection: Selection
    replay: dict[str, object]
    actor: dict[str, int]


def required(
    value: object, directory: Path, role: str
) -> tuple[Path, dict[str, object]]:
    """Read an original reference, distinguishing a gap from corrupt existing data.

    Args:
        value: Null or hash-bound JSON reference.
        directory: Sidecar owner directory.
        role: Gap diagnostic label.
    Returns:
        Path and strict decoded object.
    Raises:
        ServingGap: Reference/original unavailable.
        ValueError: Hash/path/JSON syntax conflict.
        OSError: Existing original unreadable.
    """
    original = load_reference(value, directory)
    if original is None:
        raise ServingGap(role + "_missing")
    return original


def gpu_scope(context: Operation) -> None:
    """Check the candidate actor on its selected GPU from before/after originals.

    Args:
        context: Raw operation context.
    Raises:
        ServingGap: GPU inventory missing, failed, shared or actor absent.
        ValueError: Explicit command/device identity conflict.
    """
    uuid = context.bundle["launch"]["gpu_uuid"]
    command = [
        "nvidia-smi",
        "--query-compute-apps=pid,gpu_uuid",
        "--format=csv,noheader",
    ]
    for phase in ("before", "after"):
        path = context.group / (
            context.selection.operation_id + "-" + phase + "-gpu.json"
        )
        if not path.exists():
            raise ServingGap("gpu_inventory_missing")
        raw = exact(
            read_object(path),
            {"command", "returncode", "stdout", "stderr"},
            "GPU inventory",
        )
        if raw["command"] != command:
            raise CapacityError("GPU inventory command differs")
        if type(raw["returncode"]) is not int or raw["returncode"] != 0:
            raise ServingGap("gpu_inventory_failed")
        if not isinstance(raw["stdout"], str) or not isinstance(raw["stderr"], str):
            raise CapacityError("invalid GPU inventory output")
        selected = []
        for line in raw["stdout"].splitlines():
            if not line.strip():
                continue
            fields = [field.strip() for field in line.split(",")]
            if len(fields) != 2:
                raise CapacityError("malformed GPU process row")
            if fields[1] == uuid:
                selected.append(int(fields[0]))
        if selected != [context.actor["pid"]]:
            raise ServingGap("selected_gpu_scope_not_exclusive_actor")


def verify_scope(
    path: Path, raw: dict[str, object], policy: dict[str, object], context: Operation
) -> None:
    """Reparse M1 original scans and bind root registration to the whole epoch.

    Args:
        path: Scope wrapper's canonical local path.
        raw: Wrapper containing raw registration/recipe and before/after references.
        policy: Predeclared controlled-root policy, already source/hash checked.
        context: Candidate raw capture identity and epoch.
    Raises:
        ServingGap: Incomplete/foreign/shared/unknown collection or short quiets.
        ValueError: Clock/source/registration/mount/capture identity conflicts.
        OSError: Existing source originals unreadable.
    Notes:
        This is bounded reference qualification under the explicit no-unrecorded-
        privileged-change producer assumption, not continuous security monitoring
        or cryptographic execution authentication. M1 saved findings are not read.
    """
    exact(
        raw,
        {
            "g4_scope_capture_version",
            "binding",
            "recipe",
            "declared_ns",
            "source_sha256",
            "before",
            "after",
        },
        "scope witness",
    )
    if (
        raw["g4_scope_capture_version"] != VERSION
        or raw["source_sha256"] != policy["capture_sources"]["scope_capture.py"]
    ):
        raise ServingGap("unsupported_scope_capture_profile")
    binding = binding_from_original(raw["binding"])
    recipe = recipe_from_original(raw["recipe"])
    expected_actor = {
        "pid": context.actor["pid"],
        "uid": context.actor["uid"],
        "start_ticks": context.actor["start_ticks"],
    }
    window = next(
        w for w in context.replay["windows"] if w["request_id"] == "operation"
    )
    if (
        binding.bundle_sha256 != context.selection.bundle_sha256
        or binding.group_id != context.group_id
        or binding.operation_id != context.selection.operation_id
        or binding.actor != expected_actor
        or {"boot_id": binding.boot_id, "time_namespace": binding.time_namespace}
        != window["clock_domain"]
        or binding.target.label != window["mount_namespace"]
    ):
        raise CapacityError("scope registration differs from actual request")
    if (
        binding.owner == binding.actor
        or len(binding.allowed) != 2
        or {row["pid"] for row in binding.allowed}
        != {binding.owner["pid"], binding.actor["pid"]}
    ):
        raise ServingGap("scope_allowlist_not_controlled_owner_and_actor")
    before_path, before = required(raw["before"], path.parent, "scope_before")
    after_path, after = required(raw["after"], path.parent, "scope_after")
    if before_path == after_path:
        raise CapacityError("scope before/after alias")
    mode = "synthetic" if policy["provenance"] == "synthetic" else "linux_proc"
    declared = integer(raw["declared_ns"], "scope declaration", 1)
    begin, end = interval(before["interval_ns"]), interval(after["interval_ns"])
    windows = context.replay["windows"]
    epoch = (
        min(w["capture_interval_ns"][0] for w in windows),
        max(w["capture_interval_ns"][1] for w in windows),
    )
    if (
        not policy["declared_ns"]
        <= declared
        < begin[0]
        <= begin[1]
        < epoch[0]
        < epoch[1]
        < end[0]
    ):
        raise CapacityError(
            "scope collection does not bracket full quiet/control epoch"
        )
    mounts = []
    for phase, receipt in (("before", before), ("after", after)):
        if receipt["phase"] != phase or receipt["provenance"] != mode:
            raise CapacityError("scope phase/provenance differs")
        checked = assess_collection(
            receipt, binding, recipe, source_identity(context.bundle)
        )
        if checked["collection_status"] != "complete":
            raise ServingGap(
                "scope_collection_incomplete:" + ",".join(checked["findings"])
            )
        for scan in receipt["passes"]:
            owners = [
                r for r in scan["observations"] if r["pid"] == binding.owner["pid"]
            ]
            if len(owners) != 1:
                raise CapacityError("scope owner missing or duplicated")
            mounts.append(owners[0]["mountinfo"])
    if len(set(mounts)) != 1:
        raise CapacityError("counter mountinfo changed across scope frames")
    identity = parse_mountinfo(mounts[0], context.bundle["launch"]["mountpoint"])
    if identity != window["identity"]:
        raise CapacityError("scope filesystem differs from measured counter")
    lines = [line.split() for line in mounts[0].splitlines() if line.strip()]
    targets = [row for row in lines if row[2] == identity["major_minor"]]
    if len(targets) != 1:
        raise ServingGap("shared_counter_filesystem_alias")
    target = targets[0]
    split = target.index("-")
    options = set(target[5].split(",")) | set(target[split + 3].split(","))
    if not {"proto=rdma", "nosharecache"} <= options or any(
        token.startswith(("shared:", "master:", "propagate_from:"))
        for row in lines
        for token in row[6 : row.index("-")]
    ):
        raise ServingGap("mount_scope_not_private_rdma")
    for window in (windows[0], windows[-1]):
        start, stop = interval(window["operation_interval_ns"])
        if stop - start < policy["quiet_min_ns"]:
            raise ServingGap("quiet_duration_below_predeclared_policy")
    gpu_scope(context)


def verify_baseline(
    path: Path, raw: dict[str, object], policy: dict[str, object], context: Operation
) -> bool:
    """Compare a real separately captured recompute oracle with candidate output.

    Args:
        path: Entry witness's canonical JSON path.
        raw: Recompute entry refs and identity, never a saved correctness boolean.
        policy: Predeclared source/profile policy.
        context: Actual candidate request and shared model/runtime family.
    Returns:
        True for equal completed outputs; False for a known wrong output.
    Raises:
        ServingGap: Baseline/warmup incomplete or unknown runtime/profile.
        ValueError: Model/input/family/actor/source/timing contradicts.
        OSError: Existing baseline originals unreadable.
    """
    exact(
        raw,
        {
            "g4_recompute_entry_version",
            "entry_id",
            "campaign_bundle_sha256",
            "configuration_family_sha256",
            "input_sha256",
            "runtime",
            "timing",
            "warmups",
        },
        "recompute entry",
    )
    plan = context.bundle["plan"]
    if (
        raw["g4_recompute_entry_version"] != VERSION
        or raw["entry_id"] != context.selection.entry_id
        or raw["campaign_bundle_sha256"] != context.selection.bundle_sha256
        or raw["configuration_family_sha256"] != plan["configuration_family_sha256"]
    ):
        raise CapacityError("recompute entry differs from selected family/input")
    tokens = context.bundle["inputs"][context.selection.entry_id]["prompt_token_ids"]
    if raw["input_sha256"] != canonical_sha({"prompt_token_ids": tokens}):
        raise CapacityError("recompute prompt differs")
    _, runtime = required(raw["runtime"], path.parent, "recompute_runtime")
    exact(
        runtime,
        {
            "g4_recompute_runtime_version",
            "campaign_bundle_sha256",
            "configuration_family_sha256",
            "source_sha256",
            "context",
            "model_files",
            "runtime",
            "runtime_packages",
        },
        "recompute runtime",
    )
    if (
        runtime["g4_recompute_runtime_version"] != VERSION
        or runtime["campaign_bundle_sha256"] != context.selection.bundle_sha256
        or runtime["configuration_family_sha256"] != plan["configuration_family_sha256"]
        or runtime["model_files"] != context.bundle["family"]["model_files"]
    ):
        raise CapacityError("recompute model/family differs")
    if runtime["source_sha256"] != policy["capture_sources"]["baseline_capture.py"]:
        raise ServingGap("unsupported_recompute_producer")
    actual = {
        "engine_core_client": "InprocClient",
        "prefix_caching": False,
        "kv_transfer_config": None,
        "tp": 1,
        "block_size": 16,
        "model_dtype": "torch.bfloat16",
        "kv_cache_dtype": "auto",
    }
    observed_runtime = object_value(runtime["runtime"], "recompute actual runtime")
    if set(observed_runtime) != set(actual) or any(
        type(observed_runtime[key]) is not type(value) or observed_runtime[key] != value
        for key, value in actual.items()
    ):
        raise CapacityError("recompute runtime is not cache-disabled reference")
    if runtime["runtime_packages"] != read_object(
        context.group / "runtime-packages.json"
    ):
        raise CapacityError("recompute runtime packages differ from candidate")
    actor = object_value(runtime["context"], "recompute context")
    exact(actor, {"pid", "stat", "clock_domain"}, "recompute context")
    identity = process_identity(actor["stat"])
    if identity["pid"] != actor["pid"] or actor["clock_domain"] != plan["clock_domain"]:
        raise CapacityError("recompute actor/clock conflict")
    if identity["pid"] == context.actor["pid"]:
        raise CapacityError("recompute must use a separate process")
    refs = raw["warmups"]
    if (
        not isinstance(refs, list)
        or len(refs) != context.bundle["launch"]["warmup_count"]
    ):
        raise CapacityError("recompute warmup population differs")
    previous = policy["declared_ns"]
    names = set()
    for ref in refs:
        name, original = required(ref, path.parent, "recompute_warmup")
        if name in names:
            raise CapacityError("duplicated warmup receipt")
        names.add(name)
        warmup = read_first_output(name)
        if (
            warmup["producer_sha256"] != snapshot_digest(context.bundle, TIMING_SOURCE)
            or warmup["max_tokens"] != 2
        ):
            raise CapacityError("recompute warmup source/config differs")
        if warmup["input_sha256"] != canonical_sha(
            {"prompt_token_ids": context.bundle["launch"]["warmup_token_ids"]}
        ):
            raise CapacityError("recompute warmup input differs")
        if warmup["status"] != "observed":
            raise ServingGap("recompute_warmup_incomplete")
        if not previous < warmup["submitted_ns"] < warmup["completed_ns"]:
            raise CapacityError("recompute warmup ordering differs")
        previous = warmup["completed_ns"]
    name, _ = required(raw["timing"], path.parent, "recompute_timing")
    if name in names:
        raise CapacityError("measured baseline aliases warmup")
    timing = read_first_output(name)
    if timing["producer_sha256"] != snapshot_digest(context.bundle, TIMING_SOURCE):
        raise CapacityError("recompute timing source differs")
    if (
        timing["input_sha256"] != raw["input_sha256"]
        or timing["request_id"] != "g4-recompute-" + context.selection.entry_id
        or timing["max_tokens"] != 2
    ):
        raise CapacityError("recompute timing input/config differs")
    if timing["status"] != "observed":
        raise ServingGap("recompute_request_incomplete")
    if not previous < timing["submitted_ns"] < timing["completed_ns"]:
        raise CapacityError("recompute request ordering differs")
    requests = context.replay["timing"]["requests"]
    if len(requests) != 1 or requests[0]["entry_id"] != context.selection.entry_id:
        raise CapacityError("G4 verifier requires one planned request per operation")
    return timing["events"][-1]["token_ids"] == requests[0]["events"][-1]["token_ids"]


def verify_io(
    path: Path,
    raw: dict[str, object],
    policy: dict[str, object],
    context: Operation,
    association: dict[str, object],
) -> None:
    """Check actual completed read counts/offsets, file identity and payload binding.

    Args:
        path: IO witness owner path, used only for diagnostics.
        raw: Raw instrumented read ledger; no success summary is accepted.
        policy: Known reference capture profile.
        context: Exact selected request and raw counter facts.
        association: Recomputed source/store binding and optional read association.
    Raises:
        ServingGap: Ledger/call incomplete, syscall failed or short.
        ValueError: Actor/path/buffer/range/file/counter identity contradicts.
    """
    exact(
        raw,
        {
            "g4_io_capture_version",
            "source_sha256",
            "phase",
            "context",
            "interval_ns",
            "calls",
        },
        "IO witness",
    )
    if (
        raw["g4_io_capture_version"] != VERSION
        or raw["source_sha256"] != policy["capture_sources"]["io_capture.py"]
    ):
        raise ServingGap("unsupported_io_capture_profile")
    if raw["phase"] != context.selection.operation_id:
        raise CapacityError("IO phase differs")
    actor = exact(raw["context"], {"pid", "stat", "clock_domain"}, "IO context")
    identity = process_identity(actor["stat"])
    if (
        identity["pid"] != context.actor["pid"]
        or identity["start_ticks"] != context.actor["start_ticks"]
        or actor["pid"] != identity["pid"]
        or actor["clock_domain"] != context.bundle["plan"]["clock_domain"]
    ):
        raise CapacityError("IO actor/clock differs")
    start, end = interval(raw["interval_ns"])
    windows = context.replay["windows"]
    if (
        not start
        < windows[0]["capture_interval_ns"][0]
        < windows[-1]["capture_interval_ns"][1]
        < end
    ):
        raise CapacityError("IO ledger does not cover the complete capture epoch")
    calls = raw["calls"]
    if not isinstance(calls, list):
        raise CapacityError("IO call population missing")
    if context.selection.observed_read_bytes == 0:
        if calls:
            raise ServingGap("backend_read_without_target_counter_credit")
        return
    if len(calls) != 1:
        raise ServingGap("completed_read_population_not_single_entry")
    call = object_value(calls[0], "completed read")
    call_fields = {
        "key",
        "path",
        "requested_bytes",
        "started_ns",
        "outcome",
        "error",
        "fd_flags",
        "file_before",
        "file_after",
        "offset_before",
        "completed_bytes",
        "offset_after",
        "buffer_sha256",
        "ended_ns",
    }
    if call.get("outcome") in ("raised", "incomplete"):
        minimum = {
            "key",
            "path",
            "requested_bytes",
            "started_ns",
            "outcome",
            "error",
            "ended_ns",
        }
        if not minimum <= set(call) <= call_fields:
            raise CapacityError("invalid failed read fields")
        raise ServingGap("read_syscall_incomplete")
    exact(call, call_fields, "completed read")
    if call["outcome"] != "returned" or call["error"] is not None:
        raise ServingGap("read_syscall_incomplete")
    if (
        integer(call["completed_bytes"], "completed read bytes")
        != context.selection.expected_bytes
    ):
        raise ServingGap("short_or_excess_completed_read")
    if (
        integer(call["requested_bytes"], "requested bytes")
        != context.selection.expected_bytes
        or integer(call["offset_before"], "read offset") != 0
        or integer(call["offset_after"], "read offset")
        != context.selection.expected_bytes
    ):
        raise CapacityError("read size/offset differs")
    # O_DIRECT is Linux 040000. The offline verifier can run on another OS.
    flags = integer(call["fd_flags"], "FD flags")
    if flags & 0o40000 == 0 or flags & os.O_ACCMODE != os.O_RDONLY:
        raise CapacityError("read FD is not direct read-only")
    before = exact(call["file_before"], {"device", "inode", "size"}, "file stat")
    after = exact(call["file_after"], {"device", "inode", "size"}, "file stat")
    for metadata in (before, after):
        integer(metadata["device"], "file device")
        integer(metadata["inode"], "file inode", 1)
        integer(metadata["size"], "file size")
    if (
        before != after
        or integer(before["size"], "file size") != context.selection.expected_bytes
        or integer(before["inode"], "file inode", 1) < 1
    ):
        raise CapacityError("read file changed or has wrong extent")
    dev = integer(before["device"], "file device")
    active = next(w for w in windows if w["request_id"] == "operation")
    major = ((dev >> 8) & 0xFFF) | ((dev >> 32) & 0xFFFFF000)
    minor = (dev & 0xFF) | ((dev >> 12) & 0xFFFFFF00)
    if f"{major}:{minor}" != active["identity"]["major_minor"]:
        raise CapacityError("read FD differs from measured NFS filesystem")
    checked = association["read"]
    if (
        call["key"] != checked["key"]
        or call["path"] != checked["path"]
        or call["buffer_sha256"] != checked["buffer_sha256"]
    ):
        raise CapacityError(
            "completed read differs from independently replayed IO/buffer association"
        )
    read_start, read_end = interval([call["started_ns"], call["ended_ns"]])
    if (
        not checked["interval_ns"][0]
        <= read_start
        < read_end
        <= checked["interval_ns"][1]
    ):
        raise CapacityError("completed syscall escapes original backend invocation")

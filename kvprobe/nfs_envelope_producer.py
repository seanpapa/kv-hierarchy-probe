# SPDX-License-Identifier: Apache-2.0
"""Producer side of the NFS Gate 5 first controlled run (M7 preparation).

Producers write M1/M2/M4/M5 around and during each batch and M3 in a
separate cache-disabled recompute process (Andy decision N3, 2026-12-21).
Nothing here converts older capture records: a read is
attributed to its request when it is recorded, engine request IDs are taken
from the engine's own return value at submission, and the upper-tier clear is
timed where it happens. Host-specific actions (clearing the cache, the direct
read hook, /proc scope scans, runtime queries) come from an ``EnvelopeHooks``
implementation supplied by the private host code.

Run order: ``run_envelope_campaign`` (c1 then c2, records, seal) on the host,
then ``assess_sealed_campaign`` offline after retrieval (seal check, review
copy, adapter, ``read_envelope``). Nothing in this module assesses a gate.
"""

# Standard
from collections.abc import Callable
import copy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Protocol

# Local
from .first_output_timing import StepEngine
from .nfs_envelope import (
    FIRST_CONTROLLED_ENTRY_BYTES,
    FIRST_CONTROLLED_LEVELS,
    FIRST_CONTROLLED_UPPER_TIER_BYTES,
    NfsEnvelopeError,
    read_envelope,
    validate_envelope_policy,
    write_batch_witness,
)
from .nfs_envelope_adapter import witness_specification_from_sources
from .nfs_sweep_capture import capture_sweep_operation
from .nfs_sweep_plan import validate_sweep_plan

PROFILES = {
    "m1": "completed_direct_read_ledger",
    "m2": "batch_scope_frames",
    "m3": "recompute_baselines",
    "m4": "runtime_membership",
    "m5": "upper_tier_clear",
}


def _unique_log_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Decode producer metadata without silently replacing duplicate fields.

    Args:
        pairs: JSON object entries supplied by the decoder.
    Returns:
        Unique field mapping.
    Raises:
        NfsEnvelopeError: A field is repeated.
    """
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise NfsEnvelopeError("duplicate producer run-log field: " + key)
        result[key] = value
    return result


def _collection_gaps(campaign: Path, batch_ids: list[str]) -> dict[str, list[str]]:
    """Derive per-batch collection gaps from the sealed producer run log.

    Args:
        campaign: Campaign whose complete inventory was already verified.
        batch_ids: Every batch declared by the plan, without duplicates.
    Returns:
        Named gaps for missing batch/log records or any logged stage error.
        The stored gate label never supplies evidence or grants credit.
    Raises:
        NfsEnvelopeError: Log structure, membership or error rows are invalid.
        OSError: A present run log is unreadable.
    """
    path = campaign / "run-log.json"
    if not path.exists():
        return {batch: ["producer_run_log_missing"] for batch in batch_ids}
    try:
        log = json.loads(path.read_bytes(), object_pairs_hook=_unique_log_fields)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NfsEnvelopeError("invalid producer run-log JSON") from exc
    if (
        not isinstance(log, dict)
        or set(log) != {"batches", "gate5"}
        or log["gate5"] != "not_assessed"
        or not isinstance(log["batches"], list)
    ):
        raise NfsEnvelopeError("invalid producer run log")
    gaps = {batch: ["producer_batch_status_missing"] for batch in batch_ids}
    seen: set[str] = set()
    for row in log["batches"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"batch_id", "errors"}
            or not isinstance(row["batch_id"], str)
            or row["batch_id"] not in gaps
            or row["batch_id"] in seen
            or not isinstance(row["errors"], list)
        ):
            raise NfsEnvelopeError("invalid producer batch status")
        batch = row["batch_id"]
        seen.add(batch)
        stages: set[str] = set()
        for error in row["errors"]:
            if (
                not isinstance(error, dict)
                or set(error) != {"stage", "error"}
                or any(
                    not isinstance(value, str) or not value for value in error.values()
                )
            ):
                raise NfsEnvelopeError("invalid producer stage error")
            stages.add(error["stage"])
        gaps[batch] = ["producer_stage_error:" + stage for stage in sorted(stages)]
    return gaps


def _encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _write_record(path: Path, role: str, record: dict[str, Any]) -> dict[str, str]:
    data = _encoded(record)
    with Path(path).open("xb") as stream:
        stream.write(data)
    return {
        "path": Path(path).name,
        "sha256": sha256(data).hexdigest(),
        "profile": PROFILES[role],
    }


def _inventory(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise NfsEnvelopeError("campaign contains an alias: " + str(path))
        if path.is_file() and path.relative_to(root).as_posix() != "seal.json":
            result[path.relative_to(root).as_posix()] = sha256(
                path.read_bytes()
            ).hexdigest()
    return result


def first_run_policy_specification(
    plan: dict[str, Any], quiet_min_ns: int, provenance: str
) -> dict[str, Any]:
    """Build the D3/D5/D11 policy specification for the first c1->c2 run.

    Args:
        plan: The plan to be frozen; must use 16,384 B upper tier, 8,192 B per
            entry, and exactly one c1 batch then one c2 batch.
        quiet_min_ns: Required explicit quiet-control duration (D4); no default.
        provenance: ``controlled_capture`` for the measured run, ``synthetic``
            for a dry run. There is no default so a dry run cannot be mistaken
            for a measured one.

    Returns:
        Specification for ``write_envelope_policy``: required levels [1, 2],
        expected 8,192 B per entry, zero shortfall and excess allowances, and
        the 0.95 / 0.5x diagnostic candidates (diagnostics only).

    Raises:
        NfsEnvelopeError: The plan or arguments are outside the first profile.
    """
    if provenance not in ("controlled_capture", "synthetic"):
        raise NfsEnvelopeError("first run provenance must be stated explicitly")
    if type(quiet_min_ns) is not int or quiet_min_ns < 1:
        raise NfsEnvelopeError("quiet_min_ns must be an explicit positive integer")
    plan = validate_sweep_plan(plan)
    if (
        [b["concurrency"] for b in plan["envelope_batches"]] != FIRST_CONTROLLED_LEVELS
        or plan["upper_tier_capacity_bytes"] != FIRST_CONTROLLED_UPPER_TIER_BYTES
        or any(
            e["expected_kv_bytes"] != FIRST_CONTROLLED_ENTRY_BYTES
            for e in plan["entries"]
        )
    ):
        raise NfsEnvelopeError("plan is outside the first c1->c2 G4-geometry profile")
    entries = sorted(
        {r["entry_id"] for b in plan["envelope_batches"] for r in b["requests"]}
    )
    return {
        "provenance": provenance,
        "required_levels": list(FIRST_CONTROLLED_LEVELS),
        "byte_policy": {
            "name": "expected_entry_mapping_v1",
            "expected_read_bytes": {e: FIRST_CONTROLLED_ENTRY_BYTES for e in entries},
            "allowed_shortfall_bytes": 0,
            "allowed_excess_bytes": 0,
        },
        "quiet_min_ns": quiet_min_ns,
        "diagnostic_candidates": {
            "min_expected_fraction": 0.95,
            "max_recompute_first_output_ratio": 0.5,
        },
    }


class ReadLedger:
    """M1 read ledger that attributes each read when it is recorded.

    The producer fixes the source-to-request map before the batch starts. The
    source identifier is whatever the read hook sees for every read, for
    example the stored file path recorded at priming. A read whose identifier
    is not in the map is kept with a null request, which the assessment treats
    as contamination. Nothing is attributed afterwards.
    """

    def __init__(self, batch_id: str, keys: dict[str, tuple[str, str]]) -> None:
        """Bind the batch and its cache-key to (request ID, entry ID) map.

        Args:
            batch_id: Planned batch.
            keys: Source identifier (cache key text or stored file path) to
                ``(request_id, entry_id)`` for every request.

        Raises:
            NfsEnvelopeError: Two identifiers name the same request.
        """
        requests = [value[0] for value in keys.values()]
        if len(set(requests)) != len(requests):
            raise NfsEnvelopeError("two cache keys are bound to one request")
        self.batch_id = batch_id
        self.keys = dict(keys)
        self.calls: list[dict[str, Any]] = []
        self.started_ns: int | None = None
        self.ended_ns: int | None = None
        self.lock = threading.Lock()

    def begin(self) -> None:
        """Start the ledger interval before the batch's first quiet window."""
        if self.started_ns is not None:
            raise NfsEnvelopeError("read ledger already started")
        self.started_ns = time.monotonic_ns()

    def record(
        self,
        *,
        key: str,
        pid: int,
        start_ticks: int,
        path: str,
        fd_flags: int,
        file_major_minor: str,
        requested_bytes: int,
        completed_bytes: int | None,
        outcome: str,
        started_ns: int,
        ended_ns: int,
    ) -> None:
        """Append one observed read, attributing it through the fixed key map.

        Args:
            key: Source identifier of the read, as used in the map.
            pid: Reading process ID.
            start_ticks: Reading process start time from ``/proc/<pid>/stat``.
            path: File read.
            fd_flags: ``fcntl(F_GETFL)`` of the read descriptor.
            file_major_minor: ``major:minor`` of the file's device.
            requested_bytes: Bytes requested.
            completed_bytes: Bytes the read call returned, or None if it raised.
            outcome: ``returned``, ``raised`` or ``incomplete``.
            started_ns: Monotonic time before the call.
            ended_ns: Monotonic time after the call.

        Raises:
            NfsEnvelopeError: The ledger is not running.
        """
        with self.lock:
            if self.started_ns is None or self.ended_ns is not None:
                raise NfsEnvelopeError("read ledger is not running")
            owner = self.keys.get(key)
            self.calls.append(
                {
                    "request_id": None if owner is None else owner[0],
                    "entry_id": None if owner is None else owner[1],
                    "pid": pid,
                    "start_ticks": start_ticks,
                    "path": path,
                    "fd_flags": fd_flags,
                    "file_major_minor": file_major_minor,
                    "requested_bytes": requested_bytes,
                    "completed_bytes": completed_bytes,
                    "outcome": outcome,
                    "started_ns": started_ns,
                    "ended_ns": ended_ns,
                }
            )

    def finish(self, complete: bool | None) -> dict[str, Any]:
        """End the interval after the last quiet window and return the M1 record.

        Args:
            complete: True only when the hook saw every read on the mount.

        Returns:
            The ``m1_read_ledger`` record.

        Raises:
            NfsEnvelopeError: The ledger was never started or already finished.
        """
        with self.lock:
            if self.started_ns is None or self.ended_ns is not None:
                raise NfsEnvelopeError("read ledger is not running")
            self.ended_ns = time.monotonic_ns()
            return {
                "role": "m1_read_ledger",
                "batch_id": self.batch_id,
                "interval_ns": [self.started_ns, self.ended_ns],
                "complete": complete,
                "calls": copy.deepcopy(self.calls),
            }


class RecordingEngine:
    """Engine proxy that keeps the engine's own request IDs at submission."""

    def __init__(self, engine: StepEngine) -> None:
        """Wrap an idle public synchronous engine.

        Args:
            engine: Engine passed on to ``capture_sweep_operation``.
        """
        self.engine = engine
        self.internal: dict[str, str] = {}

    def has_unfinished_requests(self) -> bool:
        """Delegate to the engine."""
        return self.engine.has_unfinished_requests()

    def add_request(self, request_id: str, prompt: Any, params: Any) -> Any:
        """Submit and record the returned internal ID for this request."""
        internal = self.engine.add_request(request_id, prompt, params)
        if isinstance(internal, str) and internal:
            self.internal[request_id] = internal
        return internal

    def step(self) -> Any:
        """Delegate to the engine."""
        return self.engine.step()

    def abort_request(self, request_ids: list[str], internal: bool = False) -> Any:
        """Delegate to the engine."""
        return self.engine.abort_request(request_ids, internal=internal)


class EnvelopeHooks(Protocol):
    """Host actions the private producer implements for the measured run."""

    def prime(self, batch_id: str, requests: list[dict[str, str]]) -> None:
        """Store every batch entry on NFS and wait for store completion.

        The engine must be idle afterwards. The implementation remembers each
        entry's stored file so ``open_ledger`` can map reads to requests.
        """
        ...

    def clear_upper_tier(self, batch_id: str) -> bool:
        """Clear the upper tier; return True only if it is empty afterwards."""
        ...

    def open_ledger(self, batch_id: str, requests: list[dict[str, str]]) -> ReadLedger:
        """Create the batch ledger with its key map and install the read hook."""
        ...

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Remove the read hook; return whether every read was seen."""
        ...

    def scope_frame(self, batch_id: str) -> dict[str, Any]:
        """Return ``{observed_ns, processes, collection_errors}`` for the mount."""
        ...

    def scope_owner(self) -> dict[str, int] | None:
        """Return the controlling owner process identity."""
        ...

    def serving_process(self) -> dict[str, int] | None:
        """Return the serving process ``{pid, start_ticks}``."""
        ...

    def worker_id(self) -> str | None:
        """Return the engine worker identity that served the requests."""
        ...

    def runtime(self) -> dict[str, Any]:
        """Return io_mode, tensor_parallel_size, local_cpu, allocator_bytes,
        max_num_seqs as observed from the running stack."""
        ...


def _attempt(log: list[dict[str, Any]], stage: str, action: Callable[[], Any]) -> Any:
    try:
        return action()
    except Exception as exc:
        log.append({"stage": stage, "error": type(exc).__name__ + ": " + str(exc)})
        return None


def _run_batch(
    root: Path,
    mountpoint: str,
    plan: dict[str, Any],
    family: dict[str, Any],
    inputs: dict[str, Any],
    engine: StepEngine,
    params: Any,
    hooks: EnvelopeHooks,
    batch: dict[str, Any],
    timeout_seconds: float,
    max_steps: int,
) -> dict[str, Any]:
    batch_id = batch["batch_id"]
    errors: list[dict[str, Any]] = []
    sources = Path(root) / "sources" / batch_id
    sources.mkdir(parents=True)
    (Path(root) / "batches" / batch_id).mkdir(parents=True)
    _attempt(errors, "prime", lambda: hooks.prime(batch_id, batch["requests"]))
    cleared = _attempt(errors, "clear", lambda: hooks.clear_upper_tier(batch_id))
    clear_ns = time.monotonic_ns()
    _write_record(
        sources / "m5.json",
        "m5",
        {
            "role": "m5_upper_tier_clear",
            "batch_id": batch_id,
            "cleared": cleared if type(cleared) is bool else None,
            "completed_ns": clear_ns if cleared is True else None,
        },
    )
    before = _attempt(errors, "scope_before", lambda: hooks.scope_frame(batch_id))
    ledger = _attempt(
        errors,
        "open_ledger",
        lambda: hooks.open_ledger(batch_id, batch["requests"]),
    )
    if ledger is not None:
        _attempt(errors, "ledger_begin", ledger.begin)
    recorder = RecordingEngine(engine)
    _attempt(
        errors,
        "capture",
        lambda: capture_sweep_operation(
            Path(root) / "batches" / batch_id / "operation",
            mountpoint,
            plan,
            {"kind": "envelope", "batch_id": batch_id},
            family,
            {r["entry_id"]: inputs[r["entry_id"]] for r in batch["requests"]},
            recorder,
            params,
            timeout_seconds=timeout_seconds,
            max_steps=max_steps,
        ),
    )
    complete = None
    m1 = None
    if ledger is not None:
        complete = _attempt(errors, "close_ledger", lambda: hooks.close_ledger(ledger))
        m1 = _attempt(
            errors,
            "ledger_finish",
            lambda: ledger.finish(complete if type(complete) is bool else None),
        )
    if m1 is not None:
        _write_record(sources / "m1.json", "m1", m1)
    after = _attempt(errors, "scope_after", lambda: hooks.scope_frame(batch_id))
    owner = _attempt(errors, "scope_owner", hooks.scope_owner)
    _write_record(
        sources / "m2.json",
        "m2",
        {
            "role": "m2_scope",
            "batch_id": batch_id,
            "owner": owner,
            "before": before,
            "after": after,
        },
    )
    runtime = _attempt(errors, "runtime", hooks.runtime)
    process = _attempt(errors, "serving_process", hooks.serving_process)
    worker = _attempt(errors, "worker_id", hooks.worker_id)
    if runtime is not None:
        _write_record(
            sources / "m4.json",
            "m4",
            {
                "role": "m4_runtime_membership",
                "batch_id": batch_id,
                "runtime": runtime,
                "requests": [
                    {
                        "request_id": r["request_id"],
                        "internal_request_id": recorder.internal.get(r["request_id"]),
                        "pid": None if process is None else process["pid"],
                        "start_ticks": None
                        if process is None
                        else process["start_ticks"],
                        "worker_id": worker,
                    }
                    for r in batch["requests"]
                ],
            },
        )
    return {"batch_id": batch_id, "errors": errors}


def run_envelope_campaign(
    root: Path,
    mountpoint: str,
    plan: dict[str, Any],
    policy: dict[str, Any],
    family: dict[str, Any],
    inputs: dict[str, Any],
    engine: StepEngine,
    params: Any,
    hooks: EnvelopeHooks,
    *,
    timeout_seconds: float = 60,
    max_steps: int = 4096,
) -> dict[str, Any]:
    """Run every planned batch in order and write its originals and M1/M2/M4/M5.

    Args:
        root: Campaign directory already holding ``plan.json`` and
            ``policy.json`` (frozen before this call); outside the mount.
        mountpoint: Measured NFS/RDMA mountpoint.
        plan: The frozen plan.
        policy: The frozen policy.
        family: Configuration family matching the plan digest.
        inputs: Entry ID to ``prompt_token_ids`` object for every entry.
        engine: Idle public synchronous engine with the stack under test.
        params: n=1, 2-64 tokens, ignore_eos, CUMULATIVE sampling.
        hooks: Host actions; see ``EnvelopeHooks``.
        timeout_seconds: Per-batch observation bound.
        max_steps: Per-batch step bound.

    Returns:
        Run log with each batch's stages and any errors. Per batch the order is
        prime, upper-tier clear (M5), scope before, ledger start, raw capture
        (quiet, batch, quiet), ledger end (M1), scope after (M2), runtime and
        membership (M4). A failed stage leaves its record absent or null so
        the assessment reports it; later batches still run. No gate is
        assessed.

    Raises:
        NfsEnvelopeError: Policy/plan mismatch or a layout that already exists.
        OSError: The campaign directory cannot be written.

    Notes:
        M3 (recompute baselines) comes from a separate cache-disabled process
        and is written with ``write_recompute_baselines``. Call
        ``seal_campaign`` afterwards and retrieve the sealed directory.
    """
    plan = validate_sweep_plan(plan)
    validate_envelope_policy(policy, plan)
    if (
        json.loads((Path(root) / "plan.json").read_bytes()) != plan
        or json.loads((Path(root) / "policy.json").read_bytes()) != policy
    ):
        raise NfsEnvelopeError("campaign plan/policy files differ from the inputs")
    log: dict[str, Any] = {"batches": [], "gate5": "not_assessed"}
    for batch in plan["envelope_batches"]:
        log["batches"].append(
            _run_batch(
                root,
                mountpoint,
                plan,
                family,
                inputs,
                engine,
                params,
                hooks,
                batch,
                timeout_seconds,
                max_steps,
            )
        )
    with (Path(root) / "run-log.json").open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(log, indent=2, sort_keys=True) + "\n")
    return log


def write_recompute_baselines(path: Path, entries: dict[str, Any]) -> dict[str, str]:
    """Write the M3 record from a separate cache-disabled recompute process.

    Args:
        path: New ``sources/m3.json`` path in the campaign.
        entries: Entry ID to ``pid``, ``start_ticks``, ``cache_disabled``,
            ``token_ids``, ``submitted_ns``, ``first_output_ns``,
            ``completed_ns`` as observed by that process. Unknown values null.

    Returns:
        The record's ``{path, sha256, profile}`` reference (path is the name).

    Raises:
        NfsEnvelopeError: Malformed entry rows.
        OSError: The file exists or cannot be written.
    """
    fields = {
        "pid",
        "start_ticks",
        "cache_disabled",
        "token_ids",
        "submitted_ns",
        "first_output_ns",
        "completed_ns",
    }
    if not isinstance(entries, dict) or any(
        not isinstance(row, dict) or set(row) != fields for row in entries.values()
    ):
        raise NfsEnvelopeError("unexpected or missing recompute baseline fields")
    return _write_record(
        Path(path), "m3", {"role": "m3_recompute_baselines", "entries": entries}
    )


def seal_campaign(root: Path) -> dict[str, Any]:
    """Write ``seal.json`` with the SHA-256 of every file in the campaign.

    Args:
        root: Finished campaign directory.

    Returns:
        The seal. It detects later change; it does not authenticate the host.

    Raises:
        NfsEnvelopeError: The campaign contains an alias.
        OSError: The seal exists or cannot be written.
    """
    seal = {"status": "sealed", "inventory": _inventory(Path(root))}
    with (Path(root) / "seal.json").open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(seal, indent=2, sort_keys=True) + "\n")
    return seal


def check_seal(root: Path, seal_sha256: str) -> dict[str, str]:
    """Verify a retrieved campaign against its seal and the seal's own digest.

    Args:
        root: Retrieved campaign directory.
        seal_sha256: Digest of ``seal.json`` recorded separately at sealing.

    Returns:
        The sealed inventory.

    Raises:
        NfsEnvelopeError: Seal digest differs, or a file was added, removed or
            changed since sealing.
        OSError: The seal is unreadable.
    """
    path = Path(root) / "seal.json"
    if sha256(path.read_bytes()).hexdigest() != seal_sha256:
        raise NfsEnvelopeError("seal digest differs from the recorded value")
    seal = json.loads(path.read_bytes())
    if seal.get("status") != "sealed" or seal.get("inventory") != _inventory(
        Path(root)
    ):
        raise NfsEnvelopeError("campaign changed since sealing")
    return seal["inventory"]


def assess_sealed_campaign(
    campaign: Path, seal_sha256: str, review: Path
) -> dict[str, Any]:
    """Offline: check the seal, build witnesses in a review copy and assess.

    Args:
        campaign: Retrieved sealed campaign; never modified.
        seal_sha256: Digest of its ``seal.json`` recorded at sealing.
        review: New empty directory for the review layout.

    Returns:
        The ``read_envelope`` report for the review layout. Missing producer
        run-log/batch status and any logged stage error become source gaps,
        so apparently complete M1-M5 records alone cannot qualify that batch.
        Shutdown observations remain separate from producer collection errors.

    Raises:
        NfsEnvelopeError: Seal mismatch, adapter or assessment refusal.
        OSError: Originals unreadable or review directory not empty.
    """
    campaign, review = Path(campaign), Path(review)
    inventory = check_seal(campaign, seal_sha256)
    plan = validate_sweep_plan(json.loads((campaign / "plan.json").read_bytes()))
    collection_gaps = _collection_gaps(
        campaign, [batch["batch_id"] for batch in plan["envelope_batches"]]
    )
    review.mkdir()
    for name in ("plan.json", "policy.json"):
        shutil.copyfile(campaign / name, review / name)
    plan = json.loads((review / "plan.json").read_bytes())
    policy = json.loads((review / "policy.json").read_bytes())
    sources_root = campaign / "sources"
    m3 = (
        [
            {
                "path": "m3.json",
                "sha256": inventory["sources/m3.json"],
                "profile": PROFILES["m3"],
            }
        ]
        if "sources/m3.json" in inventory
        else None
    )
    for batch in plan["envelope_batches"]:
        batch_id = batch["batch_id"]
        operation = campaign / "batches" / batch_id / "operation"
        if not (operation / "manifest.json").exists():
            continue
        target = review / "batches" / batch_id
        target.mkdir(parents=True)
        shutil.copytree(operation, target / "operation")
        refs: dict[str, Any] = {"m3": m3}
        for role in ("m1", "m2", "m4", "m5"):
            key = "sources/" + batch_id + "/" + role + ".json"
            refs[role] = (
                [
                    {
                        "path": batch_id + "/" + role + ".json",
                        "sha256": inventory[key],
                        "profile": PROFILES[role],
                    }
                ]
                if key in inventory
                else None
            )
        specification = witness_specification_from_sources(
            plan, batch_id, sources_root, refs
        )
        specification["source_gaps"].extend(collection_gaps[batch_id])
        write_batch_witness(target, plan, policy, batch_id, specification)
    if _inventory(campaign) != inventory:
        raise NfsEnvelopeError("campaign changed during review")
    return read_envelope(review)

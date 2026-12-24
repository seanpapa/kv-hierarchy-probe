# SPDX-License-Identifier: Apache-2.0
"""Producer for CPU-cache-on G1-G3 role campaigns (integration step 2).

Two separate processes write one campaign: a cache-disabled recompute process
and a CPU-cache-on serving process. Each runs only its own planned attempts,
in plan order, and writes the records while they run. Nothing is converted
from older captures. A failed stage is recorded with its error; the attempt
stays in the campaign and later attempts still run, so no planned row
disappears. Host actions (store/write capture, clear, read hook, scope scan,
GPU inventory, runtime) come from a ``RoleHooks`` implementation.

Layout written under the campaign directory::

    family-contract.json role-plan.json sweep-plan.json   (copied before the run)
    process-<kind>.json  run-log-<kind>.json  warmup/<kind>-NN.json
    attempts/<attempt>.json  timing/<attempt>.json
    batches/<attempt>/operation/  sources/<attempt>/m1|m2|m4|m5.json

No Gate is assessed here; see ``kvprobe.nfs_role_qualification``.
"""

# Standard
from collections.abc import Callable
from hashlib import sha256
import json
from pathlib import Path
import time
from typing import Any, Protocol

# Local
from .first_output_timing import StepEngine, capture_first_output
from .nfs_envelope_producer import ReadLedger, RecordingEngine
from .nfs_family_contract import validate_family_contract
from .nfs_role_plan import (
    NFS_ROLES,
    RECOMPUTE_ROLES,
    derived_sweep_specification,
    validate_role_plan,
)
from .nfs_sweep_capture import capture_sweep_operation
from .nfs_sweep_plan import validate_sweep_plan

PROFILES = {
    "m1": "completed_direct_read_ledger",
    "m2": "batch_scope_frames",
    "m4": "runtime_membership",
    "m5": "upper_tier_clear",
}


class NfsRoleProducerError(ValueError):
    """Producer inputs contradict the plan, contract or campaign files."""


def _encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _write(path: Path, value: Any) -> dict[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _encoded(value)
    with path.open("xb") as stream:
        stream.write(data)
    return {"sha256": sha256(data).hexdigest()}


def _ref(root: Path, path: Path) -> dict[str, str]:
    return {
        "path": path.relative_to(root).as_posix(),
        "sha256": sha256(path.read_bytes()).hexdigest(),
    }


class RoleHooks(Protocol):
    """Host actions for one process of a role campaign."""

    def process_identity(self) -> dict[str, int] | None:
        """Return this process ``{pid, start_ticks}``."""
        ...

    def cache_disabled(self) -> bool | None:
        """Recompute process: whether the engine actually has no KV cache tier."""
        ...

    def serving_runtime(self) -> dict[str, Any] | None:
        """Serving process: the session's actual runtime record."""
        ...

    def gpu_snapshot(self) -> dict[str, Any] | None:
        """Return ``{observed_ns, pids}`` of compute processes on the GPU."""
        ...

    def begin_store(self, attempt: dict[str, str]) -> None:
        """Start recording writes for a store attempt."""
        ...

    def finish_store(self, attempt: dict[str, str]) -> dict[str, Any]:
        """Wait for store completion; return ``{write_calls, ready_ns}``."""
        ...

    def clear_upper_tier(self, attempt_id: str) -> bool:
        """Clear the upper tier; True only if it is empty afterwards."""
        ...

    def open_ledger(
        self, attempt: dict[str, str], stored_path: str | None
    ) -> ReadLedger:
        """Create the attempt's read ledger keyed by the stored path."""
        ...

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Remove the read hook; return whether every read was seen."""
        ...

    def read_buffer_sha256(self, attempt_id: str) -> str | None:
        """Digest of the buffer the attempt's read filled."""
        ...

    def scope_frame(self, attempt_id: str) -> dict[str, Any]:
        """Return ``{observed_ns, processes, collection_errors}``."""
        ...

    def scope_owner(self) -> dict[str, int] | None:
        """Return the controlling owner process identity."""
        ...

    def worker_id(self) -> str | None:
        """Return the engine worker identity."""
        ...

    def runtime(self) -> dict[str, Any]:
        """Return the M4 runtime values (io_mode, tensor_parallel_size,
        local_cpu, allocator_bytes, max_num_seqs)."""
        ...


def prepare_campaign(
    root: Path,
    contract: dict[str, Any],
    plan: dict[str, Any],
    clock_domain: dict[str, str],
    family: dict[str, Any],
) -> dict[str, Any]:
    """Copy the contract and plan into a new campaign and derive its sweep plan.

    Args:
        root: New campaign directory outside the measured filesystem.
        contract: Frozen family contract (copied byte-for-byte as JSON).
        plan: Written role plan.
        clock_domain: Host ``boot_id`` and ``time_namespace``.
        family: Configuration family object bound by digest in the sweep plan.

    Returns:
        The validated sweep plan written to ``sweep-plan.json``.

    Raises:
        NfsRoleProducerError: Invalid contract/plan.
        OSError: The campaign directory already exists.
    """
    validate_role_plan(plan, contract)
    root.mkdir()
    (root / "family-contract.json").write_text(json.dumps(contract, indent=2) + "\n")
    (root / "role-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    spec = derived_sweep_specification(
        plan, contract, clock_domain, sha256(_encoded(family)).hexdigest()
    )
    sweep = validate_sweep_plan(
        {
            **spec,
            "nfs_sweep_plan_version": "0.1.0-experimental",
            "created_ns": time.monotonic_ns(),
            "clock": "CLOCK_MONOTONIC",
        }
    )
    (root / "sweep-plan.json").write_text(json.dumps(sweep, indent=2) + "\n")
    return sweep


def _attempt_record(attempt: dict[str, str], kind: str) -> dict[str, Any]:
    return {
        "nfs_role_attempt_version": "0.1.0-experimental",
        **{k: attempt[k] for k in ("attempt_id", "role", "entry_id", "group_id")},
        "status": "failed",
        "error": None,
        "process_kind": kind,
        "timing_receipt": None,
        "gpu": None,
        "store": None,
        "read_buffer_sha256": None,
        "clear_interval_ns": None,
    }


def _stage(errors: list[str], name: str, action: Callable[[], Any]) -> Any:
    try:
        return action()
    except Exception as exc:
        errors.append(name + ": " + type(exc).__name__ + ": " + str(exc))
        return None


def run_role_process(
    root: Path,
    kind: str,
    inputs: dict[str, Any],
    warmup_token_ids: list[int],
    engine: StepEngine,
    params: Any,
    hooks: RoleHooks,
    *,
    mountpoint: str | None = None,
    family: dict[str, Any] | None = None,
    timeout_seconds: float = 60,
    max_steps: int = 4096,
) -> dict[str, Any]:
    """Run one process's planned attempts and write their records.

    Args:
        root: Campaign written by ``prepare_campaign``.
        kind: ``recompute`` (cache-disabled, separate process) or ``serving``.
        inputs: Entry ID to ``{"prompt_token_ids": [...]}``; each must hash to
            the plan's ``prompt_sha256``.
        warmup_token_ids: Warmup prompt; must hash to the contract warmup.
        engine: Idle public synchronous engine of this process.
        params: Sampling object matching the contract sampling.
        hooks: Host actions.
        mountpoint: Measured mount (serving only).
        family: Configuration family object (serving only).
        timeout_seconds: Per-request observation bound.
        max_steps: Per-request step bound.

    Returns:
        Run log with per-attempt errors. The process record and every attempt
        record are written even when stages fail.

    Raises:
        NfsRoleProducerError: Inputs or warmup differ from the plan/contract,
            or required serving arguments are missing.
        OSError: Records cannot be written (e.g. a rerun into the same files).
    """
    contract = json.loads((root / "family-contract.json").read_bytes())
    plan = json.loads((root / "role-plan.json").read_bytes())
    validate_family_contract(contract)
    validate_role_plan(plan, contract)
    sweep = validate_sweep_plan(json.loads((root / "sweep-plan.json").read_bytes()))
    if kind not in ("recompute", "serving"):
        raise NfsRoleProducerError("process kind must be recompute or serving")
    if kind == "serving" and (mountpoint is None or family is None):
        raise NfsRoleProducerError("serving process needs mountpoint and family")
    prompts = {e["entry_id"]: e["prompt_sha256"] for e in plan["entries"]}
    if set(inputs) != set(prompts) or any(
        sha256(_encoded(inputs[e])).hexdigest() != prompts[e] for e in prompts
    ):
        raise NfsRoleProducerError("inputs differ from the planned prompts")
    warmup = contract["common"]["warmup"]
    if (
        sha256(_encoded({"prompt_token_ids": warmup_token_ids})).hexdigest()
        != warmup["prompt_token_ids_sha256"]
    ):
        raise NfsRoleProducerError("warmup prompt differs from the family contract")
    started = time.monotonic_ns()
    identity = hooks.process_identity()
    warmups = []
    for index in range(warmup["count"]):
        path = root / "warmup" / f"{kind}-{index:02d}.json"
        path.parent.mkdir(exist_ok=True)
        capture_first_output(
            engine,
            f"warmup-{kind}-{index}",
            warmup_token_ids,
            params,
            path,
            timeout_seconds=timeout_seconds,
            max_steps=max_steps,
        )
        warmups.append(_ref(root, path))
    log: dict[str, Any] = {"kind": kind, "attempts": []}
    ledgers: dict[str, str] = {}
    for attempt in plan["attempts"]:
        is_recompute = attempt["role"] in RECOMPUTE_ROLES
        if is_recompute != (kind == "recompute"):
            continue
        errors: list[str] = []
        record = _attempt_record(attempt, kind)
        aid, entry = attempt["attempt_id"], attempt["entry_id"]
        tokens = inputs[entry]["prompt_token_ids"]
        if attempt["role"] in NFS_ROLES:
            _run_nfs_hit(
                root,
                attempt,
                record,
                errors,
                hooks,
                engine,
                params,
                sweep,
                family,
                inputs,
                mountpoint,
                ledgers.get(entry),
                timeout_seconds,
                max_steps,
            )
        else:
            path = _run_request(
                root,
                attempt,
                record,
                errors,
                hooks,
                engine,
                params,
                tokens,
                timeout_seconds,
                max_steps,
            )
            if path is not None:
                ledgers[entry] = path
        record["status"] = "failed" if errors else "completed"
        record["error"] = "; ".join(errors) if errors else None
        _write(root / "attempts" / (aid + ".json"), record)
        log["attempts"].append({"attempt_id": aid, "errors": errors})
    _write(
        root / ("process-" + kind + ".json"),
        {
            "nfs_role_process_version": "0.1.0-experimental",
            "kind": kind,
            "pid": None if identity is None else identity["pid"],
            "start_ticks": None if identity is None else identity["start_ticks"],
            "started_ns": started,
            "ended_ns": time.monotonic_ns(),
            "cache_disabled": hooks.cache_disabled() if kind == "recompute" else None,
            "runtime": hooks.serving_runtime() if kind == "serving" else None,
            "sampling": {
                "max_tokens": params.max_tokens,
                "n": params.n,
                "ignore_eos": params.ignore_eos,
                "output_kind": params.output_kind.name,
            },
            "warmup": warmups,
        },
    )
    _write(root / ("run-log-" + kind + ".json"), log)
    return log


def _run_request(
    root: Path,
    attempt: dict[str, str],
    record: dict[str, Any],
    errors: list[str],
    hooks: RoleHooks,
    engine: StepEngine,
    params: Any,
    tokens: list[int],
    timeout_seconds: float,
    max_steps: int,
) -> str | None:
    """Run one recompute or store request; return the stored path if any."""
    aid = attempt["attempt_id"]
    store = attempt["role"] in ("store", "store_s")
    if store:
        _stage(errors, "begin_store", lambda: hooks.begin_store(attempt))
    before = _stage(errors, "gpu_before", hooks.gpu_snapshot)
    timing_path = root / "timing" / (aid + ".json")
    timing_path.parent.mkdir(exist_ok=True)
    receipt = _stage(
        errors,
        "request",
        lambda: capture_first_output(
            engine,
            aid,
            tokens,
            params,
            timing_path,
            timeout_seconds=timeout_seconds,
            max_steps=max_steps,
        ),
    )
    if timing_path.exists():
        record["timing_receipt"] = _ref(root, timing_path)
    if receipt is not None and receipt[0]["status"] != "observed":
        errors.append("request: observation incomplete")
    after = _stage(errors, "gpu_after", hooks.gpu_snapshot)
    record["gpu"] = {"before": before, "after": after}
    if not store:
        return None
    facts = _stage(errors, "finish_store", lambda: hooks.finish_store(attempt))
    record["store"] = facts
    calls = (facts or {}).get("write_calls") or []
    return calls[0]["path"] if len(calls) == 1 else None


def _run_nfs_hit(
    root: Path,
    attempt: dict[str, str],
    record: dict[str, Any],
    errors: list[str],
    hooks: RoleHooks,
    engine: StepEngine,
    params: Any,
    sweep: dict[str, Any],
    family: dict[str, Any] | None,
    inputs: dict[str, Any],
    mountpoint: str | None,
    stored_path: str | None,
    timeout_seconds: float,
    max_steps: int,
) -> None:
    aid = attempt["attempt_id"]
    sources = root / "sources" / aid
    sources.mkdir(parents=True)
    (root / "batches" / aid).mkdir(parents=True)
    if stored_path is None:
        errors.append("store: no completed store path for this entry")
    clear_start = time.monotonic_ns()
    cleared = _stage(errors, "clear", lambda: hooks.clear_upper_tier(aid))
    clear_end = time.monotonic_ns()
    record["clear_interval_ns"] = [clear_start, clear_end] if cleared is True else None
    _write(
        sources / "m5.json",
        {
            "role": "m5_upper_tier_clear",
            "batch_id": aid,
            "cleared": cleared if type(cleared) is bool else None,
            "completed_ns": clear_end if cleared is True else None,
        },
    )
    before = _stage(errors, "scope_before", lambda: hooks.scope_frame(aid))
    gpu_before = _stage(errors, "gpu_before", hooks.gpu_snapshot)
    ledger = _stage(
        errors, "open_ledger", lambda: hooks.open_ledger(attempt, stored_path)
    )
    if ledger is not None:
        _stage(errors, "ledger_begin", ledger.begin)
    recorder = RecordingEngine(engine)
    _stage(
        errors,
        "capture",
        lambda: capture_sweep_operation(
            root / "batches" / aid / "operation",
            mountpoint,
            sweep,
            {"kind": "envelope", "batch_id": aid},
            family,
            {attempt["entry_id"]: inputs[attempt["entry_id"]]},
            recorder,
            params,
            timeout_seconds=timeout_seconds,
            max_steps=max_steps,
        ),
    )
    if ledger is not None:
        complete = _stage(errors, "close_ledger", lambda: hooks.close_ledger(ledger))
        m1 = _stage(
            errors,
            "ledger_finish",
            lambda: ledger.finish(complete if type(complete) is bool else None),
        )
        if m1 is not None:
            _write(sources / "m1.json", m1)
    gpu_after = _stage(errors, "gpu_after", hooks.gpu_snapshot)
    record["gpu"] = {"before": gpu_before, "after": gpu_after}
    record["read_buffer_sha256"] = _stage(
        errors, "read_buffer", lambda: hooks.read_buffer_sha256(aid)
    )
    after = _stage(errors, "scope_after", lambda: hooks.scope_frame(aid))
    owner = _stage(errors, "scope_owner", hooks.scope_owner)
    _write(
        sources / "m2.json",
        {
            "role": "m2_scope",
            "batch_id": aid,
            "owner": owner,
            "before": before,
            "after": after,
        },
    )
    runtime = _stage(errors, "runtime", hooks.runtime)
    identity = _stage(errors, "identity", hooks.process_identity)
    worker = _stage(errors, "worker", hooks.worker_id)
    if runtime is not None:
        _write(
            sources / "m4.json",
            {
                "role": "m4_runtime_membership",
                "batch_id": aid,
                "runtime": runtime,
                "requests": [
                    {
                        "request_id": aid,
                        "internal_request_id": recorder.internal.get(aid),
                        "pid": None if identity is None else identity["pid"],
                        "start_ticks": None
                        if identity is None
                        else identity["start_ticks"],
                        "worker_id": worker,
                    }
                ],
            },
        )

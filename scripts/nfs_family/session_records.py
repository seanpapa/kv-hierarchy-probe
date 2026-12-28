# SPDX-License-Identifier: Apache-2.0
"""Observed Gate session records for the G4 and G5 runs of a family run.

Reads one finished G4 or G5 ready directory and returns its
``nfs_gate_session_version`` record. Every field comes from a file written
during the run; a missing file leaves the field null, and ``verify_gate_
separation`` then reports the Gate as not established. Nothing is estimated
and no Gate is decided. (G1-G3 records are written by their own wrapper.)

* G4, record 0.2.0: ``serving_processes`` holds one process per capacity
  group (the group's ``completion.json`` lifecycle and status, the observer's
  pid, start ticks and monotonic bounds, the group's own shutdown
  ``status``). The recompute is the independent baseline; ``cache_disabled``
  is true only when its recorded runtime has prefix caching off and no KV
  transfer.
* G5, record 0.1.0: one serving process, the recompute with its recorded
  ``cache_disabled``, collection from ``session/workload.json`` and API
  shutdown from ``session-lifecycle.json``.

Labels and the plan digest come from the execution-plan row; the plan digest
is recomputed from the originals and must match it.
"""

# Standard
from pathlib import Path
from typing import Any, Callable
import json

LIFECYCLE = ("returncode", "timed_out", "process_group_empty")
#: ``kvprobe.nfs_sweep_plan.sweep_plan_sha256``.
PlanDigest = Callable[[dict[str, Any]], str]


def _read(path: Path) -> Any:
    return json.loads(Path(path).read_bytes())


def _optional(path: Path) -> Any:
    return _read(path) if Path(path).is_file() else None


def process(
    observation: dict[str, Any] | None, lifecycle: dict[str, Any] | None, label: str
) -> dict[str, Any]:
    """Join one observer record with its bounded-child lifecycle.

    Args:
        observation: ``session_observer`` record, or None when absent.
        lifecycle: ``run_sweep.bounded`` result, or None when absent.
        label: Name used in error messages.

    Returns:
        ``pid``, ``start_ticks``, ``started_ns``, ``ended_ns`` and the
        lifecycle fields; each null when its source is absent.

    Raises:
        ValueError: Both are present and name different pids.
    """
    obs, life = observation or {}, lifecycle or {}
    if obs.get("pid") is not None and life.get("pid") is not None:
        if obs["pid"] != life["pid"]:
            raise ValueError(label + ": observed pid differs from its lifecycle")
    return {
        "pid": life.get("pid", obs.get("pid")),
        "start_ticks": obs.get("start_ticks"),
        "started_ns": obs.get("started_ns"),
        "ended_ns": obs.get("ended_ns"),
        **{k: life.get(k) for k in LIFECYCLE},
    }


def _tier(path: Path) -> dict[str, Any] | None:
    value = _optional(path)
    if value is None:
        return None
    return {k: value[k] for k in ("device", "inode", "entries_at_start")}


def _check_plan(plan: dict[str, Any], row: dict[str, Any], digest: PlanDigest) -> None:
    if digest(plan) != row["plan_sha256"]:
        raise ValueError("originals belong to another plan than the execution plan")


def _shared_status(values: list[Any]) -> Any:
    if not values or any(v is None for v in values):
        return None
    return values[0] if len(set(values)) == 1 else "mixed"


def g4_record(ready: Path, row: dict[str, Any], digest: PlanDigest) -> dict[str, Any]:
    """Return the 0.2.0 G4 session record of a finished G4 ready directory.

    Args:
        ready: G4 ready directory (``campaign/``, ``serving/``, ``outer/``).
        row: The G4 execution-plan row.
        digest: ``sweep_plan_sha256``.

    Returns:
        The record.

    Raises:
        ValueError: Plan digest or an observed pid contradicts the originals.
        OSError, KeyError: The bundle, completion record or baseline
            lifecycle is unreadable or malformed. A G4 run that stopped
            before ``campaign/completion.json`` has no record: the
            coordinator's ``collect`` leaves it out rather than call this.
    """
    campaign = ready / "campaign"
    _check_plan(_read(campaign / "bundle.json")["plan"], row, digest)
    session = ready / "outer/session"
    recompute = process(
        _optional(session / "baseline.log.json"),
        _read(ready / "outer/baseline-lifecycle.json"),
        "baseline",
    )
    runtime = _optional(ready / "serving/baseline/runtime.json")
    actual = (runtime or {}).get("runtime") or {}
    recompute["cache_disabled"] = (
        None
        if not actual
        else actual.get("prefix_caching") is False
        and actual.get("kv_transfer_config") is None
    )
    completion = _read(campaign / "completion.json")
    servers = []
    for group in completion["groups"]:
        name = group["group_id"]
        shutdown = _optional(campaign / "groups" / name / "lifecycle.json")
        servers.append(
            {
                **process(
                    _optional(session / (name + ".log.json")),
                    group.get("lifecycle"),
                    name,
                ),
                "label": name,
                "collection_status": group.get("status"),
                "api_shutdown_status": (shutdown or {}).get("status"),
            }
        )
    statuses = [s["collection_status"] for s in servers]
    return {
        "nfs_gate_session_version": "0.2.0-experimental",
        "gate": "G4",
        "session_label": row["session_label"],
        "tier_label": row["tier_label"],
        "plan_sha256": row["plan_sha256"],
        "serving_processes": servers,
        "recompute": recompute,
        "tier": _tier(session / "tier.json"),
        "collection_status": "observed"
        if completion.get("status") == "observed"
        and all(s == "observed" for s in statuses)
        else "incomplete",
        "api_shutdown_status": _shared_status(
            [s["api_shutdown_status"] for s in servers]
        ),
    }


def g5_record(ready: Path, row: dict[str, Any], digest: PlanDigest) -> dict[str, Any]:
    """Return the 0.1.0 G5 session record of a finished G5 ready directory.

    Args:
        ready: G5 ready directory (``campaign/``, ``outer/``).
        row: The G5 execution-plan row.
        digest: ``sweep_plan_sha256``.

    Returns:
        The record.

    Raises:
        ValueError: Plan digest or an observed pid contradicts the originals.
        OSError, KeyError: The plan or baseline lifecycle is unreadable.
    """
    campaign, session = ready / "campaign", ready / "outer/session"
    _check_plan(_read(campaign / "plan.json"), row, digest)
    recompute = process(
        _optional(session / "baseline.log.json"),
        _read(ready / "outer/baseline-lifecycle.json"),
        "baseline",
    )
    runtime = _optional(campaign / "recompute/runtime.json") or {}
    own = runtime.get("process") or {}
    if own.get("pid") is not None and own["pid"] != recompute["pid"]:
        raise ValueError("recompute runtime names another process")
    if (
        own.get("start_ticks") is not None
        and recompute["start_ticks"] is not None
        and own["start_ticks"] != recompute["start_ticks"]
    ):
        raise ValueError("recompute runtime names another process start")
    recompute["cache_disabled"] = runtime.get("cache_disabled")
    workload = _optional(campaign / "session/workload.json") or {}
    shutdown = _optional(campaign / "session-lifecycle.json") or {}
    return {
        "nfs_gate_session_version": "0.1.0-experimental",
        "gate": "G5",
        "session_label": row["session_label"],
        "tier_label": row["tier_label"],
        "plan_sha256": row["plan_sha256"],
        "serving": process(
            _optional(session / "serving.log.json"),
            _optional(ready / "outer/serving-lifecycle.json"),
            "serving",
        ),
        "recompute": recompute,
        "tier": _tier(session / "tier.json"),
        "collection_status": workload.get("workload_status"),
        "api_shutdown_status": shutdown.get("status"),
    }

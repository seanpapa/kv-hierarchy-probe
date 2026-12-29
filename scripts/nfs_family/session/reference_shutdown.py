# SPDX-License-Identifier: Apache-2.0
"""Observe public reference cleanup separately from collected workload results."""

# Standard
from collections.abc import Callable, Mapping
import math
import os
from pathlib import Path
import threading
import time
from typing import Protocol

# Local
from sweep_common import write_json


class CoreClient(Protocol):
    """Public in-process engine client boundary used for cleanup."""

    def shutdown(self) -> None:
        """Ask the engine to release its owned resources."""
        ...


class CacheRegistry(Protocol):
    """Public cache lookup boundary; lookup does not close resources twice."""

    def get(self, instance_id: str) -> object | None:
        """Return the registered instance or None after removal."""
        ...


def thread_inventory() -> list[dict[str, object]]:
    """Snapshot public Python thread identities without changing their lifetime."""
    current = threading.current_thread()
    return [
        {
            "name": thread.name,
            "ident": thread.ident,
            "native_id": thread.native_id,
            "daemon": thread.daemon,
            "alive": thread.is_alive(),
            "current": thread is current,
        }
        for thread in threading.enumerate()
    ]


def termination_observation(
    process: Mapping[str, object], shutdown: Mapping[str, object]
) -> dict[str, object]:
    """Classify owned-child termination separately from any workload collection.

    Args:
        process: Parent-observed return code, timeout and process-group emptiness.
        shutdown: Child's public shutdown observations or an unavailable marker.

    Returns:
        normal_exit_observed only for integer exit 0, no timeout, empty group and
        returned cleanup observations. Recovery and unknown/incomplete cleanup
        remain distinct. No workload status, serving confidence or Gate is changed.
    """
    code = process.get("returncode")
    if process.get("timed_out") is True or (type(code) is int and code < 0):
        status = "recovery_required"
    elif (
        type(code) is int
        and code == 0
        and process.get("timed_out") is False
        and process.get("process_group_empty") is True
        and shutdown.get("status") == "public_shutdown_returned"
    ):
        status = "normal_exit_observed"
    else:
        status = "incomplete"
    return {
        "status": status,
        "process": dict(process),
        "shutdown_status": shutdown.get("status"),
        "serving_verification": "not_assessed",
    }


def shutdown_reference(
    root: Path,
    core: CoreClient,
    registry: CacheRegistry,
    engine_name: str,
    drain_seconds: float,
    resource_check: Callable[[], dict[str, object]] | None = None,
) -> dict[str, object]:
    """Call public engine cleanup, then observe registry removal and thread drain.

    Args:
        root: Local group artifacts; workload.json must already be retained.
        core: Reviewed public in-process client. Its shutdown delegates cache cleanup.
        registry: Public builder lookup; no second destroy is attempted.
        engine_name: Exact cache engine identity used by this session.
        drain_seconds: Finite positive observation/join budget after API return.
        resource_check: Optional opt-in observer after API/thread checks. Its
            failure makes cleanup incomplete without changing workload evidence.

    Returns:
        Independent cleanup observations. public_shutdown_returned requires a
        returned API, absent registry entry and no remaining non-daemon Python
        threads except the caller. It never proves child exit, GPU release or a Gate.

    Raises:
        ValueError: The workload checkpoint or observation budget is unavailable.
        OSError: An exclusive cleanup receipt cannot be saved.

    Notes:
        The public API itself can block and may swallow internal exceptions. The
        enclosing owned-process deadline remains required. Start originals survive
        a blocked call; method return is not treated as successful resource cleanup.
    """
    if not (root / "workload.json").is_file():
        raise ValueError("retain workload checkpoint before shutdown")
    if (
        isinstance(drain_seconds, bool)
        or not isinstance(drain_seconds, (int, float))
        or not math.isfinite(drain_seconds)
        or not 0 < drain_seconds <= 60
    ):
        raise ValueError("invalid positive bounded thread-drain observation")
    start = time.monotonic_ns()
    before = thread_inventory()
    write_json(
        root / "shutdown-start.json",
        {
            "pid": os.getpid(),
            "started_ns": start,
            "api": "engine.engine_core.shutdown",
            "core_class": type(core).__name__,
            "engine_name": engine_name,
            "threads": before,
            "workload_checkpoint_retained": True,
        },
    )
    issues = []
    returned = False
    try:
        core.shutdown()
        returned = True
    except Exception as exc:
        issues.append("core_shutdown_error:" + type(exc).__name__ + ": " + str(exc))
    write_json(
        root / "shutdown-api.json",
        {
            "pid": os.getpid(),
            "started_ns": start,
            "returned_ns": time.monotonic_ns(),
            "api_returned": returned,
            "issues": list(issues),
        },
    )
    absent = None
    try:
        absent = registry.get(engine_name) is None
        if not absent:
            issues.append("cache_instance_retained")
    except Exception as exc:
        issues.append("cache_lookup_error:" + type(exc).__name__ + ": " + str(exc))
    current = threading.current_thread()
    deadline = time.monotonic() + drain_seconds
    while True:
        remaining = [
            t
            for t in threading.enumerate()
            if t is not current and not t.daemon and t.is_alive()
        ]
        if not remaining or time.monotonic() >= deadline:
            break
        for thread in remaining:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
    after = thread_inventory()
    blocking = [
        row
        for row in after
        if not row["current"] and not row["daemon"] and row["alive"]
    ]
    if blocking:
        issues.append("non_daemon_threads_remaining")
    extra: dict[str, object] = {}
    if resource_check is not None:
        try:
            extra["offload_cleanup"] = resource_check()
        except Exception as exc:
            issues.append(
                "offload_cleanup_error:" + type(exc).__name__ + ": " + str(exc)
            )
    result: dict[str, object] = {
        "status": "public_shutdown_returned" if not issues else "incomplete",
        "pid": os.getpid(),
        "interval_ns": [start, time.monotonic_ns()],
        "api_returned": returned,
        "cache_instance_absent": absent,
        "threads_before": before,
        "threads_after": after,
        "non_daemon_threads_remaining": blocking,
        "issues": issues,
        "child_exit": "not_assessed_in_child",
        "serving_verification": "not_assessed",
        **extra,
    }
    write_json(root / "shutdown-result.json", result)
    return result

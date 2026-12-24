# SPDX-License-Identifier: Apache-2.0
"""Experimental NFS sweep schedules; declarations, never execution evidence."""

# Standard
import copy
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from typing import Any


class NfsSweepPlanError(ValueError):
    """A sweep schedule is malformed or outside this experimental scope."""


def _keys(value: Any, names: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != names:
        raise NfsSweepPlanError("unexpected or missing " + label + " fields")


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value
    ):
        raise NfsSweepPlanError(label + " must be a bounded path component")
    return value


def _digest(value: Any, label: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise NfsSweepPlanError(label + " must be a lowercase SHA-256 digest")


def _positive(value: Any, label: str) -> None:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise NfsSweepPlanError(label + " must be a positive signed-64-bit integer")


def _rows(value: Any, label: str, *, empty: bool = False, maximum: int = 64) -> list[Any]:
    if not isinstance(value, list) or not (0 if empty else 1) <= len(value) <= maximum:
        raise NfsSweepPlanError(label + f" must be a bounded list (maximum {maximum})")
    return value


def _unique(value: str, seen: set[str], label: str) -> None:
    if value in seen:
        raise NfsSweepPlanError("duplicate " + label)
    seen.add(value)


def validate_sweep_plan(plan: Any) -> dict[str, Any]:
    """Validate a bounded capacity/envelope schedule without qualifying service.

    Args:
        plan: Parsed plan with declared family/input hashes, positive upper-tier
            capacity, ordered working sets and explicit concurrent requests.

    Returns:
        The unchanged plan. Capacity points contain unique declared entries;
        envelope batches contain distinct entries and globally unique request
        IDs. Batch concurrency is the request count, never a process count.
        Either sweep may be empty, but at least one must be scheduled. Order
        and repeated load levels are retained verbatim, never sorted or filled.

    Raises:
        NfsSweepPlanError: Unknown fields/version, invalid clock/IDs/integers,
            duplicate identities, unknown entry references or shared-entry batch.

    Notes:
        Hashes and expected sizes are declarations. This function verifies no
        runtime, allocation, source, transport, overflow, execution or gate.
    """
    _keys(
        plan,
        {
            "nfs_sweep_plan_version",
            "created_ns",
            "clock",
            "clock_domain",
            "configuration_family_sha256",
            "upper_tier_capacity_bytes",
            "entries",
            "capacity_points",
            "envelope_batches",
        },
        "sweep plan",
    )
    if (
        plan["nfs_sweep_plan_version"] not in ("0.1.0-experimental", "0.2.0-experimental")
        or plan["clock"] != "CLOCK_MONOTONIC"
        or type(plan["created_ns"]) is not int
        or not 0 <= plan["created_ns"] <= 2**63 - 1
    ):
        raise NfsSweepPlanError("unsupported sweep version or clock")
    domain = plan["clock_domain"]
    _keys(domain, {"boot_id", "time_namespace"}, "clock domain")
    for key, pattern in (
        ("boot_id", r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
        ("time_namespace", r"time:\[[0-9]+\]"),
    ):
        if not isinstance(domain[key], str) or not re.fullmatch(pattern, domain[key]):
            raise NfsSweepPlanError("invalid clock domain")
    _digest(plan["configuration_family_sha256"], "configuration family")
    _positive(plan["upper_tier_capacity_bytes"], "upper-tier capacity")
    entries: set[str] = set()
    entry_limit = 256 if plan["nfs_sweep_plan_version"] == "0.2.0-experimental" else 64
    for entry in _rows(plan["entries"], "entries", maximum=entry_limit):
        _keys(
            entry,
            {"entry_id", "prompt_sha256", "context_tokens", "expected_kv_bytes"},
            "entry",
        )
        entry_id = _identifier(entry["entry_id"], "entry ID")
        _unique(entry_id, entries, "entry ID")
        _digest(entry["prompt_sha256"], "prompt")
        _positive(entry["context_tokens"], "context tokens")
        _positive(entry["expected_kv_bytes"], "expected KV bytes")
    points = _rows(plan["capacity_points"], "capacity points", empty=True)
    batches = _rows(plan["envelope_batches"], "envelope batches", empty=True)
    if not points and not batches:
        raise NfsSweepPlanError("at least one sweep must be scheduled")
    point_ids: set[str] = set()
    used_entries: set[str] = set()
    for point in points:
        _keys(point, {"point_id", "entry_ids"}, "capacity point")
        _unique(_identifier(point["point_id"], "point ID"), point_ids, "point ID")
        working_set: set[str] = set()
        for value in _rows(point["entry_ids"], "working-set entries", maximum=entry_limit):
            entry_id = _identifier(value, "working-set entry ID")
            if entry_id not in entries:
                raise NfsSweepPlanError("unknown working-set entry")
            _unique(entry_id, working_set, "working-set entry")
        used_entries.update(working_set)
    batch_ids: set[str] = set()
    request_ids: set[str] = set()
    for batch in batches:
        _keys(batch, {"batch_id", "concurrency", "requests"}, "envelope batch")
        _unique(_identifier(batch["batch_id"], "batch ID"), batch_ids, "batch ID")
        _positive(batch["concurrency"], "concurrency")
        requests = _rows(batch["requests"], "requests")
        if batch["concurrency"] != len(requests):
            raise NfsSweepPlanError("concurrency differs from planned request count")
        batch_entries: set[str] = set()
        for request in requests:
            _keys(request, {"request_id", "entry_id"}, "request")
            _unique(
                _identifier(request["request_id"], "request ID"),
                request_ids,
                "request ID",
            )
            entry_id = _identifier(request["entry_id"], "request entry ID")
            if entry_id not in entries:
                raise NfsSweepPlanError("unknown request entry")
            _unique(entry_id, batch_entries, "entry within a batch")
        used_entries.update(batch_entries)
    if used_entries != entries:
        raise NfsSweepPlanError("declared entry has no scheduled use")
    return plan


def sweep_plan_sha256(plan: Any) -> str:
    """Fingerprint the entire validated schedule using canonical UTF-8 JSON.

    Args:
        plan: Schedule accepted by ``validate_sweep_plan``.

    Returns:
        SHA-256 over JSON with sorted object keys, compact separators and no
        NaN values. Array order and every declaration participate in the hash.
        Future receipts must retain this digest before execution; the digest
        alone proves neither creation order nor execution or authenticity.

    Raises:
        NfsSweepPlanError: Invalid schedule.
    """
    validated = validate_sweep_plan(plan)
    return sha256(
        json.dumps(
            validated, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def write_sweep_plan(output: Path, specification: dict[str, Any]) -> dict[str, Any]:
    """Exclusively freeze a detached schedule before launching a producer.

    Args:
        output: New JSON path outside the measured filesystem; the caller is
            responsible for placement. Parents must already exist.
        specification: Clock domain, configuration-family hash, declared upper
            capacity, entries, capacity points and envelope batches. Version,
            creation time and clock are assigned here, never supplied by callers.

    Returns:
        Validated plan, independent of later edits to the caller's inputs. Use
        ``sweep_plan_sha256`` to bind future originals to the saved schedule.

    Raises:
        NfsSweepPlanError: Invalid specification or unsupported schedule.
        OSError: Output exists or cannot be created/written.

    Notes:
        No process, GPU, mount or device workload is accessed. Invalid inputs
        create no file; an ordinary write failure may leave partial output.
    """
    _keys(
        specification,
        {
            "clock_domain",
            "configuration_family_sha256",
            "upper_tier_capacity_bytes",
            "entries",
            "capacity_points",
            "envelope_batches",
        },
        "sweep specification",
    )
    plan = validate_sweep_plan(
        {
            **copy.deepcopy(specification),
            "nfs_sweep_plan_version": "0.1.0-experimental",
            "created_ns": time.monotonic_ns(),
            "clock": "CLOCK_MONOTONIC",
        }
    )
    serialized = json.dumps(plan, indent=2, allow_nan=False) + "\n"
    with output.open("x", encoding="utf-8") as stream:
        stream.write(serialized)
    return plan

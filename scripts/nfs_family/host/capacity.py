# SPDX-License-Identifier: Apache-2.0
"""Bounded G4 schedules and public CPU-cache observations, without Gate credit."""

# Standard
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import time
from typing import Callable, Iterable, Protocol

# First Party
from kvprobe.geometry import derive_geometry
from kvprobe.nfs_sweep_plan import validate_sweep_plan


def _positive(value: int, name: str) -> int:
    """Require a nonboolean positive signed-64-bit experiment input."""
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise ValueError("invalid " + name)
    return value


@dataclass(frozen=True)
class CapacityBudget:
    """Explicit operation limits; values do not establish a usable cache size."""

    pool_bytes: int
    max_entries: int
    max_operations: int
    max_payload_bytes: int

    def __post_init__(self) -> None:
        """Refuse unlimited budgets; the first private profile supports 256 entries."""
        for name in (
            "pool_bytes",
            "max_entries",
            "max_operations",
            "max_payload_bytes",
        ):
            _positive(getattr(self, name), name)
        if self.max_entries > 256 or self.pool_bytes % 4096:
            raise ValueError("entry bound is 256 and pool must be 4096-byte aligned")


def capacity_workload(
    config: dict[str, object], chunk_tokens: int, budget: CapacityBudget
) -> dict[str, object]:
    """Derive below/boundary/above payload schedules using existing geometry.

    Args:
        config: Original standard-attention model config, never measured counters.
        chunk_tokens: Full tokens per entry in this schedule (one complete chunk).
        budget: Explicit resource bounds, fixed before capture.
    Returns:
        Geometry and three entry counts bracketing declared pool bytes, exact
        operation/payload totals and no serving/Gate claim. These are nominal
        brackets; actual retained capacity and eviction require observations.
    Raises:
        ValueError: Geometry/budgets cannot provide bounded below/above points.
    """
    geometry = derive_geometry(config, chunk_tokens=chunk_tokens, dtype="bfloat16")
    entry_bytes = geometry["geometry"]["per_tp_rank"]["bytes_per_chunk"]
    slots = budget.pool_bytes // entry_bytes
    if slots < 2:
        raise ValueError("pool cannot bracket this geometry with a below point")
    counts = [max(1, slots // 2), slots, slots * 2]
    if counts[-1] > budget.max_entries:
        raise ValueError("entry budget cannot cross the declared pool")
    operations = 2 * sum(counts)
    payload = operations * entry_bytes
    if operations > budget.max_operations or payload > budget.max_payload_bytes:
        raise ValueError("operation/payload budget would be exceeded")
    return {
        "geometry": geometry,
        "bytes_per_entry": entry_bytes,
        "entry_counts": counts,
        "working_set_bytes": [n * entry_bytes for n in counts],
        "declared_pool_bytes": budget.pool_bytes,
        "planned_operations": operations,
        "planned_payload_bytes": payload,
        "capacity_basis": "declared_pool_not_usable_capacity",
        "gate4": "not_assessed",
    }


def distinct_prompts(count: int, vocab_size: int) -> dict[str, dict[str, list[int]]]:
    """Create distinct full prefixes for the established tiny execution profile.

    Args:
        count: Number of entries, at most 256.
        vocab_size: Model vocabulary size, at least eight.
    Returns:
        Entry IDs mapped to 33-token prompts with distinct first 32 tokens.
        Token seven is reserved for the separate warmup prefix.
    Raises:
        ValueError: Count/vocabulary is unsupported.
    """
    if not 1 <= _positive(count, "count") <= 256 or _positive(vocab_size, "vocab") < 8:
        raise ValueError("unsupported bounded prompt population")
    base = vocab_size - 1
    if base**3 < count:
        raise ValueError("vocabulary cannot encode the requested unique prefixes")
    result = {}
    for index in range(count):
        digits = [(index // base**power) % base for power in range(3)]
        tokens = [2, *digits, *([5] * 28), 6]
        result[f"entry-{index:04d}"] = {"prompt_token_ids": tokens}
    return result


def write_capacity_plan(
    output: Path, specification: dict[str, object]
) -> dict[str, object]:
    """Write the new explicit private capacity-plan version exclusively.

    Args:
        output: Fresh local JSON path outside the measured tier.
        specification: Existing sweep specification fields, without version/time.
    Returns:
        Validated private 0.2 plan; the patched SDK retains old 0.1 limits.
    Raises:
        ValueError: The plan/binding is invalid or uses caller-supplied timestamps.
        OSError: Exclusive writing fails.
    """
    if set(specification) != {
        "clock_domain",
        "configuration_family_sha256",
        "upper_tier_capacity_bytes",
        "entries",
        "capacity_points",
        "envelope_batches",
    }:
        raise ValueError("unexpected capacity specification fields")
    value = {
        **specification,
        "nfs_sweep_plan_version": "0.2.0-experimental",
        "created_ns": time.monotonic_ns(),
        "clock": "CLOCK_MONOTONIC",
    }
    validate_sweep_plan(value)
    with output.open("x") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return value


class CacheKey(Protocol):
    """Public key identity interface, without any backend-private access."""

    def to_string(self) -> str:
        """Return the cache key's stable textual identity."""
        ...


def snapshot_keys(
    read_keys: Callable[[], Iterable[CacheKey]], phase: str, position: str
) -> dict[str, object]:
    """Retain public CPU key membership, without inferring tier service.

    Args:
        read_keys: Public get_keys callback, invoked inside the retained interval.
        phase: Explicit operation label.
        position: before or after; this is not a trusted namespace frame.
    Returns:
        Sorted unique key strings and original monotonic acquisition interval.
    Raises:
        ValueError: Duplicate/empty identities or invalid label/position.
    """
    start = time.monotonic_ns()
    values = [key.to_string() for key in read_keys()]
    if (
        not phase
        or position not in ("before", "after")
        or any(not isinstance(k, str) or not k for k in values)
        or len(values) != len(set(values))
    ):
        raise ValueError("invalid CPU membership observation")
    return {
        "phase": phase,
        "position": position,
        "keys": sorted(values),
        "interval_ns": [start, time.monotonic_ns()],
        "basis": "public_cpu_backend_get_keys_not_dram_service_proof",
        "serving_verification": "not_assessed",
    }

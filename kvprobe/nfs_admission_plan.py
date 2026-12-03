# SPDX-License-Identifier: Apache-2.0
"""Experimental ex-ante admission schedule; no economic or serving verdict."""

# Standard
import copy
import json
import math
import time
from pathlib import Path
from typing import Any

# Local
from .nfs_timing import NfsTimingError, validate_timing_plan


class NfsAdmissionPlanError(ValueError):
    """An admission schedule is missing, contradictory or unsupported."""


def validate_admission_plan(plan: Any) -> dict[str, Any]:
    """Validate a tiny serial admission plan without claiming it executed.

    Args:
        plan: Parsed schedule containing the full common timing plan, expected
            reuses and a fixed recompute-S/recompute-R/candidate arm order.

    Returns:
        The unchanged plan. One store and one reuse are scheduled per entry;
        expected reuses is a separate workload input, not the sample count.

    Raises:
        NfsAdmissionPlanError: Unsupported version, fields, timing policy,
            creation order or a non-finite/negative/bool expected-reuse input.
    """
    if not isinstance(plan, dict) or set(plan) != {
        "nfs_admission_plan_version",
        "created_ns",
        "timing_plan",
        "expected_reuses",
        "order",
        "reuse_attempts_per_entry",
    }:
        raise NfsAdmissionPlanError("unexpected or missing admission-plan fields")
    if (
        plan["nfs_admission_plan_version"] != "0.1.0-experimental"
        or type(plan["created_ns"]) is not int
        or plan["created_ns"] < 0
        or plan["order"]
        != ["recompute_store", "recompute_reuse", "candidate_store_reuse"]
        or type(plan["reuse_attempts_per_entry"]) is not int
        or plan["reuse_attempts_per_entry"] != 1
    ):
        raise NfsAdmissionPlanError("unsupported admission schedule")
    try:
        timing = validate_timing_plan(plan["timing_plan"])
    except NfsTimingError as exc:
        raise NfsAdmissionPlanError("invalid common timing plan: " + str(exc)) from exc
    if plan["created_ns"] < timing["created_ns"]:
        raise NfsAdmissionPlanError("admission plan precedes its timing plan")
    expected = plan["expected_reuses"]
    try:
        valid = (
            type(expected) in {int, float} and math.isfinite(expected) and expected >= 0
        )
    except OverflowError:
        valid = False
    if not valid:
        raise NfsAdmissionPlanError(
            "expected reuses must be a finite nonnegative number"
        )
    return plan


def write_admission_plan(
    output: Path, timing_plan: dict[str, Any], expected_reuses: float
) -> dict[str, Any]:
    """Exclusively freeze an admission schedule before starting its children.

    Args:
        output: New local JSON path outside the measured filesystem.
        timing_plan: Valid predeclared common warmup/clock/entry schedule.
        expected_reuses: Ex-ante workload estimate; never inferred from entries.

    Returns:
        Validated schedule. No model, process or storage workload is started.

    Raises:
        NfsAdmissionPlanError: Unsupported input or creation order.
        OSError: Output exists or cannot be created.
    """
    plan = validate_admission_plan(
        {
            "nfs_admission_plan_version": "0.1.0-experimental",
            "created_ns": time.monotonic_ns(),
            "timing_plan": copy.deepcopy(timing_plan),
            "expected_reuses": expected_reuses,
            "order": ["recompute_store", "recompute_reuse", "candidate_store_reuse"],
            "reuse_attempts_per_entry": 1,
        }
    )
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(plan, indent=2, allow_nan=False) + "\n")
    return plan

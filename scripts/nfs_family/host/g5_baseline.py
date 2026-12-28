# SPDX-License-Identifier: Apache-2.0
"""Write the G5 M3 record from a separate cache-disabled recompute process.

Run this in its own process, not the serving session. ``cache_disabled`` is
taken from the recompute engine's actual configuration, not assumed.
"""

# Standard
from pathlib import Path
from typing import Any

# First Party
from kvprobe.first_output_timing import capture_first_output
from kvprobe.nfs_envelope_producer import write_recompute_baselines

# Local
from g5_hooks import self_identity


def record_baselines(
    engine: Any,
    params: Any,
    inputs: dict[str, Any],
    cache_disabled: bool | None,
    work: Path,
    output: Path,
    proc: Path = Path("/proc"),
) -> dict[str, str]:
    """Run each entry once on the recompute engine and write ``m3.json``.

    Args:
        engine: Idle public engine with no KV transfer and prefix caching off.
        params: Same sampling settings as the serving session.
        inputs: Entry ID to ``prompt_token_ids`` object.
        cache_disabled: Observed from the engine's configuration; None if not
            observed. Never defaulted to True.
        work: Directory for the per-entry timing receipts.
        output: New ``sources/m3.json`` path in the campaign.
        proc: Proc root, replaceable in tests.

    Returns:
        The M3 reference from ``write_recompute_baselines``.

    Raises:
        OSError: A receipt or the record cannot be written.
    """
    identity = self_identity(proc)
    rows = {}
    for entry in sorted(inputs):
        timing, final = capture_first_output(
            engine,
            "recompute-" + entry,
            inputs[entry]["prompt_token_ids"],
            params,
            work / ("recompute-" + entry + ".json"),
        )
        complete = timing["status"] == "observed" and final is not None
        events = timing["events"]
        rows[entry] = {
            "pid": identity["pid"],
            "start_ticks": identity["start_ticks"],
            "cache_disabled": cache_disabled,
            "token_ids": events[-1]["token_ids"] if complete else None,
            "submitted_ns": timing["submitted_ns"],
            "first_output_ns": events[0]["observed_ns"] if events else None,
            "completed_ns": timing["completed_ns"] if complete else None,
        }
    return write_recompute_baselines(output, rows)

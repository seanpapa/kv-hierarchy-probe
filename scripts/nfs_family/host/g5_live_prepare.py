# SPDX-License-Identifier: Apache-2.0
"""Build the first controlled G5 plan specification."""

# Standard
from hashlib import sha256
import json
from typing import Any

# First Party
from kvprobe.nfs_envelope import (
    FIRST_CONTROLLED_ENTRY_BYTES,
    FIRST_CONTROLLED_UPPER_TIER_BYTES,
)


def _prompt_sha256(prompt: dict[str, Any]) -> str:
    """Hash a prompt object exactly as the sweep capture API does."""
    return sha256(
        json.dumps(
            prompt, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def first_run_plan_specification(
    clock_domain: dict[str, str], family_sha256: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Return the c1 -> c2 plan specification for ``write_sweep_plan``.

    Args:
        clock_domain: ``boot_id`` and ``time_namespace`` of the host session.
        family_sha256: Digest of the retained configuration family.
        inputs: Exactly ``entry-a`` and ``entry-b`` prompt objects
            (``{"prompt_token_ids": [...]}``) of the frozen tiny inputs.

    Returns:
        Specification with a 16,384 B upper tier, 8,192 B per entry, one c1
        batch (entry-a) and then one c2 batch (entry-a, entry-b), and no
        capacity points.

    Raises:
        ValueError: Inputs are not exactly the two entries.
    """
    if set(inputs) != {"entry-a", "entry-b"}:
        raise ValueError("first run uses exactly entry-a and entry-b")
    return {
        "clock_domain": dict(clock_domain),
        "configuration_family_sha256": family_sha256,
        "upper_tier_capacity_bytes": FIRST_CONTROLLED_UPPER_TIER_BYTES,
        "entries": [
            {
                "entry_id": entry,
                "prompt_sha256": _prompt_sha256(inputs[entry]),
                "context_tokens": len(inputs[entry]["prompt_token_ids"]),
                "expected_kv_bytes": FIRST_CONTROLLED_ENTRY_BYTES,
            }
            for entry in ("entry-a", "entry-b")
        ],
        "capacity_points": [],
        "envelope_batches": [
            {
                "batch_id": "c1",
                "concurrency": 1,
                "requests": [{"request_id": "c1-a", "entry_id": "entry-a"}],
            },
            {
                "batch_id": "c2",
                "concurrency": 2,
                "requests": [
                    {"request_id": "c2-a", "entry_id": "entry-a"},
                    {"request_id": "c2-b", "entry_id": "entry-b"},
                ],
            },
        ],
    }

# SPDX-License-Identifier: Apache-2.0
"""Reading the G4 capacity plan version 0.2.0 (step-4 P3 finding); synthetic only.

The reviewed G4 package writes capacity plans as ``0.2.0-experimental``: the
0.1.0 schema with up to 256 entries per plan and per working set. The SDK
reads both versions and still writes only 0.1.0.
"""

# Standard
import copy
from pathlib import Path
import tempfile
import unittest

# First Party
from kvprobe.nfs_sweep_plan import (
    NfsSweepPlanError,
    sweep_plan_sha256,
    validate_sweep_plan,
    write_sweep_plan,
)

# Local
from test_nfs_sweep_plan import specification


def capacity_plan(entries: int, version: str) -> dict:
    """A written-shape capacity plan with ``entries`` entries in one working set."""
    plan = specification()
    plan["entries"] = [
        {
            "entry_id": "entry-%03d" % i,
            "prompt_sha256": "%064x" % (i + 1),
            "context_tokens": 33,
            "expected_kv_bytes": 512,
        }
        for i in range(entries)
    ]
    plan["capacity_points"] = [
        {"point_id": "all", "entry_ids": [e["entry_id"] for e in plan["entries"]]}
    ]
    plan["envelope_batches"] = []
    return {
        **plan,
        "nfs_sweep_plan_version": version,
        "created_ns": 1,
        "clock": "CLOCK_MONOTONIC",
    }


class SweepPlanV2Tests(unittest.TestCase):
    """0.2.0 is read with its own entry limit; 0.1.0 is unchanged."""

    def test_0_2_0_plans_are_read_up_to_256_entries(self) -> None:
        for entries in (1, 65, 256):
            with self.subTest(entries=entries):
                plan = capacity_plan(entries, "0.2.0-experimental")
                self.assertEqual(validate_sweep_plan(plan), plan)
                self.assertRegex(sweep_plan_sha256(plan), "^[0-9a-f]{64}$")
        with self.assertRaises(NfsSweepPlanError):
            validate_sweep_plan(capacity_plan(257, "0.2.0-experimental"))

    def test_0_1_0_limit_is_unchanged(self) -> None:
        validate_sweep_plan(capacity_plan(64, "0.1.0-experimental"))
        with self.assertRaises(NfsSweepPlanError):
            validate_sweep_plan(capacity_plan(65, "0.1.0-experimental"))

    def test_version_is_part_of_the_digest(self) -> None:
        old = capacity_plan(2, "0.1.0-experimental")
        new = capacity_plan(2, "0.2.0-experimental")
        self.assertNotEqual(sweep_plan_sha256(old), sweep_plan_sha256(new))

    def test_unknown_versions_are_refused_and_the_writer_writes_0_1_0(self) -> None:
        for version in ("0.3.0-experimental", "0.2.0", None):
            with self.subTest(version=version):
                with self.assertRaises(NfsSweepPlanError):
                    validate_sweep_plan(capacity_plan(2, version))
        with tempfile.TemporaryDirectory() as tmp:
            written = write_sweep_plan(Path(tmp) / "plan.json", specification())
        self.assertEqual(written["nfs_sweep_plan_version"], "0.1.0-experimental")

    def test_other_limits_stay_at_64_in_0_2_0(self) -> None:
        plan = capacity_plan(2, "0.2.0-experimental")
        plan["capacity_points"] = [
            copy.deepcopy(plan["capacity_points"][0]) | {"point_id": "p%02d" % i}
            for i in range(65)
        ]
        with self.assertRaises(NfsSweepPlanError):
            validate_sweep_plan(plan)


if __name__ == "__main__":
    unittest.main()

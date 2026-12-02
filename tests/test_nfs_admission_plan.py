# SPDX-License-Identifier: Apache-2.0
"""Admission plans freeze distinct baselines and do not prove execution."""

# Standard
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# First Party
from kvprobe.nfs_admission_plan import (
    NfsAdmissionPlanError,
    validate_admission_plan,
    write_admission_plan,
)
from kvprobe.nfs_timing import write_timing_plan


class AdmissionPlanTests(unittest.TestCase):
    """Exercise the public plan writer/validator through actual JSON files."""

    def test_plan_keeps_expected_reuses_separate_from_attempt_count(self) -> None:
        """The ex-ante workload estimate is not inferred from one pilot entry."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            timing = write_timing_plan(
                root / "timing.json",
                ["entry-1"],
                {
                    "boot_id": "00000000-0000-0000-0000-000000000001",
                    "time_namespace": "time:[200]",
                },
                [90] * 31,
            )
            plan = write_admission_plan(root / "admission.json", timing, 7.5)
            self.assertEqual(plan["expected_reuses"], 7.5)
            self.assertEqual(plan["reuse_attempts_per_entry"], 1)
            self.assertEqual(plan["timing_plan"], timing)
            self.assertEqual(
                plan["order"],
                ["recompute_store", "recompute_reuse", "candidate_store_reuse"],
            )
            self.assertEqual(
                validate_admission_plan(
                    json.loads((root / "admission.json").read_text())
                ),
                plan,
            )
            timing["pair_ids"].append("later-entry")
            self.assertEqual(plan["timing_plan"]["pair_ids"], ["entry-1"])

    def test_invalid_estimates_never_write_a_plan(self) -> None:
        """Negative, bool, missing, nonfinite and unrepresentable inputs fail."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            timing = write_timing_plan(
                root / "timing.json",
                ["entry-1"],
                {
                    "boot_id": "00000000-0000-0000-0000-000000000001",
                    "time_namespace": "time:[200]",
                },
                [90] * 31,
            )
            for value in [-1, True, None, "7", float("nan"), float("inf"), 10**10000]:
                with (
                    self.subTest(kind=type(value).__name__),
                    self.assertRaises(NfsAdmissionPlanError),
                ):
                    write_admission_plan(root / "bad.json", timing, value)
                self.assertFalse((root / "bad.json").exists())
            self.assertEqual(
                write_admission_plan(root / "zero.json", timing, 0)["expected_reuses"],
                0,
            )

    def test_versions_fields_order_and_clock_are_strict(self) -> None:
        """A changed schedule is not silently accepted as the reference plan."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            timing = write_timing_plan(
                root / "timing.json",
                ["entry-1"],
                {
                    "boot_id": "00000000-0000-0000-0000-000000000001",
                    "time_namespace": "time:[200]",
                },
                [90] * 31,
            )
            plan = write_admission_plan(root / "admission.json", timing, 1)
            for key, value in [
                ("nfs_admission_plan_version", "99.0.0"),
                ("created_ns", True),
                ("created_ns", timing["created_ns"] - 1),
                ("reuse_attempts_per_entry", True),
                ("reuse_attempts_per_entry", 2),
                (
                    "order",
                    ["recompute_reuse", "recompute_store", "candidate_store_reuse"],
                ),
                ("timing_plan", {}),
                ("extra", "unrecognized"),
            ]:
                with self.subTest(key=key), self.assertRaises(NfsAdmissionPlanError):
                    validate_admission_plan({**plan, key: value})
            missing = copy.deepcopy(plan)
            del missing["expected_reuses"]
            with self.assertRaises(NfsAdmissionPlanError):
                validate_admission_plan(missing)
            with self.assertRaises(NfsAdmissionPlanError):
                validate_admission_plan([])

    def test_overwrite_and_creation_before_common_plan_are_refused(self) -> None:
        """Reserve an exclusive plan only after the common schedule exists."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            timing = write_timing_plan(
                root / "timing.json",
                ["entry-1"],
                {
                    "boot_id": "00000000-0000-0000-0000-000000000001",
                    "time_namespace": "time:[200]",
                },
                [90] * 31,
            )
            output = root / "admission.json"
            write_admission_plan(output, timing, 1)
            original = output.read_bytes()
            with self.assertRaises(FileExistsError):
                write_admission_plan(output, timing, 2)
            self.assertEqual(output.read_bytes(), original)
            with patch(
                "kvprobe.nfs_admission_plan.time.monotonic_ns",
                return_value=timing["created_ns"] - 1,
            ):
                with self.assertRaises(NfsAdmissionPlanError):
                    write_admission_plan(root / "backwards.json", timing, 1)
            self.assertFalse((root / "backwards.json").exists())


if __name__ == "__main__":
    unittest.main()

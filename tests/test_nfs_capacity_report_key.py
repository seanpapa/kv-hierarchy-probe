# SPDX-License-Identifier: Apache-2.0
"""The G4 port's report names its version key ``nfs_g4_assessment_version``.

The key follows the ``nfs_*_version`` naming of the other NFS contracts in
docs/VERSIONING.md. Synthetic facts and a fake verifier; nothing is measured.
"""

# Standard
from pathlib import Path
import unittest

# First Party
from kvprobe.nfs_capacity_policy import assess_g4

# Local
from test_nfs_capacity_policy import FixtureVerifier, fixture

VERSIONING = Path(__file__).resolve().parents[1] / "docs/VERSIONING.md"


class ReportKeyTests(unittest.TestCase):
    """Report key name and its registry row agree."""

    def test_report_carries_the_nfs_prefixed_key_only(self) -> None:
        plan, observations = fixture()
        report = assess_g4(plan, observations, FixtureVerifier())
        self.assertEqual(report["nfs_g4_assessment_version"], "0.1.0-experimental")
        self.assertNotIn("g4_assessment_version", report)

    def test_versioning_registers_the_same_key(self) -> None:
        text = VERSIONING.read_text(encoding="utf-8")
        self.assertIn("| `nfs_g4_assessment_version` | `0.1.0-experimental` |", text)
        self.assertNotIn("| `g4_assessment_version` |", text)


if __name__ == "__main__":
    unittest.main()

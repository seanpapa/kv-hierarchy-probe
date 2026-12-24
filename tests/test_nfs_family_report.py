# SPDX-License-Identifier: Apache-2.0
"""Five-gate family report (F2, F3); synthetic only.

The fixture reports are labelled ``controlled_capture`` to exercise the
rules; they are fakes, not measured results.
"""

# Standard
import copy
from typing import Any
import unittest

# First Party
from kvprobe.nfs_family_report import NfsFamilyReportError, assess_family

# Local
from nfs_family_fixtures import FamilyFixture

ENFORCED = {
    "status": "enforced",
    "violations": [],
    "reasons": [],
    "gates": [
        {
            "gate": g,
            "collection_status": "observed",
            "api_shutdown_status": "incomplete",
        }
        for g in ("G1", "G2", "G3", "G4", "G5")
    ],
}


class FamilyReportTests(FamilyFixture, unittest.TestCase):
    """Behavior promised by ``assess_family``."""

    def assess(self, **changes: Any) -> dict[str, Any]:
        return assess_family(self.bind(**({"separation": ENFORCED} | changes)))

    def economical(self) -> None:
        self.reports["G3"]["result"] = {"outcome": "economical", "reuses_to_repay": 1}

    def test_all_valid_and_enforced_is_pass_with_economics_apart(self) -> None:
        report = self.assess()
        self.assertEqual(report["overall"], "PASS", report["overall_reasons"])
        self.assertEqual([report["gate%d" % n] for n in range(1, 6)], ["PASS"] * 5)
        self.assertEqual(report["economics"]["g3_outcome"], "not_economical")
        self.assertEqual(
            report["economics"]["g2_comparison"],
            {"pairs": 3, "retrieval_faster_pairs": 1},
        )
        self.assertEqual(report["numeric_performance_claims"], "suppressed")
        self.assertEqual(report["prior_results"], "not_inherited")

    def test_claims_allowed_only_for_pass_and_economical(self) -> None:
        self.economical()
        self.assertEqual(self.assess()["numeric_performance_claims"], "allowed")
        self.economical()
        separation = copy.deepcopy(ENFORCED) | {"status": "not_established"}
        report = self.assess(separation=separation)
        self.assertEqual(report["overall"], "UNPROVEN")
        self.assertEqual(report["numeric_performance_claims"], "suppressed")

    def test_separation_not_enforced_is_unproven(self) -> None:
        for status in ("not_established", "violated"):
            with self.subTest(status=status):
                separation = copy.deepcopy(ENFORCED) | {"status": status}
                report = self.assess(separation=separation)
                self.assertEqual(report["overall"], "UNPROVEN")
                self.assertEqual(report["overall_reasons"], ["separation_" + status])
                self.assertEqual(report["gate4"], "PASS")
        report = assess_family(self.bind())
        self.assertEqual(report["overall"], "UNPROVEN")
        self.assertIn("separation_None", report["overall_reasons"])

    def test_clock_domains_must_be_consistent(self) -> None:
        (self.tmp / "G3" / "sweep-plan.json").write_text(
            '{"clock_domain": {"boot_id": "other", "time_namespace": "x"}}'
        )
        report = self.assess()
        self.assertEqual(report["overall"], "UNPROVEN")
        self.assertEqual(report["overall_reasons"], ["clock_domains_differ"])

    def test_missing_gate_is_unproven(self) -> None:
        runs = dict(self.runs)
        del runs["G5"]
        report = self.assess(runs=runs)
        self.assertEqual(report["gate5"], "UNPROVEN")
        self.assertEqual(report["overall"], "UNPROVEN")
        self.assertIn("gap:originals_missing", report["gate_reasons"]["G5"])
        self.assertIn("clock_domains_unknown", report["overall_reasons"])

    def test_complete_fail_is_fail_but_blocked_fail_is_unproven(self) -> None:
        self.reports["G2"] = self.report("G2", "FAIL")
        report = self.assess()
        self.assertEqual(report["gate2"], "FAIL")
        self.assertEqual(report["overall"], "FAIL")
        self.reports["G2"]["evidence_provenance"] = "synthetic"
        report = self.assess()
        self.assertEqual(report["gate2"], "UNPROVEN")
        self.assertEqual(report["overall"], "UNPROVEN")

    def test_synthetic_or_unbound_gate_never_passes(self) -> None:
        self.reports["G5"]["evidence_provenance"] = "synthetic"
        report = self.assess()
        self.assertEqual(report["gate5"], "UNPROVEN")
        self.assertEqual(report["overall"], "UNPROVEN")
        self.reports["G5"]["evidence_provenance"] = "controlled_capture"
        self.reports["G4"]["campaign_bundle_sha256"] = "e" * 64
        self.assertEqual(self.assess()["gate4"], "UNPROVEN")

    def test_execution_status_is_copied_apart_from_verdicts(self) -> None:
        separation = copy.deepcopy(ENFORCED)
        separation["gates"][3]["api_shutdown_status"] = "error"
        report = self.assess(separation=separation)
        self.assertEqual(
            report["execution_status"]["G4"]["api_shutdown_status"], "error"
        )
        self.assertEqual(report["overall"], "PASS")

    def test_foreign_records_are_refused(self) -> None:
        binding = self.bind(separation=ENFORCED)
        for bad in (
            {**binding, "nfs_family_binding_version": "9"},
            {**binding, "gates": binding["gates"][:4]},
            {**binding, "separation_status": "assumed"},
        ):
            with self.assertRaises(NfsFamilyReportError):
                assess_family(bad)


if __name__ == "__main__":
    unittest.main()

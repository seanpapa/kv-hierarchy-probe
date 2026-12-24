# SPDX-License-Identifier: Apache-2.0
"""Five-gate family binding tests; synthetic only, no Gate is assessed."""

# Standard
import copy
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest
from unittest import mock

# First Party
from kvprobe.nfs_family_binding import NfsFamilyBindingError, bind_family_runs
from kvprobe.nfs_family_contract import family_contract_sha256
from kvprobe.nfs_role_plan import (
    role_plan_sha256,
    write_execution_plan,
    write_role_plan,
)
from kvprobe.nfs_sweep_plan import sweep_plan_sha256

# Local
from nfs_envelope_fixtures import Campaign
from nfs_family_fixtures import ROLE_ENTRIES, FamilyFixture, facts_like_contract
from nfs_role_fixtures import campaign, contract, plan_spec


class FamilyBindingTests(FamilyFixture, unittest.TestCase):
    """Behavior promised by ``bind_family_runs``."""

    def test_complete_consistent_runs_are_unblocked_but_not_assessed(self) -> None:
        result = self.bind()
        self.assertEqual(result["blocking"], [])
        self.assertFalse(result["overall_pass_blocked"])
        self.assertEqual(result["overall"], "not_assessed")
        self.assertEqual(result["overall_rule"], "nfs_family_report")
        self.assertTrue(result["clock_domains_consistent"])
        for n in range(1, 6):
            self.assertEqual(result["gate%d" % n], "not_assessed")
        self.assertEqual(result["numeric_performance_claims"], "suppressed")
        self.assertEqual(result["prior_results"], "not_inherited")
        self.assertEqual(
            [r["reverified_decision"] for r in result["gates"]], ["PASS"] * 5
        )
        self.assertEqual(
            self.row(result, "G3")["measured_result"],
            {"outcome": "not_economical", "reuses_to_repay": None},
        )

    def test_clock_domains_differ_or_unknown(self) -> None:
        other = {
            "boot_id": "00000000-0000-0000-0000-00000000000f",
            "time_namespace": "x",
        }
        (self.tmp / "G2" / "sweep-plan.json").write_text(
            json.dumps({"clock_domain": other})
        )
        self.assertFalse(self.bind()["clock_domains_consistent"])
        (self.tmp / "G2" / "sweep-plan.json").unlink()
        result = self.bind()
        self.assertIsNone(result["clock_domains_consistent"])
        self.assertIsNone(self.row(result, "G2")["binding"]["clock_domain"])
        runs = dict(self.runs)
        del runs["G5"]
        (self.tmp / "G2" / "sweep-plan.json").write_text(
            json.dumps(
                {"clock_domain": self.row(self.bind(), "G1")["binding"]["clock_domain"]}
            )
        )
        self.assertIsNone(self.bind(runs=runs)["clock_domains_consistent"])

    def test_missing_gate_blocks_overall(self) -> None:
        runs = dict(self.runs)
        del runs["G5"]
        result = self.bind(runs=runs)
        self.assertEqual(self.row(result, "G5")["availability"], "missing")
        self.assertEqual(result["blocking"], ["G5:originals_missing"])
        self.assertTrue(result["overall_pass_blocked"])

    def test_disabled_g4_reverifier_is_a_gap(self) -> None:
        result = self.bind(reverifiers=self.fakes() | {"G4": None})
        self.assertEqual(
            self.row(result, "G4")["availability"], "reverifier_unavailable"
        )
        self.assertIn("G4:reverifier_unavailable", result["blocking"])

    def test_g4_default_is_the_sdk_port(self) -> None:
        fakes = self.fakes()
        del fakes["G4"]
        runs = self.runs | {
            "G4": {
                "originals": self.runs["G4"]["originals"],
                "model_config": "config.json",
                "serving_input": "input.json",
            }
        }
        with mock.patch(
            "kvprobe.nfs_family_binding.read_g4", return_value=self.reports["G4"]
        ) as port:
            result = self.bind(runs=runs, reverifiers=fakes)
        port.assert_called_once_with(
            Path(runs["G4"]["originals"]), Path("config.json"), Path("input.json")
        )
        self.assertEqual(self.row(result, "G4")["reverified_decision"], "PASS")
        self.assertEqual(result["blocking"], [])
        with mock.patch("kvprobe.nfs_family_binding.read_g4") as port:
            self.bind(reverifiers=fakes)
        port.assert_called_once_with(Path(self.runs["G4"]["originals"]), None, None)

    def test_refused_reverification_is_a_gap_not_a_fail(self) -> None:
        def refuse(run: dict[str, Any]) -> dict[str, Any]:
            raise ValueError("seal check failed")

        result = self.bind(reverifiers=self.fakes() | {"G2": refuse})
        row = self.row(result, "G2")
        self.assertEqual(row["availability"], "refused")
        self.assertIn("seal check failed", row["refusal"])
        self.assertEqual(
            row["blocks"], [{"kind": "gap", "reason": "reverification_refused"}]
        )
        self.assertIsNone(row["reverified_decision"])

    def test_fail_and_unproven_are_distinguished(self) -> None:
        self.reports["G1"] = self.report("G1", "FAIL")
        self.reports["G4"] = self.report("G4", "UNPROVEN")
        result = self.bind()
        self.assertEqual(
            self.row(result, "G1")["blocks"],
            [{"kind": "fail", "reason": "decision_fail"}],
        )
        self.assertEqual(
            self.row(result, "G4")["blocks"],
            [{"kind": "gap", "reason": "decision_unproven"}],
        )

    def test_saved_verdict_is_not_imported(self) -> None:
        called = []

        def reverify(run: dict[str, Any]) -> dict[str, Any]:
            called.append(run["originals"])
            return self.report("G1", "UNPROVEN")

        (self.tmp / "G1" / "role-report.json").write_text(
            json.dumps({"decision": "PASS"})
        )
        result = self.bind(reverifiers=self.fakes() | {"G1": reverify})
        self.assertEqual(called, [self.tmp / "G1"])
        self.assertEqual(self.row(result, "G1")["reverified_decision"], "UNPROVEN")

    def test_report_digest_conflicting_with_originals_blocks(self) -> None:
        self.reports["G2"]["role_plan_sha256"] = "f" * 64
        self.reports["G4"]["campaign_bundle_sha256"] = "e" * 64
        self.reports["G5"]["plan_sha256"] = "d" * 64
        result = self.bind()
        self.assertIn(
            "G2:report_plan_sha256_differs_from_originals", result["blocking"]
        )
        self.assertIn(
            "G4:report_bundle_sha256_differs_from_originals", result["blocking"]
        )
        self.assertIn(
            "G5:report_plan_sha256_differs_from_originals", result["blocking"]
        )

    def test_originals_bound_to_another_plan_block(self) -> None:
        other = self.tmp / "G3-other"
        other.mkdir()
        write_role_plan(
            other / "role-plan.json",
            plan_spec(self.family, "G3", ["entry-a"]),
            self.family,
        )
        (other / "family-contract.json").write_text(json.dumps(self.family))
        runs = self.runs | {"G3": {"originals": other, "seal_sha256": "0" * 64}}
        result = self.bind(runs=runs)
        self.assertIn("G3:plan_sha256_differs_from_execution_plan", result["blocking"])
        self.assertEqual(self.row(result, "G3")["blocks"][0]["kind"], "conflict")

    def test_campaign_with_another_contract_blocks(self) -> None:
        other = self.tmp / "other-family"
        other.mkdir()
        foreign = contract(other, quiet_min_ns=5)
        root = self.tmp / "G1-foreign"
        root.mkdir()
        write_role_plan(
            root / "role-plan.json",
            plan_spec(foreign, "G1", ["entry-a"]),
            foreign,
        )
        (root / "family-contract.json").write_text(json.dumps(foreign))
        runs = self.runs | {"G1": {"originals": root, "seal_sha256": "0" * 64}}
        result = self.bind(runs=runs)
        self.assertIn(
            "G1:family_contract_sha256_differs_from_contract", result["blocking"]
        )
        self.assertIn("G1:plan_sha256_differs_from_execution_plan", result["blocking"])

    def test_g4_g5_family_consistency_is_required(self) -> None:
        result = self.bind(reference_facts={})
        self.assertIn("G4:family_consistency_not_compared", result["blocking"])
        self.assertIn("G5:family_consistency_not_compared", result["blocking"])
        self.assertFalse(
            any(b.startswith(("G1:", "G2:", "G3:")) for b in result["blocking"])
        )
        differs = facts_like_contract(self.family) | {"quiet_min_ns": 5}
        missing = facts_like_contract(self.family) | {"warmup": None}
        result = self.bind(
            reference_facts={
                "G4": [facts_like_contract(self.family), differs],
                "G5": missing,
            }
        )
        self.assertEqual(
            self.row(result, "G4")["blocks"],
            [{"kind": "family", "reason": "family_facts_differ"}],
        )
        self.assertEqual(
            self.row(result, "G5")["blocks"],
            [{"kind": "gap", "reason": "family_facts_incomplete"}],
        )

    def test_non_controlled_provenance_never_counts(self) -> None:
        self.reports["G5"]["evidence_provenance"] = "synthetic"
        result = self.bind()
        self.assertIn("G5:provenance_synthetic", result["blocking"])

    def test_separation_is_copied_not_upgraded(self) -> None:
        separation = {"status": "not_established", "reasons": ["G4:tier_unobserved"]}
        result = self.bind(separation=separation)
        self.assertEqual(result["separation_status"], "not_established")
        self.assertEqual(result["separation"], separation)
        self.assertEqual(result["overall"], "not_assessed")
        with self.assertRaises(NfsFamilyBindingError):
            self.bind(separation={"status": "assumed"})

    def test_invalid_inputs_are_refused(self) -> None:
        with self.assertRaises(NfsFamilyBindingError):
            self.bind(runs={"G6": {"originals": self.tmp}})
        with self.assertRaises(NfsFamilyBindingError):
            self.bind(runs=self.runs | {"G1": {"originals": self.tmp / "G1"}})
        draft = copy.deepcopy(self.execution)
        draft["gates"][3]["plan_sha256"] = None
        with self.assertRaises(NfsFamilyBindingError):
            bind_family_runs(self.family, draft, self.runs)

    def test_inputs_unchanged(self) -> None:
        files = sorted(p for p in self.tmp.rglob("*") if p.is_file())
        before = {p: p.read_bytes() for p in files}
        family, execution = copy.deepcopy(self.family), copy.deepcopy(self.execution)
        self.bind()
        self.assertEqual({p: p.read_bytes() for p in files}, before)
        self.assertEqual((family, execution), (self.family, self.execution))


class DefaultReverifierTests(unittest.TestCase):
    """The defaults re-read real synthetic originals through the SDK assessors."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_g1_and_g5_defaults_read_originals(self) -> None:
        camp, seal, plan = campaign(self.tmp / "g1", "G1", ["entry-a"])
        family = json.loads((camp / "family-contract.json").read_bytes())
        (self.tmp / "g5").mkdir()
        envelope = Campaign(self.tmp / "g5")
        execution = write_execution_plan(
            self.tmp / "execution-plan.json",
            {
                "family_contract_sha256": family_contract_sha256(family),
                "gates": [
                    {
                        "gate": gate,
                        "plan_kind": "role_plan"
                        if gate in ROLE_ENTRIES
                        else "sweep_plan",
                        "plan_sha256": role_plan_sha256(plan, family)
                        if gate == "G1"
                        else sweep_plan_sha256(envelope.plan)
                        if gate == "G5"
                        else str(i) * 64,
                        "session_label": "s-" + gate.lower(),
                        "tier_label": "t-" + gate.lower(),
                    }
                    for i, gate in enumerate(family["execution_order"], 1)
                ],
            },
            family,
        )
        result = bind_family_runs(
            family,
            execution,
            {
                "G1": {"originals": camp, "seal_sha256": seal},
                "G5": {"originals": envelope.root},
            },
        )
        g1, g5 = result["gates"][0], result["gates"][4]
        self.assertEqual(g1["availability"], "reverified")
        self.assertEqual(g1["binding"]["conflicts"], [])
        self.assertEqual(g5["availability"], "reverified")
        self.assertEqual(g5["binding"]["conflicts"], [])
        self.assertIn("G1:provenance_synthetic", result["blocking"])
        self.assertIn("G5:provenance_synthetic", result["blocking"])
        for gate in ("G2", "G3", "G4"):
            self.assertIn(gate + ":originals_missing", result["blocking"])
        self.assertEqual(result["overall"], "not_assessed")

    def test_g5_with_seal_is_read_as_sealed_campaign(self) -> None:
        (self.tmp / "g5").mkdir()
        envelope = Campaign(self.tmp / "g5")
        family = contract(self.tmp)
        result = bind_family_runs(
            family,
            self.execution_for(family, {"G5": sweep_plan_sha256(envelope.plan)}),
            {"G5": {"originals": envelope.root, "seal_sha256": "0" * 64}},
        )
        g5 = result["gates"][4]
        self.assertEqual(g5["availability"], "refused")
        self.assertIn("seal", g5["refusal"])

    def execution_for(self, family: dict, digests: dict[str, str]) -> dict:
        """Written execution plan with the given digests, placeholders elsewhere."""
        return write_execution_plan(
            self.tmp / "execution-plan.json",
            {
                "family_contract_sha256": family_contract_sha256(family),
                "gates": [
                    {
                        "gate": gate,
                        "plan_kind": "role_plan"
                        if gate in ROLE_ENTRIES
                        else "sweep_plan",
                        "plan_sha256": digests.get(gate, str(i) * 64),
                        "session_label": "s-" + gate.lower(),
                        "tier_label": "t-" + gate.lower(),
                    }
                    for i, gate in enumerate(family["execution_order"], 1)
                ],
            },
            family,
        )

    def test_wrong_seal_is_refused(self) -> None:
        camp, _, plan = campaign(self.tmp / "g1", "G1", ["entry-a"])
        family = json.loads((camp / "family-contract.json").read_bytes())
        execution = write_execution_plan(
            self.tmp / "execution-plan.json",
            {
                "family_contract_sha256": family_contract_sha256(family),
                "gates": [
                    {
                        "gate": gate,
                        "plan_kind": "role_plan"
                        if gate in ROLE_ENTRIES
                        else "sweep_plan",
                        "plan_sha256": role_plan_sha256(plan, family)
                        if gate == "G1"
                        else str(i) * 64,
                        "session_label": "s-" + gate.lower(),
                        "tier_label": "t-" + gate.lower(),
                    }
                    for i, gate in enumerate(family["execution_order"], 1)
                ],
            },
            family,
        )
        result = bind_family_runs(
            family, execution, {"G1": {"originals": camp, "seal_sha256": "0" * 64}}
        )
        self.assertEqual(result["gates"][0]["availability"], "refused")


if __name__ == "__main__":
    unittest.main()

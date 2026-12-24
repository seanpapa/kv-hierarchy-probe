# SPDX-License-Identifier: Apache-2.0
"""Synthetic G1-G3 role producer and qualification tests; nothing is measured."""

# Standard
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

# First Party
from kvprobe.nfs_envelope_producer import seal_campaign
from kvprobe.nfs_role_qualification import (
    NfsRoleQualificationError,
    assess_role_campaign,
)

# Local
from nfs_role_fixtures import campaign


class RoleQualificationTests(unittest.TestCase):
    """End-to-end producer -> seal -> offline assessment on synthetic runs."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.count = 0

    def run_gate(self, gate: str, entries: list[str], **kwargs: Any) -> dict:
        """Run a campaign in a fresh directory and assess it."""
        self.count += 1
        camp, seal, _ = campaign(self.tmp / str(self.count), gate, entries, **kwargs)
        return assess_role_campaign(camp, seal)

    def reasons(self, report: dict, role: str) -> list[str]:
        """Collected reasons of every attempt with that role."""
        return [
            x for a in report["attempts"] if a["role"] == role for x in a["reasons"]
        ]

    # Positive paths ---------------------------------------------------------

    def test_g1_synthetic_pass_only(self) -> None:
        """A complete G1 run is a synthetic PASS; gate1 stays not_assessed."""
        report = self.run_gate("G1", ["entry-a"])
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["synthetic_decision"], "PASS")
        for gate in ("gate1", "gate2", "gate3", "gate4", "gate5", "overall"):
            self.assertEqual(report[gate], "not_assessed")
        self.assertEqual(report["prior_results"], "not_inherited")
        hit = next(a for a in report["attempts"] if a["role"] == "nfs_hit")
        self.assertEqual(hit["completed_read_bytes"], 8192)
        self.assertEqual(hit["correctness"], "matches_recompute")
        self.assertEqual(
            report["service_wording"], "NFS service after the explicit upper-tier clear"
        )

    def test_controlled_label_writes_only_its_gate(self) -> None:
        """controlled_capture writes gate1 only; nothing else changes."""
        report = self.run_gate("G1", ["entry-a"], provenance="controlled_capture")
        self.assertEqual(report["gate1"], report["decision"])
        self.assertNotIn("synthetic_decision", report)
        self.assertEqual(report["gate4"], "not_assessed")
        self.assertEqual(report["overall"], "not_assessed")

    def test_g2_pairs_keep_slower_retrieval(self) -> None:
        """A valid G2 with slower retrieval stays PASS and says so."""
        report = self.run_gate("G2", ["entry-a", "entry-b"], slow_serving=True)
        self.assertEqual(report["synthetic_decision"], "PASS")
        self.assertEqual(len(report["pairs"]), 2)
        self.assertTrue(all(p["valid"] for p in report["pairs"]))
        self.assertEqual(report["result"]["retrieval_faster_pairs"], 0)
        self.assertEqual(report["result"]["observation"], "application_first_output")

    def test_g3_assumption_and_measured_count_are_separate(self) -> None:
        """expected_reuses stays 2 while the measured count is the planned one."""
        report = self.run_gate(
            "G3",
            ["entry-a"],
            reuse_attempts_per_entry=3,
            cost_boundary={"store_end": "ready", "clear": "included"},
        )
        econ = report["admission"]["economics"]
        self.assertEqual(econ["expected_reuses"], 2)
        self.assertEqual(econ["expected_reuses_kind"], "ex_ante_workload_assumption")
        self.assertEqual(econ["measured_reuse_attempts"], 3)
        self.assertEqual(econ["planned_reuse_attempts"], 3)
        self.assertIn(econ["outcome"], ("economical", "not_economical"))
        self.assertEqual(report["synthetic_decision"], "PASS")
        self.assertEqual(len(report["attempts"]), 2 + 2 * 3)

    def test_g3_unfavourable_result_is_kept(self) -> None:
        """A slow reuse (no saving) is not_economical, decision still PASS."""
        report = self.run_gate("G3", ["entry-a"], slow_serving=True)
        self.assertEqual(report["admission"]["economics"]["outcome"], "not_economical")
        self.assertEqual(report["decision"], "PASS")

    # Rejections: serving ----------------------------------------------------

    def test_serving_faults_block_qualification(self) -> None:
        """Missing clear, partial/foreign read, scope, RPC, bytes: UNPROVEN."""
        cases = {
            "clear-left": "explicit_clear_not_established",
            "clear-fails": "attempt_failed",
            "short-read": "partial_payload",
            "no-read": "no_completed_read",
            "foreign-read": "contamination:read_by_other_process",
            "stranger": "contamination:foreign_process_in_scope_before",
            "rpc-timeout": "rpc_error_or_timeout",
            "wrong-bytes": "read_bytes_differ_from_store",
            "short-write": "store_write_incomplete",
            "no-ready": "store_ready_missing",
            "quiet-rpc": "quiet_before_read_rpc_activity",
            "late-ready": "clear_before_store_ready",
        }
        for fault, reason in cases.items():
            with self.subTest(fault=fault):
                report = self.run_gate("G1", ["entry-a"], faults=(fault,))
                self.assertEqual(report["decision"], "UNPROVEN")
                found = [x for a in report["attempts"] for x in a["reasons"]]
                self.assertIn(reason, found)
                self.assertEqual(report["synthetic_decision"], "UNPROVEN")

    def test_wrong_output_fails_only_against_valid_recompute(self) -> None:
        """Wrong output vs. a valid recompute is FAIL; vs. unknown cache, UNPROVEN."""
        self.assertEqual(
            self.run_gate("G1", ["entry-a"], wrong=True)["decision"], "FAIL"
        )
        report = self.run_gate(
            "G1", ["entry-a"], wrong=True, recompute_faults=("cache-unknown",)
        )
        self.assertEqual(report["decision"], "UNPROVEN")
        self.assertIn("recompute_reference_not_valid", self.reasons(report, "nfs_hit"))

    def test_quiet_below_family_duration(self) -> None:
        """Quiet windows shorter than the contract duration are UNPROVEN."""
        report = self.run_gate("G1", ["entry-a"], quiet_min_ns=10**12)
        self.assertIn(
            "quiet_before_below_family_duration", self.reasons(report, "nfs_hit")
        )

    def test_missing_process_or_attempts_stay_visible(self) -> None:
        """A process that never ran leaves its attempts as not_recorded."""
        report = self.run_gate("G1", ["entry-a"], skip=("recompute",))
        rec = next(a for a in report["attempts"] if a["role"] == "recompute")
        self.assertEqual(rec["recorded"], "not_recorded")
        self.assertEqual(rec["status"], "UNPROVEN")
        self.assertEqual(rec["reasons"], ["attempt_not_recorded"])
        self.assertEqual(report["decision"], "UNPROVEN")
        self.assertIn("process_order_unknown", report["process_order_reasons"])

    def test_g2_gpu_snapshots_required(self) -> None:
        """G2 arms without exclusive GPU snapshots are not valid pairs."""
        report = self.run_gate("G2", ["entry-a", "entry-b"], faults=("gpu-shared",))
        self.assertIn(
            "gpu_before_not_exclusive_to_attempt_process",
            self.reasons(report, "nfs_hit"),
        )
        self.assertFalse(any(p["valid"] for p in report["pairs"]))
        self.assertIsNone(report["result"])
        report = self.run_gate(
            "G2", ["entry-a", "entry-b"], recompute_faults=("gpu-missing",)
        )
        self.assertIn("gpu_before_missing", self.reasons(report, "recompute"))

    def test_runtime_and_tamper_refusals(self) -> None:
        """Missing runtime is UNPROVEN; a changed original fails the seal."""
        report = self.run_gate("G1", ["entry-a"], faults=("runtime-missing",))
        self.assertIn("serving_runtime_missing", self.reasons(report, "nfs_hit"))
        self.count += 1
        camp, seal, _ = campaign(self.tmp / str(self.count), "G1", ["entry-a"])
        path = camp / "attempts" / "e00-recompute.json"
        record = json.loads(path.read_bytes())
        record["status"] = "completed"
        path.write_text(json.dumps({**record, "error": "x"}))
        with self.assertRaisesRegex(NfsRoleQualificationError, "seal"):
            assess_role_campaign(camp, seal)

    def test_foreign_contract_is_refused(self) -> None:
        """A campaign whose plan names another contract cannot be assessed."""
        self.count += 1
        camp, seal, _ = campaign(self.tmp / str(self.count), "G1", ["entry-a"])
        contract = json.loads((camp / "family-contract.json").read_bytes())
        contract["family_id"] = "other"
        (camp / "seal.json").unlink()
        (camp / "family-contract.json").write_text(json.dumps(contract))
        seal_campaign(camp)
        digest = sha256((camp / "seal.json").read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            assess_role_campaign(camp, digest)

    def test_failed_clear_is_recorded_as_not_cleared(self) -> None:
        """M5 and the attempt record keep a left-over clear as not cleared."""
        self.count += 1
        camp, _, _ = campaign(
            self.tmp / str(self.count), "G1", ["entry-a"], faults=("clear-left",)
        )
        m5 = json.loads((camp / "sources/e00-nfs-hit/m5.json").read_bytes())
        self.assertIs(m5["cleared"], False)
        self.assertIsNone(m5["completed_ns"])
        record = json.loads((camp / "attempts/e00-nfs-hit.json").read_bytes())
        self.assertIsNone(record["clear_interval_ns"])

    def test_producer_refuses_foreign_inputs(self) -> None:
        """Inputs that do not hash to the planned prompts are refused before running."""
        from kvprobe.nfs_role_producer import NfsRoleProducerError, run_role_process
        from nfs_envelope_fixtures import INPUTS, params
        from nfs_role_fixtures import WARMUP, Engine, Hooks

        self.count += 1
        camp, _, _ = campaign(
            self.tmp / str(self.count), "G1", ["entry-a"], skip=("recompute", "serving")
        )
        hooks = Hooks("recompute", {})
        with self.assertRaisesRegex(NfsRoleProducerError, "planned prompts"):
            run_role_process(
                camp,
                "recompute",
                {"entry-a": INPUTS["entry-b"]},
                WARMUP,
                Engine(hooks),
                params(),
                hooks,
            )


if __name__ == "__main__":
    unittest.main()

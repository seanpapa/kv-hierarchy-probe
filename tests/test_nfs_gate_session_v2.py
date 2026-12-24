# SPDX-License-Identifier: Apache-2.0
"""Gate session record 0.2.0 (several serving processes); synthetic only."""

# Standard
import copy
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

# First Party
from kvprobe.nfs_family_contract import family_contract_sha256
from kvprobe.nfs_role_plan import (
    NfsRolePlanError,
    validate_gate_session_record,
    verify_gate_separation,
    write_execution_plan,
)

# Local
from nfs_role_fixtures import contract
from test_nfs_role_plan import session


def _multi(record: dict[str, Any], groups: int = 3) -> dict[str, Any]:
    """Turn a 0.1.0 record into 0.2.0 with ``groups`` sequential servers."""
    serving = record.pop("serving")
    rows = []
    for i in range(groups):
        rows.append(
            {
                **serving,
                "pid": serving["pid"] * 100 + i,
                "start_ticks": serving["start_ticks"] * 100 + i,
                "started_ns": serving["started_ns"] + 40 + 10 * i,
                "ended_ns": serving["started_ns"] + 45 + 10 * i,
                "label": "capacity-%03d" % i,
                "collection_status": "observed",
                "api_shutdown_status": "incomplete",
            }
        )
    return {
        **record,
        "nfs_gate_session_version": "0.2.0-experimental",
        "serving_processes": rows,
    }


class GateSessionV2Tests(unittest.TestCase):
    """Behavior promised by ``validate_gate_session_record`` and the verifier."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.family = contract(self.tmp)
        self.plan = write_execution_plan(
            self.tmp / "exec.json",
            {
                "family_contract_sha256": family_contract_sha256(self.family),
                "gates": [
                    {
                        "gate": g,
                        "plan_kind": "role_plan"
                        if g in ("G1", "G2", "G3")
                        else "sweep_plan",
                        "plan_sha256": str(i) * 64,
                        "session_label": "session-" + g,
                        "tier_label": "tier-" + g,
                    }
                    for i, g in enumerate(self.family["execution_order"], 1)
                ],
            },
            self.family,
        )

    def records(self) -> list[dict[str, Any]]:
        """0.1.0 records for G1-G3 and G5, a 0.2.0 record for G4."""
        rows = [
            session(gate, self.plan, 1000 * (i + 1), 10 * (i + 1))
            for i, gate in enumerate(self.family["execution_order"])
        ]
        rows[3] = _multi(rows[3])
        return rows

    def verify(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        return verify_gate_separation(self.plan, self.family, records)

    def test_mixed_versions_with_three_g4_servers_are_enforced(self) -> None:
        result = self.verify(self.records())
        self.assertEqual(result["status"], "enforced", result["reasons"])
        self.assertEqual(result["gate_verdicts"], "not_assessed")

    def test_each_serving_process_is_checked(self) -> None:
        records = self.records()
        records[3]["serving_processes"][1]["started_ns"] = None
        result = self.verify(records)
        self.assertEqual(result["status"], "not_established")
        self.assertEqual(
            result["reasons"], ["G4:serving:capacity-001_process_identity_unknown"]
        )
        records = self.records()
        records[3]["serving_processes"][2]["process_group_empty"] = False
        self.assertEqual(
            self.verify(records)["reasons"],
            ["G4:serving:capacity-002_exit_not_observed"],
        )

    def test_reused_serving_process_is_violated(self) -> None:
        records = self.records()
        first = records[0]["serving"]
        records[3]["serving_processes"][0].update(
            pid=first["pid"], start_ticks=first["start_ticks"]
        )
        result = self.verify(records)
        self.assertEqual(result["status"], "violated")
        self.assertIn("G4:serving:capacity-000_process_reused", result["violations"])

    def test_gate_interval_spans_all_processes(self) -> None:
        records = self.records()
        last = records[3]["serving_processes"][2]
        last["ended_ns"] = records[4]["recompute"]["started_ns"] + 1
        records[4]["serving"]["started_ns"] = last["ended_ns"] - 2
        result = self.verify(records)
        self.assertIn("G5:overlaps_previous_gate", result["violations"])

    def test_0_1_0_results_are_unchanged(self) -> None:
        records = [
            session(gate, self.plan, 1000 * (i + 1), 10 * (i + 1))
            for i, gate in enumerate(self.family["execution_order"])
        ]
        self.assertEqual(self.verify(records)["status"], "enforced")
        records[3]["serving"] = None
        self.assertEqual(
            self.verify(records)["reasons"], ["G4:serving_process_unobserved"]
        )

    def test_malformed_records_are_refused(self) -> None:
        good = self.records()[3]
        cases = []
        empty = copy.deepcopy(good)
        empty["serving_processes"] = []
        cases.append(empty)
        twice = copy.deepcopy(good)
        twice["serving_processes"][1]["label"] = "capacity-000"
        cases.append(twice)
        both = copy.deepcopy(good)
        both["serving"] = None
        cases.append(both)
        extra = copy.deepcopy(good)
        extra["serving_processes"][0]["note"] = "x"
        cases.append(extra)
        old_with_list = copy.deepcopy(good)
        old_with_list["nfs_gate_session_version"] = "0.1.0-experimental"
        cases.append(old_with_list)
        future = copy.deepcopy(good)
        future["nfs_gate_session_version"] = "0.3.0-experimental"
        cases.append(future)
        for case in cases:
            with self.subTest(case=case.get("nfs_gate_session_version")):
                with self.assertRaises(NfsRolePlanError):
                    validate_gate_session_record(case)
        self.assertIs(validate_gate_session_record(good), good)


if __name__ == "__main__":
    unittest.main()

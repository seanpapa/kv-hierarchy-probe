# SPDX-License-Identifier: Apache-2.0
"""Role plan, execution plan and Gate separation tests; synthetic only."""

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
    derived_sweep_specification,
    planned_attempts,
    validate_execution_plan,
    validate_role_plan,
    verify_gate_separation,
    write_execution_plan,
    write_role_plan,
)
from kvprobe.nfs_sweep_plan import validate_sweep_plan

# Local
from nfs_role_fixtures import DOMAIN, contract, plan_spec


def undecided(family: dict[str, Any], gate: str, entries: list[str]) -> dict:
    """A draft with every Gate-specific decision left null."""
    spec = plan_spec(family, gate, entries)
    if gate == "G2":
        spec["workload"]["pair_count"] = None
    if gate == "G3":
        spec["workload"].update(
            entry_count=None, reuse_attempts_per_entry=None, cost_boundary=None
        )
    spec["process_order"] = None
    spec["budget"] = dict.fromkeys(spec["budget"])
    return spec


def session(gate: str, plan: dict, base: int, pid: int, **changes: Any) -> dict:
    """An observed session record for one Gate."""
    row = next(r for r in plan["gates"] if r["gate"] == gate)
    proc = {
        "pid": pid,
        "start_ticks": 100 + pid,
        "started_ns": base,
        "ended_ns": base + 10,
        "returncode": 0,
        "timed_out": False,
        "process_group_empty": True,
    }
    record = {
        "nfs_gate_session_version": "0.1.0-experimental",
        "gate": gate,
        "session_label": row["session_label"],
        "tier_label": row["tier_label"],
        "plan_sha256": row["plan_sha256"],
        "serving": dict(proc),
        "recompute": {
            **proc,
            "pid": pid + 1,
            "start_ticks": 200 + pid,
            "started_ns": base + 20,
            "ended_ns": base + 30,
            "cache_disabled": True,
        },
        "tier": {"device": 55, "inode": 1000 + pid, "entries_at_start": 0},
        "collection_status": "observed",
        "api_shutdown_status": "incomplete",
    }
    record.update(changes)
    return record


class RolePlanTests(unittest.TestCase):
    """Plan validation and attempt derivation."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.family = contract(self.tmp)

    def test_undecided_values_are_pending_not_defaulted(self) -> None:
        """Pair count, entry/reuse counts, cost boundary, order, budget are required."""
        pending = validate_role_plan(
            undecided(self.family, "G3", ["entry-a"]), self.family, draft=True
        )
        self.assertEqual(
            pending,
            [
                "workload.entry_count",
                "workload.reuse_attempts_per_entry",
                "workload.cost_boundary",
                "process_order",
                "budget.recompute_seconds",
                "budget.serving_seconds",
                "budget.retrieval_seconds",
                "budget.max_retries",
            ],
        )
        self.assertIn(
            "workload.pair_count",
            validate_role_plan(
                undecided(self.family, "G2", ["entry-a"]), self.family, draft=True
            ),
        )
        with self.assertRaisesRegex(NfsRolePlanError, "pending"):
            write_role_plan(
                self.tmp / "p.json",
                undecided(self.family, "G2", ["entry-a"]),
                self.family,
            )

    def test_written_plan_with_pending_field_is_refused(self) -> None:
        """A written plan cannot carry an undecided value, even with no attempts."""
        plan = write_role_plan(
            self.tmp / "g2.json",
            plan_spec(self.family, "G2", ["entry-a", "entry-b"]),
            self.family,
        )
        bad = copy.deepcopy(plan)
        bad["workload"]["pair_count"] = None
        bad["attempts"] = None
        with self.assertRaisesRegex(NfsRolePlanError, "pending"):
            validate_role_plan(bad, self.family)

    def test_attempts_are_derived_and_tamper_refused(self) -> None:
        """Omitted, added, reordered or relabelled attempts are refused."""
        plan = write_role_plan(
            self.tmp / "g3.json", plan_spec(self.family, "G3", ["entry-a"]), self.family
        )
        self.assertEqual(
            [a["role"] for a in plan["attempts"]],
            [
                "recompute_s",
                "store_s",
                "recompute_r",
                "reuse_r",
                "recompute_r",
                "reuse_r",
            ],
        )
        for change in (
            lambda a: a.pop(),
            lambda a: a.append(dict(a[0], attempt_id="extra")),
            lambda a: a.reverse(),
            lambda a: a[1].update(role="reuse_r"),
        ):
            bad = copy.deepcopy(plan)
            change(bad["attempts"])
            with self.subTest(change=change), self.assertRaises(NfsRolePlanError):
                validate_role_plan(bad, self.family)

    def test_contract_bindings_are_enforced(self) -> None:
        """Foreign contract, geometry, prompts, assumption and context are checked."""
        cases = {
            "foreign": lambda s: s.update(family_contract_sha256="0" * 64),
            "context": lambda s: s["entries"][0].update(context_tokens=64),
            "duplicate prompt": lambda s: s["entries"].append(
                dict(s["entries"][0], entry_id="entry-z")
            ),
            "gate": lambda s: s.update(gate="G4"),
            "provenance": lambda s: s.update(provenance="retained_replay"),
            "order": lambda s: s.update(process_order=["serving", "serving"]),
            "retries": lambda s: s["budget"].update(max_retries=-1),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                spec = plan_spec(self.family, "G1", ["entry-a"])
                change(spec)
                with self.assertRaises(NfsRolePlanError):
                    validate_role_plan(spec, self.family, draft=True)
        g3 = plan_spec(self.family, "G3", ["entry-a"])
        g3["workload"]["expected_reuses"] = 3
        with self.assertRaisesRegex(NfsRolePlanError, "ex-ante"):
            validate_role_plan(g3, self.family, draft=True)
        g2 = plan_spec(self.family, "G2", ["entry-a", "entry-b"])
        g2["workload"]["context_tokens"] = 64
        with self.assertRaises(NfsRolePlanError):
            validate_role_plan(g2, self.family, draft=True)
        g1 = plan_spec(self.family, "G1", ["entry-a"])
        g1["workload"]["entries"] = 2
        with self.assertRaises(NfsRolePlanError):
            validate_role_plan(g1, self.family, draft=True)
        with self.assertRaises(NfsRolePlanError):
            planned_attempts("G2", ["entry-a"], {"pair_count": 2})

    def test_derived_sweep_plan_has_one_batch_per_nfs_attempt(self) -> None:
        """Every NFS-hit/reuse attempt is a concurrency-1 batch with its own ID."""
        plan = write_role_plan(
            self.tmp / "g3.json", plan_spec(self.family, "G3", ["entry-a"]), self.family
        )
        spec = derived_sweep_specification(plan, self.family, DOMAIN, "a" * 64)
        sweep = validate_sweep_plan(
            {
                **spec,
                "nfs_sweep_plan_version": "0.1.0-experimental",
                "created_ns": 1,
                "clock": "CLOCK_MONOTONIC",
            }
        )
        self.assertEqual(
            [b["batch_id"] for b in sweep["envelope_batches"]],
            ["a00-reuse-r-00", "a00-reuse-r-01"],
        )
        self.assertEqual(sweep["upper_tier_capacity_bytes"], 16384)


class GateSeparationTests(unittest.TestCase):
    """S5: fresh session and tier per Gate, from observations only."""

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

    def records(self, **changes: dict) -> list[dict]:
        """Observed records for all five Gates, in order."""
        rows = []
        for i, gate in enumerate(self.family["execution_order"]):
            rows.append(
                session(
                    gate,
                    self.plan,
                    1000 * (i + 1),
                    10 * (i + 1),
                    **changes.get(gate, {}),
                )
            )
        return rows

    def test_observed_fresh_sessions_are_enforced(self) -> None:
        """All Gates observed distinct and sequential: enforced, no verdict."""
        result = verify_gate_separation(self.plan, self.family, self.records())
        self.assertEqual(result["status"], "enforced")
        self.assertEqual(result["gate_verdicts"], "not_assessed")
        self.assertEqual(result["gates"][0]["api_shutdown_status"], "incomplete")

    def test_declared_only_or_unknown_is_not_established(self) -> None:
        """A missing record or unknown observation never counts as fresh."""
        rows = self.records()[:-1]
        self.assertEqual(
            verify_gate_separation(self.plan, self.family, rows)["status"],
            "not_established",
        )
        for change in (
            {"tier": None},
            {"tier": {"device": 55, "inode": 1, "entries_at_start": None}},
            {"serving": None},
        ):
            with self.subTest(change=change):
                result = verify_gate_separation(
                    self.plan, self.family, self.records(G2=change)
                )
                self.assertEqual(result["status"], "not_established")
        cache = self.records()
        cache[0]["recompute"]["cache_disabled"] = None
        self.assertIn(
            "G1:recompute_cache_disabled_not_observed",
            verify_gate_separation(self.plan, self.family, cache)["reasons"],
        )

    def test_shared_or_overlapping_sessions_are_violations(self) -> None:
        """Reused tier/process, non-empty tier or overlap are violations."""
        rows = self.records()
        rows[1]["tier"] = dict(rows[0]["tier"])
        self.assertIn(
            "G2:tier_reused",
            verify_gate_separation(self.plan, self.family, rows)["violations"],
        )
        rows = self.records()
        rows[2]["serving"] = dict(rows[1]["serving"])
        result = verify_gate_separation(self.plan, self.family, rows)
        self.assertIn("G3:serving_process_reused", result["violations"])
        rows = self.records(
            G4={"tier": {"device": 55, "inode": 9, "entries_at_start": 3}}
        )
        self.assertIn(
            "G4:tier_not_empty_at_start",
            verify_gate_separation(self.plan, self.family, rows)["violations"],
        )
        rows = self.records()
        rows[1]["serving"]["started_ns"] = rows[0]["recompute"]["ended_ns"] - 1
        self.assertEqual(
            verify_gate_separation(self.plan, self.family, rows)["status"], "violated"
        )

    def test_plan_and_record_bindings(self) -> None:
        """Order, kinds, labels and record bindings are refused when wrong."""
        bad = copy.deepcopy(self.plan)
        bad["gates"].reverse()
        with self.assertRaises(NfsRolePlanError):
            validate_execution_plan(bad, self.family)
        bad = copy.deepcopy(self.plan)
        bad["gates"][0]["plan_kind"] = "sweep_plan"
        with self.assertRaises(NfsRolePlanError):
            validate_execution_plan(bad, self.family)
        bad = copy.deepcopy(self.plan)
        bad["gates"][1]["tier_label"] = bad["gates"][0]["tier_label"]
        with self.assertRaises(NfsRolePlanError):
            validate_execution_plan(bad, self.family)
        rows = self.records()
        rows[0]["plan_sha256"] = "f" * 64
        with self.assertRaises(NfsRolePlanError):
            verify_gate_separation(self.plan, self.family, rows)
        rows = self.records()
        rows.append(dict(rows[0]))
        with self.assertRaises(NfsRolePlanError):
            verify_gate_separation(self.plan, self.family, rows)


if __name__ == "__main__":
    unittest.main()

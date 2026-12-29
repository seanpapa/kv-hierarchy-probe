# SPDX-License-Identifier: Apache-2.0
"""Synthetic G1-G5 originals and fake reverifiers for family binding tests.

Every file here is synthetic: role campaigns hold only the contract, role
plan and sweep-plan clock domain; G4/G5 hold only their sweep plans. The fake
reverifiers return reports shaped like each Gate's assessor output.
"""

# Standard
import copy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any

# First Party
from kvprobe.nfs_family_binding import bind_family_runs
from kvprobe.nfs_family_contract import family_contract_sha256
from kvprobe.nfs_role_plan import (
    role_plan_sha256,
    write_execution_plan,
    write_role_plan,
)
from kvprobe.nfs_sweep_plan import sweep_plan_sha256, write_sweep_plan

# Local
from nfs_envelope_fixtures import plan_specification
from nfs_role_fixtures import contract, plan_spec

#: Clock domain of ``plan_specification`` sweep plans.
DOMAIN = plan_specification(("c1",))["clock_domain"]
ROLE_ENTRIES = {
    "G1": ["entry-a"],
    "G2": ["entry-a", "entry-b"],
    "G3": ["entry-a", "entry-b"],
}


def facts_like_contract(family: dict[str, Any]) -> dict[str, Any]:
    """Facts equal to the contract (what a consistent retained run shows)."""
    common = family["common"]
    return {
        "source": "synthetic",
        "model_files": common["model_files"],
        "runtime_packages": common["runtime_packages"],
        "serving_runtime": common["serving_runtime"],
        "upper_tier_bytes": common["upper_tier_bytes"],
        "entries": [common["entry"]],
        "sampling": common["sampling"],
        "warmup": common["warmup"],
        "quiet_min_ns": common["measurement"]["quiet_min_ns"],
        "allowed_shortfall_bytes": common["measurement"]["allowed_shortfall_bytes"],
        "allowed_excess_bytes": common["measurement"]["allowed_excess_bytes"],
    }


class FamilyFixture:
    """Mixin for ``unittest.TestCase``: synthetic runs and a ``bind`` helper."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.family = contract(self.tmp)
        self.digest = family_contract_sha256(self.family)
        self.runs: dict[str, dict[str, Any]] = {}
        self.digests: dict[str, str] = {}
        for gate, entries in ROLE_ENTRIES.items():
            root = self.tmp / gate
            root.mkdir()
            plan = write_role_plan(
                root / "role-plan.json",
                plan_spec(self.family, gate, entries),
                self.family,
            )
            (root / "family-contract.json").write_text(json.dumps(self.family))
            (root / "sweep-plan.json").write_text(json.dumps({"clock_domain": DOMAIN}))
            self.digests[gate] = role_plan_sha256(plan, self.family)
            self.runs[gate] = {"originals": root, "seal_sha256": "0" * 64}
        g4 = self.tmp / "G4"
        g4.mkdir()
        g4_plan = write_sweep_plan(g4 / "plan.json", plan_specification(("c1",)))
        (g4 / "bundle.json").write_text(json.dumps({"plan": g4_plan}))
        self.bundle_sha256 = sha256((g4 / "bundle.json").read_bytes()).hexdigest()
        self.digests["G4"] = sweep_plan_sha256(g4_plan)
        self.runs["G4"] = {"originals": g4}
        g5 = self.tmp / "G5"
        g5.mkdir()
        g5_plan = write_sweep_plan(g5 / "plan.json", plan_specification(("c1", "c2")))
        self.digests["G5"] = sweep_plan_sha256(g5_plan)
        self.runs["G5"] = {"originals": g5}
        self.execution = write_execution_plan(
            self.tmp / "execution-plan.json",
            {
                "family_contract_sha256": self.digest,
                "gates": [
                    {
                        "gate": gate,
                        "plan_kind": "role_plan"
                        if gate in ROLE_ENTRIES
                        else "sweep_plan",
                        "plan_sha256": self.digests[gate],
                        "session_label": "s-" + gate.lower(),
                        "tier_label": "t-" + gate.lower(),
                    }
                    for gate in self.family["execution_order"]
                ],
            },
            self.family,
        )
        self.reports = {gate: self.report(gate) for gate in self.digests}
        self.facts = {
            "G4": [facts_like_contract(self.family)] * 3,
            "G5": facts_like_contract(self.family),
        }

    def report(self, gate: str, decision: str = "PASS") -> dict[str, Any]:
        """A report shaped like that Gate's assessor output."""
        if gate in ROLE_ENTRIES:
            return {
                "gate": gate,
                "decision": decision,
                "evidence_provenance": "controlled_capture",
                "family_contract_sha256": self.digest,
                "role_plan_sha256": self.digests[gate],
                "result": {"outcome": "not_economical", "reuses_to_repay": None}
                if gate == "G3"
                else {"pairs": 3, "retrieval_faster_pairs": 1}
                if gate == "G2"
                else None,
            }
        if gate == "G4":
            return {
                "gate4": decision,
                "measurement_provenance": "controlled_capture",
                "campaign_bundle_sha256": self.bundle_sha256,
                "capacity_basis": "nominal",
            }
        return {
            "decision": decision,
            "evidence_provenance": "controlled_capture",
            "plan_sha256": self.digests["G5"],
            "required_levels": [1, 2],
            "qualified_envelope": {"min_concurrency": 1, "max_concurrency": 2},
        }

    def fakes(self) -> dict[str, Any]:
        """Reverifiers returning the current ``self.reports`` entries."""
        return {
            g: (lambda run, g=g: copy.deepcopy(self.reports[g])) for g in self.reports
        }

    def bind(self, **changes: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "reverifiers": self.fakes(),
            "reference_facts": self.facts,
        }
        return bind_family_runs(
            self.family,
            self.execution,
            changes.pop("runs", self.runs),
            **(args | changes),
        )

    def row(self, result: dict[str, Any], gate: str) -> dict[str, Any]:
        return next(r for r in result["gates"] if r["gate"] == gate)

# SPDX-License-Identifier: Apache-2.0
"""Evidence 0.7.0: family run ingest and report, on synthetic runs only.

The family run directories here hold synthetic contract, plan and campaign
files; reverifiers are fakes except where a test needs the real G4 reader to
refuse. A ``controlled_capture`` label in a fake report tests the report
rules; it is not a measurement.
"""

# Standard
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from typing import Any
import copy
import io
import json
import os
import shutil
import unittest

# First Party
from kvprobe.cli import main
from kvprobe.nfs_family_evidence import (
    ASSESSMENT_VERSION,
    NfsFamilyEvidenceError,
    assess_family_document,
    build_family_document,
    capacity_facts,
    document_provenance,
    envelope_facts,
    validate_family_document,
)
from kvprobe.nfs_role_plan import write_execution_plan
from kvprobe.nfs_sweep_plan import sweep_plan_sha256, validate_sweep_plan
from kvprobe.nfs_envelope import read_envelope
from kvprobe.report import EvidenceError, assess_evidence, render_markdown, render_text

# Local
from nfs_envelope_fixtures import Campaign
from nfs_family_fixtures import FamilyFixture, facts_like_contract
import nfs_role_fixtures

try:
    # Third Party
    import jsonschema  # noqa: F401

    HAS_JSONSCHEMA = True
except ImportError:  # pragma: no cover - test-only dependency
    HAS_JSONSCHEMA = False

ROOT = Path(__file__).resolve().parents[1]


def write_json(path: Path, value: Any) -> None:
    """Write one synthetic JSON file, creating its directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class FamilyRun(FamilyFixture):
    """A synthetic family run directory in the 0.7.0 layout."""

    def setUp(self) -> None:
        super().setUp()
        common = self.family["common"]
        launch = {
            "warmup_token_ids": nfs_role_fixtures.WARMUP,
            "warmup_count": common["warmup"]["count"],
        }
        records = {
            "family": {"model_files": common["model_files"]},
            "runtime": common["serving_runtime"],
            "packages": common["runtime_packages"],
            "settings": {"settings": common["sampling"]},
        }
        g4 = self.tmp / "G4"
        bundle = json.loads((g4 / "bundle.json").read_text())
        bundle["family"] = records["family"]
        bundle["launch"] = launch
        bundle["plan"]["upper_tier_capacity_bytes"] = common["upper_tier_bytes"]
        for entry in bundle["plan"]["entries"]:
            entry.update(common["entry"])
        validate_sweep_plan(bundle["plan"])
        (g4 / "bundle.json").write_text(json.dumps(bundle))
        self.digests["G4"] = sweep_plan_sha256(bundle["plan"])
        self.execution = json.loads((self.tmp / "execution-plan.json").read_text())
        for row in self.execution["gates"]:
            if row["gate"] == "G4":
                row["plan_sha256"] = self.digests["G4"]
        (self.tmp / "execution-plan.json").unlink()
        self.execution = write_execution_plan(
            self.tmp / "execution-plan.json",
            {
                k: v
                for k, v in self.execution.items()
                if k in ("family_contract_sha256", "gates")
            },
            self.family,
        )
        for group in ("g1", "g2", "g3"):
            write_json(
                g4 / "groups" / group / "actual-runtime.json", records["runtime"]
            )
            write_json(
                g4 / "groups" / group / "runtime-packages.json", records["packages"]
            )
            write_json(
                g4 / "groups" / group / "op-0000/manifest.json", records["settings"]
            )
        write_json(
            self.tmp / "G4-serving/policy.json",
            {"byte_policy": "exact_full_chunk_payload_v1", "quiet_min_ns": 1},
        )
        g5 = self.tmp / "G5"
        write_json(
            g5 / "bundle.json",
            {
                "family": records["family"],
                "launch": {
                    **launch,
                    "envelope_preparation": "prime_then_public_cpu_clear",
                },
                "plan": {
                    "upper_tier_capacity_bytes": common["upper_tier_bytes"],
                    "entries": [dict(common["entry"])],
                },
            },
        )
        write_json(
            g5 / "policy.json",
            {
                "quiet_min_ns": common["measurement"]["quiet_min_ns"],
                "byte_policy": {
                    "allowed_shortfall_bytes": common["measurement"][
                        "allowed_shortfall_bytes"
                    ],
                    "allowed_excess_bytes": common["measurement"][
                        "allowed_excess_bytes"
                    ],
                },
            },
        )
        write_json(g5 / "session/actual-runtime.json", records["runtime"])
        write_json(g5 / "session/runtime-packages.json", records["packages"])
        write_json(g5 / "batches/c1/operation/manifest.json", records["settings"])
        self.bundle_sha256 = sha256((g4 / "bundle.json").read_bytes()).hexdigest()
        self.reports = {gate: self.report(gate) for gate in self.digests}
        (self.tmp / "family-contract.json").write_text(json.dumps(self.family))
        self.manifest = {
            "nfs_family_run_version": "0.1.0-experimental",
            "family_contract": "family-contract.json",
            "execution_plan": "execution-plan.json",
            "session_records": [],
            "gates": {
                "G1": {"campaign": "G1", "seal_sha256": "0" * 64},
                "G2": {"campaign": "G2", "seal_sha256": "0" * 64},
                "G3": {"campaign": "G3", "seal_sha256": "0" * 64},
                "G4": {"campaign": "G4", "serving_policy": "G4-serving/policy.json"},
                "G5": {"campaign": "G5"},
            },
        }
        self.write_manifest()

    def write_manifest(self) -> None:
        (self.tmp / "family-run.json").write_text(json.dumps(self.manifest))

    def document(self, **kwargs: Any) -> dict[str, Any]:
        return build_family_document(
            self.tmp, "synthetic-family", reverifiers=self.fakes(), **kwargs
        )

    def enforced(self, document: dict[str, Any]) -> dict[str, Any]:
        """The document with an enforced separation record (report rules test)."""
        changed = copy.deepcopy(document)
        changed["binding"]["separation"] = {"status": "enforced", "gates": []}
        changed["binding"]["separation_status"] = "enforced"
        return changed


class FactsTests(FamilyRun, unittest.TestCase):
    """The public reducers give facts equal to the contract for a matching run."""

    def test_envelope_and_capacity_facts_match_the_contract(self) -> None:
        expected = facts_like_contract(self.family)
        g5 = envelope_facts(self.tmp / "G5")
        self.assertEqual(g5["preparation"], "explicit_upper_tier_clear")
        self.assertTrue(g5["source"].startswith("g5-"))
        for key in ("model_files", "runtime_packages", "serving_runtime", "sampling"):
            self.assertEqual(g5[key], expected[key], key)
        g4 = capacity_facts(self.tmp / "G4", self.tmp / "G4-serving/policy.json")
        self.assertEqual(len(g4), 3)
        self.assertEqual(
            {r["preparation"] for r in g4}, {"capacity_displacement_no_clear"}
        )
        self.assertEqual({r["allowed_shortfall_bytes"] for r in g4}, {0})
        self.assertNotIn(str(self.tmp), json.dumps(g4 + [g5]))


    def test_campaign_that_stopped_before_any_group_gives_no_facts(self) -> None:
        shutil.rmtree(self.tmp / "G4" / "groups")
        self.assertEqual(
            capacity_facts(self.tmp / "G4", self.tmp / "G4-serving/policy.json"), []
        )

    def test_campaign_with_an_incomplete_group_gives_no_facts(self) -> None:
        groups = self.tmp / "G4" / "groups"
        for name in ("actual-runtime.json", "runtime-packages.json"):
            with self.subTest(missing=name):
                kept = (groups / "g2" / name).read_bytes()
                (groups / "g2" / name).unlink()
                self.assertEqual(
                    capacity_facts(
                        self.tmp / "G4", self.tmp / "G4-serving/policy.json"
                    ),
                    [],
                )
                (groups / "g2" / name).write_bytes(kept)
        shutil.rmtree(groups)
        groups.mkdir()
        self.assertEqual(
            capacity_facts(self.tmp / "G4", self.tmp / "G4-serving/policy.json"), []
        )


class IngestTests(FamilyRun, unittest.TestCase):
    """Ingest re-reads originals, stores no verdict and keeps paths inside."""

    def test_document_is_consistent_and_stores_no_verdict(self) -> None:
        document = self.document(expected_contract=self.family)
        validate_family_document(document)
        self.assertEqual(document["schema_version"], "0.7.0")
        self.assertEqual(document["provenance"], "controlled_capture")
        self.assertEqual(document["binding"]["overall"], "not_assessed")
        self.assertEqual(document["prior_results"], "not_inherited")
        paths = {f["path"] for f in document["originals"]["files"]}
        self.assertIn("family-run.json", paths)
        self.assertIn("G4/bundle.json", paths)
        self.assertNotIn(str(self.tmp), json.dumps(document))

    @unittest.skipUnless(HAS_JSONSCHEMA, "jsonschema is a test-only dependency")
    def test_document_satisfies_the_published_schema(self) -> None:
        # Third Party
        from jsonschema import Draft202012Validator

        schema = json.loads((ROOT / "schemas/evidence-v0.7.0.schema.json").read_text())
        errors = list(Draft202012Validator(schema).iter_errors(self.document()))
        self.assertEqual([e.message for e in errors], [])

    def test_contract_other_than_the_configuration_is_refused(self) -> None:
        other = copy.deepcopy(self.family)
        other["common"]["measurement"]["quiet_min_ns"] += 1
        with self.assertRaisesRegex(NfsFamilyEvidenceError, "differs"):
            self.document(expected_contract=other)
        with self.assertRaisesRegex(NfsFamilyEvidenceError, "not a valid"):
            self.document(expected_contract={"not": "a contract"})

    def test_manifest_paths_must_stay_inside_and_not_be_links(self) -> None:
        for campaign in ("../G1", "/G1"):
            self.manifest["gates"]["G1"]["campaign"] = campaign
            self.write_manifest()
            with self.assertRaisesRegex(NfsFamilyEvidenceError, "inside"):
                self.document()
        os.symlink(self.tmp / "G1", self.tmp / "G1-link")
        self.manifest["gates"]["G1"]["campaign"] = "G1-link"
        self.write_manifest()
        with self.assertRaisesRegex(NfsFamilyEvidenceError, "symbolic link"):
            self.document()

    def test_unknown_keys_version_and_missing_seal_are_refused(self) -> None:
        cases = [
            ("nfs_family_run_version", "0.0.0", "version"),
            ("extra", 1, "unexpected keys"),
        ]
        for key, value, message in cases:
            with self.subTest(key=key):
                saved = copy.deepcopy(self.manifest)
                self.manifest[key] = value
                self.write_manifest()
                with self.assertRaisesRegex(NfsFamilyEvidenceError, message):
                    self.document()
                self.manifest = saved
        del self.manifest["gates"]["G2"]["seal_sha256"]
        self.write_manifest()
        with self.assertRaisesRegex(NfsFamilyEvidenceError, "seal_sha256"):
            self.document()

    def test_absent_gate_is_missing_not_inherited(self) -> None:
        del self.manifest["gates"]["G5"]
        self.write_manifest()
        rows = {r["gate"]: r for r in self.document()["binding"]["gates"]}
        self.assertEqual(rows["G5"]["availability"], "missing")
        self.assertIn("G5:originals_missing", self.document()["binding"]["blocking"])

    def test_g4_that_stopped_before_any_group_is_reported_not_refused(self) -> None:
        shutil.rmtree(self.tmp / "G4" / "groups")
        fakes = self.fakes()
        del fakes["G4"]
        document = build_family_document(
            self.tmp, "synthetic-family", reverifiers=fakes
        )
        row = next(r for r in document["binding"]["gates"] if r["gate"] == "G4")
        self.assertNotEqual(row["availability"], "available")
        assessment = assess_evidence(self.enforced(document))
        self.assertEqual(assessment["gates"][3]["status"], "UNPROVEN")
        self.assertEqual(assessment["overall"], "UNPROVEN")

    def test_g4_that_stopped_inside_a_group_is_not_compared(self) -> None:
        (self.tmp / "G4" / "groups" / "g3" / "runtime-packages.json").unlink()
        document = self.document()
        row = next(r for r in document["binding"]["gates"] if r["gate"] == "G4")
        self.assertEqual(row["family_comparison"], [])
        assessment = assess_evidence(self.enforced(document))
        statuses = [g["status"] for g in assessment["gates"]]
        self.assertEqual(statuses, ["PASS", "PASS", "PASS", "UNPROVEN", "PASS"])
        self.assertIn("family_consistency_not_compared", assessment["gates"][3]["reason"])
        self.assertEqual(assessment["overall"], "UNPROVEN")
        self.assertEqual(assessment["performance_claims"], "suppressed")

    def test_mixed_family_banner_does_not_contradict_passing_gates(self) -> None:
        fakes = self.fakes()
        del fakes["G4"]
        document = build_family_document(
            self.tmp, "synthetic-family", reverifiers=fakes
        )
        self.assertEqual(document["provenance"], "mixed")
        assessment = assess_evidence(self.enforced(document))
        self.assertEqual(
            [g["status"] for g in assessment["gates"]],
            ["PASS", "PASS", "PASS", "UNPROVEN", "PASS"],
        )
        text = render_text(assessment)
        self.assertTrue(text.startswith("NOT A MEASUREMENT"))
        self.assertIn("the family cannot pass", text)
        self.assertNotIn("no Gate can pass", text)
        self.assertEqual(assessment["validated_envelope"], {"max_concurrency": None})

    def test_refusal_text_names_no_absolute_path(self) -> None:
        fakes = self.fakes()
        del fakes["G4"]
        document = build_family_document(
            self.tmp, "synthetic-family", reverifiers=fakes
        )
        row = next(r for r in document["binding"]["gates"] if r["gate"] == "G4")
        self.assertEqual(row["availability"], "refused")
        self.assertNotIn(str(self.tmp), json.dumps(document))
        self.assertNotIn(str(self.tmp.resolve()), json.dumps(document))


class ReportTests(FamilyRun, unittest.TestCase):
    """Report judges the document; synthetic runs never pass."""

    def test_controlled_labels_with_enforced_separation_pass(self) -> None:
        assessment = assess_evidence(self.enforced(self.document()))
        self.assertEqual(assessment["assessment_version"], ASSESSMENT_VERSION)
        self.assertEqual(assessment["overall"], "PASS")
        self.assertIsNone(assessment["banner"])
        self.assertEqual(assessment["performance_claims"], "suppressed")
        self.assertEqual(
            assessment["gates"][2]["result"], "admission economics: not_economical"
        )
        self.assertEqual(assessment["gates"][4]["result"], "qualified levels c1-c2")
        self.assertEqual(assessment["validated_envelope"], {"max_concurrency": 2})
        self.assertNotIn("3", render_text(assessment).split("Gate 2")[1].split("\n")[0])

    def test_envelope_in_the_g5_reader_shape_is_shown(self) -> None:
        root = self.tmp / "envelope-reader"
        root.mkdir()
        campaign = Campaign(root)
        campaign.witnesses()
        envelope = read_envelope(root)["qualified_envelope"]
        self.assertEqual(envelope, {"min_concurrency": 1, "max_concurrency": 2})
        self.reports["G5"]["qualified_envelope"] = envelope
        assessment = assess_evidence(self.enforced(self.document()))
        self.assertEqual(assessment["overall"], "PASS")
        self.assertEqual(assessment["gates"][4]["result"], "qualified levels c1-c2")
        self.assertEqual(assessment["validated_envelope"], {"max_concurrency": 2})
        self.assertIn("Validated envelope: concurrency <= 2", render_text(assessment))

    def test_without_separation_records_overall_is_unproven(self) -> None:
        assessment = assess_evidence(self.document())
        self.assertEqual(assessment["overall"], "UNPROVEN")
        self.assertIn("separation_None", assessment["family"]["overall_reasons"])
        self.assertEqual(assessment["validated_envelope"], {"max_concurrency": None})

    def test_synthetic_run_never_passes_and_carries_the_banner(self) -> None:
        for gate in self.reports:
            key = "measurement_provenance" if gate == "G4" else "evidence_provenance"
            self.reports[gate][key] = "synthetic"
        document = self.enforced(self.document())
        self.assertEqual(document["provenance"], "synthetic")
        assessment = assess_evidence(document)
        self.assertEqual(assessment["overall"], "UNPROVEN")
        self.assertIn(
            "non_controlled_provenance", assessment["family"]["overall_reasons"]
        )
        self.assertTrue(assessment["banner"].startswith("NOT A MEASUREMENT"))
        self.assertTrue(render_text(assessment).startswith("NOT A MEASUREMENT"))
        self.assertIn("NOT A MEASUREMENT", render_markdown(assessment))
        self.assertEqual(assessment["performance_claims"], "suppressed")

    def test_relabelled_or_tampered_documents_are_refused(self) -> None:
        for gate in self.reports:
            key = "measurement_provenance" if gate == "G4" else "evidence_provenance"
            self.reports[gate][key] = "synthetic"
        document = self.enforced(self.document())
        cases = {
            "provenance": lambda d: d.update(provenance="controlled_capture"),
            "verdict": lambda d: d["binding"].update(overall="PASS"),
            "blocking": lambda d: d["binding"].update(blocking=[]),
            "inventory": lambda d: d["originals"]["files"].pop(),
            "contract": lambda d: d["family_contract"]["common"].update(
                upper_tier_bytes=1
            ),
            "inherited": lambda d: d.update(prior_results="inherited"),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                changed = copy.deepcopy(document)
                change(changed)
                with self.assertRaises(EvidenceError):
                    assess_evidence(changed)

    def test_a_fail_stays_fail(self) -> None:
        self.reports["G2"] = self.report("G2", "FAIL")
        assessment = assess_evidence(self.enforced(self.document()))
        self.assertEqual(assessment["overall"], "FAIL")
        self.assertEqual(assessment["gates"][1]["status"], "FAIL")

    def test_assess_family_document_refuses_other_versions(self) -> None:
        document = self.document()
        document["schema_version"] = "0.6.0"
        with self.assertRaises(NfsFamilyEvidenceError):
            assess_family_document(document)


def canonical_sha256(value: Any) -> str:
    """Digest of a JSON value as the 0.7.0 document computes it."""
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def row(document: dict[str, Any], gate: str) -> dict[str, Any]:
    """The binding row of one Gate."""
    return next(r for r in document["binding"]["gates"] if r["gate"] == gate)


def restate_blocking(document: dict[str, Any]) -> None:
    """Recompute ``blocking`` from the rows, as a careful forger would."""
    binding = document["binding"]
    binding["blocking"] = [
        r["gate"] + ":" + b["reason"] for r in binding["gates"] for b in r["blocks"]
    ]
    binding["overall_pass_blocked"] = bool(binding["blocking"])


def mark_g1_missing(document: dict[str, Any]) -> None:
    row(document, "G1")["availability"] = "missing"


def mark_g1_refused(document: dict[str, Any]) -> None:
    row(document, "G1")["availability"] = "refused"
    row(document, "G1")["refusal"] = "ValueError: synthetic refusal"


def drop_separation_record(document: dict[str, Any]) -> None:
    document["binding"]["separation"] = None


def change_bound_plan(document: dict[str, Any]) -> None:
    row(document, "G2")["binding"]["plan_sha256"] = "f" * 64


def change_execution_plan(document: dict[str, Any]) -> None:
    for entry in document["execution_plan"]["gates"]:
        if entry["gate"] == "G3":
            entry["plan_sha256"] = "e" * 64
    document["binding"]["execution_plan_sha256"] = canonical_sha256(
        document["execution_plan"]
    )


def null_g1_without_block(document: dict[str, Any]) -> None:
    """A G1 row restated as missing in every field except its block."""
    g1 = row(document, "G1")
    g1["availability"] = "missing"
    for key in (
        "reverified_decision",
        "evidence_provenance",
        "binding",
        "measured_result",
        "report_sha256",
    ):
        g1[key] = None
    document["provenance"] = "mixed"
    restate_blocking(document)


def g4_comparison_not_compared(document: dict[str, Any]) -> None:
    row(document, "G4")["family_comparison"][0]["status"] = "not_compared"


def g4_comparison_unknown(document: dict[str, Any]) -> None:
    row(document, "G4")["family_comparison"][0]["status"] = "unknown"


#: Internally contradictory variants of a passing document.
CONTRADICTIONS = {
    "missing_row_keeps_pass_fields": mark_g1_missing,
    "refused_row_keeps_pass_fields": mark_g1_refused,
    "separation_null_status_enforced": drop_separation_record,
    "bound_plan_differs_from_execution_plan": change_bound_plan,
    "execution_plan_changed_row_not": change_execution_plan,
    "missing_row_without_gap_block": null_g1_without_block,
    "family_status_not_compared": g4_comparison_not_compared,
    "family_status_unknown": g4_comparison_unknown,
}


class ContradictionTests(FamilyRun, unittest.TestCase):
    """A document whose fields contradict each other is refused, not passed.

    Every variant starts from the passing controlled-rule fixture (fake
    reports labelled ``controlled_capture``; not a measurement).
    """

    def passing(self) -> dict[str, Any]:
        document = self.enforced(self.document())
        self.assertEqual(assess_family_document(document)["overall"], "PASS")
        return document

    def test_contradictory_variants_are_refused(self) -> None:
        for name, change in CONTRADICTIONS.items():
            with self.subTest(case=name):
                document = self.passing()
                change(document)
                with self.assertRaises(NfsFamilyEvidenceError):
                    validate_family_document(document)
                with self.assertRaises(EvidenceError):
                    assess_evidence(document)

    def test_cli_report_refuses_a_contradictory_document(self) -> None:
        for change in (mark_g1_missing, g4_comparison_not_compared):
            with self.subTest(case=change.__name__):
                document = self.passing()
                change(document)
                path = self.tmp.parent / (self.tmp.name + "-contradiction.json")
                self.addCleanup(lambda: path.unlink(missing_ok=True))
                path.write_text(json.dumps(document))
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = main(["report", str(path)])
                self.assertEqual(code, 2, out.getvalue())
                self.assertNotIn("Overall: PASS", out.getvalue())
                self.assertIn("evidence error", err.getvalue())

    def test_missing_and_refused_gates_stay_unproven(self) -> None:
        del self.manifest["gates"]["G1"]
        self.write_manifest()
        fakes = self.fakes()
        del fakes["G4"]
        document = self.enforced(
            build_family_document(self.tmp, "synthetic-family", reverifiers=fakes)
        )
        validate_family_document(document)
        self.assertEqual(row(document, "G1")["availability"], "missing")
        self.assertEqual(row(document, "G4")["availability"], "refused")
        self.assertNotEqual(document["provenance"], "controlled_capture")
        assessment = assess_evidence(document)
        self.assertEqual(assessment["overall"], "UNPROVEN")
        self.assertEqual(assessment["gates"][0]["status"], "UNPROVEN")
        self.assertEqual(assessment["gates"][3]["status"], "UNPROVEN")
        self.assertEqual(assessment["performance_claims"], "suppressed")

    def test_consistently_listed_plan_conflict_is_unproven(self) -> None:
        document = self.passing()
        g2 = row(document, "G2")
        g2["binding"]["plan_sha256"] = "f" * 64
        g2["binding"]["conflicts"] = ["plan_sha256_differs_from_execution_plan"]
        g2["blocks"] = [
            {"kind": "conflict", "reason": "plan_sha256_differs_from_execution_plan"}
        ]
        restate_blocking(document)
        assessment = assess_evidence(document)
        self.assertEqual(assessment["gates"][1]["status"], "UNPROVEN")
        self.assertEqual(assessment["overall"], "UNPROVEN")

    def test_controlled_label_on_an_unavailable_row_is_not_controlled(self) -> None:
        binding = copy.deepcopy(self.document()["binding"])
        binding["gates"][0]["availability"] = "missing"
        self.assertEqual(document_provenance(binding), "mixed")


class CliTests(FamilyRun, unittest.TestCase):
    """``ingest --adapter nfs-family`` and ``report`` from the command line."""

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_ingest_then_report_round_trip(self) -> None:
        contract = self.tmp / "family-contract.json"
        output = self.tmp.parent / (self.tmp.name + "-family.json")
        self.addCleanup(lambda: output.unlink(missing_ok=True))
        # The CLI uses this package's readers: the fake campaigns are refused
        # or unproven, which is the expected outcome for this synthetic run.
        code, _, err = self.run_cli(
            "ingest",
            "--adapter",
            "nfs-family",
            str(self.tmp),
            "--configuration",
            str(contract),
            "--run-id",
            "synthetic-family",
            "--output",
            str(output),
        )
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(
            "ingest",
            "--adapter",
            "nfs-family",
            str(self.tmp),
            "--configuration",
            str(contract),
            "--run-id",
            "synthetic-family",
            "--output",
            str(output),
        )
        self.assertEqual(code, 2, "existing output must not be overwritten")
        code, out, err = self.run_cli("report", str(output), "--no-readings")
        self.assertEqual(code, 1)
        self.assertIn("Overall: UNPROVEN", out)
        self.assertIn("verdict, not an installation", err)
        code, out, _ = self.run_cli("report", str(output), "--format", "json")
        self.assertEqual(json.loads(out)["assessment_version"], ASSESSMENT_VERSION)

    def test_nfs_family_ingest_refuses_expected_reuses(self) -> None:
        code, _, err = self.run_cli(
            "ingest",
            "--adapter",
            "nfs-family",
            str(self.tmp),
            "--configuration",
            str(self.tmp / "family-contract.json"),
            "--run-id",
            "x",
            "--expected-reuses",
            "2",
        )
        self.assertEqual(code, 2)
        self.assertIn("expected-reuses", err)


EXAMPLES = ROOT / "examples/nfs-family"
#: Bundled synthetic examples: name -> (expected overall, Gates left out).
EXAMPLE_CASES = {
    "synthetic-all-gates.json": ("UNPROVEN", ()),
    "synthetic-g4-missing.json": ("UNPROVEN", ("G4",)),
}


class ExampleTests(FamilyRun, unittest.TestCase):
    """Bundled 0.7.0 examples are synthetic ingest outputs and never pass."""

    #: Warmup tokens of the bundled examples. They differ from the shared
    #: fixture's so that no example digest coincides with a measured run's.
    EXAMPLE_WARMUP = [5] * 31

    def setUp(self) -> None:
        saved = nfs_role_fixtures.WARMUP
        nfs_role_fixtures.WARMUP = self.EXAMPLE_WARMUP
        try:
            super().setUp()
        finally:
            nfs_role_fixtures.WARMUP = saved

    def build_example(self, missing: tuple[str, ...]) -> dict[str, Any]:
        for gate in self.reports:
            key = "measurement_provenance" if gate == "G4" else "evidence_provenance"
            self.reports[gate][key] = "synthetic"
        for gate in missing:
            del self.manifest["gates"][gate]
        self.write_manifest()
        return self.document()

    @unittest.skipUnless(
        os.environ.get("KVPROBE_REGENERATE_FAMILY_EXAMPLES") == "1",
        "set KVPROBE_REGENERATE_FAMILY_EXAMPLES=1 to rewrite the examples",
    )
    def test_regenerate_examples(self) -> None:
        """Rewrite the bundled examples from this synthetic family run."""
        EXAMPLES.mkdir(parents=True, exist_ok=True)
        for name, (_, missing) in EXAMPLE_CASES.items():
            self.setUp()
            built = self.build_example(missing)
            (EXAMPLES / name).write_text(json.dumps(built, indent=2) + "\n")

    def test_examples_are_synthetic_consistent_and_never_pass(self) -> None:
        for name, (overall, missing) in EXAMPLE_CASES.items():
            with self.subTest(example=name):
                stored = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
                validate_family_document(stored)
                if HAS_JSONSCHEMA:
                    # Third Party
                    from jsonschema import Draft202012Validator

                    schema = json.loads(
                        (ROOT / "schemas/evidence-v0.7.0.schema.json").read_text()
                    )
                    errors = Draft202012Validator(schema).iter_errors(stored)
                    self.assertEqual([e.message for e in errors], [])
                self.assertEqual(stored["provenance"], "synthetic")
                rows = {r["gate"]: r for r in stored["binding"]["gates"]}
                for gate in missing:
                    self.assertEqual(rows[gate]["availability"], "missing")
                assessment = assess_evidence(stored)
                self.assertEqual(assessment["overall"], overall)
                self.assertTrue(assessment["banner"].startswith("NOT A MEASUREMENT"))
                self.assertEqual(assessment["performance_claims"], "suppressed")
                self.assertTrue(all(g["status"] != "PASS" for g in assessment["gates"]))

    def test_example_directory_holds_only_synthetic_examples(self) -> None:
        names = sorted(p.name for p in EXAMPLES.glob("*.json"))
        self.assertEqual(names, sorted(EXAMPLE_CASES))
        self.assertTrue(all(n.startswith("synthetic-") for n in names))


if __name__ == "__main__":
    unittest.main()

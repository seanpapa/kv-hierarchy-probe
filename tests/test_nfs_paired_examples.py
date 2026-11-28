# SPDX-License-Identifier: Apache-2.0
"""Public examples must show their origin and match the documented CLI decisions."""

# Standard
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest

# First Party
from kvprobe.readings import compute_readings
from kvprobe.report import assess_evidence

# Local
from test_nfs_timing import campaign
from test_schema_contract import _HAS_JSONSCHEMA, _validator

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/nfs-paired"
CASES = {
    "valid-slower.json": ("PARTIAL", "PASS", "retrieval slower"),
    "missing-attempt.json": ("UNPROVEN", "UNPROVEN", "not established"),
}


class NfsPairedExampleTests(unittest.TestCase):
    """Check reader-facing behavior rather than implementation details."""

    def test_examples_have_explicit_origin_and_withhold_claims(self) -> None:
        for filename, (overall, gate, finding) in CASES.items():
            with self.subTest(filename=filename):
                value = json.loads((EXAMPLES / filename).read_text())
                self.assertTrue(value["run_id"].startswith("SYNTHETIC-"))
                result = assess_evidence(value)
                self.assertEqual(result["overall"], overall)
                self.assertEqual(
                    [g["status"] for g in result["gates"][:2]], [gate, gate]
                )
                self.assertEqual(result["comparison"]["finding"], finding)
                self.assertEqual(result["performance_claims"], "suppressed")
                self.assertTrue(
                    all(g["status"] == "SKIP_UNSUPPORTED" for g in result["gates"][2:])
                )
                readings = compute_readings(value)
                self.assertFalse(readings["claims_allowed"])
                self.assertTrue(
                    all(m["value"] is None for m in readings["efficiency"].values())
                )
        missing = assess_evidence(
            json.loads((EXAMPLES / "missing-attempt.json").read_text())
        )
        self.assertEqual(missing["comparison"]["planned_pairs"], 2)
        self.assertEqual(missing["comparison"]["complete_pairs"], 1)

    @unittest.skipUnless(_HAS_JSONSCHEMA, "jsonschema is a test-only dependency")
    def test_examples_match_schema_0_5_0(self) -> None:
        validator = _validator("0.5.0")
        for filename in CASES:
            with self.subTest(filename=filename):
                self.assertEqual(
                    list(
                        validator.iter_errors(
                            json.loads((EXAMPLES / filename).read_text())
                        )
                    ),
                    [],
                )

    def test_documented_report_commands_work_as_printed(self) -> None:
        text = (ROOT / "docs/NFS-PAIRED-QUICKSTART.md").read_text()
        commands = re.findall(
            r"^python3 -m kvprobe report examples/nfs-paired/[^\n]+", text, re.MULTILINE
        )
        self.assertEqual(len(commands), 2)
        for command in commands:
            args = shlex.split(command)
            filename = Path(args[4]).name
            result = subprocess.run(
                [sys.executable, *args[1:]], cwd=ROOT, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("SYNTHETIC-nfs-paired", result.stdout)
            self.assertIn("Overall: " + CASES[filename][0], result.stdout)
            self.assertIn("Performance claims: SUPPRESSED", result.stdout)
            self.assertNotIn("READINGS", result.stdout)
            self.assertNotIn("Traceback", result.stderr)

    def test_regeneration_is_deterministic_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = ROOT / "scripts/tools/generate_nfs_paired_examples.py"
            for directory in [root / "one", root / "two"]:
                result = subprocess.run(
                    [sys.executable, str(script), "--output-dir", str(directory)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                for filename in CASES:
                    self.assertEqual(
                        (directory / filename).read_bytes(),
                        (EXAMPLES / filename).read_bytes(),
                    )
            result = subprocess.run(
                [sys.executable, str(script), "--output-dir", str(root / "one")],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            for filename in CASES:
                self.assertEqual(
                    (root / "one" / filename).read_bytes(),
                    (EXAMPLES / filename).read_bytes(),
                )

    def test_retained_campaign_ingest_recipe_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "synthetic-campaign"
            source.mkdir()
            campaign(source)
            before = {
                p.relative_to(source).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in source.rglob("*")
                if p.is_file()
            }
            output = root / "evidence.json"
            cfg = source / "pairs/pair-1/candidate/client/serving/configuration.json"
            ingest = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "kvprobe",
                    "ingest",
                    str(source),
                    "--adapter",
                    "nfs-paired",
                    "--configuration",
                    str(cfg),
                    "--run-id",
                    "SYNTHETIC-recipe-check",
                    "--output",
                    str(output),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(ingest.returncode, 0, ingest.stderr)
            report = assess_evidence(json.loads(output.read_text()))
            self.assertEqual(
                [g["status"] for g in report["gates"][:2]], ["PASS", "PASS"]
            )
            self.assertEqual(report["overall"], "PARTIAL")
            after = {
                p.relative_to(source).as_posix(): sha256(p.read_bytes()).hexdigest()
                for p in source.rglob("*")
                if p.is_file()
            }
            self.assertEqual(before, after)

# SPDX-License-Identifier: Apache-2.0
"""Admission examples are fabricated, runnable and distinct from hardware claims."""

# Standard
from pathlib import Path
import json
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
from test_nfs_admission import schema_errors

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/nfs-admission"
CASES = {
    "valid-economical.json": ("PARTIAL", "PASS", "PASS", "ECONOMICAL"),
    "valid-not-economical.json": ("PARTIAL", "PASS", "PASS", "NOT_ECONOMICAL"),
    "missing-attempt.json": ("UNPROVEN", "UNPROVEN", "UNPROVEN", "INDETERMINATE"),
    "unknown-completion-source.json": ("UNPROVEN", "PASS", "UNPROVEN", "INDETERMINATE"),
}


class NfsAdmissionExampleTests(unittest.TestCase):
    """Check the reader's report/schema/CLI workflow and reproducible fake data."""

    def test_examples_keep_measurement_validity_and_finding_separate(self) -> None:
        """Positive and adverse findings never grant a complete performance claim."""
        for filename, (overall, g1, g3, finding) in CASES.items():
            with self.subTest(filename=filename):
                document = json.loads((EXAMPLES / filename).read_text())
                self.assertEqual(document["schema_version"], "0.6.0")
                self.assertTrue(document["run_id"].startswith("SYNTHETIC-"))
                result = assess_evidence(document)
                self.assertEqual(result["overall"], overall)
                self.assertEqual(result["gates"][0]["status"], g1)
                self.assertEqual(result["gates"][2]["status"], g3)
                self.assertEqual(result["admission"]["finding"], finding)
                self.assertEqual(result["performance_claims"], "suppressed")
                self.assertEqual(
                    [g["status"] for g in result["gates"][3:]],
                    ["SKIP_UNSUPPORTED", "SKIP_UNSUPPORTED"],
                )
                self.assertFalse(compute_readings(document)["claims_allowed"])
        missing = assess_evidence(
            json.loads((EXAMPLES / "missing-attempt.json").read_text())
        )
        self.assertEqual(missing["admission"]["planned_attempts"], 2)
        self.assertEqual(missing["admission"]["verified_attempts"], 1)

    def test_examples_match_schema_0_6_0(self) -> None:
        """Schema resources are checked offline with test dependencies installed."""
        for filename in CASES:
            with self.subTest(filename=filename):
                self.assertEqual(
                    schema_errors(json.loads((EXAMPLES / filename).read_text())), []
                )

    def test_documented_report_commands_match_their_printed_decisions(self) -> None:
        """All four GPU-free commands run without generation or a serving stack."""
        text = (ROOT / "docs/NFS-ADMISSION-EXPERIMENTAL.md").read_text()
        commands = re.findall(
            r"^python3 -m kvprobe report examples/nfs-admission/[^\n]+",
            text,
            re.MULTILINE,
        )
        self.assertEqual(len(commands), 4)
        for command in commands:
            args = shlex.split(command)
            filename = Path(args[4]).name
            result = subprocess.run(
                [sys.executable, *args[1:]], cwd=ROOT, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("SYNTHETIC-nfs-admission", result.stdout)
            self.assertIn("Overall: " + CASES[filename][0], result.stdout)
            self.assertIn("Performance claims: SUPPRESSED", result.stdout)
            self.assertNotIn("READINGS", result.stdout)
            self.assertNotIn("Traceback", result.stderr)

    def test_regeneration_matches_checked_in_bytes_and_refuses_overwrite(self) -> None:
        """The generator uses mock fixtures, with no retained campaign inputs."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            generator = ROOT / "scripts/tools/generate_nfs_admission_examples.py"
            for output in (root / "one", root / "two"):
                done = subprocess.run(
                    [sys.executable, str(generator), "--output-dir", str(output)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(done.returncode, 0, done.stderr)
                for filename in CASES:
                    self.assertEqual(
                        (output / filename).read_bytes(),
                        (EXAMPLES / filename).read_bytes(),
                    )
            again = subprocess.run(
                [sys.executable, str(generator), "--output-dir", str(root / "one")],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(again.returncode, 0)
            for filename in CASES:
                self.assertEqual(
                    (root / "one" / filename).read_bytes(),
                    (EXAMPLES / filename).read_bytes(),
                )


if __name__ == "__main__":
    unittest.main()

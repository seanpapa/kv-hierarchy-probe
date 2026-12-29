# SPDX-License-Identifier: Apache-2.0
"""Reports for evidence 0.3.x-0.6.0 are unchanged by evidence 0.7.0.

``tests/fixtures/report-golden-v0.3-v0.6.json`` holds the SHA-256 of the
JSON, text and Markdown report of every bundled 0.3.x-0.6.0 example, recorded
before evidence 0.7.0 was added. Each must still match byte for byte.
"""

# Standard
from hashlib import sha256
from pathlib import Path
import json
import unittest

# First Party
from kvprobe.report import (
    assess_evidence,
    gate1_next_steps,
    render_markdown,
    render_text,
)

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/fixtures/report-golden-v0.3-v0.6.json"


def renders(path: Path) -> dict[str, str]:
    """SHA-256 of the three report formats for one evidence file."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    assessment = assess_evidence(payload)
    steps = gate1_next_steps(payload, assessment)
    outputs = {
        "json": json.dumps(assessment, indent=2, sort_keys=True),
        "text": render_text(assessment, None, steps),
        "markdown": render_markdown(assessment, None, steps),
    }
    return {k: sha256(v.encode()).hexdigest() for k, v in outputs.items()}


class ReportRegressionTests(unittest.TestCase):
    """Every recorded example renders exactly as before."""

    def test_every_bundled_example_renders_byte_for_byte_as_recorded(self) -> None:
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["reports"]
        self.assertGreaterEqual(len(golden), 17)
        for name, expected in sorted(golden.items()):
            with self.subTest(example=name):
                self.assertEqual(renders(ROOT / name), expected)

    def test_no_bundled_0_3_to_0_6_example_is_left_out(self) -> None:
        golden = set(json.loads(GOLDEN.read_text(encoding="utf-8"))["reports"])
        found = set()
        for path in sorted((ROOT / "examples").rglob("*.json")):
            version = json.loads(path.read_text(encoding="utf-8")).get("schema_version")
            if isinstance(version, str) and version[:3] in ("0.3", "0.4", "0.5", "0.6"):
                found.add(path.relative_to(ROOT).as_posix())
        self.assertEqual(found, golden)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: Apache-2.0
"""The maintainer's measured five-gate result is stated once, word for word.

The five-gate overview, the family report guide and the capacity reader guide
each carry the same **Measured use.** paragraph, so the claim scope (tiny
reference family only, G3 ``not_economical`` with claims suppressed, Gate 5
c1–c2 after an explicit clear, which G4 reader judged the run) cannot drift
between them.
"""

# Standard
from pathlib import Path
import re
import unittest

DOCS = Path(__file__).resolve().parents[1] / "docs"
PAGES = (
    "NFS-FIVE-GATE-EXPERIMENTAL.md",
    "NFS-FAMILY-REPORT-EXPERIMENTAL.md",
    "NFS-CAPACITY-READER-EXPERIMENTAL.md",
)
#: The paragraph: from its bold lead-in to the end of its last sentence.
PARAGRAPH = re.compile(
    r"\*\*Measured use\.\*\*.*?it is not an independent\s+reproduction\.", re.S
)


def measured_paragraph(text: str) -> list[str]:
    """Every **Measured use.** paragraph in ``text``, whitespace-normalized.

    Args:
        text: Markdown page.

    Returns:
        The matches with runs of whitespace collapsed to one space.
    """
    return [" ".join(m.group(0).split()) for m in PARAGRAPH.finditer(text)]


class MeasuredParagraphTests(unittest.TestCase):
    """One paragraph, identical on every page that reports the result."""

    def test_each_page_has_it_once_and_all_are_identical(self) -> None:
        found = {
            page: measured_paragraph((DOCS / page).read_text(encoding="utf-8"))
            for page in PAGES
        }
        for page, matches in found.items():
            with self.subTest(page=page):
                self.assertEqual(len(matches), 1)
        self.assertEqual(len({m[0] for m in found.values()}), 1)

    def test_it_keeps_the_claim_scope(self) -> None:
        text = measured_paragraph((DOCS / PAGES[0]).read_text(encoding="utf-8"))[0]
        for phrase in (
            "for that tiny-reference family only",
            "Gate separation `enforced`",
            "G3 is `not_economical`, so numeric performance claims stay suppressed",
            "covers envelope c1–c2 only, after an explicit upper-tier clear",
            "No earlier PASS was carried over",
            "At run time, G4 was judged by the maintainer's own G4 reader",
            "cannot be checked from this repository",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)


if __name__ == "__main__":
    unittest.main()

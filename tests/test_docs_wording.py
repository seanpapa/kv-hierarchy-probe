"""Keep the published documentation's description of hardware runs in plain words."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Disclaimer phrasing that was replaced by plain statements of what ran, what
# passed and that the raw data is not published. Each pattern is matched
# case-insensitively against every published Markdown line.
RETIRED_PHRASES: tuple[tuple[str, str], ...] = (
    (r"author-reported", "say who ran it: 'The maintainer has run ...'"),
    (r"\b(author|maintainer) reports\b", "state the run: 'The maintainer has run ...'"),
    (r"reported (execution|campaign|pilot)", "name the run: 'the maintainer's hardware run'"),
    (
        r"(verifiable|verified|verify) from (this|a) checkout",
        "write 'cannot be checked from this repository'",
    ),
    (r"checkout-verifiab", "write 'cannot be checked from this repository'"),
)

# Local directories that are never published as documentation.
EXCLUDED_PARTS: frozenset[str] = frozenset({"build", "dist", "node_modules", "venv"})


def _is_published(relative: Path) -> bool:
    """Tell whether a repository-relative Markdown path is published documentation.

    Args:
        relative: Path relative to the repository root.

    Returns:
        False for hidden directories (version control, virtual environments),
        build output and egg-info directories; True otherwise.
    """
    directories = relative.parts[:-1]
    return not any(
        part.startswith(".") or part in EXCLUDED_PARTS or part.endswith(".egg-info")
        for part in directories
    )


def _published_markdown() -> list[Path]:
    """List the Markdown files that ship with the repository.

    Returns:
        Markdown paths under the repository root that ``_is_published`` accepts, sorted.
    """
    return sorted(path for path in ROOT.rglob("*.md") if _is_published(path.relative_to(ROOT)))


def find_retired_phrases(paths: list[Path]) -> list[str]:
    """Find retired disclaimer phrasing in the given Markdown files.

    Args:
        paths: Markdown files to scan.

    Returns:
        One ``path:line: phrase -> suggestion`` entry per match, in file and line
        order; empty when no retired phrase is present.
    """
    compiled = [(re.compile(pattern, re.IGNORECASE), hint) for pattern, hint in RETIRED_PHRASES]
    findings: list[str] = []
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for regex, hint in compiled:
                match = regex.search(line)
                if match:
                    name = path.relative_to(ROOT).as_posix()
                    findings.append(f"{name}:{number}: '{match.group(0)}' -> {hint}")
    return findings


class DocsWordingTest(unittest.TestCase):
    """Published docs describe the maintainer's runs plainly."""

    def test_no_retired_disclaimer_phrasing(self) -> None:
        """Hardware runs are stated plainly, not as disclaimers.

        A run on the maintainer's hardware is described by what ran, what passed
        and that its raw data is not published, so readers do not have to decode
        legal-sounding qualifiers.
        """
        self.assertEqual(find_retired_phrases(_published_markdown()), [])

    def test_patterns_catch_the_retired_forms(self) -> None:
        """Each retired form is still recognised, so the guard cannot silently lapse."""
        samples = [
            "Author-reported hardware result.",
            "The maintainer reports one campaign.",
            "See the limited reported execution.",
            "It cannot be verified from this checkout.",
            "Reported execution, not checkout-verifiable data.",
        ]
        compiled = [re.compile(pattern, re.IGNORECASE) for pattern, _ in RETIRED_PHRASES]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(any(regex.search(sample) for regex in compiled))

    def test_plain_statement_passes(self) -> None:
        """The plain form used in the docs is not flagged."""
        plain = (
            "The maintainer has run one campaign on their own hardware. The raw data is "
            "not published, so the run cannot be checked from this repository."
        )
        compiled = [re.compile(pattern, re.IGNORECASE) for pattern, _ in RETIRED_PHRASES]
        self.assertFalse(any(regex.search(plain) for regex in compiled))


if __name__ == "__main__":
    unittest.main()

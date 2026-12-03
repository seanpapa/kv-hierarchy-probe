# SPDX-License-Identifier: Apache-2.0
"""Keep published documentation's description of hardware runs in plain words."""

from __future__ import annotations

# Standard
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Each pattern applies to the Markdown files tracked by Git in this repository.
RETIRED_PHRASES: tuple[tuple[str, str], ...] = (
    (r"author-reported", "say who ran it: 'The maintainer has run ...'"),
    (r"\b(author|maintainer) reports\b", "state the run: 'The maintainer has run ...'"),
    (
        r"reported (execution|campaign|pilot)",
        "name the run: 'the maintainer's hardware run'",
    ),
    (
        r"(verifiable|verified|verify) from (this|a) checkout",
        "write 'cannot be checked from this repository'",
    ),
    (r"checkout-verifiab", "write 'cannot be checked from this repository'"),
)

EXCLUDED_PARTS: frozenset[str] = frozenset({"build", "dist", "node_modules", "venv"})


class NotACheckout(ValueError):
    """The directory is not the root of a Git checkout, so no tracked inventory exists."""


def _is_published(relative: Path) -> bool:
    """Exclude hidden, build-output and egg-info directories."""
    return not any(
        part.startswith(".") or part in EXCLUDED_PARTS or part.endswith(".egg-info")
        for part in relative.parts[:-1]
    )


def published_markdown(root: Path) -> list[Path]:
    """Select existing regular public Markdown files tracked by this checkout.

    Args:
        root: Repository root of a Git checkout, including a linked worktree.

    Returns:
        Sorted paths tracked in the index, excluding hidden or generated
        directories, symlinks and deleted files. Untracked files are never
        inspected. NUL-delimited Git output preserves spaced names.

    Raises:
        NotACheckout: Git is unavailable or root is not a checkout root, as in
            a source archive or a copy inside another repository.
        ValueError: The checkout exists but its inventory cannot be listed.
        OSError: The supplied root cannot be resolved.

    Notes:
        Git is used by this test helper only, not by the portable runtime CLI.
    """
    root = root.resolve(strict=True)
    try:
        top = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise NotACheckout("wording check requires a Git checkout") from exc
    if Path(os.fsdecode(top.stdout).strip()).resolve() != root:
        raise NotACheckout("wording check requires the Git checkout root")
    try:
        tracked = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "ls-files",
                "--cached",
                "--full-name",
                "-z",
                "--",
                "*.md",
            ],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError("wording check cannot list tracked Markdown") from exc
    result = []
    for name in tracked.stdout.split(b"\0"):
        if not name:
            continue
        relative = Path(os.fsdecode(name))
        path = root / relative
        if _is_published(relative) and path.is_file() and not path.is_symlink():
            result.append(path)
    return sorted(result)


def find_retired_phrases(paths: list[Path], root: Path = ROOT) -> list[str]:
    """Find retired phrasing in an explicit public Markdown inventory.

    Args:
        paths: Selected Markdown files to scan.
        root: Repository root used for relative diagnostic paths.

    Returns:
        One path:line:phrase/suggestion entry per match, or an empty list.

    Raises:
        OSError: A selected document cannot be read.
        UnicodeError: A document is not UTF-8.
        ValueError: A supplied path is outside root.
    """
    root = root.resolve()
    compiled = [
        (re.compile(pattern, re.IGNORECASE), hint) for pattern, hint in RETIRED_PHRASES
    ]
    findings: list[str] = []
    for path in paths:
        for number, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            for regex, hint in compiled:
                match = regex.search(line)
                if match:
                    name = path.relative_to(root).as_posix()
                    findings.append(f"{name}:{number}: '{match.group(0)}' -> {hint}")
    return findings


def tracked_fixture(root: Path, documents: dict[str, str]) -> None:
    """Create and index fabricated documents in a temporary Git checkout.

    Args:
        root: New temporary directory.
        documents: Relative paths and fake Markdown contents to track.

    Returns:
        None. No commits, identity configuration or network access are used.

    Raises:
        OSError: Fixture files cannot be written or Git is unavailable.
        subprocess.CalledProcessError: Git init/add fails.
    """
    subprocess.run(
        ["git", "init", "--quiet", str(root)], check=True, capture_output=True
    )
    for name, text in documents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(root), "add", "--force", "--", *documents],
        check=True,
        capture_output=True,
    )


class DocsWordingTest(unittest.TestCase):
    """Published docs describe the maintainer's runs plainly."""

    def test_no_retired_disclaimer_phrasing(self) -> None:
        """Check the tracked Markdown inventory; skip in a source archive.

        A source archive or a copy inside another repository has no tracked
        inventory of its own. The check is skipped there, visibly, instead of
        scanning files Git does not publish.
        """
        try:
            paths = published_markdown(ROOT)
        except NotACheckout as exc:
            self.skipTest(str(exc))
        self.assertEqual(find_retired_phrases(paths), [])

    def test_patterns_catch_the_retired_forms(self) -> None:
        """Each retired form is still recognised, so the guard cannot silently lapse."""
        samples = [
            "Author-reported hardware result.",
            "The maintainer reports one campaign.",
            "See the limited reported execution.",
            "It cannot be verified from this checkout.",
            "Reported execution, not checkout-verifiable data.",
        ]
        compiled = [
            re.compile(pattern, re.IGNORECASE) for pattern, _ in RETIRED_PHRASES
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(any(regex.search(sample) for regex in compiled))

    def test_plain_statement_passes(self) -> None:
        """The plain form used in the docs is not flagged."""
        plain = (
            "The maintainer has run one campaign on their own hardware. The raw data is "
            "not published, so the run cannot be checked from this repository."
        )
        compiled = [
            re.compile(pattern, re.IGNORECASE) for pattern, _ in RETIRED_PHRASES
        ]
        self.assertFalse(any(regex.search(plain) for regex in compiled))

    def test_inventory_ignores_generated_and_untracked_but_detects_tracked_phrases(
        self,
    ) -> None:
        """A tracked violation still fails; generated, hidden and untracked files stay outside."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tracked_fixture(
                root,
                {
                    "README.md": "Plain published text.\n",
                    "docs/guide.md": "The maintainer reports one campaign.\n",
                    "build/generated.md": "Author-reported generated text.\n",
                    ".hidden/note.md": "Author-reported hidden text.\n",
                },
            )
            for name in ("local-notes/review.md", "docs/local-draft.md"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("Author-reported untracked text.\n")
            selected = published_markdown(root)
            self.assertEqual(
                [p.relative_to(root).as_posix() for p in selected],
                ["README.md", "docs/guide.md"],
            )
            findings = find_retired_phrases(selected, root)
            self.assertEqual(len(findings), 1)
            self.assertTrue(findings[0].startswith("docs/guide.md:1:"))
            (root / "docs/guide.md").write_text("Plain published text.\n")
            self.assertEqual(find_retired_phrases(published_markdown(root), root), [])

    def test_inventory_handles_spaced_names_deleted_files_and_symlinks(self) -> None:
        """Tracked names are not split on spaces or followed outside the inventory."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tracked_fixture(
                root,
                {
                    "README.md": "Plain text.\n",
                    "docs/topic with spaces.md": "The maintainer reports one campaign.\n",
                    "docs/deleted.md": "Deleted file.\n",
                },
            )
            (root / "docs/deleted.md").unlink()
            target = root / "local-note.md"
            target.write_text("Author-reported local text.\n")
            (root / "docs/link.md").symlink_to(target)
            subprocess.run(
                ["git", "-C", str(root), "add", "--force", "--", "docs/link.md"],
                check=True,
                capture_output=True,
            )
            selected = published_markdown(root)
            self.assertEqual(
                [p.relative_to(root).as_posix() for p in selected],
                ["README.md", "docs/topic with spaces.md"],
            )
            findings = find_retired_phrases(selected, root)
            self.assertEqual(len(findings), 1)
            self.assertTrue(findings[0].startswith("docs/topic with spaces.md:1:"))

    def test_inventory_requires_its_own_checkout_root(self) -> None:
        """A missing inventory or an enclosing repository is reported, never a clean pass."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with self.assertRaisesRegex(NotACheckout, "Git checkout"):
                published_markdown(root)
            tracked_fixture(root, {"README.md": "Plain text.\n"})
            nested = root / "nested"
            nested.mkdir()
            with self.assertRaisesRegex(NotACheckout, "checkout root"):
                published_markdown(nested)


if __name__ == "__main__":
    unittest.main()

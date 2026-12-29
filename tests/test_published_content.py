# SPDX-License-Identifier: Apache-2.0
"""Published-content and link checks from docs/RELEASING.md, as unit tests.

Every relative Markdown link must resolve inside the checkout and every
``#anchor`` on a Markdown target must name a heading or an ``<a name|id>``
there. Text files must not carry a home or user path, a non-documentation
IPv4 address or a real e-mail address. Loopback, ``0.0.0.0`` and the RFC 5737
documentation ranges are allowed, as are example and GitHub noreply mail
domains. Host names are not checked here; they are reviewed before release.

A directory that holds a file named ``.unpublished`` is left out of the
checks, with everything below it, and links into it count as broken. The
published tree carries no such marker, so there every file is checked.
"""

# Standard
from pathlib import Path
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
#: Marker file: its directory and everything below it are not published.
MARKER = ".unpublished"
SKIP_PARTS = {".git", "__pycache__", ".venv", "build", "dist"}
TEXT_SUFFIXES = (".py", ".md", ".json", ".toml", ".yml", ".yaml", ".txt", ".sh")
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
HTML_ANCHOR = re.compile(r"""<a\s+(?:name|id)=["']([^"']+)["']""")
OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
IPV4 = re.compile(r"(?<![\w.])" + r"\.".join([OCTET] * 4) + r"(?![\w.])")
DOC_IP = re.compile(
    r"^(?:127\.\d+\.\d+\.\d+|0\.0\.0\.0|192\.0\.2\.\d+|198\.51\.100\.\d+"
    r"|203\.0\.113\.\d+)$"
)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
MAIL_OK = re.compile(r"^(?:example\.(?:com|org|net)|users\.noreply\.github\.com)$")
HOME = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")


def unpublished_dirs(root: Path) -> list[str]:
    """Directories under ``root`` (POSIX, relative) that hold a ``MARKER`` file.

    Args:
        root: Tree to search.

    Returns:
        Sorted relative directory paths; empty when no marker exists.
    """
    return sorted(
        m.parent.relative_to(root).as_posix()
        for m in root.rglob(MARKER)
        if m.is_file() and not SKIP_PARTS & set(m.relative_to(root).parts)
    )


def is_unpublished(rel: str, dirs: list[str]) -> bool:
    """Whether the relative path ``rel`` is one of ``dirs`` or lies below one."""
    return any(d == "." or rel == d or rel.startswith(d + "/") for d in dirs)


def published(suffixes: tuple[str, ...], root: Path = ROOT) -> list[Path]:
    """Files of the given suffixes that the tree at ``root`` publishes.

    Args:
        suffixes: File-name endings to include.
        root: Tree to list; defaults to this checkout.

    Returns:
        Sorted files outside build/VCS directories and marked directories.
    """
    dirs = unpublished_dirs(root)
    found = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if (
            path.is_file()
            and path.name.endswith(suffixes)
            and not SKIP_PARTS & set(path.relative_to(root).parts)
            and not is_unpublished(rel, dirs)
        ):
            found.append(path)
    return found


def slug(heading: str) -> str:
    """GitHub-style anchor for one heading text."""
    text = re.sub(r"<[^>]+>", "", heading.strip().lower())
    text = text.replace("`", "").replace("*", "")
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(text: str) -> set[str]:
    """Heading anchors (with ``-n`` suffixes for repeats) and HTML anchors."""
    found, seen, fence = set(HTML_ANCHOR.findall(text)), {}, False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        match = None if fence else HEADING.match(line)
        if match:
            base = slug(match.group(1))
            count = seen.get(base, 0)
            found.add(base if count == 0 else base + "-" + str(count))
            seen[base] = count + 1
    return found


def broken_links(path: Path, root: Path = ROOT) -> list[str]:
    """Relative links in one Markdown file that do not resolve.

    Args:
        path: Markdown file inside ``root``.
        root: Tree the links must stay in; defaults to this checkout.

    Returns:
        ``name:line target`` for each link that leaves ``root``, points at a
        missing or unpublished file, or names a missing anchor.
    """
    dirs = unpublished_dirs(root)
    problems, fence = [], False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        for target in [] if fence else LINK.findall(line):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target):
                continue
            name, _, anchor = target.partition("#")
            resolved = (path.parent / name).resolve() if name else path
            rel = (
                resolved.relative_to(root).as_posix()
                if root.resolve() in resolved.parents
                else ""
            )
            if name and (not rel or not resolved.exists() or is_unpublished(rel, dirs)):
                problems.append("%s:%d %s" % (path.name, number, target))
            elif anchor and resolved.suffix == ".md" and resolved.is_file():
                if anchor.lower() not in anchors(resolved.read_text(encoding="utf-8")):
                    problems.append("%s:%d %s (anchor)" % (path.name, number, target))
    return problems


def content_problems(text: str) -> list[str]:
    """Home paths, non-documentation IPv4 addresses and real e-mail addresses."""
    found = [m.group(0) for m in HOME.finditer(text)]
    found += [m.group(0) for m in IPV4.finditer(text) if not DOC_IP.match(m.group(0))]
    found += [
        m.group(0)
        for m in EMAIL.finditer(text)
        if not (MAIL_OK.match(m.group(1)) or DOC_IP.match(m.group(1)))
    ]
    return found


class PublishedContentTests(unittest.TestCase):
    """RELEASING 'Links' and 'Published content' checks on this tree."""

    def test_relative_links_resolve(self) -> None:
        problems = [p for path in published((".md",)) for p in broken_links(path)]
        self.assertEqual(problems, [])

    def test_no_private_paths_addresses_or_mail(self) -> None:
        problems = []
        for path in published(TEXT_SUFFIXES):
            rel = path.relative_to(ROOT).as_posix()
            for hit in content_problems(
                path.read_text(encoding="utf-8", errors="replace")
            ):
                problems.append(rel + ": " + hit)
        self.assertEqual(problems, [])

    def test_detectors_find_what_they_promise(self) -> None:
        """Synthetic strings are built here so this file holds none itself."""
        home = "/" + "Users" + "/someone/x"
        address = ".".join(["10", "1", "2", "3"])
        mail = "person" + "@" + "corp.invalid"
        found = content_problems(" ".join([home, address, mail, "v1.2.3"]))
        self.assertEqual(found, ["/" + "Users" + "/someone", address, mail])
        fine = " ".join(
            [
                ".".join(["127", "0", "0", "1"]),
                ".".join(["192", "0", "2", "10"]),
                "dev" + "@" + "example.com",
            ]
        )
        self.assertEqual(content_problems(fine), [])
        self.assertEqual(slug('Set `A_B` for <a name="x"></a>it'), "set-a_b-for-it")
        self.assertEqual(
            anchors('## <a name="n"></a>Title\n## Title\n'), {"n", "title", "title-1"}
        )


class MarkerTests(unittest.TestCase):
    """A ``.unpublished`` marker hides its directory; nothing else is hidden."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "docs/notes").mkdir(parents=True)
        (self.root / "docs/notes/n.md").write_text("notes\n")
        (self.root / "docs/a.md").write_text("[n](notes/n.md)\n")

    def test_without_a_marker_every_file_is_published(self) -> None:
        names = [
            p.relative_to(self.root).as_posix() for p in published((".md",), self.root)
        ]
        self.assertEqual(names, ["docs/a.md", "docs/notes/n.md"])
        self.assertEqual(unpublished_dirs(self.root), [])
        self.assertEqual(broken_links(self.root / "docs/a.md", self.root), [])

    def test_marker_hides_its_directory_and_breaks_links_into_it(self) -> None:
        (self.root / "docs/notes" / MARKER).write_text("")
        names = [
            p.relative_to(self.root).as_posix() for p in published((".md",), self.root)
        ]
        self.assertEqual(names, ["docs/a.md"])
        self.assertEqual(unpublished_dirs(self.root), ["docs/notes"])
        self.assertEqual(
            broken_links(self.root / "docs/a.md", self.root), ["a.md:1 notes/n.md"]
        )

    def test_a_directory_named_like_the_marker_is_not_a_marker(self) -> None:
        (self.root / "docs/notes" / MARKER).mkdir()
        self.assertEqual(unpublished_dirs(self.root), [])

    def test_is_unpublished_matches_whole_path_segments(self) -> None:
        self.assertTrue(is_unpublished("docs/notes", ["docs/notes"]))
        self.assertTrue(is_unpublished("docs/notes/x.md", ["docs/notes"]))
        self.assertFalse(is_unpublished("docs/notes2/x.md", ["docs/notes"]))


if __name__ == "__main__":
    unittest.main()

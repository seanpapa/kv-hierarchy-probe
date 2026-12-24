# SPDX-License-Identifier: Apache-2.0
"""Published-content and link checks from docs/RELEASING.md, as unit tests.

Every relative Markdown link must resolve inside the checkout and every
``#anchor`` on a Markdown target must name a heading or an ``<a name|id>``
there. Text files must not carry a home or user path, a non-documentation
IPv4 address or a real e-mail address. Loopback, ``0.0.0.0`` and the RFC 5737
documentation ranges are allowed, as are example and GitHub noreply mail
domains. Host names are not checked here; they are reviewed before release.
"""

# Standard
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
#: Directories that are not published from this tree.
UNPUBLISHED = ("docs/design",)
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


def published(suffixes: tuple[str, ...]) -> list[Path]:
    """Files of the given suffixes that this tree publishes."""
    found = []
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT).as_posix()
        if (
            path.is_file()
            and path.name.endswith(suffixes)
            and not SKIP_PARTS & set(path.relative_to(ROOT).parts)
            and not any(rel == d or rel.startswith(d + "/") for d in UNPUBLISHED)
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


def broken_links(path: Path) -> list[str]:
    """Relative links in one Markdown file that do not resolve."""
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
                resolved.relative_to(ROOT).as_posix()
                if ROOT in resolved.parents
                else ""
            )
            if name and (
                not rel
                or not resolved.exists()
                or any(rel == d or rel.startswith(d + "/") for d in UNPUBLISHED)
            ):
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


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: Apache-2.0
"""The NFS/RDMA quickstart states what the code and the bundled example do.

The page quotes each Gate's time bound and the first lines of a bundled
report. Both are checked here against the public interfaces, so the page
cannot drift from the coordinator or the report.
"""

# Standard
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import io
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/nfs_family"))

# Third Party
import coordinator  # noqa: E402

# First Party
from kvprobe.cli import main as kvprobe_main  # noqa: E402

PAGE = ROOT / "docs/NFS-FAMILY-QUICKSTART.md"
EXAMPLE = ROOT / "examples/nfs-family/synthetic-all-gates.json"
OPERATOR = {
    "nfs_family_operator_version": "0.2.0-experimental",
    "export": "storage.invalid:/export/kv",
    "mount_options": "vers=4.2,proto=rdma,port=20049",
    "model": "/models/tiny",
    "python": "/usr/bin/python3",
    "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
    "offload_cleanup": "installed",
}


def _seconds(text: str) -> list[int]:
    """Every ``<n> seconds`` number in ``text``, commas removed."""
    found = re.findall(r"([0-9][0-9,]*) seconds", " ".join(text.split()))
    return [int(n.replace(",", "")) for n in found]


class QuickstartTests(unittest.TestCase):
    """Numbers and output quoted on the page equal what the code gives."""

    def setUp(self) -> None:
        self.text = PAGE.read_text(encoding="utf-8")

    def test_time_bounds_equal_the_coordinator_bounds(self) -> None:
        bounds = {
            gate: coordinator.launch_entry(Path("/work"), OPERATOR, gate, gate)[
                "timeout_seconds"
            ]
            for gate in coordinator.GATES
        }
        role = {bounds[g] for g in coordinator.ROLE_GATES}
        sweep = {bounds["G4"], bounds["G5"]}
        self.assertEqual(len(role), 1)
        self.assertEqual(len(sweep), 1)
        self.assertEqual(
            _seconds(self.text), [role.pop(), sweep.pop(), sum(bounds.values())]
        )

    def test_report_excerpt_is_the_report_output(self) -> None:
        block = re.search(r"```text\n(NOT A MEASUREMENT.*?)```", self.text, re.S)
        self.assertIsNotNone(block)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = kvprobe_main(["report", str(EXAMPLE)])
        self.assertEqual(code, 1)
        lines = out.getvalue().splitlines()
        excerpt = block.group(1).splitlines()  # type: ignore[union-attr]
        self.assertEqual(lines[: len(excerpt)], excerpt)

    def test_entry_points_link_to_the_page(self) -> None:
        for page, link in (
            ("README.md", "docs/NFS-FAMILY-QUICKSTART.md"),
            ("docs/README.md", "NFS-FAMILY-QUICKSTART.md"),
            ("docs/NFS-RDMA-EXPERIMENTAL.md", "NFS-FAMILY-QUICKSTART.md"),
        ):
            with self.subTest(page=page):
                text = (ROOT / page).read_text(encoding="utf-8")
                self.assertIn("(" + link + ")", text)


if __name__ == "__main__":
    unittest.main()

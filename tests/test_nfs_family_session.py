# SPDX-License-Identifier: Apache-2.0
"""Public session and sweep tools and their store-binding tool profile.

Synthetic only: no engine, GPU, mount or NFS is used. The tools under
``scripts/nfs_family/session/`` are imported with that directory on the path,
as a producer runs them.
"""

# Standard
from hashlib import sha256
from pathlib import Path
import re
import sys
import tempfile
import unittest

# First Party
from kvprobe import nfs_capacity_read_association, nfs_capacity_store_binding
from kvprobe.nfs_capacity_capture_profile import (
    PUBLIC_V1_TOOLS,
    tool_profile_recognized,
)
from kvprobe.nfs_capacity_store_binding import PROFILE

SESSION = Path(__file__).resolve().parents[1] / "scripts/nfs_family/session"


class ToolProfileTests(unittest.TestCase):
    """Maintainer tool profile unchanged; public_v1 pinned to the public files."""

    def test_public_pins_equal_the_public_files(self) -> None:
        self.assertEqual(set(PUBLIC_V1_TOOLS), set(PROFILE))
        for name, digest in PUBLIC_V1_TOOLS.items():
            with self.subTest(tool=name):
                self.assertEqual(
                    sha256((SESSION / name).read_bytes()).hexdigest(), digest
                )

    def test_maintainer_profile_is_recognized_exactly_as_before(self) -> None:
        old = lambda s: not any(s.get(n) != d for n, d in PROFILE.items())  # noqa: E731
        cases = [
            dict(PROFILE),
            {**PROFILE, "extra.py": "0" * 64},
            {k: v for k, v in list(PROFILE.items())[1:]},
            {**PROFILE, next(iter(PROFILE)): "1" * 64},
            {},
        ]
        for sources in cases:
            with self.subTest(sources=sorted(sources)):
                self.assertEqual(
                    tool_profile_recognized(sources, PROFILE), old(sources)
                )

    def test_public_profile_is_recognized_and_a_mix_is_not(self) -> None:
        self.assertTrue(tool_profile_recognized(dict(PUBLIC_V1_TOOLS), PROFILE))
        mixed = dict(PUBLIC_V1_TOOLS)
        name = next(iter(mixed))
        mixed[name] = PROFILE[name]
        self.assertFalse(tool_profile_recognized(mixed, PROFILE))

    def test_store_binding_and_read_association_use_the_profile_check(self) -> None:
        for module in (nfs_capacity_store_binding, nfs_capacity_read_association):
            text = Path(module.__file__).read_text(encoding="utf-8")
            self.assertIn("tool_profile_recognized(sources, PROFILE)", text)


class SessionToolTests(unittest.TestCase):
    """Installed cleanup only; no private provenance in the public tools."""

    def setUp(self) -> None:
        sys.path.insert(0, str(SESSION))
        self.addCleanup(sys.path.remove, str(SESSION))

    def test_installed_cleanup_is_recorded_and_wakeup_reference_refused(self) -> None:
        # Third Party
        import offload_cleanup

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            offload_cleanup.CleanupSelection(
                root, offload_cleanup.CleanupMode.INSTALLED, "inprocess.v1"
            )
            self.assertTrue((root / "offload-cleanup-selected.json").is_file())
            with self.assertRaisesRegex(ValueError, "not available"):
                offload_cleanup.CleanupSelection(
                    root / "x",
                    offload_cleanup.CleanupMode.WAKEUP_REFERENCE,
                    "inprocess.v1",
                )

    def test_tiny_session_uses_the_public_cleanup_selection(self) -> None:
        text = (SESSION / "tiny_session.py").read_text(encoding="utf-8")
        self.assertIn("from offload_cleanup import CleanupMode, CleanupSelection", text)
        self.assertNotIn("reference_cleanup", text)

    def test_tools_name_no_private_source_or_label(self) -> None:
        forbidden = re.compile(
            r"(?i)\bprivate\b(?!_child)|port_g4" + r"_reader|integration\s+step"
            r"|\bqualification/|producer" + r"/tools/|/(?:Users|home)/"
            r"|offload_cleanup_refer" + r"ence|(?-i:\bF[0-9]-[0-9]\b)"
        )
        for path in sorted(SESSION.glob("*.py")):
            with self.subTest(tool=path.name):
                self.assertEqual(
                    forbidden.findall(path.read_text(encoding="utf-8")), []
                )


if __name__ == "__main__":
    unittest.main()

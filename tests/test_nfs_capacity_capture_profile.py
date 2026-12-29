# SPDX-License-Identifier: Apache-2.0
"""Capture source profiles: maintainer campaigns read as before, public_v1 added.

Synthetic bundles only. ``old_capture_sources`` and ``old_source_identity``
restate the reader's lookups before profiles existed, so every maintainer
case is compared with the earlier behaviour value for value.
"""

# Standard
from hashlib import sha256
from pathlib import Path
from typing import Any
import re
import unittest

# First Party
from kvprobe import (
    nfs_capacity_capture_profile,
    nfs_capacity_collector,
    nfs_capacity_serving_contract,
    nfs_scope_collector,
)
from kvprobe.nfs_capacity_capture_profile import (
    PROFILES,
    capture_profile,
    local_sources,
    snapshot_profile_digests,
)

KVPROBE = Path(nfs_capacity_capture_profile.__file__).resolve().parent
CAPTURE_MODULES = (
    "nfs_capacity_capture_scope.py",
    "nfs_capacity_capture_io.py",
    "nfs_capacity_capture_baseline.py",
    "nfs_scope_collector.py",
    "nfs_proc_source.py",
)


def bundle(sources: Any) -> dict[str, Any]:
    """A synthetic bundle whose snapshot holds ``sources``."""
    return {"family": {"producer_sources": sources}}


def old_capture_sources(value: dict[str, Any]) -> dict[str, Any]:
    """The reader's capture lookup before profiles (maintainer paths only)."""
    family = value.get("family")
    sources = family.get("producer_sources") if isinstance(family, dict) else None
    out = {}
    for name in ("scope_capture.py", "io_capture.py", "baseline_capture.py"):
        entry = sources.get("g4_capture/" + name) if isinstance(sources, dict) else None
        out[name] = entry if isinstance(entry, str) else None
    return out


def old_source_identity(value: dict[str, Any]) -> dict[str, Any]:
    """The reader's collector lookup before profiles (maintainer paths only)."""
    family = value.get("family")
    sources = family.get("producer_sources") if isinstance(family, dict) else None
    sources = sources if isinstance(sources, dict) else {}
    return {
        name: sources.get("scope-collector/" + name)
        for name in ("metadata_collector.py", "proc_source.py")
    }


def every_path(profile: str, digest: str = "a") -> dict[str, str]:
    """Snapshot entries for every path of one profile."""
    return {
        path: digest * 64
        for part in PROFILES[profile].values()
        for path in part.values()
    }


class ProfileTests(unittest.TestCase):
    """Profile choice and lookups."""

    def test_maintainer_campaigns_read_exactly_as_before(self) -> None:
        cases = [
            every_path("maintainer"),
            {**every_path("maintainer"), "kvprobe/first_output_timing.py": "b" * 64},
            {**every_path("maintainer"), **every_path("public_v1", "c")},
            {"g4_capture/scope_capture.py": "d" * 64},
            {"scope-collector/proc_source.py": 7, "g4_capture/io_capture.py": 7},
            {},
            None,
            "not a mapping",
        ]
        for sources in cases:
            with self.subTest(sources=sources):
                value = bundle(sources)
                self.assertEqual(capture_profile(value), "maintainer")
                self.assertEqual(
                    nfs_capacity_serving_contract.capture_sources(value),
                    old_capture_sources(value),
                )
                self.assertEqual(
                    nfs_capacity_collector.source_identity(value),
                    old_source_identity(value),
                )
        for value in ({}, {"family": None}, {"family": {"producer_sources": []}}):
            self.assertEqual(
                nfs_capacity_serving_contract.capture_sources(value),
                old_capture_sources(value),
            )
            self.assertEqual(
                nfs_capacity_collector.source_identity(value),
                old_source_identity(value),
            )

    def test_public_v1_reads_the_package_paths(self) -> None:
        value = bundle(every_path("public_v1", "e"))
        self.assertEqual(capture_profile(value), "public_v1")
        self.assertEqual(
            nfs_capacity_serving_contract.capture_sources(value),
            {
                "scope_capture.py": "e" * 64,
                "io_capture.py": "e" * 64,
                "baseline_capture.py": "e" * 64,
            },
        )
        self.assertEqual(
            nfs_capacity_collector.source_identity(value),
            {"metadata_collector.py": "e" * 64, "proc_source.py": "e" * 64},
        )

    def test_public_v1_missing_entry_is_null_never_a_match(self) -> None:
        sources = every_path("public_v1")
        del sources["kvprobe/nfs_capacity_capture_io.py"]
        found = snapshot_profile_digests(bundle(sources), "capture")
        self.assertIsNone(found["io_capture.py"])

    def test_any_maintainer_path_selects_the_maintainer_profile(self) -> None:
        sources = {
            **every_path("public_v1"),
            "scope-collector/proc_source.py": "f" * 64,
        }
        value = bundle(sources)
        self.assertEqual(capture_profile(value), "maintainer")
        self.assertEqual(
            snapshot_profile_digests(value, "collector"),
            {"metadata_collector.py": None, "proc_source.py": "f" * 64},
        )

    def test_role_names_are_the_same_in_both_profiles(self) -> None:
        for part in ("capture", "collector"):
            self.assertEqual(
                list(PROFILES["maintainer"][part]), list(PROFILES["public_v1"][part])
            )

    def test_unknown_part_is_refused(self) -> None:
        with self.assertRaises(KeyError):
            snapshot_profile_digests(bundle({}), "other")


class LocalSourceTests(unittest.TestCase):
    """What a producer using these modules records."""

    def test_local_sources_hash_the_installed_files(self) -> None:
        for part, paths in PROFILES["public_v1"].items():
            expected = {
                role: sha256((KVPROBE / Path(path).name).read_bytes()).hexdigest()
                for role, path in paths.items()
            }
            self.assertEqual(local_sources(part), expected)

    def test_collector_records_its_public_files(self) -> None:
        self.assertEqual(
            nfs_scope_collector.source_identity(), local_sources("collector")
        )

    def test_public_snapshot_of_these_files_matches_what_they_record(self) -> None:
        snapshot = {
            path: sha256((KVPROBE / Path(path).name).read_bytes()).hexdigest()
            for part in PROFILES["public_v1"].values()
            for path in part.values()
        }
        value = bundle(snapshot)
        self.assertEqual(
            nfs_capacity_serving_contract.capture_sources(value),
            local_sources("capture"),
        )
        self.assertEqual(
            nfs_capacity_collector.source_identity(value), local_sources("collector")
        )


class PublicTextTests(unittest.TestCase):
    """The capture modules carry no private provenance."""

    def test_capture_modules_name_no_private_source_generator_or_label(self) -> None:
        """The pattern is split so this file does not hold the names it looks for."""
        forbidden = re.compile(
            r"(?i)\bprivate\b(?!_rdma)|port_g4" + r"_reader|integration\s+step"
            r"|\bqualification/|producer/tools|\(sha256\s+[0-9a-f]{12}\)"
            r"|/(?:Users|home)/|(?-i:\bF[0-9]-[0-9]\b)"
        )
        for name in CAPTURE_MODULES + ("nfs_capacity_capture_profile.py",):
            with self.subTest(module=name):
                text = (KVPROBE / name).read_text(encoding="utf-8")
                self.assertEqual(forbidden.findall(text), [])

    def test_capture_modules_carry_the_common_header(self) -> None:
        for name in CAPTURE_MODULES:
            with self.subTest(module=name):
                text = (KVPROBE / name).read_text(encoding="utf-8")
                self.assertIn("Copied whole from the maintainer's reviewed", text)
                self.assertIn("kvprobe.nfs_capacity_capture_profile", text)


if __name__ == "__main__":
    unittest.main()

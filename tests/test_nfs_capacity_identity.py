# SPDX-License-Identifier: Apache-2.0
"""Source identity of the G4 capacity reader (snapshot digests); synthetic only."""

# Standard
from pathlib import Path
import unittest

# First Party
from kvprobe import nfs_capacity_collector, nfs_capacity_serving_contract

ROOT = Path(__file__).resolve().parents[1] / "kvprobe"
SOURCES = {
    "g4_capture/scope_capture.py": "1" * 64,
    "g4_capture/io_capture.py": "2" * 64,
    "g4_capture/baseline_capture.py": "3" * 64,
    "scope-collector/metadata_collector.py": "4" * 64,
    "scope-collector/proc_source.py": "5" * 64,
    "kvprobe/first_output_timing.py": "6" * 64,
}


def bundle(sources: object) -> dict[str, object]:
    return {"family": {"producer_sources": sources}}


class SnapshotIdentityTests(unittest.TestCase):
    """Recorded digests are compared with the campaign's own snapshot."""

    def test_digests_come_from_the_snapshot(self) -> None:
        self.assertEqual(
            nfs_capacity_serving_contract.capture_sources(bundle(SOURCES)),
            {
                "scope_capture.py": "1" * 64,
                "io_capture.py": "2" * 64,
                "baseline_capture.py": "3" * 64,
            },
        )
        self.assertEqual(
            nfs_capacity_collector.source_identity(bundle(SOURCES)),
            {"metadata_collector.py": "4" * 64, "proc_source.py": "5" * 64},
        )
        self.assertEqual(
            nfs_capacity_serving_contract.snapshot_digest(
                bundle(SOURCES), "kvprobe/first_output_timing.py"
            ),
            "6" * 64,
        )

    def test_absent_or_malformed_snapshot_gives_null_never_a_match(self) -> None:
        for value in ({}, None, [], {"g4_capture/scope_capture.py": 7}):
            with self.subTest(value=value):
                found = nfs_capacity_serving_contract.capture_sources(bundle(value))
                self.assertIsNone(found["scope_capture.py"])
                self.assertIsNone(found["io_capture.py"])
                self.assertEqual(
                    set(nfs_capacity_collector.source_identity(bundle(value)).values()),
                    {None},
                )
        self.assertIsNone(
            nfs_capacity_serving_contract.snapshot_digest({}, "kvprobe/x.py")
        )

    def test_identity_never_reads_the_ports_own_files(self) -> None:
        """No reader module hashes its own source; identity is the snapshot's.

        The capture modules and the profile are producer side: they record
        the digest of the file that ran, which the reader then compares with
        the campaign's snapshot.
        """
        producer = {
            "nfs_capacity_capture_baseline.py",
            "nfs_capacity_capture_io.py",
            "nfs_capacity_capture_scope.py",
            "nfs_capacity_capture_profile.py",
        }
        readers = [p for p in ROOT.glob("nfs_capacity_*.py") if p.name not in producer]
        self.assertEqual(len(readers), 11)
        for path in sorted(readers):
            with self.subTest(module=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("__file__", text)


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: Apache-2.0
"""Failed snapshot originals must never qualify NFS admission evidence."""

# Standard
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

# First Party
from kvprobe.nfs_admission import build_nfs_admission_document
from kvprobe.nfs_timing import build_nfs_timing_document
from kvprobe.report import EvidenceError, assess_evidence

# Local
from nfs_admission_fixtures import campaign
from test_nfs_admission import refresh

ROOT = Path(__file__).resolve().parents[1]
PHASES = ("quiet_before", "request", "quiet_after")
EPOCHS = ("before", "after")


def snapshot_path(root: Path, phase: str, epoch: str) -> Path:
    """Locate a fabricated WRITE snapshot through its retained window references."""
    client = root / "pairs/pair-1/candidate/client"
    controls = json.loads((client / "store-controls.json").read_text())
    window = json.loads(
        (client / "admission-write" / controls[phase]["path"]).read_text()
    )
    return client / "admission-write" / window[epoch]["path"]


def failed_snapshot(root: Path, phase: str, epoch: str) -> None:
    """Record the actual collector's context-change failure shape in mock data."""
    path = snapshot_path(root, phase, epoch)
    value = json.loads(path.read_text())
    value["capture_error"] = "namespace_or_clock_domain_changed"
    value["context_after"] = {
        "mount_namespace": "mnt:[999999]",
        "clock_domain": value["clock_domain"],
    }
    path.write_text(json.dumps(value))
    refresh(root)


def normalized_from_changed_originals(
    root: Path, configuration: dict[str, object], original: dict[str, object]
) -> dict[str, object]:
    """Rebind mock hashes so report checks metadata, not an incidental hash error.

    Paired G1/G2 originals do not assess the separate store WRITE snapshots.
    The explicit 0.6.0 reader must independently refuse their failure metadata.
    """
    document = copy.deepcopy(original)
    document["reuse_evidence"] = build_nfs_timing_document(
        root, configuration, document["reuse_evidence"]["run_id"]
    )
    client = root / "pairs/pair-1/candidate/client"
    for name, ref in document["attempts"][0]["originals"]["candidate"].items():
        data = (client / name).read_bytes()
        ref["sha256"] = sha256(data).hexdigest()
        ref["bytes"] = len(data)
        if ref["text"] is not None:
            ref["text"] = data.decode()
    return document


class FailedAdmissionSnapshotTests(unittest.TestCase):
    """Public ingest/report/CLI behavior on hash-consistent fabricated failures."""

    def test_each_write_snapshot_failure_is_refused_by_ingest(self) -> None:
        """All three controls and both capture epochs preserve a failure as error."""
        for phase in PHASES:
            for epoch in EPOCHS:
                with (
                    self.subTest(phase=phase, epoch=epoch),
                    tempfile.TemporaryDirectory() as temp,
                ):
                    root = Path(temp)
                    configuration = campaign(root)
                    failed_snapshot(root, phase, epoch)
                    with self.assertRaisesRegex(ValueError, "failed store snapshot"):
                        build_nfs_admission_document(
                            root, configuration, "synthetic-failed-capture"
                        )

    def test_each_write_snapshot_failure_is_refused_by_normalized_report(self) -> None:
        """A preexisting normalized envelope cannot bypass independent replay."""
        for phase in PHASES:
            for epoch in EPOCHS:
                with (
                    self.subTest(phase=phase, epoch=epoch),
                    tempfile.TemporaryDirectory() as temp,
                ):
                    root = Path(temp)
                    configuration = campaign(root)
                    original = build_nfs_admission_document(
                        root, configuration, "synthetic-before-failure"
                    )
                    failed_snapshot(root, phase, epoch)
                    document = normalized_from_changed_originals(
                        root, configuration, original
                    )
                    with self.assertRaisesRegex(EvidenceError, "failed store snapshot"):
                        assess_evidence(document)

    def test_failure_marker_presence_is_refused_even_when_null(self) -> None:
        """An empty marker is not a successful snapshot in this versioned contract."""
        for marker in ("capture_error", "context_after"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                configuration = campaign(root)
                original = build_nfs_admission_document(
                    root, configuration, "synthetic-before-marker"
                )
                path = snapshot_path(root, "request", "before")
                value = json.loads(path.read_text())
                value[marker] = None
                path.write_text(json.dumps(value))
                refresh(root)
                document = normalized_from_changed_originals(
                    root, configuration, original
                )
                with self.assertRaisesRegex(EvidenceError, "failed store snapshot"):
                    assess_evidence(document)

    def test_unknown_snapshot_or_proc_fields_are_refused(self) -> None:
        """Unsupported metadata is not silently dropped by the admission reader."""
        for location in ("snapshot", "raw"):
            with self.subTest(location=location), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                configuration = campaign(root)
                original = build_nfs_admission_document(
                    root, configuration, "synthetic-before-extra"
                )
                path = snapshot_path(root, "request", "before")
                value = json.loads(path.read_text())
                target = value if location == "snapshot" else value["raw"]
                target["unexpected"] = None
                path.write_text(json.dumps(value))
                refresh(root)
                document = normalized_from_changed_originals(
                    root, configuration, original
                )
                with self.assertRaisesRegex(
                    EvidenceError, "unexpected or missing store snapshot"
                ):
                    assess_evidence(document)

    def test_cli_refuses_failed_ingest_and_report_without_claims(self) -> None:
        """Failure exits two, writes no evidence output and leaves inputs unchanged."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            configuration = campaign(root)
            original = build_nfs_admission_document(
                root, configuration, "synthetic-before-cli-failure"
            )
            failed_snapshot(root, "request", "after")
            document = normalized_from_changed_originals(root, configuration, original)
            configuration_path = root / "configuration.json"
            configuration_path.write_text(json.dumps(configuration))
            report_input = root / "failed-evidence.json"
            report_input.write_text(json.dumps(document))
            output = root / "refused-output.json"
            before = {
                str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*")
                if p.is_file()
            }
            commands = (
                [
                    "ingest",
                    str(root),
                    "--adapter",
                    "nfs-admission",
                    "--configuration",
                    str(configuration_path),
                    "--run-id",
                    "synthetic-failed-cli",
                    "--output",
                    str(output),
                ],
                ["report", str(report_input), "--no-readings"],
            )
            for command in commands:
                with self.subTest(command=command[0]):
                    result = subprocess.run(
                        [sys.executable, "-m", "kvprobe", *command],
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(
                        result.returncode, 2, result.stdout + result.stderr
                    )
                    self.assertIn("failed store snapshot", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertNotIn("PASS", result.stdout)
                    self.assertNotIn("ECONOMICAL", result.stdout)
                    self.assertFalse(output.exists())
            after = {
                str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*")
                if p.is_file()
            }
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()

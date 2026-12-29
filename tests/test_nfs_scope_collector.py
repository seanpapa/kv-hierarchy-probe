# SPDX-License-Identifier: Apache-2.0
"""Public M1 primitive/ACK contracts using synthetic proc and race outcomes.

The cases are those of the maintainer's reviewed scope-collector suite,
unchanged, with imports pointed at the SDK copies.
"""

# Standard
from dataclasses import asdict, replace
import errno
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

# First Party
from kvprobe.nfs_proc_source import AcquisitionError, Namespace
from kvprobe.nfs_scope_collector import (
    FrameSequence,
    MetadataError,
    Recipe,
    assess_collection,
    collect_metadata,
    encoded,
)

# Local
from nfs_scope_fixtures import OUTER, TARGET, Clock, Handle, Source, binding, stat


class MetadataTests(unittest.TestCase):
    """Success requires complete raw populations, never caller PASS assertions."""

    def setUp(self) -> None:
        """Use exclusively synthetic namespaces, credentials, processes and clock."""
        self.binding = binding()
        self.recipe = Recipe()
        self.source = Source()
        self.clock = Clock()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def capture(self, phase: str = "before") -> dict[str, object]:
        """Collect through the public primitive without any real proc access."""
        return collect_metadata(
            self.binding, self.recipe, self.source, self.clock.now, "synthetic", phase
        )

    def assess(self, receipt: object) -> dict[str, object]:
        """Recheck raw evidence; saved assessment fields cannot substitute."""
        return assess_collection(receipt, self.binding, self.recipe)

    def test_complete_two_pass_population_with_no_credit(self) -> None:
        """Retain outside entries and actual acquisition ordering in both passes."""
        receipt = self.capture()
        result = self.assess(receipt)
        self.assertEqual(result["collection_status"], "complete")
        self.assertEqual(len(receipt["passes"]), 2)
        self.assertEqual(set(receipt["passes"][0]["listed_pids"]), {10, 20, 30})
        self.assertEqual(result["scope_qualification"], "unavailable")
        self.assertEqual(result["collector_trust"], "not_established")
        self.assertTrue(all(h.closed for h in self.source.handles))

    def test_namespace_classification_precedes_uid_read(self) -> None:
        """Foreign UIDs inside are visible; outside credentials are never sampled."""
        receipt = self.capture()
        outside = [h for h in self.source.handles if h.pid == 30]
        self.assertTrue(all("status" not in h.calls for h in outside))
        inside = [h for h in self.source.handles if h.pid == 20]
        self.assertTrue(
            all(h.calls.index("namespace") < h.calls.index("status") for h in inside)
        )
        rows = [r for r in receipt["passes"][0]["observations"] if r["pid"] == 30]
        self.assertIsNone(rows[0]["status"])

    def test_foreign_uid_member_blocks_ack(self) -> None:
        """A foreign inside process cannot be hidden by matching our actor UID."""
        self.source.lists = [[10, 20, 40]] * 2
        result = self.assess(self.capture())
        self.assertEqual(result["collection_status"], "incomplete")
        self.assertIn("foreign_member", result["findings"])

    def test_missing_owner_is_not_empty_success(self) -> None:
        """No inventory can be complete for acceptance without the owner actor."""
        self.source.lists = [[20, 30]] * 2
        self.assertIn("owner_or_actor_missing", self.assess(self.capture())["findings"])

    def test_permission_failure_not_ignored(self) -> None:
        """An unreadable namespace retains errno and blocks complete status."""
        h = Handle(30, 0, 130, 777, OUTER)
        h.namespaces = [PermissionError(errno.EACCES, "synthetic denied")]
        self.source.plans[30] = [h, Handle(30, 0, 130, 777, OUTER)]
        receipt = self.capture()
        error = receipt["passes"][0]["observations"][0]["error"]
        self.assertEqual(error["errno"], errno.EACCES)
        self.assertEqual(error["stage"], "namespace_before")
        self.assertIn("unresolved", self.assess(receipt)["findings"])

    def test_live_enoent_is_unresolved(self) -> None:
        """A stable kernel/no-mm-like task with missing namespace is not vanished."""
        h = Handle(30, 0, 130, 777, OUTER)
        h.namespaces = [FileNotFoundError(errno.ENOENT, "synthetic ns missing")]
        self.source.plans[30] = [h, Handle(30, 0, 130, 777, OUTER)]
        receipt = self.capture()
        self.assertEqual(receipt["passes"][0]["observations"][0]["error"]["errno"], 2)
        self.assertIn("unresolved", self.assess(receipt)["findings"])

    def test_verified_exit_keeps_original_enoent(self) -> None:
        """Pinned exit can explain disappearance while preserving errno 2 verbatim."""
        h = Handle(30, 0, 130, 777, OUTER)
        h.namespaces = [FileNotFoundError(errno.ENOENT, "synthetic vanished")]
        h.alive_value = False
        self.source.plans[30] = [h, Handle(30, 0, 130, 777, OUTER)]
        receipt = self.capture()
        self.assertEqual(receipt["passes"][0]["observations"][0]["error"]["errno"], 2)
        self.assertEqual(self.assess(receipt)["collection_status"], "complete")

    def test_pidfd_esrch_differs_from_generic_pin_error(self) -> None:
        """Only precise pidfd-open ESRCH counts as confirmed absent identity."""
        self.source.plans[30] = [
            AcquisitionError("pidfd_open", ProcessLookupError(3, "synthetic gone")),
            Handle(30, 0, 130, 777, OUTER),
        ]
        self.assertEqual(self.assess(self.capture())["collection_status"], "complete")
        self.source = Source()
        self.source.plans[30] = [
            ProcessLookupError(3, "unknown acquisition stage"),
            Handle(30, 0, 130, 777, OUTER),
        ]
        self.assertIn("unresolved", self.assess(self.capture())["findings"])

    def test_status_failure_keeps_inside_namespace_evidence(self) -> None:
        """Credential failure cannot hide an already identified inside process."""
        h = Handle(20, 10, 120, 1000, TARGET)
        h.status_value = PermissionError(13, "synthetic status denied")
        self.source.plans[20] = [h, Handle(20, 10, 120, 1000, TARGET)]
        receipt = self.capture()
        raw = next(r for r in receipt["passes"][0]["observations"] if r["pid"] == 20)
        self.assertEqual(raw["namespace_before"], asdict(TARGET))
        self.assertIn("unresolved", self.assess(receipt)["findings"])

    def test_namespace_switch_race_is_recorded(self) -> None:
        """Changing opened namespace identity between brackets cannot classify safe."""
        h = Handle(30, 0, 130, 777, OUTER)
        h.namespaces = [OUTER, TARGET]
        self.source.plans[30] = [h, Handle(30, 0, 130, 777, OUTER)]
        self.assertIn("identity_race", self.assess(self.capture())["findings"])

    def test_pid_reuse_in_observation_is_recorded(self) -> None:
        """Two raw start ticks disagree even if numeric PID remains identical."""
        h = Handle(20, 10, 120, 1000, TARGET)
        h.stats = [stat(20, 10, 120), stat(20, 10, 121)]
        self.source.plans[20] = [h, Handle(20, 10, 120, 1000, TARGET)]
        self.assertIn("identity_race", self.assess(self.capture())["findings"])

    def test_registered_identity_drift_is_invalid(self) -> None:
        """A consistently new UID/start is still not the registered actor."""
        self.source.plans[20] = [
            Handle(20, 10, 999, 1000, TARGET),
            Handle(20, 10, 999, 1000, TARGET),
        ]
        with self.assertRaises(MetadataError):
            self.assess(self.capture())

    def test_member_set_changes_between_passes(self) -> None:
        """An actor that disappears between scans cannot leave a complete receipt."""
        self.source.lists = [[10, 20, 30], [10, 30]]
        self.assertIn("membership_changed", self.assess(self.capture())["findings"])

    def test_missing_ancestry_is_unresolved(self) -> None:
        """A registered identity needs a retained parent path to the owner."""
        self.source.plans[20] = [
            Handle(20, 888, 120, 1000, TARGET),
            Handle(20, 888, 120, 1000, TARGET),
        ]
        self.assertIn("ancestry_unresolved", self.assess(self.capture())["findings"])

    def test_mountinfo_raw_is_owner_only(self) -> None:
        """Proc mount metadata is retained within owner identity brackets only."""
        receipt = self.capture()
        for scan in receipt["passes"]:
            for row in scan["observations"]:
                self.assertEqual(row["mountinfo"] is not None, row["pid"] == 10)

    def test_mount_change_between_scans_blocks(self) -> None:
        """Two raw owner mount tables must agree under the frozen epoch policy."""
        h = Handle(10, 0, 100, 0, TARGET)
        h.mount_value += "synthetic mount change\n"
        self.source.plans[10] = [Handle(10, 0, 100, 0, TARGET), h]
        self.assertIn(
            "owner_mountinfo_changed", self.assess(self.capture())["findings"]
        )

    def test_liveness_failure_remains_unknown(self) -> None:
        """A failed pidfd query never becomes an alive/vanished assertion."""
        h = Handle(30, 0, 130, 777, OUTER)
        h.alive_value = OSError(5, "synthetic poll failure")
        self.source.plans[30] = [h, Handle(30, 0, 130, 777, OUTER)]
        self.assertIn("unresolved", self.assess(self.capture())["findings"])

    def test_secondary_poll_failure_is_preserved(self) -> None:
        """A credential error and a subsequent liveness error retain both errnos."""
        handle = Handle(20, 10, 120, 1000, TARGET)
        handle.status_value = PermissionError(13, "synthetic credentials denied")
        handle.alive_value = OSError(5, "synthetic liveness failure")
        self.source.plans[20] = [handle, Handle(20, 10, 120, 1000, TARGET)]
        receipt = self.capture()
        row = next(r for r in receipt["passes"][0]["observations"] if r["pid"] == 20)
        self.assertEqual(row["error"]["errno"], 13)
        self.assertEqual(row["liveness_error"]["errno"], 5)
        self.assertIn("unresolved", self.assess(receipt)["findings"])

    def test_enumeration_failure_keeps_partial_list_and_skipped_pass(self) -> None:
        """A failed scan is not retried until a successful subset appears."""
        self.source.lists = [
            [10, PermissionError(13, "synthetic proc list denied")],
            [10, 20],
        ]
        receipt = self.capture()
        self.assertEqual(receipt["passes"][0]["listed_pids"], [10])
        self.assertFalse(receipt["passes"][1]["enumeration_complete"])
        self.assertEqual(receipt["passes"][1]["error"]["stage"], "not_started")
        self.assertEqual(self.assess(receipt)["collection_status"], "incomplete")

    def test_union_pid_limit_preserves_overflow_diagnostic(self) -> None:
        """One overflow sentinel is retained, with no over-budget observation."""
        self.recipe = Recipe(max_pids=1)
        receipt = self.capture()
        self.assertIn("pid_budget_exceeded", self.assess(receipt)["findings"])
        self.assertEqual(len(receipt["passes"][0]["observations"]), 1)

    def test_deadline_blocks_completion(self) -> None:
        """Exceeding a cooperative clock guard withholds any successful ACK."""
        self.recipe = Recipe(deadline_ns=1)
        self.clock = Clock(step=5)
        self.assertIn("deadline_exceeded", self.assess(self.capture())["findings"])

    def test_backward_clock_is_invalid(self) -> None:
        """Raw monotonic timestamps cannot silently move backward."""
        self.clock = Clock(step=-1)
        with self.assertRaises(MetadataError):
            self.capture()

    def test_json_budget_failure_is_bounded_and_explicit(self) -> None:
        """Oversized raw evidence yields a bounded incomplete hash diagnostic."""
        self.recipe = Recipe(max_json_bytes=4096)
        h = Handle(10, 0, 100, 0, TARGET)
        h.mount_value = "synthetic oversized mountinfo" * 1000
        self.source.plans[10] = [h, Handle(10, 0, 100, 0, TARGET)]
        receipt = self.capture()
        self.assertLessEqual(len(encoded(receipt)), 4096)
        self.assertEqual(self.assess(receipt)["collection_status"], "incomplete")

    def test_collector_context_must_be_root_and_same_domain(self) -> None:
        """A label cannot override actual raw collector credentials/clock."""
        context = self.source.contexts[0]
        raw = replace(
            context.collector, status="Pid:\t99\nPPid:\t0\nUid:\t7\t7\t7\t7\n"
        )
        self.binding = replace(
            self.binding, collector={"pid": 99, "uid": 7, "start_ticks": 90}
        )
        self.source.contexts = [replace(context, collector=raw)] * 2
        self.assertIn("collector_not_root", self.assess(self.capture())["findings"])
        self.source.contexts = [
            replace(context, boot_id="22222222-2222-4222-8222-222222222222")
        ] * 2
        with self.assertRaises(MetadataError):
            self.assess(self.capture())

    def test_collector_context_changes_at_end(self) -> None:
        """End-of-frame context cannot silently switch time namespace."""
        self.source.contexts[1] = replace(
            self.source.contexts[1], time_namespace="time:[99]"
        )
        with self.assertRaises(MetadataError):
            self.assess(self.capture())

    def test_receipt_population_and_assertions_are_rechecked(self) -> None:
        """Dropping rows or adding saved PASS never turns a raw subset complete."""
        receipt = self.capture()
        receipt["passes"][0]["observations"].pop()
        self.assertIn("listed_process_unobserved", self.assess(receipt)["findings"])
        receipt["PASS"] = True
        with self.assertRaises(MetadataError):
            self.assess(receipt)

    def test_duplicate_or_foreign_observed_pid_is_invalid(self) -> None:
        """A row cannot stand in for a missing listed PID."""
        receipt = self.capture()
        receipt["passes"][0]["observations"] *= 2
        with self.assertRaises(MetadataError):
            self.assess(receipt)

    def test_recipe_change_breaks_binding(self) -> None:
        """Different resource guards cannot borrow the old receipt identity."""
        receipt = self.capture()
        with self.assertRaises(MetadataError):
            assess_collection(receipt, self.binding, Recipe(max_pids=2))

    def test_namespace_label_matches_fd_identity(self) -> None:
        """Readlink strings alone are not stable namespace proof."""
        with self.assertRaises(MetadataError):
            replace(self.binding, target=Namespace(1, 77, "mnt:[88]"))

    def test_before_after_ack_only_after_exclusive_write(self) -> None:
        """ACKs follow complete raw replay and close of the corresponding file."""
        sequence = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        before = self.capture()
        ack = sequence.accept("before", self.binding.transaction_id, before)
        self.assertEqual(ack["ack"], "BEFORE_ACK")
        self.assertTrue((sequence.output / "before.receipt.json").exists())
        after = self.capture("after")
        self.assertEqual(
            sequence.accept("after", self.binding.transaction_id, after)["ack"],
            "AFTER_ACK",
        )
        self.assertEqual(sequence.state, "DONE")
        self.assertEqual(ack["scope_qualification"], "unavailable")

    def test_failure_receipt_persisted_without_ack(self) -> None:
        """Unknown before scope is retained and stops the sequence."""
        self.source.lists = [[10, 20, 40]] * 2
        sequence = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        result = sequence.accept("before", self.binding.transaction_id, self.capture())
        self.assertIsNone(result["ack"])
        self.assertEqual(sequence.state, "STOPPED")
        self.assertTrue((sequence.output / "before.receipt.json").exists())

    def test_overlapping_after_frame_kept_without_ack(self) -> None:
        """Reusing the before interval as after cannot complete the sequence."""
        sequence = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        before = self.capture()
        sequence.accept("before", self.binding.transaction_id, before)
        after = self.capture("after")
        after["interval_ns"] = before["interval_ns"][:]
        with self.assertRaises(MetadataError):
            sequence.accept("after", self.binding.transaction_id, after)
        self.assertEqual(sequence.state, "STOPPED")
        self.assertTrue((sequence.output / "after.receipt.json").exists())

    def test_registration_cannot_change_between_frames(self) -> None:
        """Mutable identity dictionaries cannot replace the initial registration."""
        sequence = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        sequence.accept("before", self.binding.transaction_id, self.capture())
        self.binding.actor["start_ticks"] += 1
        after = self.capture("after")
        with self.assertRaises(MetadataError):
            sequence.accept("after", self.binding.transaction_id, after)
        self.assertEqual(sequence.state, "STOPPED")

    def test_wrong_transaction_order_and_duplicate_ack(self) -> None:
        """Cross-operation, after-first and duplicate-before ACKs are refused."""
        receipt = self.capture()
        for phase, token in [
            ("before", "foreign-token"),
            ("after", self.binding.transaction_id),
        ]:
            seq = FrameSequence(self.binding, self.recipe, self.root / phase)
            with self.assertRaises(MetadataError):
                seq.accept(phase, token, receipt)
            self.assertEqual(seq.state, "STOPPED")
        seq = FrameSequence(self.binding, self.recipe, self.root / "duplicate")
        seq.accept("before", self.binding.transaction_id, receipt)
        with self.assertRaises(MetadataError):
            seq.accept("before", self.binding.transaction_id, receipt)

    def test_invalid_identity_keeps_raw_failure_artifact(self) -> None:
        """Contradictory receipt data stays available for diagnosing a failed frame."""
        receipt = self.capture()
        receipt["binding_sha256"] = "0" * 64
        seq = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        with self.assertRaises(MetadataError):
            seq.accept("before", self.binding.transaction_id, receipt)
        self.assertTrue((seq.output / "before.receipt.json").exists())

    def test_existing_output_cannot_issue_ack(self) -> None:
        """Write refusal prevents an ACK and preserves earlier data."""
        seq = FrameSequence(self.binding, self.recipe, self.root / "sequence")
        (seq.output / "before.receipt.json").write_bytes(b"earlier")
        with self.assertRaises(FileExistsError):
            seq.accept("before", self.binding.transaction_id, self.capture())
        self.assertEqual((seq.output / "before.receipt.json").read_bytes(), b"earlier")
        self.assertEqual(seq.state, "STOPPED")

    def test_no_process_or_gpu_execution_in_m1(self) -> None:
        """Only injected synthetic IO runs; no live subprocess or serving import."""
        with patch("subprocess.run", side_effect=AssertionError("no live execution")):
            self.assertEqual(
                self.assess(self.capture())["collection_status"], "complete"
            )

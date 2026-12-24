# SPDX-License-Identifier: Apache-2.0
"""M1-M5 adapter tests on synthetic records; no hardware result is produced."""

# Standard
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

# First Party
from kvprobe.nfs_envelope import NfsEnvelopeError, read_envelope
from kvprobe.nfs_envelope_adapter import (
    LEGACY_GAP,
    build_batch_witness,
    check_witness_sources,
    witness_specification_from_sources,
)

# Local
from nfs_envelope_fixtures import ROLES, Campaign, encoded


def legacy_call(index: int, start: int, end: int) -> dict[str, Any]:
    """Return a synthetic record with the retained sweep I/O call field set."""
    return {
        "buffer_sha256": str(index) * 64,
        "ended_ns": end,
        "key": "synthetic-key-" + str(index),
        "operation": "read",
        "outcome": "returned",
        "path": "/mnt/nfs-envelope-test/synthetic-" + str(index) + ".kv",
        "phase": "op-0002",
        "pid": 4242,
        "requested_bytes": 512,
        "started_ns": start,
        "thread_id": 7,
        "use_odirect": True,
    }


class AdapterTests(unittest.TestCase):
    """Source binding, mapping and refusal behavior of the M1-M5 adapter."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def campaign(self, **kwargs: Any) -> Campaign:
        """Build a campaign in a fresh subdirectory."""
        root = self.tmp / ("campaign-" + str(len(list(self.tmp.iterdir()))))
        root.mkdir()
        return Campaign(root, **kwargs)

    # Positive path and source inventory -------------------------------------

    def test_end_to_end_synthetic_c1_c2_is_synthetic_pass_only(self) -> None:
        """M1-M5 records -> adapter -> witness -> envelope: synthetic PASS only."""
        campaign = self.campaign()
        before = {}
        for name in campaign.replays:
            refs = campaign.sources(name)
            for role in ROLES:
                path = campaign.root / "sources" / refs[role][0]["path"]
                before[path] = path.read_bytes()
            witness = build_batch_witness(
                campaign.root / "batches" / name,
                campaign.plan,
                campaign.policy,
                name,
                campaign.root / "sources",
                refs,
            )
            self.assertEqual(witness["sources"], refs)
            self.assertEqual(witness["source_gaps"], [])
            check_witness_sources(witness, campaign.root / "sources")
        report = read_envelope(campaign.root)
        self.assertEqual(report["synthetic_decision"], "PASS")
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["gate5"], "not_assessed")
        self.assertEqual(
            report["qualified_envelope"], {"min_concurrency": 1, "max_concurrency": 2}
        )
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data, "adapter changed a source")

    def test_witness_records_path_hash_and_profile_per_role(self) -> None:
        """Each role keeps its relative path, SHA-256 and profile."""
        campaign = self.campaign()
        spec = campaign.spec("c2")
        for role in ROLES:
            (ref,) = spec["sources"][role]
            data = (campaign.root / "sources" / ref["path"]).read_bytes()
            self.assertEqual(ref["path"], "c2/" + role + ".json")
            self.assertEqual(ref["sha256"], sha256(data).hexdigest())
        self.assertEqual(
            spec["members"][1]["internal_request_id"],
            campaign.replays["c2"]["timing"]["requests"][1]["internal_request_id"],
        )
        self.assertEqual(spec["runtime"]["upper_tier_capacity_bytes"], 1024)

    # Missing roles: null fields and UNPROVEN reasons, never inferred ---------

    def test_each_missing_role_is_null_and_unproven(self) -> None:
        """A role that was not supplied leaves its fields null with a reason."""
        campaign = self.campaign()
        expected = {
            "m1": "read_ledger_missing",
            "m2": "scope_before_missing",
            "m3": "recompute_baseline_missing:entry-a",
            "m4": "member_process_identity_unknown:r1",
            "m5": "upper_tier_clear_before_batch_not_established",
        }
        for role, reason in expected.items():
            with self.subTest(role=role):
                result = campaign.batch("c1", record_change=lambda r, x=role: r.pop(x))
                self.assertEqual(result["status"], "UNPROVEN")
                self.assertIn("source_role_missing:" + role, result["reasons"])
                self.assertIn(reason, result["reasons"])

    def test_missing_m4_does_not_take_engine_ids_from_timing(self) -> None:
        """Without M4 the engine request ID stays null instead of being copied."""
        campaign = self.campaign()
        spec = campaign.spec("c1", lambda r: r.pop("m4"))
        self.assertIsNone(spec["members"][0]["internal_request_id"])
        self.assertIsNone(spec["runtime"]["local_cpu"])
        partial = campaign.spec("c2", lambda r: r["m4"]["requests"].pop())
        self.assertIn("m4_request_not_recorded:r3", partial["source_gaps"])
        self.assertIsNone(partial["members"][1]["process"])

    def test_null_values_inside_records_stay_unknown(self) -> None:
        """Explicit unknowns in a record become UNPROVEN reasons, not zero."""
        campaign = self.campaign()

        def unknown(records: dict[str, Any]) -> None:
            records["m1"]["calls"][0]["completed_bytes"] = None
            records["m4"]["runtime"]["io_mode"] = None
            records["m3"]["entries"]["entry-a"]["pid"] = None
            records["m3"]["entries"]["entry-a"]["start_ticks"] = None

        result = campaign.batch("c1", record_change=unknown)
        for reason in (
            "completed_read_count_missing:r1",
            "runtime_io_mode_unknown",
            "recompute_process_unknown:entry-a",
        ):
            self.assertIn(reason, result["reasons"])

    # Legacy retained profile --------------------------------------------------

    def test_legacy_c2_shape_alone_stays_unproven_with_missing_level_one(self) -> None:
        """Retained-style c2 call records alone give missing [1] and no envelope."""
        campaign = self.campaign(levels=("c2",))
        timing = campaign.replays["c2"]["timing"]["requests"]
        directory = campaign.root / "sources" / "c2"
        directory.mkdir(parents=True)
        refs = []
        for index, row in enumerate(timing, 3):
            path = directory / ("call-000" + str(index) + ".json")
            path.write_bytes(
                encoded(
                    legacy_call(index, row["submitted_ns"] + 1, row["completed_ns"] - 1)
                )
            )
            refs.append(
                {
                    "path": "c2/" + path.name,
                    "sha256": sha256(path.read_bytes()).hexdigest(),
                    "profile": "legacy_sweep_io_call",
                }
            )
        sources = {"m1": refs, "m2": None, "m3": None, "m4": None, "m5": None}
        witness = build_batch_witness(
            campaign.root / "batches" / "c2",
            campaign.plan,
            campaign.policy,
            "c2",
            campaign.root / "sources",
            sources,
        )
        self.assertIsNone(witness["read_ledger"])
        self.assertEqual(witness["source_gaps"], [LEGACY_GAP])
        report = read_envelope(campaign.root)
        self.assertEqual(report["missing_levels"], [1])
        self.assertIsNone(report["qualified_envelope"])
        self.assertEqual(report["decision"], "UNPROVEN")
        self.assertEqual(report["gate5"], "not_assessed")
        batch = report["levels"][1]["batches"][0]
        self.assertIn("source_gap:" + LEGACY_GAP, batch["reasons"])
        self.assertTrue(all(r["credit"] == "none" for r in batch["requests"]))

    def test_legacy_write_or_backwards_call_is_refused(self) -> None:
        """A legacy write record or a backwards legacy interval is malformed."""
        campaign = self.campaign(levels=("c2",))
        directory = campaign.root / "sources" / "c2"
        directory.mkdir(parents=True)
        for name, record in (
            ("write", {**legacy_call(3, 10, 20), "operation": "write"}),
            ("backwards", legacy_call(3, 20, 10)),
        ):
            with self.subTest(case=name):
                path = directory / (name + ".json")
                path.write_bytes(encoded(record))
                ref = {
                    "path": "c2/" + path.name,
                    "sha256": sha256(path.read_bytes()).hexdigest(),
                    "profile": "legacy_sweep_io_call",
                }
                with self.assertRaises(NfsEnvelopeError):
                    witness_specification_from_sources(
                        campaign.plan,
                        "c2",
                        campaign.root / "sources",
                        {"m1": [ref], "m2": None, "m3": None, "m4": None, "m5": None},
                    )

    # Rejections -------------------------------------------------------------

    def test_missing_record_fields_are_refused(self) -> None:
        """A present record without one of its required fields is malformed."""
        campaign = self.campaign()
        cases = {
            "m1": lambda r: r["m1"]["calls"][0].pop("completed_bytes"),
            "m1-ledger": lambda r: r["m1"].pop("complete"),
            "m2": lambda r: r["m2"].pop("owner"),
            "m3": lambda r: r["m3"]["entries"]["entry-a"].pop("first_output_ns"),
            "m4": lambda r: r["m4"]["runtime"].pop("allocator_bytes"),
            "m4-request": lambda r: r["m4"]["requests"][0].pop("worker_id"),
            "m5": lambda r: r["m5"].pop("completed_ns"),
        }
        for name, change in cases.items():
            with self.subTest(case=name), self.assertRaises(NfsEnvelopeError):
                campaign.spec("c1", change)

    def test_hash_mismatch_and_later_change_are_refused(self) -> None:
        """A wrong expected digest, or a source changed after use, is refused."""
        campaign = self.campaign()
        refs = campaign.sources("c1")
        refs["m3"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(NfsEnvelopeError, "hash mismatch"):
            witness_specification_from_sources(
                campaign.plan, "c1", campaign.root / "sources", refs
            )
        witness = campaign.witness("c1")
        (campaign.root / "sources" / "c1" / "m2.json").write_bytes(b"{}")
        with self.assertRaisesRegex(NfsEnvelopeError, "hash mismatch"):
            check_witness_sources(witness, campaign.root / "sources")

    def test_time_reversal_is_refused(self) -> None:
        """Backwards read, baseline or scope-frame times are contradictions."""
        campaign = self.campaign()

        def read(records: dict[str, Any]) -> None:
            call = records["m1"]["calls"][0]
            call["started_ns"], call["ended_ns"] = call["ended_ns"], call["started_ns"]

        def baseline(records: dict[str, Any]) -> None:
            records["m3"]["entries"]["entry-a"]["first_output_ns"] = 10

        def scope(records: dict[str, Any]) -> None:
            frames = records["m2"]
            frames["before"]["observed_ns"], frames["after"]["observed_ns"] = (
                frames["after"]["observed_ns"],
                frames["before"]["observed_ns"],
            )

        for name, change, message in (
            ("read", read, "backwards read"),
            ("baseline", baseline, "baseline timestamps"),
            ("scope", scope, "scope frames are out of order"),
        ):
            with (
                self.subTest(case=name),
                self.assertRaisesRegex(NfsEnvelopeError, message),
            ):
                campaign.batch("c1", record_change=change)

    def test_duplicate_request_attribution_is_refused_or_unproven(self) -> None:
        """One read attributed twice or a repeated M4 request is refused."""
        campaign = self.campaign()

        def same_read(records: dict[str, Any]) -> None:
            calls = records["m1"]["calls"]
            calls.append({**calls[0], "request_id": "r3", "entry_id": "entry-b"})

        def repeated(records: dict[str, Any]) -> None:
            records["m4"]["requests"].append(dict(records["m4"]["requests"][0]))

        with self.assertRaisesRegex(NfsEnvelopeError, "attributed more than once"):
            campaign.spec("c2", same_read)
        with self.assertRaisesRegex(NfsEnvelopeError, "more than once"):
            campaign.spec("c2", repeated)

        def second_read(records: dict[str, Any]) -> None:
            calls = records["m1"]["calls"]
            calls.append({**calls[0], "started_ns": calls[0]["started_ns"] + 1})

        result = campaign.batch("c2", record_change=second_read)
        self.assertIn("multiple_reads_for_request:r2", result["reasons"])
        self.assertEqual(result["status"], "UNPROVEN")

    def test_process_outside_scope_is_unproven(self) -> None:
        """A scope frame or read process outside the members/owner withholds credit."""
        campaign = self.campaign()
        stranger = {"pid": 9999, "start_ticks": 1}
        frame = campaign.batch(
            "c2",
            record_change=lambda r: r["m2"]["before"]["processes"].append(stranger),
        )
        self.assertIn(
            "batch_contamination:foreign_process_in_scope_before", frame["reasons"]
        )

        def reader(records: dict[str, Any]) -> None:
            records["m1"]["calls"][1].update(pid=9999, start_ticks=1)

        read = campaign.batch("c2", record_change=reader)
        self.assertIn(
            "batch_contamination:read_process_differs_from_member", read["reasons"]
        )

    def test_no_read_after_clear_is_unproven_not_fail(self) -> None:
        """D7: no NFS read after the clear, or a clear after the batch began."""
        campaign = self.campaign()
        late = campaign.batch(
            "c1",
            record_change=lambda r: r["m5"].update(
                completed_ns=r["m1"]["interval_ns"][1]
            ),
        )
        self.assertIn("upper_tier_clear_before_batch_not_established", late["reasons"])
        self.assertEqual(late["status"], "UNPROVEN")
        no_read = campaign.batch("c2", record_change=lambda r: r["m1"]["calls"].pop())
        self.assertIn("request_not_verified_nfs_served:r3", no_read["reasons"])
        self.assertEqual(no_read["status"], "UNPROVEN")
        self.assertEqual(no_read["failures"], [])

    def test_binding_path_profile_and_identity_refusals(self) -> None:
        """Foreign batch, escapes, aliases, profiles and partial identities."""
        campaign = self.campaign()
        cases = {
            "foreign batch": lambda r: r["m1"].update(batch_id="c2"),
            "wrong role": lambda r: r["m5"].update(role="m4_runtime_membership"),
            "m4 extra request": lambda r: r["m4"]["requests"].append(
                {**r["m4"]["requests"][0], "request_id": "r9"}
            ),
            "partial identity": lambda r: r["m4"]["requests"][0].update(
                start_ticks=None
            ),
        }
        for name, change in cases.items():
            with self.subTest(case=name), self.assertRaises(NfsEnvelopeError):
                campaign.spec("c1", change)
        refs = campaign.sources("c1")
        root = campaign.root / "sources"
        escaped = sha256((campaign.root / "plan.json").read_bytes()).hexdigest()
        for name, change, message in (
            ("escape", {"path": "../plan.json", "sha256": escaped}, "canonical"),
            ("absolute", {"path": str(root / "c1" / "m1.json")}, "canonical"),
            ("profile", {"profile": "legacy_sweep_io_call"}, "profile"),
        ):
            with (
                self.subTest(case=name),
                self.assertRaisesRegex(NfsEnvelopeError, message),
            ):
                bad = {**refs, "m2": [{**refs["m2"][0], **change}]}
                witness_specification_from_sources(campaign.plan, "c1", root, bad)
        (root / "alias").symlink_to(root / "c1")
        with self.assertRaisesRegex(NfsEnvelopeError, "alias"):
            witness_specification_from_sources(
                campaign.plan,
                "c1",
                root,
                {**refs, "m2": [{**refs["m2"][0], "path": "alias/m2.json"}]},
            )
        with self.assertRaises(FileNotFoundError):
            witness_specification_from_sources(
                campaign.plan,
                "c1",
                root,
                {**refs, "m2": [{**refs["m2"][0], "path": "c1/absent.json"}]},
            )
        with self.assertRaises(NfsEnvelopeError):
            witness_specification_from_sources(
                campaign.plan, "c1", root, {**refs, "m6": None}
            )


if __name__ == "__main__":
    unittest.main()

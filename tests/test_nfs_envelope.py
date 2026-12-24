# SPDX-License-Identifier: Apache-2.0
"""Synthetic G5 envelope qualification tests; no storage or serving is measured.

Every campaign here is built from mocked /proc counters and a fake engine, and
every witness goes through the M1-M5 adapter. A decision reached on these
inputs is a synthetic decision, labelled as such by the module, and is never a
hardware result.
"""

# Standard
import copy
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

# First Party
from kvprobe.nfs_envelope import (
    NfsEnvelopeError,
    assess_batch,
    assess_envelope,
    envelope_policy_sha256,
    read_envelope,
    validate_batch_witness,
    validate_envelope_policy,
    write_envelope_policy,
    write_retained_replay_policy,
)
from kvprobe.nfs_sweep_plan import write_sweep_plan

# Local
from nfs_envelope_fixtures import (
    ENTRY_BYTES,
    G4_CAPACITY,
    G4_ENTRY_BYTES,
    SERVER,
    Campaign,
    plan_specification,
    policy_specification,
)


class EnvelopeTests(unittest.TestCase):
    """Decision, envelope and rejection behavior of the G5 qualification."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def campaign(self, **kwargs: Any) -> Campaign:
        """Build a campaign in a fresh subdirectory."""
        root = self.tmp / ("campaign-" + str(len(list(self.tmp.iterdir()))))
        root.mkdir()
        return Campaign(root, **kwargs)

    # Positive path -------------------------------------------------------

    def test_complete_synthetic_c1_c2_reaches_synthetic_pass_only(self) -> None:
        """A complete synthetic campaign decides PASS but never sets gate5."""
        campaign = self.campaign()
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["synthetic_decision"], "PASS")
        self.assertEqual(report["gate5"], "not_assessed")
        self.assertEqual(report["evidence_provenance"], "synthetic")
        self.assertEqual(
            report["qualified_envelope"], {"min_concurrency": 1, "max_concurrency": 2}
        )
        self.assertEqual(report["missing_levels"], [])
        self.assertEqual(report["overall"], "not_assessed")
        self.assertEqual(report["numeric_performance_claims"], "suppressed")
        for level in report["levels"]:
            for batch in level["batches"]:
                self.assertEqual(batch["status"], "QUALIFIED")
                self.assertTrue(batch["observed_overlap"])
                for row in batch["requests"]:
                    self.assertEqual(row["classification"], "nfs_read_verified")
                    self.assertEqual(row["correctness"], "matches_recompute")
                    self.assertEqual(row["process"], SERVER)
                    self.assertEqual(row["worker_id"], "engine-core-0")
                    self.assertLess(row["submitted_ns"], row["first_output_ns"])
                    self.assertLess(row["first_output_ns"], row["completed_ns"])

    def test_controlled_provenance_reports_gate5_equal_to_decision(self) -> None:
        """Only controlled_capture copies the decision into gate5.

        The data is synthetic, so the case is kept UNPROVEN (no c2 witness);
        a synthetic input never produces a gate5 PASS in this suite.
        """
        campaign = self.campaign(
            policy_changes={"provenance": "controlled_capture"},
            entry_bytes=G4_ENTRY_BYTES,
            capacity=G4_CAPACITY,
        )
        campaign.witness("c1")
        report = read_envelope(campaign.root)
        self.assertEqual(report["levels"][0]["status"], "QUALIFIED")
        self.assertEqual(report["decision"], "UNPROVEN")
        self.assertEqual(report["gate5"], "UNPROVEN")
        self.assertNotIn("synthetic_decision", report)

    def test_first_controlled_profile_follows_andy_decisions(self) -> None:
        """First controlled run: c1 then c2, zero allowances, G4 tiny geometry."""
        ok = self.campaign(
            policy_changes={"provenance": "controlled_capture"},
            entry_bytes=G4_ENTRY_BYTES,
            capacity=G4_CAPACITY,
        )
        validate_envelope_policy(ok.policy, ok.plan)
        widened = copy.deepcopy(ok.policy)
        widened["byte_policy"]["allowed_excess_bytes"] = 1
        with self.assertRaisesRegex(NfsEnvelopeError, "zero byte allowances"):
            validate_envelope_policy(widened, ok.plan)
        synthetic = self.campaign()
        relabelled = copy.deepcopy(synthetic.policy)
        relabelled["provenance"] = "controlled_capture"
        with self.assertRaisesRegex(NfsEnvelopeError, "G4 tiny geometry"):
            validate_envelope_policy(relabelled, synthetic.plan)
        for levels, required in ((("c1", "c2", "c3"), [1, 2]), (("c1", "c2"), [1])):
            plan = write_sweep_plan(
                self.tmp / ("p" + str(len(levels)) + str(required[-1]) + ".json"),
                plan_specification(levels, G4_ENTRY_BYTES, G4_CAPACITY),
            )
            with self.assertRaisesRegex(NfsEnvelopeError, "c1 then c2"):
                write_envelope_policy(
                    self.tmp / ("q" + str(len(levels)) + str(required[-1]) + ".json"),
                    plan,
                    policy_specification(
                        plan, required, provenance="controlled_capture"
                    ),
                )

    def test_retained_replay_never_qualifies_or_sets_gate5(self) -> None:
        """A post-capture policy keeps every batch UNPROVEN and gate5 unset."""
        campaign = self.campaign(policy_changes={"provenance": "retained_replay"})
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["gate5"], "not_assessed")
        self.assertEqual(report["retained_replay_decision"], "UNPROVEN")
        self.assertNotIn("synthetic_decision", report)
        self.assertIn(
            "policy_post_capture_not_ex_ante",
            report["levels"][0]["batches"][0]["reasons"],
        )
        for level in report["levels"]:
            for batch in level["batches"]:
                self.assertEqual(batch["status"], "UNPROVEN")
                self.assertTrue(all(r["credit"] == "none" for r in batch["requests"]))

    def test_retained_replay_is_separate_from_controlled_capture(self) -> None:
        """Retained replay has its own writer and never mixes with a controlled run."""
        controlled = self.campaign(
            policy_changes={"provenance": "controlled_capture"},
            entry_bytes=G4_ENTRY_BYTES,
            capacity=G4_CAPACITY,
        )
        spec = policy_specification(controlled.plan, [1, 2])
        spec["provenance"] = "retained_replay"
        with self.assertRaisesRegex(NfsEnvelopeError, "write_retained_replay_policy"):
            write_envelope_policy(self.tmp / "mixed.json", controlled.plan, spec)
        del spec["provenance"]
        replay = write_retained_replay_policy(
            self.tmp / "replay.json", controlled.plan, spec
        )
        with self.assertRaises(NfsEnvelopeError):
            write_retained_replay_policy(
                self.tmp / "replay-2.json",
                controlled.plan,
                {**spec, "provenance": "controlled_capture"},
            )
        # A witness bound to the controlled policy is refused under the replay
        # policy, and the other way round.
        witness = controlled.bind("c1", controlled.spec("c1"))
        with self.assertRaises(NfsEnvelopeError):
            assess_batch(
                controlled.plan,
                replay,
                "c1",
                controlled.replays["c1"],
                witness,
                controlled.manifest("c1"),
            )
        qualified = controlled.batch("c1")
        self.assertEqual(qualified["status"], "QUALIFIED")
        with self.assertRaisesRegex(NfsEnvelopeError, "retained replay"):
            assess_envelope(controlled.plan, replay, {"c1": qualified})
        report = assess_envelope(controlled.plan, controlled.policy, {"c1": qualified})
        self.assertNotIn("retained_replay_decision", report)
        self.assertEqual(report["evidence_provenance"], "controlled_capture")

    # Current retained state ------------------------------------------------

    def test_c2_only_plan_keeps_missing_level_one_unproven(self) -> None:
        """Required [1,2] with planned [2] gives missing [1] and no envelope."""
        campaign = self.campaign(levels=("c2",))
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["missing_levels"], [1])
        self.assertEqual(report["planned_levels"], [2])
        self.assertIsNone(report["qualified_envelope"])
        self.assertEqual(report["decision"], "UNPROVEN")
        self.assertIn("envelope_level_not_planned:1", report["gaps"])
        self.assertEqual(report["levels"][1]["status"], "QUALIFIED")

    def test_missing_completed_count_is_unproven_not_zero(self) -> None:
        """A read without a completed count is the retained c2 gap: no credit."""
        campaign = self.campaign()

        def drop(spec: dict[str, Any]) -> None:
            for call in spec["read_ledger"]["calls"]:
                call["completed_bytes"] = None

        result = campaign.batch("c2", drop)
        self.assertEqual(result["status"], "UNPROVEN")
        self.assertIn("completed_read_count_missing:r2", result["reasons"])
        self.assertTrue(all(r["credit"] == "none" for r in result["requests"]))

    # Ordered envelope ------------------------------------------------------

    def test_later_success_never_extends_past_an_unproven_level(self) -> None:
        """c1 unproven and c2 qualified yields no envelope."""
        campaign = self.campaign()
        campaign.witness("c1", lambda s: s["scope"].update(before=None))
        campaign.witness("c2")
        report = read_envelope(campaign.root)
        self.assertIsNone(report["qualified_envelope"])
        self.assertEqual(report["first_unqualified_level"], 1)
        self.assertEqual(report["levels"][1]["status"], "QUALIFIED")
        self.assertEqual(report["decision"], "UNPROVEN")

    def test_middle_gap_stops_envelope_before_a_later_success(self) -> None:
        """c1 qualified, c2 unproven, c3 qualified gives envelope 1-1 only."""
        campaign = self.campaign(levels=("c1", "c2", "c3"), required=[1])
        campaign.witness("c1")
        campaign.witness("c2", lambda s: s["scope"].update(after=None))
        campaign.witness("c3")
        report = read_envelope(campaign.root)
        self.assertEqual(report["levels"][2]["status"], "QUALIFIED")
        self.assertEqual(
            report["qualified_envelope"], {"min_concurrency": 1, "max_concurrency": 1}
        )
        self.assertEqual(report["first_unqualified_level"], 2)
        self.assertEqual(report["decision"], "PASS")

    def test_wrong_output_at_level_one_fails(self) -> None:
        """A verified recompute mismatch at the first level is FAIL."""
        campaign = self.campaign(wrong=("c1",))
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["levels"][0]["status"], "FAILED")
        self.assertEqual(report["decision"], "FAIL")
        self.assertIsNone(report["qualified_envelope"])

    def test_failure_above_required_levels_bounds_envelope_only(self) -> None:
        """A failing c3 beyond required [1,2] leaves PASS with envelope 1-2."""
        campaign = self.campaign(levels=("c1", "c2", "c3"), wrong=("c3",))
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["decision"], "PASS")
        self.assertEqual(report["qualified_envelope"]["max_concurrency"], 2)
        self.assertEqual(
            report["envelope_note"], "envelope_bounded_above_required_levels"
        )

    def test_missing_required_level_and_missing_batch_stay_unproven(self) -> None:
        """An unplanned required level or an absent batch directory is not skipped."""
        campaign = self.campaign(required=[1, 2, 3])
        campaign.witnesses()
        report = read_envelope(campaign.root)
        self.assertEqual(report["missing_levels"], [3])
        self.assertEqual(report["qualified_envelope"]["max_concurrency"], 2)
        self.assertEqual(report["decision"], "UNPROVEN")
        skipped = self.campaign(skip=("c2",))
        skipped.witnesses()
        report = read_envelope(skipped.root)
        self.assertEqual(report["levels"][1]["status"], "UNPROVEN")
        self.assertIn(
            "batch_originals_missing", report["levels"][1]["batches"][0]["reasons"]
        )
        self.assertEqual(report["qualified_envelope"]["max_concurrency"], 1)

    def test_missing_witness_file_is_unproven(self) -> None:
        """A captured batch without its witness has no qualification."""
        campaign = self.campaign()
        campaign.witness("c1")
        report = read_envelope(campaign.root)
        self.assertEqual(
            report["levels"][1]["batches"][0]["reasons"], ["batch_witness_missing"]
        )

    # Rejections: counts, capacity, concurrency, plan -----------------------

    def test_counter_delta_missing_counts_is_refused(self) -> None:
        """Absent raw counter fields are a contradiction, not zero."""
        campaign = self.campaign()

        def drop(replay: dict[str, Any]) -> None:
            del replay["windows"][1]["counter_delta"]["read_rpc_errors"]

        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c1", replay_change=drop)

    def test_witness_missing_read_ledger_is_refused(self) -> None:
        """A witness without its read ledger field is malformed."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c1", lambda s: s.pop("read_ledger"))

    def test_zero_capacity_and_zero_expected_bytes_are_refused(self) -> None:
        """An enabled upper tier with zero bytes and zero expected sizes fail closed."""
        campaign = self.campaign()
        with self.assertRaisesRegex(NfsEnvelopeError, "zero capacity"):
            campaign.batch(
                "c1", lambda s: s["runtime"].update(upper_tier_capacity_bytes=0)
            )
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch(
                "c1", lambda s: s["runtime"].update(upper_tier_capacity_bytes=4096)
            )
        policy = copy.deepcopy(campaign.policy)
        policy["byte_policy"]["expected_read_bytes"]["entry-a"] = 0
        with self.assertRaises(NfsEnvelopeError):
            validate_envelope_policy(policy, campaign.plan)

    def test_concurrency_mismatches_are_refused_or_unproven(self) -> None:
        """Membership count and max_num_seqs contradict; no overlap is unproven."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c2", lambda s: s["members"].pop())
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c2", lambda s: s["runtime"].update(max_num_seqs=1))

        def serialize(replay: dict[str, Any]) -> None:
            first, second = replay["timing"]["requests"]
            first["completed_ns"] = second["submitted_ns"] - 1

        result = campaign.batch("c2", replay_change=serialize)
        self.assertIn("planned_concurrency_not_observed", result["reasons"])
        self.assertEqual(result["status"], "UNPROVEN")

    def test_single_process_concurrency_is_not_replaced_by_pid_count(self) -> None:
        """Two in-flight requests in one PID qualify; the membership is per request."""
        campaign = self.campaign()
        result = campaign.batch("c2")
        self.assertEqual(result["status"], "QUALIFIED")
        self.assertEqual({r["process"]["pid"] for r in result["requests"]}, {4242})
        self.assertEqual(len(result["requests"]), 2)

    def test_plan_mismatches_are_refused(self) -> None:
        """Foreign plan/policy bindings, member order and mapping are refused."""
        campaign = self.campaign()
        other = self.campaign(levels=("c1", "c2", "c3"))
        with self.assertRaises(NfsEnvelopeError):
            validate_envelope_policy(campaign.policy, other.plan)
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c2", lambda s: s["members"].reverse())
        policy = copy.deepcopy(campaign.policy)
        policy["byte_policy"]["expected_read_bytes"]["entry-a"] = ENTRY_BYTES + 1
        with self.assertRaises(NfsEnvelopeError):
            validate_envelope_policy(policy, campaign.plan)
        with self.assertRaises(NfsEnvelopeError):
            validate_batch_witness(
                {"nfs_envelope_batch_version": "0.1.0-experimental"},
                campaign.plan,
                campaign.policy,
                "c9",
            )
        decreasing = plan_specification(("c2", "c1"))
        plan = write_sweep_plan(self.tmp / "decreasing.json", decreasing)
        with self.assertRaises(NfsEnvelopeError):
            write_envelope_policy(
                self.tmp / "decreasing-policy.json",
                plan,
                policy_specification(plan, [1, 2]),
            )
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch(
                "c1", lambda s: s["read_ledger"]["calls"][0].update(entry_id="entry-b")
            )

    def test_policy_must_predate_batches(self) -> None:
        """A policy written after capture cannot qualify it."""
        campaign = self.campaign()
        late = write_envelope_policy(
            self.tmp / "late.json",
            campaign.plan,
            policy_specification(campaign.plan, [1, 2]),
        )
        witness = {
            **campaign.bind("c1", campaign.spec("c1")),
            "policy_sha256": envelope_policy_sha256(late),
        }
        with self.assertRaises(NfsEnvelopeError):
            assess_batch(
                campaign.plan,
                late,
                "c1",
                campaign.replays["c1"],
                witness,
                campaign.manifest("c1"),
            )

    # Rejections: payload ---------------------------------------------------

    def test_partial_and_excess_batch_payload_are_unproven(self) -> None:
        """Counter payload outside the frozen range gives no qualification."""
        campaign = self.campaign(
            read_bytes={"c1": ENTRY_BYTES - 64, "c2": 4 * ENTRY_BYTES}
        )
        self.assertIn("partial_payload", campaign.batch("c1")["reasons"])
        self.assertIn("excess_payload", campaign.batch("c2")["reasons"])

    def test_diagnostic_fraction_alone_never_qualifies(self) -> None:
        """Payload above the 0.95 candidate but below the exact range is UNPROVEN."""
        campaign = self.campaign(read_bytes={"c1": ENTRY_BYTES - 8})
        result = campaign.batch("c1")
        self.assertTrue(result["diagnostics"]["meets_candidate_expected_fraction"])
        self.assertEqual(
            result["diagnostics"]["role"], "diagnostic_only_never_qualifies"
        )
        self.assertEqual(result["status"], "UNPROVEN")

    def test_allowance_is_explicit_and_bounded(self) -> None:
        """A frozen shortfall allowance accepts exactly its range, not zero bytes."""
        campaign = self.campaign(
            read_bytes={"c1": ENTRY_BYTES - 8},
            policy_changes={
                "byte_policy": {
                    "name": "expected_entry_mapping_v1",
                    "expected_read_bytes": {
                        "entry-a": ENTRY_BYTES,
                        "entry-b": ENTRY_BYTES,
                    },
                    "allowed_shortfall_bytes": 8,
                    "allowed_excess_bytes": 0,
                }
            },
        )
        self.assertEqual(campaign.batch("c1")["status"], "QUALIFIED")
        policy = copy.deepcopy(campaign.policy)
        policy["byte_policy"]["allowed_shortfall_bytes"] = ENTRY_BYTES
        with self.assertRaises(NfsEnvelopeError):
            validate_envelope_policy(policy, campaign.plan)

    def test_partial_or_excess_completed_read_is_unproven(self) -> None:
        """Per-request completed counts must equal the expected entry bytes."""
        campaign = self.campaign()
        short = campaign.batch(
            "c1",
            lambda s: s["read_ledger"]["calls"][0].update(
                completed_bytes=ENTRY_BYTES - 1
            ),
        )
        self.assertIn("partial_completed_read:r1", short["reasons"])
        excess = campaign.batch(
            "c1",
            lambda s: s["read_ledger"]["calls"][0].update(
                completed_bytes=ENTRY_BYTES + 1
            ),
        )
        self.assertIn("excess_completed_read:r1", excess["reasons"])

    def test_write_error_and_retransmission_are_unproven(self) -> None:
        """Write payload, RPC errors and retransmissions withhold qualification."""
        campaign = self.campaign()

        def write(replay: dict[str, Any]) -> None:
            replay["windows"][1]["counter_delta"]["server_write_payload_bytes"] = 1

        def error(replay: dict[str, Any]) -> None:
            replay["windows"][2]["counter_delta"]["read_rpc_timeouts"] = 1

        def retransmit(replay: dict[str, Any]) -> None:
            replay["windows"][1]["counter_delta"]["read_rpc_transmissions"] += 1

        self.assertIn(
            "write_payload_during_batch",
            campaign.batch("c1", replay_change=write)["reasons"],
        )
        self.assertIn(
            "rpc_error_or_timeout", campaign.batch("c1", replay_change=error)["reasons"]
        )
        self.assertIn(
            "read_rpc_retransmission",
            campaign.batch("c1", replay_change=retransmit)["reasons"],
        )

    # Rejections: contamination ---------------------------------------------

    def test_batch_contamination_is_unproven(self) -> None:
        """Quiet payload, foreign scope processes and unattributed reads."""
        campaign = self.campaign()

        def quiet(replay: dict[str, Any]) -> None:
            replay["windows"][0]["counter_delta"]["server_read_payload_bytes"] = 4096

        self.assertIn(
            "batch_contamination:quiet_before_payload",
            campaign.batch("c2", replay_change=quiet)["reasons"],
        )
        foreign = campaign.batch(
            "c2",
            lambda s: s["scope"]["after"]["processes"].append(
                {"pid": 9999, "start_ticks": 1}
            ),
        )
        self.assertIn(
            "batch_contamination:foreign_process_in_scope_after", foreign["reasons"]
        )

        def unattributed(spec: dict[str, Any]) -> None:
            extra = copy.deepcopy(spec["read_ledger"]["calls"][0])
            extra.update(request_id=None, entry_id=None)
            spec["read_ledger"]["calls"].append(extra)

        self.assertIn(
            "batch_contamination:unattributed_read",
            campaign.batch("c2", unattributed)["reasons"],
        )

        def other_process(spec: dict[str, Any]) -> None:
            spec["read_ledger"]["calls"][0]["process"] = {"pid": 9999, "start_ticks": 1}

        self.assertIn(
            "batch_contamination:read_process_differs_from_member",
            campaign.batch("c2", other_process)["reasons"],
        )

    def test_read_outside_request_or_filesystem_is_contamination(self) -> None:
        """A read outside its request interval or measured device has no credit."""
        campaign = self.campaign()
        late = campaign.batch(
            "c1",
            lambda s: s["read_ledger"]["calls"][0].update(
                ended_ns=s["read_ledger"]["interval_ns"][1] - 1
            ),
        )
        self.assertIn("batch_contamination:read_outside_request:r1", late["reasons"])
        device = campaign.batch(
            "c1", lambda s: s["read_ledger"]["calls"][0].update(file_major_minor="0:99")
        )
        self.assertIn(
            "batch_contamination:read_outside_measured_filesystem", device["reasons"]
        )

    # Rejections: identity ----------------------------------------------------

    def test_unknown_process_worker_and_owner_are_unproven(self) -> None:
        """Unknown source/process identity never becomes a qualified member."""
        campaign = self.campaign()
        cases = {
            "member_process_identity_unknown:r1": lambda s: s["members"][0].update(
                process=None
            ),
            "member_worker_identity_unknown:r1": lambda s: s["members"][0].update(
                worker_id=None
            ),
            "member_internal_request_unknown:r1": lambda s: s["members"][0].update(
                internal_request_id=None
            ),
            "scope_owner_unknown": lambda s: s["scope"].update(owner=None),
            "runtime_upper_tier_flag_unknown": lambda s: s["runtime"].update(
                local_cpu=None
            ),
            "recompute_process_unknown:entry-a": lambda s: s["baselines"][
                "entry-a"
            ].update(process=None),
        }
        for reason, change in cases.items():
            with self.subTest(reason=reason):
                result = campaign.batch("c1", change)
                self.assertEqual(result["status"], "UNPROVEN")
                self.assertIn(reason, result["reasons"])

    def test_mismatch_against_invalid_reference_is_unproven_not_fail(self) -> None:
        """Only a valid cache-disabled recompute in a known process can prove FAIL."""
        campaign = self.campaign()
        for change in (
            {"cache_disabled": False, "token_ids": [999]},
            {"cache_disabled": None, "token_ids": [999]},
            {"process": None, "token_ids": [999]},
        ):
            with self.subTest(change=change):
                result = campaign.batch(
                    "c1", lambda s, c=change: s["baselines"]["entry-a"].update(c)
                )
                self.assertEqual(result["status"], "UNPROVEN")
                self.assertEqual(result["failures"], [])
                self.assertEqual(
                    result["requests"][0]["correctness"],
                    "differs_from_unqualified_reference",
                )

    def test_recompute_sharing_serving_process_is_refused(self) -> None:
        """An independent baseline must come from a different process."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch(
                "c1", lambda s: s["baselines"]["entry-a"].update(process=dict(SERVER))
            )

    def test_internal_request_mismatch_is_refused(self) -> None:
        """A member cannot claim a different engine request than the raw timing."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch(
                "c1", lambda s: s["members"][0].update(internal_request_id="other")
            )

    # Classification and upper tier -----------------------------------------

    def test_request_without_read_keeps_inferred_class_without_credit(self) -> None:
        """No attributable read: inferred class and confidence, UNPROVEN, no credit."""
        campaign = self.campaign()

        def drop(spec: dict[str, Any]) -> None:
            spec["read_ledger"]["calls"].pop()

        result = campaign.batch("c2", drop)
        row = result["requests"][1]
        self.assertEqual(row["classification"], "upper_tier_hit_inferred")
        self.assertEqual(
            row["classification_confidence"], "inferred_from_first_output_timing"
        )
        self.assertEqual(row["credit"], "none")
        self.assertIn("request_not_verified_nfs_served:r3", result["reasons"])
        self.assertEqual(result["status"], "UNPROVEN")

    def test_enabled_upper_tier_requires_clear_before_batch(self) -> None:
        """local_cpu on without a recorded clear cannot be read as NFS-only."""
        campaign = self.campaign()
        result = campaign.batch(
            "c1", lambda s: s["upper_tier_preparation"].update(cleared=None)
        )
        self.assertIn(
            "upper_tier_clear_before_batch_not_established", result["reasons"]
        )
        disabled = campaign.batch(
            "c1",
            lambda s: s["runtime"].update(local_cpu=False, upper_tier_capacity_bytes=0),
        )
        self.assertEqual(disabled["status"], "QUALIFIED")

    def test_buffered_io_is_out_of_scope(self) -> None:
        """Only direct I/O is accepted in the runtime and FD flags."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch("c1", lambda s: s["runtime"].update(io_mode="buffered"))
        with self.assertRaises(NfsEnvelopeError):
            campaign.batch(
                "c1",
                lambda s: s["read_ledger"]["calls"][0].update(fd_flags=os.O_RDONLY),
            )
        policy = copy.deepcopy(campaign.policy)
        policy["io_mode"] = "buffered"
        with self.assertRaises(NfsEnvelopeError):
            validate_envelope_policy(policy, campaign.plan)

    def test_quiet_duration_and_scope_errors_are_unproven(self) -> None:
        """Short quiet windows and incomplete scope collection withhold credit."""
        campaign = self.campaign(policy_changes={"quiet_min_ns": 10**12})
        self.assertIn(
            "quiet_before_below_policy_duration", campaign.batch("c1")["reasons"]
        )
        other = self.campaign()
        result = other.batch(
            "c1",
            lambda s: s["scope"]["before"]["collection_errors"].append(
                "proc_scan_failed"
            ),
        )
        self.assertIn("scope_before_collection_incomplete", result["reasons"])

    # Layout integrity --------------------------------------------------------

    def test_layout_and_manifest_binding_are_checked(self) -> None:
        """Unplanned batch directories, extra members and foreign manifests."""
        campaign = self.campaign()
        campaign.witnesses()
        (campaign.root / "batches" / "c1" / "extra.json").write_text("{}")
        with self.assertRaises(NfsEnvelopeError):
            read_envelope(campaign.root)
        (campaign.root / "batches" / "c1" / "extra.json").unlink()
        (campaign.root / "batches" / "c9").mkdir()
        with self.assertRaises(NfsEnvelopeError):
            read_envelope(campaign.root)
        (campaign.root / "batches" / "c9").rmdir()
        with self.assertRaises(NfsEnvelopeError):
            assess_batch(
                campaign.plan,
                campaign.policy,
                "c1",
                campaign.replays["c1"],
                json.loads(
                    (campaign.root / "batches" / "c1" / "witness.json").read_text()
                ),
                "0" * 64,
            )
        with self.assertRaises(FileExistsError):
            campaign.witness("c1")

    def test_unplanned_batch_result_is_refused(self) -> None:
        """assess_envelope refuses a result for a batch outside the plan."""
        campaign = self.campaign()
        with self.assertRaises(NfsEnvelopeError):
            assess_envelope(campaign.plan, campaign.policy, {"c9": {}})

    def test_controlled_profile_refuses_disabled_upper_tier(self) -> None:
        """The first controlled profile requires a real enabled 16-KiB CPU tier."""
        for capacity in (0, G4_CAPACITY):
            with self.subTest(capacity=capacity):
                campaign = self.campaign(
                    policy_changes={"provenance": "controlled_capture"},
                    entry_bytes=G4_ENTRY_BYTES,
                    capacity=G4_CAPACITY,
                )

                def disable(
                    records: dict[str, Any], actual_capacity: int = capacity
                ) -> None:
                    records["m4"]["runtime"].update(
                        local_cpu=False, allocator_bytes=actual_capacity
                    )
                    records["m5"].update(cleared=False, completed_ns=None)

                with self.assertRaisesRegex(
                    NfsEnvelopeError, "requires an enabled upper tier"
                ):
                    campaign.batch("c1", record_change=disable)

    def test_controlled_profile_unknown_runtime_or_clear_cannot_qualify(self) -> None:
        """Unknown CPU/allocation or missing clear stays unproven in controlled mode."""
        cases = (
            ("local_cpu", None, "runtime_upper_tier_flag_unknown"),
            ("allocator_bytes", None, "actual_upper_tier_capacity_missing"),
            ("cleared", False, "upper_tier_clear_before_batch_not_established"),
        )
        for field, value, reason in cases:
            with self.subTest(field=field):
                campaign = self.campaign(
                    policy_changes={"provenance": "controlled_capture"},
                    entry_bytes=G4_ENTRY_BYTES,
                    capacity=G4_CAPACITY,
                )

                def incomplete(
                    records: dict[str, Any],
                    runtime_field: str = field,
                    runtime_value: object = value,
                ) -> None:
                    if runtime_field == "cleared":
                        records["m5"].update(cleared=runtime_value, completed_ns=None)
                    else:
                        records["m4"]["runtime"][runtime_field] = runtime_value

                result = campaign.batch("c1", record_change=incomplete)
                self.assertEqual(result["status"], "UNPROVEN")
                self.assertIn(reason, result["reasons"])


if __name__ == "__main__":
    unittest.main()

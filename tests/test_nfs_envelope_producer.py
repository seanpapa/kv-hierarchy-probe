# SPDX-License-Identifier: Apache-2.0
"""Dry run of the envelope producer path with synthetic hooks; nothing is measured.

The engine, /proc counters and host hooks are fakes. Every policy here uses
``synthetic`` provenance, so the strongest possible result is
``synthetic_decision=PASS`` with ``gate5=not_assessed``.
"""

# Standard
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
from hashlib import sha256
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import patch

# First Party
import kvprobe.nfs_sweep_capture as sweep_capture
from kvprobe.nfs_envelope import NfsEnvelopeError, write_envelope_policy
from kvprobe.nfs_envelope_producer import (
    ReadLedger,
    assess_sealed_campaign,
    check_seal,
    first_run_policy_specification,
    run_envelope_campaign,
    seal_campaign,
    write_recompute_baselines,
)
from kvprobe.nfs_sweep_plan import write_sweep_plan

# Local
from nfs_envelope_fixtures import (
    DIRECT_READ,
    FAMILY,
    G4_CAPACITY,
    G4_ENTRY_BYTES,
    INPUTS,
    MOUNT,
    OWNER,
    RECOMPUTE,
    SERVER,
    TOKENS,
    params,
    plan_specification,
    proc,
)


class DryRunEngine:
    """Fake engine: the first step reads every entry through the hooks' ledger."""

    def __init__(self, state: dict[str, Any], hooks: "SyntheticHooks") -> None:
        self.state, self.hooks = state, hooks
        self.pending: list[tuple[str, str]] = []
        self.frames = 0

    def has_unfinished_requests(self) -> bool:
        """Report the synthetic queue."""
        return bool(self.pending)

    def add_request(self, request_id: str, prompt: Any, sampling: Any) -> str:
        """Queue a request under an engine-assigned internal ID."""
        self.pending.append((request_id, "engine-" + request_id))
        self.frames = 0
        return "engine-" + request_id

    def step(self) -> list[Any]:
        """Frame 1 performs reads and moves counters; frame 2 finishes."""
        time.sleep(0.002)
        self.frames += 1
        if self.frames == 1:
            for request_id, _ in self.pending:
                self.hooks.read(request_id, self.state)
        finished = self.frames == 2
        rows = [
            SimpleNamespace(
                request_id=internal,
                finished=finished,
                outputs=[SimpleNamespace(token_ids=TOKENS if finished else TOKENS[:1])],
            )
            for _, internal in self.pending
        ]
        if finished:
            self.pending = []
        time.sleep(0.002)
        return rows

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Clear the queue after a failure."""
        self.pending = []


class SyntheticHooks:
    """EnvelopeHooks stand-in. Faults are injected by name."""

    def __init__(self, plan: dict[str, Any], faults: tuple[str, ...] = ()) -> None:
        self.plan, self.faults = plan, faults
        self.ledger: ReadLedger | None = None
        self.paths: dict[str, str] = {}
        self.entry: dict[str, str] = {}

    def prime(self, batch_id: str, requests: list[dict[str, str]]) -> None:
        """Remember each request's stored file path."""
        for request in requests:
            self.paths[request["request_id"]] = MOUNT + "/" + request["entry_id"]
            self.entry[request["request_id"]] = request["entry_id"]

    def clear_upper_tier(self, batch_id: str) -> bool:
        """Report a clear; ``clear-left`` reports entries left behind."""
        if "clear-raises" in self.faults:
            raise RuntimeError("synthetic clear failure")
        return "clear-left" not in self.faults

    def open_ledger(self, batch_id: str, requests: list[dict[str, str]]) -> ReadLedger:
        """Bind stored paths to requests before the batch starts."""
        self.ledger = ReadLedger(
            batch_id,
            {
                self.paths[r["request_id"]]: (r["request_id"], r["entry_id"])
                for r in requests
            },
        )
        return self.ledger

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Report that every read was seen."""
        return None if "ledger-unknown" in self.faults else True

    def read(self, request_id: str, state: dict[str, Any]) -> None:
        """Perform one synthetic direct read and record it."""
        if "no-read" in self.faults and request_id == "r3":
            return
        started = time.monotonic_ns()
        time.sleep(0.0005)
        state["read"] = state.get("read", 0) + G4_ENTRY_BYTES
        state["read_ops"] = state.get("read_ops", 0) + 1
        state["read_trans"] = state.get("read_trans", 0) + 1
        if "rpc-timeout" in self.faults:
            state["read_timeouts"] = 1
        assert self.ledger is not None
        self.ledger.record(
            key=self.paths[request_id],
            pid=SERVER["pid"],
            start_ticks=SERVER["start_ticks"],
            path=self.paths[request_id],
            fd_flags=DIRECT_READ,
            file_major_minor="0:55",
            requested_bytes=G4_ENTRY_BYTES,
            completed_bytes=G4_ENTRY_BYTES,
            outcome="returned",
            started_ns=started,
            ended_ns=time.monotonic_ns(),
        )

    def scope_frame(self, batch_id: str) -> dict[str, Any]:
        """List the owner and server; ``stranger`` adds a foreign process."""
        if "scope-raises" in self.faults:
            raise PermissionError("synthetic /proc denial")
        processes = [dict(OWNER), dict(SERVER)]
        if "stranger" in self.faults:
            processes.append({"pid": 9999, "start_ticks": 1})
        return {
            "observed_ns": time.monotonic_ns(),
            "processes": processes,
            "collection_errors": [],
        }

    def scope_owner(self) -> dict[str, int] | None:
        """Return the owner identity."""
        return dict(OWNER)

    def serving_process(self) -> dict[str, int] | None:
        """Return the serving identity."""
        return dict(SERVER)

    def worker_id(self) -> str | None:
        """Return the engine worker identity."""
        return "engine-core-0"

    def runtime(self) -> dict[str, Any]:
        """Return the observed runtime values."""
        return {
            "io_mode": "direct",
            "tensor_parallel_size": 1,
            "local_cpu": True,
            "allocator_bytes": G4_CAPACITY,
            "max_num_seqs": 2,
        }


def baselines() -> dict[str, Any]:
    """Synthetic M3 rows from a separate cache-disabled process."""
    return {
        entry: {
            "pid": RECOMPUTE["pid"],
            "start_ticks": RECOMPUTE["start_ticks"],
            "cache_disabled": True,
            "token_ids": list(TOKENS),
            "submitted_ns": 1_000,
            "first_output_ns": 1_000 + 10**12,
            "completed_ns": 2_000 + 10**12,
        }
        for entry in ("entry-a", "entry-b")
    }


class ProducerDryRunTests(unittest.TestCase):
    """producer -> records -> seal -> adapter -> read_envelope, end to end."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def run_campaign(
        self, faults: tuple[str, ...] = (), quiet_min_ns: int = 1
    ) -> tuple[Path, dict[str, Any], str]:
        """Freeze plan/policy, run c1 then c2 with synthetic hooks, seal."""
        root = self.tmp / ("campaign-" + str(len(list(self.tmp.iterdir()))))
        root.mkdir()
        plan = write_sweep_plan(
            root / "plan.json",
            plan_specification(("c1", "c2"), G4_ENTRY_BYTES, G4_CAPACITY),
        )
        policy = write_envelope_policy(
            root / "policy.json",
            plan,
            first_run_policy_specification(plan, quiet_min_ns, "synthetic"),
        )
        hooks = SyntheticHooks(plan, faults)
        state: dict[str, Any] = {}
        with proc(state):
            log = run_envelope_campaign(
                root,
                MOUNT,
                plan,
                policy,
                FAMILY,
                {e: INPUTS[e] for e in ("entry-a", "entry-b")},
                DryRunEngine(state, hooks),
                params(),
                hooks,
            )
        write_recompute_baselines(root / "sources" / "m3.json", baselines())
        seal_campaign(root)
        return root, log, sha256((root / "seal.json").read_bytes()).hexdigest()

    def test_dry_run_reaches_synthetic_pass_only(self) -> None:
        """A complete dry run ends at synthetic_decision=PASS, gate5 not assessed."""
        root, log, seal = self.run_campaign()
        self.assertTrue(all(not b["errors"] for b in log["batches"]))
        self.assertEqual(log["gate5"], "not_assessed")
        before = {p: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
        report = assess_sealed_campaign(root, seal, self.tmp / "review")
        self.assertEqual(report["evidence_provenance"], "synthetic")
        self.assertEqual(report["synthetic_decision"], "PASS")
        self.assertEqual(report["gate5"], "not_assessed")
        self.assertEqual(
            report["qualified_envelope"], {"min_concurrency": 1, "max_concurrency": 2}
        )
        for level in report["levels"]:
            for row in level["batches"][0]["requests"]:
                self.assertEqual(row["classification"], "nfs_read_verified")
                self.assertTrue(row["internal_request_id"].startswith("engine-"))
        self.assertEqual(
            before, {p: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}
        )

    def test_records_are_written_by_the_producer_in_place(self) -> None:
        """M1-M5 exist per batch with producer-assigned attribution and IDs."""
        root, _, _ = self.run_campaign()
        for batch in ("c1", "c2"):
            for role in ("m1", "m2", "m4", "m5"):
                self.assertTrue((root / "sources" / batch / (role + ".json")).is_file())
        m1 = json.loads((root / "sources" / "c2" / "m1.json").read_bytes())
        self.assertEqual([c["request_id"] for c in m1["calls"]], ["r2", "r3"])
        m4 = json.loads((root / "sources" / "c2" / "m4.json").read_bytes())
        self.assertEqual(
            [r["internal_request_id"] for r in m4["requests"]],
            ["engine-r2", "engine-r3"],
        )
        m5 = json.loads((root / "sources" / "c1" / "m5.json").read_bytes())
        self.assertTrue(m5["cleared"])

    def test_d7_no_read_after_clear_is_unproven(self) -> None:
        """A request with no NFS read after the clear stays UNPROVEN, not FAIL."""
        root, _, seal = self.run_campaign(("no-read",))
        report = assess_sealed_campaign(root, seal, self.tmp / "review")
        batch = report["levels"][1]["batches"][0]
        self.assertEqual(batch["status"], "UNPROVEN")
        self.assertIn("request_not_verified_nfs_served:r3", batch["reasons"])
        self.assertEqual(report["synthetic_decision"], "UNPROVEN")

    def test_d9_rpc_timeout_is_unproven(self) -> None:
        """An RPC timeout in the batch leaves it UNPROVEN, not FAIL."""
        root, _, seal = self.run_campaign(("rpc-timeout",))
        report = assess_sealed_campaign(root, seal, self.tmp / "review")
        self.assertIn(
            "rpc_error_or_timeout", report["levels"][0]["batches"][0]["reasons"]
        )
        self.assertEqual(report["synthetic_decision"], "UNPROVEN")

    def test_failed_stages_leave_records_null_and_unproven(self) -> None:
        """Clear/scope failures are logged and become UNPROVEN reasons."""
        cases = {
            "clear-raises": "upper_tier_clear_before_batch_not_established",
            "clear-left": "upper_tier_clear_before_batch_not_established",
            "scope-raises": "scope_before_missing",
            "ledger-unknown": "read_ledger_completeness_unknown",
            "stranger": "batch_contamination:foreign_process_in_scope_before",
        }
        for fault, reason in cases.items():
            with self.subTest(fault=fault):
                root, log, seal = self.run_campaign((fault,))
                review = self.tmp / ("review-" + fault)
                report = assess_sealed_campaign(root, seal, review)
                self.assertIn(reason, report["levels"][0]["batches"][0]["reasons"])
                self.assertEqual(report["synthetic_decision"], "UNPROVEN")
                self.assertEqual(report["gate5"], "not_assessed")
                if fault.endswith("raises"):
                    self.assertTrue(log["batches"][0]["errors"])

    def test_failed_clear_is_recorded_as_unknown_not_cleared(self) -> None:
        """M5 keeps a raised clear null and a partial clear false, without a time."""
        for fault, expected in (("clear-raises", None), ("clear-left", False)):
            with self.subTest(fault=fault):
                root, _, _ = self.run_campaign((fault,))
                m5 = json.loads((root / "sources" / "c1" / "m5.json").read_bytes())
                self.assertIs(m5["cleared"], expected)
                self.assertIsNone(m5["completed_ns"])

    def test_missing_m3_is_unproven(self) -> None:
        """Without the separate recompute record, correctness stays unknown."""
        root, _, _ = self.run_campaign()
        (root / "seal.json").unlink()
        (root / "sources" / "m3.json").unlink()
        seal_campaign(root)
        seal = sha256((root / "seal.json").read_bytes()).hexdigest()
        report = assess_sealed_campaign(root, seal, self.tmp / "review")
        self.assertIn(
            "source_role_missing:m3", report["levels"][0]["batches"][0]["reasons"]
        )

    def test_seal_detects_change_and_wrong_digest(self) -> None:
        """A changed, added or removed file, or a wrong seal digest, is refused."""
        root, _, seal = self.run_campaign()
        with self.assertRaisesRegex(NfsEnvelopeError, "seal digest"):
            check_seal(root, "0" * 64)
        (root / "sources" / "c1" / "m2.json").write_bytes(b"{}")
        with self.assertRaisesRegex(NfsEnvelopeError, "changed since sealing"):
            assess_sealed_campaign(root, seal, self.tmp / "review")
        self.assertFalse((self.tmp / "review").exists())

    def test_first_run_policy_is_fixed_to_d3_d5_d11(self) -> None:
        """The helper refuses other plans and requires explicit quiet/provenance."""
        plan = write_sweep_plan(
            self.tmp / "plan.json",
            plan_specification(("c1", "c2"), G4_ENTRY_BYTES, G4_CAPACITY),
        )
        spec = first_run_policy_specification(plan, 5, "controlled_capture")
        self.assertEqual(spec["required_levels"], [1, 2])
        self.assertEqual(spec["byte_policy"]["allowed_shortfall_bytes"], 0)
        self.assertEqual(spec["byte_policy"]["allowed_excess_bytes"], 0)
        self.assertEqual(
            set(spec["byte_policy"]["expected_read_bytes"].values()), {G4_ENTRY_BYTES}
        )
        self.assertEqual(spec["quiet_min_ns"], 5)
        for args in ((plan, 0, "synthetic"), (plan, 5, "retained_replay")):
            with self.assertRaises(NfsEnvelopeError):
                first_run_policy_specification(*args)
        other = write_sweep_plan(
            self.tmp / "other.json", plan_specification(("c1", "c2"), 512, 1024)
        )
        with self.assertRaises(NfsEnvelopeError):
            first_run_policy_specification(other, 5, "synthetic")
        wider = write_sweep_plan(
            self.tmp / "wider.json",
            plan_specification(("c1", "c2", "c3"), G4_ENTRY_BYTES, G4_CAPACITY),
        )
        with self.assertRaises(NfsEnvelopeError):
            first_run_policy_specification(wider, 5, "synthetic")

    def test_ledger_attribution_is_fixed_before_the_batch(self) -> None:
        """Unknown sources stay unattributed; two sources cannot share a request."""
        with self.assertRaises(NfsEnvelopeError):
            ReadLedger("c2", {"a": ("r2", "entry-a"), "b": ("r2", "entry-b")})
        ledger = ReadLedger("c1", {"a": ("r1", "entry-a")})
        with self.assertRaises(NfsEnvelopeError):
            ledger.finish(True)
        ledger.begin()
        ledger.record(
            key="unknown",
            pid=1,
            start_ticks=1,
            path="/x",
            fd_flags=DIRECT_READ,
            file_major_minor="0:55",
            requested_bytes=1,
            completed_bytes=1,
            outcome="returned",
            started_ns=1,
            ended_ns=2,
        )
        record = ledger.finish(True)
        self.assertIsNone(record["calls"][0]["request_id"])
        with self.assertRaises(NfsEnvelopeError):
            ledger.finish(True)

    def test_partial_prime_error_cannot_be_hidden_by_complete_records(self) -> None:
        """A logged priming collection error withholds credit despite complete M1-M5."""
        original_prime = SyntheticHooks.prime

        def partial_prime(
            hooks: SyntheticHooks, batch: str, requests: list[dict[str, str]]
        ) -> None:
            original_prime(hooks, batch, requests)
            raise OSError("synthetic priming receipt collection failed")

        with patch.object(SyntheticHooks, "prime", partial_prime):
            root, log, seal = self.run_campaign()
        self.assertTrue(all(batch["errors"] for batch in log["batches"]))
        report = assess_sealed_campaign(root, seal, self.tmp / "review")
        self.assertEqual(report["synthetic_decision"], "UNPROVEN")
        self.assertIsNone(report["qualified_envelope"])
        for level in report["levels"]:
            batch = level["batches"][0]
            self.assertIn("source_gap:producer_stage_error:prime", batch["reasons"])
            self.assertTrue(all(row["credit"] == "none" for row in batch["requests"]))
        check_seal(root, seal)

    def test_missing_producer_run_log_is_unproven(self) -> None:
        """Absent collection outcomes cannot be inferred from M1-M5 alone."""
        root, _, _ = self.run_campaign()
        (root / "seal.json").unlink()
        (root / "run-log.json").unlink()
        seal_campaign(root)
        digest = sha256((root / "seal.json").read_bytes()).hexdigest()
        report = assess_sealed_campaign(root, digest, self.tmp / "review")
        self.assertEqual(report["synthetic_decision"], "UNPROVEN")
        for level in report["levels"]:
            self.assertIn(
                "source_gap:producer_run_log_missing", level["batches"][0]["reasons"]
            )

    def test_missing_producer_batch_status_withholds_required_level(self) -> None:
        """A missing planned log row leaves that level unproven, not skipped."""
        root, log, _ = self.run_campaign()
        (root / "seal.json").unlink()
        log["batches"].pop()
        (root / "run-log.json").write_text(json.dumps(log))
        seal_campaign(root)
        digest = sha256((root / "seal.json").read_bytes()).hexdigest()
        report = assess_sealed_campaign(root, digest, self.tmp / "review")
        self.assertEqual(report["synthetic_decision"], "UNPROVEN")
        self.assertEqual(report["levels"][0]["status"], "QUALIFIED")
        self.assertIn(
            "source_gap:producer_batch_status_missing",
            report["levels"][1]["batches"][0]["reasons"],
        )
        self.assertEqual(
            report["qualified_envelope"], {"min_concurrency": 1, "max_concurrency": 1}
        )

    def test_invalid_producer_log_is_refused_before_review(self) -> None:
        """Duplicate/foreign rows, malformed errors and stored verdicts are invalid."""
        for fault in (
            "duplicate",
            "foreign",
            "missing-errors",
            "bad-error",
            "stored-pass",
            "duplicate-json-field",
            "invalid-json",
        ):
            with self.subTest(fault=fault):
                root, log, _ = self.run_campaign()
                (root / "seal.json").unlink()
                if fault == "duplicate":
                    log["batches"].append(dict(log["batches"][0]))
                elif fault == "foreign":
                    log["batches"][0]["batch_id"] = "foreign"
                elif fault == "missing-errors":
                    del log["batches"][0]["errors"]
                elif fault == "bad-error":
                    log["batches"][0]["errors"] = [{"stage": "prime", "error": None}]
                elif fault == "stored-pass":
                    log["gate5"] = "PASS"
                if fault == "duplicate-json-field":
                    text = json.dumps(log).replace(
                        '"gate5": "not_assessed"',
                        '"gate5": "PASS", "gate5": "not_assessed"',
                    )
                elif fault == "invalid-json":
                    text = "{invalid JSON"
                else:
                    text = json.dumps(log)
                (root / "run-log.json").write_text(text)
                seal_campaign(root)
                digest = sha256((root / "seal.json").read_bytes()).hexdigest()
                review = self.tmp / ("review-" + fault)
                with self.assertRaises(NfsEnvelopeError):
                    assess_sealed_campaign(root, digest, review)
                self.assertFalse(review.exists())

    def test_quiet_read_rpc_activity_is_unproven_from_raw_originals(self) -> None:
        """Quiet READs/retries with zero payload still prevent qualification."""
        original_proc = proc
        original_window = sweep_capture.capture_write_window
        states: list[dict[str, Any]] = []

        @contextmanager
        def tracked_proc(state: dict[str, Any]) -> Iterator[None]:
            with original_proc(state):
                states.append(state)
                try:
                    yield
                finally:
                    states.pop()

        for label in ("quiet-before", "quiet-after"):
            for operations, transmissions in ((0, 1), (1, 1), (1, 2)):
                with self.subTest(
                    label=label, operations=operations, transmissions=transmissions
                ):

                    def window(
                        root: Path,
                        mount: str,
                        name: str,
                        action: Callable[[], None],
                        quiet_label: str = label,
                        read_operations: int = operations,
                        read_transmissions: int = transmissions,
                    ) -> dict[str, Any]:
                        def observe() -> None:
                            action()
                            if name == quiet_label:
                                state = states[-1]
                                state["read_ops"] = (
                                    state.get("read_ops", 0) + read_operations
                                )
                                state["read_trans"] = (
                                    state.get("read_trans", 0) + read_transmissions
                                )

                        return original_window(root, mount, name, observe)

                    with (
                        patch.dict(globals(), {"proc": tracked_proc}),
                        patch.object(sweep_capture, "capture_write_window", window),
                    ):
                        root, _, seal = self.run_campaign()
                    review = self.tmp / ("review-" + str(len(list(self.tmp.iterdir()))))
                    report = assess_sealed_campaign(root, seal, review)
                    self.assertEqual(report["synthetic_decision"], "UNPROVEN")
                    phase = label.replace("-", "_")
                    reasons = report["levels"][0]["batches"][0]["reasons"]
                    self.assertIn(
                        "batch_contamination:" + phase + "_read_rpc_activity", reasons
                    )
                    if operations != transmissions:
                        self.assertIn("read_rpc_retransmission:" + phase, reasons)
                    check_seal(root, seal)


if __name__ == "__main__":
    unittest.main()

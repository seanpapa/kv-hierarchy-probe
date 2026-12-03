# SPDX-License-Identifier: Apache-2.0
"""Synthetic paired timing contracts; no GPU, server or hardware performance claim."""

# Standard
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# First Party
from kvprobe import first_output_timing
from kvprobe.configuration import fingerprint_configuration
from kvprobe.first_output_timing import capture_first_output
from kvprobe.nfs_timing import (
    NfsTimingError,
    build_nfs_timing_document,
    write_timing_plan,
)
from kvprobe.readings import compute_readings
from kvprobe.report import EvidenceError, assess_evidence, render_text

# Local
from nfs_c3_fixtures import raw_bundle
from test_first_output_timing import Engine, event, params
from test_nfs_client import obj, seal
from test_schema_contract import _validator


def timing(
    client: Path, name: str, request_id: str, tokens: list[int], start: int, end: int
) -> None:
    """Capture synthetic public-shaped intermediate/final outputs on a fixed clock."""
    unit = (end - start) // 5
    with patch(
        "kvprobe.first_output_timing.time.monotonic_ns",
        side_effect=[
            start,
            start + unit,
            start + 2 * unit,
            start + 3 * unit,
            start + 4 * unit,
            end,
        ],
    ):
        capture_first_output(
            Engine(
                [[event([55], False, request_id)], [event([55, 21], True, request_id)]]
            ),
            request_id,
            tokens,
            params(),
            client / name,
        )


def campaign(root: Path, *, layout_source: bytes | None = None) -> dict:
    """Retain one planned pair from existing trusted-boundary synthetic G1 fixtures."""
    pair = root / "pairs/pair-1"
    pair.mkdir(parents=True)
    cfg = raw_bundle(pair, layout_source=layout_source)
    candidate = pair / "candidate/client"
    frozen = json.loads((candidate / "frozen.json").read_text())
    domain = {k: frozen[k] for k in ("boot_id", "time_namespace")}
    request = json.loads((candidate / "retrieve.json").read_text())
    nstart, nend = request["interval_ns"]
    # NFS fixture times are generated dynamically; keep all warmups and baseline
    # outside the independently retained NFS request interval.
    with patch("kvprobe.nfs_timing.time.monotonic_ns", return_value=nstart - 10000):
        plan = write_timing_plan(root / "plan.json", ["pair-1"], domain, [90] * 31)
    baseline = pair / "baseline/client"
    shutil.copytree(candidate / "baseline", baseline)
    for client, start, end, warm_start in [
        (baseline, nstart - 5000, nstart - 4000, nstart - 7000),
        (candidate, nstart, nend, nstart - 2000),
    ]:
        obj(client, "g2-plan.json", plan)
        obj(client, "g2-pair.json", {"pair_id": "pair-1"})
        (client / "first_output_timing.py.source").write_bytes(
            Path(first_output_timing.__file__).read_bytes()
        )
        f = json.loads((client / "frozen.json").read_text())
        f["sampling"]["ignore_eos"] = True
        obj(client, "frozen.json", f)
        # Bind full device inventory, including the actual selected-device token.
        obj(client, "device.json", json.loads((candidate / "device.json").read_text()))
        for epoch in ("pre-request", "after-request"):
            obj(
                client,
                epoch + ".gpu.json",
                {"exit_code": 0, "stdout": str(f["pid"]) + ", synthetic-gpu\n"},
            )
        if client == baseline:
            obj(
                client,
                "actual-runtime.json",
                {
                    "prefix_cache_enabled": False,
                    "tensor_parallel_size": 1,
                    "block_size": 16,
                    "kv_cache_dtype": "auto",
                    "kv_connector": None,
                    "lmcache": None,
                },
            )
        req = json.loads((client / "retrieve.json").read_text())
        req["interval_ns"] = [start, end]
        obj(client, "retrieve.json", req)
        timing(
            client,
            "first-output-timing.json",
            "retrieve-1",
            req["input"]["prompt_token_ids"],
            start,
            end,
        )
        timing(
            client,
            "warmup-0000.json",
            "warmup-0000",
            [90] * 31,
            warm_start,
            warm_start + 500,
        )
        if client == candidate:
            obj(
                client,
                "store.json",
                {
                    "input": {
                        "prompt_token_ids": req["input"]["prompt_token_ids"][:-1] + [51]
                    },
                    "interval_ns": [start - 1400, start - 1300],
                },
            )
        seal(client)
    shutil.rmtree(candidate / "baseline")
    shutil.copytree(baseline, candidate / "baseline")
    seal(candidate)
    return cfg


class NfsTimingTests(unittest.TestCase):
    """Judge validity independently of whether the retrieved request is faster."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = campaign(self.root)

    def document(self) -> dict:
        """Normalize this test's synthetic sealed pair through the public API."""
        return build_nfs_timing_document(self.root, self.cfg, "synthetic-g2")

    def test_complete_pair_establishes_g1_g2_only(self) -> None:
        result = assess_evidence(self.document())
        self.assertEqual(
            [g["status"] for g in result["gates"]],
            ["PASS", "PASS"] + ["SKIP_UNSUPPORTED"] * 3,
        )
        self.assertEqual(result["overall"], "PARTIAL")
        self.assertEqual(result["performance_claims"], "suppressed")
        self.assertEqual(result["comparison"]["crossover"], "not established")
        self.assertIn("Gate 2", render_text(result))
        self.assertFalse(compute_readings(self.document())["claims_allowed"])

    def test_faster_equal_slower_are_all_valid(self) -> None:
        for direction, factor in [
            ("retrieval faster", 0.5),
            ("equal observed medians", 1),
            ("retrieval slower", 2),
        ]:
            with self.subTest(direction=direction):
                value = self.document()
                b = value["pairs"][0]["baseline"]["timing"]
                n = value["pairs"][0]["nfs"]["timing"]
                # Keep all raw events inside the bound request; vary only the
                # first-output latency, never the G1 request interval.
                available = (
                    min(
                        b["completed_ns"] - b["submitted_ns"],
                        n["completed_ns"] - n["submitted_ns"],
                    )
                    // 4
                )
                b["events"][0]["observed_ns"] = b["submitted_ns"] + available
                n["events"][0]["observed_ns"] = n["submitted_ns"] + int(
                    available * factor
                )
                result = assess_evidence(value)
                self.assertEqual(result["gates"][1]["status"], "PASS")
                self.assertEqual(result["comparison"]["finding"], direction)

    def test_missing_pair_retained_and_never_selected_away(self) -> None:
        shutil.rmtree(self.root / "pairs/pair-1")
        value = self.document()
        self.assertEqual(value["pairs"][0]["status"], "incomplete")
        result = assess_evidence(value)
        self.assertEqual(result["gates"][1]["status"], "UNPROVEN")
        self.assertEqual(result["comparison"]["planned_pairs"], 1)
        value["pairs"] = []
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_g1_nonpass_never_establishes_g2(self) -> None:
        value = self.document()
        req = value["pairs"][0]["gate1_evidence"]["evidence"]["attribution"][
            "requests"
        ][0]
        req["nfs_measurement"]["counter_after"] = req["nfs_measurement"][
            "counter_before"
        ]
        req["nfs_measurement"]["rpc_after"] = req["nfs_measurement"]["rpc_before"]
        req["observed_bytes"] = 0
        result = assess_evidence(value)
        self.assertNotEqual(result["gates"][0]["status"], "PASS")
        self.assertEqual(result["gates"][1]["status"], "UNPROVEN")

    def test_binding_contradictions_are_refused(self) -> None:
        for action in (
            "warmup",
            "warmup_source",
            "clock",
            "device",
            "input",
            "output",
            "helper",
            "interval",
            "source",
            "omitted",
            "unknown",
            "plan",
            "prime",
            "gpu_process",
            "model_missing",
            "package",
            "engine",
        ):
            with self.subTest(action=action):
                value = self.document()
                row = value["pairs"][0]
                arm = row["nfs"]
                if action == "warmup":
                    arm["warmups"] = []
                elif action == "warmup_source":
                    arm["warmups"][0]["producer_sha256"] = "a" * 64
                elif action == "clock":
                    arm["clock_domain"]["boot_id"] = "0" * 36
                elif action == "device":
                    arm["profile"]["device"]["stdout"] = "wrong-device"
                elif action == "input":
                    arm["request"]["input"]["prompt_token_ids"][0] = 91
                elif action == "output":
                    arm["request"]["output_token_ids"] = [1, 2]
                elif action == "helper":
                    arm["helper_sha256"] = "b" * 64
                elif action == "interval":
                    row["gate1_evidence"]["evidence"]["attribution"]["requests"][0][
                        "nfs_measurement"
                    ]["interval_ns"][1] = arm["timing"]["completed_ns"]
                elif action == "source":
                    arm["profile"]["source_sha256"] = "c" * 64
                elif action == "prime":
                    arm["prime"]["interval_ns"] = arm["request"]["interval_ns"]
                elif action == "gpu_process":
                    arm["process_binding"]["before"]["stdout"] = "999, other-gpu"
                elif action == "model_missing":
                    row["baseline"]["profile"]["model_files"] = None
                    arm["profile"]["model_files"] = None
                elif action == "package":
                    row["baseline"]["profile"]["runtime"]["vllm"] = "another-version"
                    arm["profile"]["runtime"]["vllm"] = "another-version"
                elif action == "engine":
                    row["baseline"]["profile"]["requested_engine"][
                        "enable_prefix_caching"
                    ] = True
                    arm["profile"]["requested_engine"]["enable_prefix_caching"] = True
                elif action == "omitted":
                    value["pairs"] = []
                elif action == "unknown":
                    value["new_claim"] = True
                else:
                    value["plan"]["created_ns"] += 1
                with self.assertRaises(EvidenceError):
                    assess_evidence(value)

    def test_rehashed_raw_timing_contradiction_is_refused(self) -> None:
        client = self.root / "pairs/pair-1/candidate/client"
        raw = json.loads((client / "first-output-timing.json").read_text())
        raw["input_sha256"] = "a" * 64
        obj(client, "first-output-timing.json", raw)
        seal(client)
        with self.assertRaises(ValueError):
            assess_evidence(self.document())

    def test_capture_without_plan_cannot_be_promoted_with_declaration(self) -> None:
        client = self.root / "pairs/pair-1/candidate/client"
        (client / "g2-plan.json").unlink()
        seal(client)
        with self.assertRaises(NfsTimingError):
            self.document()

    def test_explicit_plan_never_overwrites(self) -> None:
        value = json.loads((self.root / "plan.json").read_text())
        with self.assertRaises(FileExistsError):
            write_timing_plan(
                self.root / "plan.json", ["new"], value["clock_domain"], [90] * 31
            )

    def test_unplanned_and_escaping_paths_refused(self) -> None:
        (self.root / "pairs/extra").mkdir()
        with self.assertRaises(NfsTimingError):
            self.document()
        (self.root / "pairs/extra").rmdir()
        target = self.root / "pairs/pair-1"
        target.rename(self.root / "moved")
        target.symlink_to(self.root / "moved", target_is_directory=True)
        with self.assertRaises(NfsTimingError):
            self.document()

    def test_hidden_file_under_pairs_is_ignored(self) -> None:
        """A desktop metadata file next to the pairs does not block ingest."""
        expected = self.document()
        (self.root / "pairs/.DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
        self.assertEqual(self.document(), expected)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][1]["status"], "PASS")

    def test_hidden_non_file_entries_under_pairs_are_refused(self) -> None:
        """Only hidden regular files are ignored; directories and aliases are not."""
        hidden_dir = self.root / "pairs/.extra"
        hidden_dir.mkdir()
        with self.assertRaisesRegex(NfsTimingError, "unplanned pair directory"):
            self.document()
        hidden_dir.rmdir()
        hidden_alias = self.root / "pairs/.alias"
        hidden_alias.symlink_to(self.root / "plan.json")
        with self.assertRaisesRegex(NfsTimingError, "unplanned pair directory"):
            self.document()

    def test_dangling_pair_alias_is_refused_not_incomplete(self) -> None:
        """A dangling alias is an error, never a missing (incomplete) attempt."""
        target = self.root / "pairs/pair-1"
        shutil.rmtree(target)
        target.symlink_to(self.root / "absent", target_is_directory=True)
        with self.assertRaisesRegex(NfsTimingError, "must not be aliases"):
            self.document()

    def test_dangling_arm_alias_is_refused_not_incomplete(self) -> None:
        """The same rule holds one level down, for an arm directory."""
        arm = self.root / "pairs/pair-1/baseline"
        shutil.rmtree(arm)
        arm.symlink_to(self.root / "absent", target_is_directory=True)
        with self.assertRaisesRegex(NfsTimingError, "must not be aliases"):
            self.document()

    def test_stack_diagnostic_does_not_change_measurement(self) -> None:
        value = self.document()
        value["pairs"][0]["nfs"]["stack_health"] = {
            "status": "error",
            "process_returncode": -6,
        }
        self.assertEqual(assess_evidence(value)["gates"][1]["status"], "PASS")

    def test_legacy_g1_document_stays_g1_only(self) -> None:
        value = self.document()["pairs"][0]["gate1_evidence"]
        result = assess_evidence(value)
        self.assertEqual(result["gates"][1]["status"], "SKIP_UNSUPPORTED")
        value["evidence"]["break_even"] = {"availability": {"status": "supported"}}
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_schema_and_semantics_reject_extra_and_wrong_version(self) -> None:
        value = self.document()
        schema = _validator("0.5.0")
        self.assertEqual(list(schema.iter_errors(value)), [])
        value["pairs"][0]["nfs"]["timing"]["unmeasured_duration"] = 1
        self.assertTrue(list(schema.iter_errors(value)))
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_two_planned_pairs_cannot_be_reordered_or_selected(self) -> None:
        # Independent originals for a later attempt, then freeze the same plan
        # into every child and its copied baseline. No hardware is involved.
        other = self.root / "next"
        other.mkdir()
        campaign(other)
        shutil.move(str(other / "pairs/pair-1"), str(self.root / "pairs/pair-2"))
        plan = json.loads((self.root / "plan.json").read_text())
        plan["pair_ids"].append("pair-2")
        obj(self.root, "plan.json", plan)
        for pair_id in plan["pair_ids"]:
            pair = self.root / "pairs" / pair_id
            for arm in ("baseline", "candidate"):
                client = pair / arm / "client"
                obj(client, "g2-plan.json", plan)
                obj(client, "g2-pair.json", {"pair_id": pair_id})
                seal(client)
            copied = pair / "candidate/client/baseline"
            shutil.rmtree(copied)
            shutil.copytree(pair / "baseline/client", copied)
            seal(pair / "candidate/client")
        value = self.document()
        self.assertEqual(assess_evidence(value)["gates"][1]["status"], "PASS")
        value["pairs"] = value["pairs"][::-1]
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_normalized_nfs_runtime_must_match_gate1(self) -> None:
        for field, wrong in [
            ("chunk_size", 16),
            ("local_cpu", True),
            ("use_layerwise", True),
            ("save_unfull_chunk", True),
            ("enable_scheduler_bypass_lookup", True),
            ("store_location", "OtherBackend"),
            ("retrieve_locations", []),
            ("use_odirect", False),
            ("use_odirect", 1),
            ("local_disk", "/synthetic/wrong-tier"),
        ]:
            with self.subTest(field=field, wrong=wrong):
                value = self.document()
                value["pairs"][0]["nfs"]["process_binding"]["runtime"]["lmcache"][
                    field
                ] = wrong
                with self.assertRaises(EvidenceError):
                    assess_evidence(value)
        value = self.document()
        value["pairs"][0]["nfs"]["process_binding"]["runtime"]["lmcache"] = None
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_explicit_buffered_declaration_requires_matching_runtime(self) -> None:
        # A normalized synthetic declaration, not a new buffered raw capture.
        value = self.document()
        pair = value["pairs"][0]
        g1 = pair["gate1_evidence"]
        cfg = g1["configurations"][0]
        cfg["parameters"]["arms"][0]["tier_identity"]["io_mode"] = "buffered"
        cfg["fingerprint"] = fingerprint_configuration(
            cfg["parameters"], evidence_version="0.4.0"
        )
        g1["evidence"]["attribution"]["requests"][0]["nfs_measurement"][
            "configuration_fingerprint"
        ] = cfg["fingerprint"]
        pair["nfs"]["process_binding"]["runtime"]["lmcache"]["use_odirect"] = False
        self.assertEqual(assess_evidence(value)["gates"][1]["status"], "PASS")
        pair["nfs"]["process_binding"]["runtime"]["lmcache"]["use_odirect"] = True
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_extra_unused_gate1_configuration_is_not_a_reference_pair(self) -> None:
        value = self.document()
        g1 = value["pairs"][0]["gate1_evidence"]
        extra = json.loads(json.dumps(g1["configurations"][0]))
        extra["id"] = "unused-configuration"
        g1["configurations"].append(extra)
        self.assertEqual(assess_evidence(g1)["gates"][0]["status"], "PASS")
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_model_weight_identity_is_required_in_both_profiles(self) -> None:
        value = self.document()
        for role in ("baseline", "nfs"):
            profile = value["pairs"][0][role]["profile"]
            profile["model_files"] = {
                "config.json": profile["model_files"]["config.json"]
            }
        with self.assertRaises(EvidenceError):
            assess_evidence(value)

    def test_malformed_nested_types_have_controlled_cli_errors(self) -> None:
        for case in ("g1", "stdout"):
            with self.subTest(case=case):
                value = self.document()
                if case == "g1":
                    value["pairs"][0]["gate1_evidence"] = []
                else:
                    value["pairs"][0]["baseline"]["process_binding"]["before"][
                        "stdout"
                    ] = None
                with self.assertRaises(EvidenceError):
                    assess_evidence(value)
                path = self.root / (case + ".json")
                path.write_text(json.dumps(value))
                result = subprocess.run(
                    [sys.executable, "-m", "kvprobe", "report", str(path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("evidence error:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_non_object_pairs_have_controlled_api_and_cli_errors(self) -> None:
        original = self.document()
        for label, item in (
            ("null", None),
            ("number", 7),
            ("list", []),
            ("string", "not-a-pair"),
            ("boolean", True),
        ):
            for position in (0, 1):
                with self.subTest(item=label, position=position):
                    value = json.loads(json.dumps(original))
                    value["pairs"].insert(position, item)
                    with self.assertRaises(EvidenceError):
                        assess_evidence(value)
                    path = self.root / f"mixed-{label}-{position}.json"
                    path.write_text(json.dumps(value))
                    result = subprocess.run(
                        [sys.executable, "-m", "kvprobe", "report", str(path)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("evidence error:", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_gate1_checkpoint_schedule_is_not_the_warmup_campaign(self) -> None:
        for warmup, upper in ((1, 0), (0, 8192)):
            with self.subTest(warmup=warmup, upper=upper):
                value = self.document()
                g1 = value["pairs"][0]["gate1_evidence"]
                cfg = g1["configurations"][0]
                cfg["parameters"]["measurement"]["warmup"] = warmup
                cfg["parameters"]["cache"]["upper_tier_capacity_bytes"] = upper
                cfg["fingerprint"] = fingerprint_configuration(
                    cfg["parameters"], evidence_version="0.4.0"
                )
                g1["evidence"]["attribution"]["requests"][0]["nfs_measurement"][
                    "configuration_fingerprint"
                ] = cfg["fingerprint"]
                with self.assertRaises(EvidenceError):
                    assess_evidence(value)

    def test_cli_explicit_ingest_and_report(self) -> None:
        cfg = self.root / "config.json"
        obj(self.root, "config.json", self.cfg)
        out = self.root / "evidence.json"
        command = [
            sys.executable,
            "-m",
            "kvprobe",
            "ingest",
            str(self.root),
            "--adapter",
            "nfs-paired",
            "--configuration",
            str(cfg),
            "--run-id",
            "synthetic",
            "--output",
            str(out),
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        result = subprocess.run(
            [sys.executable, "-m", "kvprobe", "report", str(out)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Gate 2 Single-hit retrieval break-even: PASS", result.stdout)

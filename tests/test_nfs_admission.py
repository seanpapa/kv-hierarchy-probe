# SPDX-License-Identifier: Apache-2.0
"""Synthetic admission contracts; no new device or hardware acceptance."""

# Standard
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from typing import Any

# Local
from nfs_admission_fixtures import campaign
from test_nfs_client import seal

# First Party
from kvprobe.nfs_admission import (
    NfsAdmissionError,
    admission_economics,
    build_nfs_admission_document,
    recognized_store_completion,
)
from kvprobe.readings import compute_readings
from kvprobe.report import EvidenceError, assess_evidence, gate1_next_steps, render_text

ROOT = Path(__file__).resolve().parents[1]


def schema_errors(document: dict) -> list:
    """Check against bundled schemas offline when optional test deps are present."""
    try:
        from jsonschema import Draft202012Validator
        from referencing import Registry, Resource
    except ImportError as exc:
        raise unittest.SkipTest(
            "optional JSON Schema test dependencies unavailable"
        ) from exc
    resources = []
    for path in sorted((ROOT / "schemas").glob("evidence-v*.schema.json")):
        schema = json.loads(path.read_text())
        resources.append((schema["$id"], Resource.from_contents(schema)))
    schema = json.loads((ROOT / "schemas/evidence-v0.6.0.schema.json").read_text())
    return list(
        Draft202012Validator(
            schema, registry=Registry().with_resources(resources)
        ).iter_errors(document)
    )


def refresh(root: Path) -> None:
    """Reseal deliberately modified mock originals, never retained measurements."""
    candidate = root / "pairs/pair-1/candidate/client"
    for _ in range(16):
        changed = False
        for path in sorted(candidate.rglob("*.json")):
            if path.name == "client-manifest.json":
                continue
            value = json.loads(path.read_text())

            def refs(node: object, path: Path = path) -> bool:
                updated = False
                if isinstance(node, dict):
                    if set(node) == {"path", "sha256"} and isinstance(
                        node["path"], str
                    ):
                        targets = [
                            path.parent / node["path"],
                            path.parent / "admission-write" / node["path"],
                        ]
                        selected = next((p for p in targets if p.is_file()), None)
                        if selected is not None:
                            digest = sha256(selected.read_bytes()).hexdigest()
                            if node["sha256"] != digest:
                                node["sha256"] = digest
                                updated = True
                    for item in node.values():
                        updated = refs(item) or updated
                elif isinstance(node, list):
                    for item in node:
                        updated = refs(item) or updated
                return updated

            if refs(value):
                path.write_text(json.dumps(value))
                changed = True
        if not changed:
            break
    seal(candidate)


def update_later_write_counter(
    root: Path, field: str, value: int, *, before: bool = False
) -> None:
    """Change a mock cumulative counter and keep later snapshots continuous."""
    candidate = root / "pairs/pair-1/candidate/client"
    paths = []
    if before:
        paths += list(
            (candidate / "admission-write").glob("store-quiet-before*.mountstats.txt")
        )
        paths += list(
            (candidate / "admission-write").glob("store-1-write-before.mountstats.txt")
        )
    else:
        paths += list(
            (candidate / "admission-write").glob("store-1-write-after.mountstats.txt")
        )
        paths += list(
            (candidate / "admission-write").glob("store-quiet-after*.mountstats.txt")
        )
        paths += list((candidate / "serving").glob("*.mountstats.txt"))
    for path in paths:
        lines = []
        for line in path.read_text().splitlines():
            words = line.split()
            if words[:1] == ["WRITE:"] and field.startswith("rpc-"):
                words[1 + int(field.split("-")[1])] = str(value)
                line = " ".join(words)
            elif words[:1] == ["bytes:"] and field.startswith("byte-"):
                words[1 + int(field.split("-")[1])] = str(value)
                line = " ".join(words)
            lines.append(line)
        path.write_text("\n".join(lines) + "\n")
    refresh(root)


#: Mock snapshot order: the three store windows, then the reuse capture.
SNAPSHOT_ORDER: tuple[str, ...] = (
    "store-quiet-before-write-before",
    "store-quiet-before-write-after",
    "store-1-write-before",
    "store-1-write-after",
    "store-quiet-after-write-before",
    "store-quiet-after-write-after",
    "serving",
)


def raise_counter_from(
    root: Path, start: str, row: str, index: int, delta: int = 1
) -> None:
    """Add to one mock cumulative counter from a snapshot onward and reseal.

    Args:
        root: Synthetic campaign root.
        start: First entry of ``SNAPSHOT_ORDER`` that carries the increase; all
            later snapshots carry it too, so only the interval ending at
            ``start`` shows activity.
        row: Mountstats row label, such as ``"WRITE:"``, ``"READ:"`` or ``"bytes:"``.
        index: Zero-based counter position within that row.
        delta: Amount added to the counter.
    """
    candidate = root / "pairs/pair-1/candidate/client"
    for stage in SNAPSHOT_ORDER[SNAPSHOT_ORDER.index(start) :]:
        paths = (
            sorted((candidate / "serving").glob("*.mountstats.txt"))
            if stage == "serving"
            else [candidate / "admission-write" / f"{stage}.mountstats.txt"]
        )
        for path in paths:
            lines = []
            for line in path.read_text().splitlines():
                words = line.split()
                if words[:1] == [row]:
                    words[1 + index] = str(int(words[1 + index]) + delta)
                    line = " " + " ".join(words)
                lines.append(line)
            path.write_text("\n".join(lines) + "\n")
    refresh(root)


def edit_candidate_json(root: Path, name: str, changes: dict[str, Any]) -> None:
    """Update top-level fields of one mock candidate original and reseal.

    Args:
        root: Synthetic campaign root.
        name: Path relative to the candidate client directory.
        changes: Fields to replace.
    """
    path = root / "pairs/pair-1/candidate/client" / name
    value = json.loads(path.read_text())
    value.update(changes)
    path.write_text(json.dumps(value))
    refresh(root)


class AdmissionArithmeticTests(unittest.TestCase):
    """Test economic policy after qualification, independently of fake counters."""

    def sample(self, outcome: str = "target_tier", **changes: int) -> dict:
        """Return explicitly synthetic integer-duration arithmetic inputs."""
        return (
            dict(
                store_ns=30,
                recompute_store_ns=10,
                reuse_ns=10,
                recompute_reuse_ns=30,
                outcome=outcome,
            )
            | changes
        )

    def test_exact_repayment_boundary_and_zero_expected_reuses(self) -> None:
        """Equality repays admission; a lower declared reuse count does not."""
        self.assertEqual(
            admission_economics([self.sample()], 1)["finding"], "ECONOMICAL"
        )
        self.assertEqual(
            admission_economics([self.sample()], 0)["finding"], "NOT_ECONOMICAL"
        )
        self.assertEqual(admission_economics([self.sample()], 1)["reuses_to_repay"], 1)

    def test_admission_is_clamped_per_attempt_before_the_mean(self) -> None:
        """A negative signed store delta cannot erase another attempt's cost."""
        result = admission_economics([self.sample(store_ns=0), self.sample()], 1)
        self.assertEqual(result["mean_admission_s"], 10 / 10**9)
        self.assertEqual(result["reuses_to_repay"], 0.5)

    def test_non_target_speedup_receives_no_positive_credit(self) -> None:
        """Every qualified outcome stays in the denominator, including penalties."""
        result = admission_economics(
            [
                self.sample(),
                self.sample("fallback"),
                self.sample("store_unattributed", reuse_ns=40),
            ],
            10,
        )
        self.assertAlmostEqual(result["mean_saving_s"], (20 + 0 - 10) / 3 / 10**9)
        self.assertEqual(result["reuses_to_repay"], 6)

    def test_nonpositive_saving_has_no_finite_repayment(self) -> None:
        """An unfavorable valid measurement remains NOT_ECONOMICAL."""
        for reuse in [30, 40]:
            result = admission_economics([self.sample(reuse_ns=reuse)], 100)
            self.assertEqual(result["finding"], "NOT_ECONOMICAL")
            self.assertIsNone(result["reuses_to_repay"])

    def test_unknown_or_missing_attempt_cannot_be_averaged_away(self) -> None:
        """Missing data is not a zero-cost or zero-saving successful sample."""
        for row in [self.sample("unattributed"), self.sample(store_ns=None)]:
            result = admission_economics([self.sample(), row], 10)
            self.assertEqual(result["finding"], "INDETERMINATE")
            self.assertIsNone(result["mean_admission_s"])

    def test_malformed_or_nonfinite_arithmetic_is_refused(self) -> None:
        """Bad types/outcomes and numeric overflow are controlled input errors."""
        for rows, expected in [
            ([], 1),
            ([self.sample(outcome=[])], 1),
            ([self.sample(store_ns=True)], 1),
            ([self.sample()], True),
            ([self.sample()], float("nan")),
            ([self.sample()], float("inf")),
            ([self.sample(store_ns=10**10000)], 1),
        ]:
            with (
                self.subTest(expected_type=type(expected).__name__),
                self.assertRaises(NfsAdmissionError),
            ):
                admission_economics(rows, expected)


class AdmissionContractTests(unittest.TestCase):
    """Actual raw ingest/report/schema/CLI paths, using fabricated originals."""

    def setUp(self) -> None:
        """Prepare one controlled synthetic source tree per test."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = campaign(self.root)

    def document(self) -> dict:
        """Use the public offline adapter rather than hand-entered costs."""
        return build_nfs_admission_document(self.root, self.cfg, "synthetic-g3")

    def test_complete_valid_admission_is_partial_and_numbers_stay_withheld(
        self,
    ) -> None:
        """G3 validity and economic finding never create an NFS five-gate PASS."""
        document = self.document()
        result = assess_evidence(document)
        self.assertEqual(
            [g["status"] for g in result["gates"]],
            ["PASS"] * 3 + ["SKIP_UNSUPPORTED"] * 2,
        )
        self.assertEqual(result["gates"][2]["result"], "ECONOMICAL")
        self.assertEqual(result["overall"], "PARTIAL")
        self.assertEqual(result["performance_claims"], "suppressed")
        self.assertFalse(compute_readings(document)["claims_allowed"])
        self.assertEqual(
            result["admission"]["numeric_metrics"], "withheld_until_all_gates_pass"
        )
        self.assertNotIn("reuses to repay", render_text(result))
        self.assertEqual(schema_errors(document), [])
        for ref in document["attempts"][0]["originals"]["candidate"].values():
            if ref["bytes"] == 8192:
                self.assertIsNone(ref["text"])

    def test_valid_slow_or_equal_reuse_still_passes_g3(self) -> None:
        """Unfavorable retrieval is a valid economic finding, not gate failure."""
        for duration in [500, 1000]:
            with self.subTest(duration=duration), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = campaign(root, reuse_duration=duration)
                result = assess_evidence(
                    build_nfs_admission_document(root, cfg, "synthetic-slow")
                )
                self.assertEqual(result["gates"][2]["status"], "PASS")
                self.assertEqual(result["gates"][2]["result"], "NOT_ECONOMICAL")

    def test_zero_declared_reuses_does_not_change_measurement_validity(self) -> None:
        """The workload input is separate from observed sample count."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = campaign(root, expected_reuses=0)
            result = assess_evidence(
                build_nfs_admission_document(root, cfg, "synthetic-zero-reuse")
            )
        self.assertEqual(result["gates"][2]["status"], "PASS")
        self.assertEqual(result["admission"]["finding"], "NOT_ECONOMICAL")

    def test_all_planned_attempts_are_retained_when_one_never_ran(self) -> None:
        """An absent entry stays in both paired and admission denominators."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = campaign(root, pair_ids=["pair-1", "missing"])
            document = build_nfs_admission_document(root, cfg, "synthetic-missing")
            result = assess_evidence(document)
        self.assertEqual(len(document["attempts"]), 2)
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")
        self.assertEqual(result["admission"]["planned_attempts"], 2)
        self.assertEqual(result["admission"]["finding"], "INDETERMINATE")

    def test_missing_admission_control_is_unproven_not_zero(self) -> None:
        """A required original absent from its seal withholds G3."""
        path = self.root / "pairs/pair-1/candidate/client/store-controls.json"
        path.unlink()
        refresh(self.root)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")

    def test_file_inspection_cannot_overlap_reuse_quiet_control(self) -> None:
        """Store file reads must end before the reuse quiet-before snapshot."""
        cfg = self.cfg
        client = self.root / "pairs/pair-1/candidate/client"
        controls = json.loads((client / "serving/serving-manifest.json").read_text())
        snap = json.loads(
            (
                client
                / "serving"
                / controls["phases"]["quiet_before"]["before"]["path"]
            ).read_text()
        )
        path = client / "io/before-request-files.json"
        value = json.loads(path.read_text())
        start = snap["capture_interval_ns"][0]
        value["interval_ns"] = [start + 1, start + 2]
        path.write_text(json.dumps(value))
        refresh(self.root)
        document = build_nfs_admission_document(self.root, cfg, "synthetic-overlap")
        result = assess_evidence(document)
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")
        self.assertEqual(result["admission"]["finding"], "INDETERMINATE")
        self.assertEqual(result["performance_claims"], "suppressed")

    def test_unproven_reuse_keeps_next_steps_and_all_attempts(self) -> None:
        """NFS guidance uses the admission envelope rather than legacy fields."""
        root = self.root / "missing"
        root.mkdir()
        cfg = campaign(root, pair_ids=["pair-1", "missing-2", "missing-3"])
        document = build_nfs_admission_document(root, cfg, "synthetic-missing")
        result = assess_evidence(document)
        self.assertEqual(result["admission"]["planned_attempts"], 3)
        self.assertEqual(result["admission"]["finding"], "INDETERMINATE")
        self.assertEqual(result["overall"], "UNPROVEN")
        self.assertTrue(gate1_next_steps(document, result))

    def test_callback_flags_cannot_replace_actual_completion(self) -> None:
        """Changing summary success strings cannot repair wrong key membership."""
        path = self.root / "pairs/pair-1/candidate/client/io/completion-0001.json"
        data = json.loads(path.read_text())
        data["contains"] = False
        path.write_text(json.dumps(data))
        refresh(self.root)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")
        self.assertEqual(result["nfs_admissions"][0]["reason_code"], "store_not_ready")

    def test_duplicate_completion_is_not_silently_selected(self) -> None:
        """All completion events, rather than the first ready summary, are read."""
        client = self.root / "pairs/pair-1/candidate/client"
        (client / "io/completion-0002.json").write_bytes(
            (client / "io/completion-0001.json").read_bytes()
        )
        refresh(self.root)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")

    def test_late_unsealed_completion_is_refused(self) -> None:
        """An event created after sealing cannot vanish from normalization."""
        client = self.root / "pairs/pair-1/candidate/client"
        (client / "io/completion-0002.json").write_bytes(
            (client / "io/completion-0001.json").read_bytes()
        )
        with self.assertRaisesRegex(NfsAdmissionError, "unsealed"):
            self.document()

    def test_store_rpc_error_timeout_retry_and_no_rpc_are_distinct(self) -> None:
        """RPC accounting is never replaced by matching payload bytes."""
        for field, value, status, reason in [
            ("rpc-8", 1, "INVALID", "store_rpc_error"),
            ("rpc-2", 1, "INVALID", "store_rpc_error"),
            ("rpc-1", 2, "UNPROVEN", "store_rpc_retry"),
            ("rpc-0", 0, "INVALID", "store_payload_without_write_rpc"),
        ]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = campaign(root)
                update_later_write_counter(root, field, value)
                if field == "rpc-0":
                    update_later_write_counter(root, "rpc-1", 0)
                result = assess_evidence(
                    build_nfs_admission_document(root, cfg, "synthetic-rpc")
                )
                self.assertEqual(result["gates"][2]["status"], status)
                self.assertEqual(result["nfs_admissions"][0]["reason_code"], reason)

    def test_partial_remote_store_is_a_failure_not_admission_success(self) -> None:
        """Matching callbacks/files cannot replace missing external payload."""
        update_later_write_counter(self.root, "byte-5", 4096)
        update_later_write_counter(self.root, "byte-3", 4096)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][2]["status"], "FAIL")
        self.assertEqual(
            result["nfs_admissions"][0]["reason_code"], "store_payload_mismatch"
        )

    def assert_admission(self, status: str, reason: str) -> None:
        """Assess the current mock campaign and check the single entry's G3 decision."""
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][0]["status"], "PASS")
        self.assertEqual(result["gates"][2]["status"], status)
        self.assertEqual(result["gates"][2]["result"], "INDETERMINATE")
        self.assertEqual(result["nfs_admissions"][0]["reason_code"], reason)

    def test_activity_in_a_store_quiet_control_is_unproven(self) -> None:
        """A WRITE inside the quiet control before the store is not store cost."""
        raise_counter_from(self.root, "store-quiet-before-write-after", "WRITE:", 0)
        self.assert_admission("UNPROVEN", "store_quiet_or_gap_activity")

    def test_write_between_store_and_reuse_is_unproven(self) -> None:
        """A WRITE after the store controls and before reuse leaves readiness open."""
        raise_counter_from(self.root, "serving", "WRITE:", 0)
        self.assert_admission("UNPROVEN", "late_store_write_activity")

    def test_read_during_store_is_mixed_activity(self) -> None:
        """A READ inside the store bracket cannot be attributed to the store."""
        raise_counter_from(self.root, "store-1-write-after", "READ:", 0)
        self.assert_admission("UNPROVEN", "store_mixed_read_activity")

    def test_store_mount_without_nosharecache_is_invalid(self) -> None:
        """A store control on a differently scoped mount breaks the shared scope."""
        path = (
            self.root
            / "pairs/pair-1/candidate/client/admission-write"
            / "store-quiet-before-write-before.mountstats.txt"
        )
        path.write_text(path.read_text().replace(",nosharecache", ""))
        refresh(self.root)
        self.assert_admission("INVALID", "store_scope_changed")

    def test_completion_for_another_key_is_invalid(self) -> None:
        """A completion callback for a different key does not bind the submitted entry."""
        edit_candidate_json(
            self.root, "io/completion-0001.json", {"callback_key": "another-key"}
        )
        self.assert_admission("INVALID", "store_completion_binding_mismatch")

    def test_store_runtime_saving_decode_cache_is_unproven(self) -> None:
        """Only the reviewed store runtime (no decode save, no async load) qualifies."""
        path = self.root / "pairs/pair-1/candidate/client/actual-runtime.json"
        runtime = json.loads(path.read_text())
        runtime["lmcache"]["save_decode_cache"] = True
        path.write_text(json.dumps(runtime))
        refresh(self.root)
        self.assert_admission("UNPROVEN", "store_runtime_not_qualified")

    def test_store_output_differing_from_its_recompute_fails(self) -> None:
        """The store request must reproduce the cache-off S output to count."""
        edit_candidate_json(self.root, "store.json", {"output_token_ids": [56, 99]})
        path = self.root / "pairs/pair-1/candidate/client/store-first-output-timing.json"
        timing = json.loads(path.read_text())
        timing["events"][-1]["token_ids"] = [56, 99]
        path.write_text(json.dumps(timing))
        refresh(self.root)
        self.assert_admission("FAIL", "incorrect_store_output")

    def test_store_path_or_file_tamper_never_passes(self) -> None:
        """A write to another path or a changed stored file cannot pass G1 or G3."""
        client = self.root / "pairs/pair-1/candidate/client"

        def other_path() -> None:
            edit_candidate_json(self.root, "io/0001-call.json", {"path": "/tier/nfs/other.pt"})

        def changed_file() -> None:
            path = client / "io/before-request-file.bin"
            data = bytearray(path.read_bytes())
            data[0] ^= 0xFF
            path.write_bytes(bytes(data))
            listing = json.loads((client / "io/before-request-files.json").read_text())
            listing["files"][0]["sha256"] = sha256(bytes(data)).hexdigest()
            (client / "io/before-request-files.json").write_text(json.dumps(listing))
            refresh(self.root)

        original = {p: p.read_bytes() for p in client.rglob("*") if p.is_file()}
        for change in (other_path, changed_file):
            with self.subTest(change=change.__name__):
                for path, data in original.items():
                    path.write_bytes(data)
                change()
                result = assess_evidence(self.document())
                self.assertNotEqual(result["gates"][0]["status"], "PASS")
                self.assertNotEqual(result["gates"][2]["status"], "PASS")
                self.assertEqual(result["gates"][2]["result"], "INDETERMINATE")

    def test_original_missing_from_the_inventory_is_unavailable(self) -> None:
        """An absent original withholds G3 as unavailable evidence, never as malformed."""
        for role, name in (
            ("candidate", "proof/store_cpu-0-32-call1.bin"),
            ("store_baseline", "first_output_timing.py.source"),
        ):
            with self.subTest(role=role, name=name):
                document = self.document()
                del document["attempts"][0]["originals"][role][name]
                result = assess_evidence(document)
                self.assertEqual(result["gates"][0]["status"], "PASS")
                self.assertEqual(result["gates"][2]["status"], "UNPROVEN")
                self.assertEqual(result["gates"][2]["result"], "INDETERMINATE")
                self.assertEqual(
                    result["nfs_admissions"][0]["reason_code"],
                    "required_admission_original_unavailable",
                )

    def test_malformed_store_baseline_original_is_refused(self) -> None:
        """A present original that lacks a contract field is refused, not unavailable."""
        pair = self.root / "pairs/pair-1"
        client = pair / "store-baseline/client"
        frozen = json.loads((client / "frozen.json").read_text())
        del frozen["pid"]
        (client / "frozen.json").write_text(json.dumps(frozen))
        seal(client)
        copied = pair / "candidate/client/store-baseline"
        shutil.rmtree(copied)
        shutil.copytree(client, copied)
        refresh(self.root)
        with self.assertRaisesRegex(EvidenceError, "malformed admission original"):
            self.document()

    def test_counter_reset_is_invalid_not_clamped(self) -> None:
        """A backwards cumulative counter cannot become a zero-cost sample."""
        update_later_write_counter(self.root, "byte-5", 16384, before=True)
        update_later_write_counter(self.root, "byte-3", 16384, before=True)
        result = assess_evidence(self.document())
        self.assertEqual(result["gates"][2]["status"], "INVALID")

    def test_unknown_completion_source_stays_unproven(self) -> None:
        """Existing G1 layout support does not qualify unknown store callbacks."""
        source = (ROOT / "tests/fixtures/nfs/admission-layout-source.txt").read_bytes()
        source = source.replace(
            b"on_complete_callback(key)",
            b'on_complete_callback(key); logger.info("changed execution")',
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = campaign(root, source_override=source)
            result = assess_evidence(
                build_nfs_admission_document(root, cfg, "synthetic-source")
            )
        self.assertEqual(result["gates"][0]["status"], "PASS")
        self.assertEqual(result["gates"][2]["status"], "UNPROVEN")

    def test_reviewed_inference_decorator_keeps_body_qualification(self) -> None:
        """Retain the actual installed save decorators in the parsing fixture."""
        source = (ROOT / "tests/fixtures/nfs/admission-layout-source.txt").read_text()
        self.assertIn("@torch.inference_mode()", source)
        self.assertTrue(recognized_store_completion(source))
        for replacement in (
            "@torch.inference_mode(True)",
            "@torch.inference_mode(mode=True)",
            "@torch.no_grad()",
            "@other.inference_mode()",
            "@torch.inference_mode()\n    @torch.inference_mode()",
        ):
            with self.subTest(replacement=replacement):
                self.assertFalse(
                    recognized_store_completion(
                        source.replace("@torch.inference_mode()", replacement)
                    )
                )
        changed = source.replace("@torch.inference_mode()\n", "")
        changed = changed.replace(
            "    def contains(", "    @torch.inference_mode()\n    def contains("
        )
        self.assertFalse(recognized_store_completion(changed))

    def test_source_recognition_never_executes_retained_python(self) -> None:
        """Recognition is parsing-only and fails closed on executable changes."""
        source = (ROOT / "tests/fixtures/nfs/admission-layout-source.txt").read_text()
        self.assertTrue(recognized_store_completion(source))
        self.assertFalse(
            recognized_store_completion('raise RuntimeError("must not execute")')
        )
        self.assertFalse(
            recognized_store_completion(
                source.replace("self.insert_key(", "self.other_insert(")
            )
        )

    def test_omitted_reordered_duplicate_or_mixed_attempts_are_input_errors(
        self,
    ) -> None:
        """The report never filters malformed attempt rows before comparison."""
        document = self.document()
        row = document["attempts"][0]
        for attempts in [[], [row, row], [None, row], [row, []], [1], ["attempt"]]:
            with (
                self.subTest(kind=type(attempts[0]).__name__ if attempts else "empty"),
                self.assertRaises(EvidenceError),
            ):
                assess_evidence({**document, "attempts": attempts})

    def test_normalized_tampering_and_unsupported_versions_are_refused(self) -> None:
        """Raw text hashes and exact versioned fields remain enforced."""
        document = self.document()
        changed = copy.deepcopy(document)
        changed["attempts"][0]["originals"]["candidate"]["store.json"]["text"] = "{}"
        with self.assertRaises(EvidenceError):
            assess_evidence(changed)
        with self.assertRaises(EvidenceError):
            assess_evidence({**document, "schema_version": "0.6.1"})
        with self.assertRaises(EvidenceError):
            assess_evidence({**document, "admission_cost_s": 0})
        changed = copy.deepcopy(document)
        changed["plan"]["expected_reuses"] = 0
        with self.assertRaises(EvidenceError):
            assess_evidence(changed)
        self.assertTrue(schema_errors({**document, "unexpected": True}))

    def test_store_baseline_alias_and_original_hash_tamper_are_refused(self) -> None:
        """Aliases and corrupted retained bytes are not missing attempts."""
        pair = self.root / "pairs/pair-1"
        (pair / "store-baseline").rename(pair / "saved-baseline")
        (pair / "store-baseline").symlink_to("saved-baseline", target_is_directory=True)
        with self.assertRaises(NfsAdmissionError):
            self.document()
        (pair / "store-baseline").unlink()
        (pair / "saved-baseline").rename(pair / "store-baseline")
        path = pair / "candidate/client/store-controls.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            self.document()

    def test_cli_ingest_report_and_overwrite_refusal(self) -> None:
        """The explicit adapter writes once; PARTIAL reports exit one."""
        configuration = self.root / "configuration.json"
        configuration.write_text(json.dumps(self.cfg))
        output = self.root / "evidence.json"
        args = [
            sys.executable,
            "-m",
            "kvprobe",
            "ingest",
            str(self.root),
            "--adapter",
            "nfs-admission",
            "--configuration",
            str(configuration),
            "--run-id",
            "synthetic-cli",
            "--output",
            str(output),
        ]
        first = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        retained = output.read_bytes()
        again = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(again.returncode, 2)
        self.assertEqual(output.read_bytes(), retained)
        report = subprocess.run(
            [sys.executable, "-m", "kvprobe", "report", str(output), "--no-readings"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(report.returncode, 1, report.stderr)
        self.assertIn("Gate 3 Admission cost: PASS", report.stdout)
        self.assertIn("PARTIAL", report.stdout)
        self.assertIn("ECONOMICAL", report.stdout)


if __name__ == "__main__":
    unittest.main()

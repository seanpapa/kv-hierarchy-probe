# SPDX-License-Identifier: Apache-2.0
"""A frozen NFS sweep plan declares every attempt without granting a verdict."""

# Standard
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

# First Party
from kvprobe.nfs_sweep_plan import (
    NfsSweepPlanError,
    sweep_plan_sha256,
    validate_sweep_plan,
    write_sweep_plan,
)


def specification() -> dict:
    """Return synthetic declarations; no size, input hash or clock is measured."""
    return {
        "clock_domain": {
            "boot_id": "00000000-0000-0000-0000-000000000001",
            "time_namespace": "time:[200]",
        },
        "configuration_family_sha256": "a" * 64,
        "upper_tier_capacity_bytes": 512,
        "entries": [
            {
                "entry_id": name,
                "prompt_sha256": digest * 64,
                "context_tokens": 33,
                "expected_kv_bytes": 512,
            }
            for name, digest in (("entry-a", "b"), ("entry-b", "c"))
        ],
        "capacity_points": [
            {"point_id": "small", "entry_ids": ["entry-a"]},
            {"point_id": "large", "entry_ids": ["entry-a", "entry-b"]},
        ],
        "envelope_batches": [
            {
                "batch_id": "serial",
                "concurrency": 1,
                "requests": [{"request_id": "r1", "entry_id": "entry-a"}],
            },
            {
                "batch_id": "parallel",
                "concurrency": 2,
                "requests": [
                    {"request_id": "r2", "entry_id": "entry-a"},
                    {"request_id": "r3", "entry_id": "entry-b"},
                ],
            },
        ],
    }


class SweepPlanTests(unittest.TestCase):
    """Test the public writer, validator and canonical plan fingerprint."""

    def make_plan(self, root: Path) -> dict:
        """Create one synthetic plan through the public writer."""
        return write_sweep_plan(root / "plan.json", specification())

    def test_roundtrip_preserves_every_point_request_and_input(self) -> None:
        """Serialized plans preserve membership and detach the caller's inputs."""
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "plan.json"
            source = specification()
            saved_input = copy.deepcopy(source)
            plan = write_sweep_plan(output, source)
            self.assertEqual(source, saved_input)
            self.assertEqual(json.loads(output.read_text()), plan)
            self.assertIs(validate_sweep_plan(plan), plan)
            self.assertEqual(plan["capacity_points"], source["capacity_points"])
            self.assertEqual(plan["envelope_batches"], source["envelope_batches"])
            self.assertNotIn("gate4", plan)
            self.assertNotIn("gate5", plan)
            self.assertNotIn("serving_verification", plan)
            source["entries"][0]["context_tokens"] = 999
            self.assertEqual(plan["entries"][0]["context_tokens"], 33)

    def test_fingerprint_ignores_object_format_but_binds_array_order(self) -> None:
        """Declaration or ordering changes cannot keep the same plan binding."""
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make_plan(Path(tmp))
            digest = sweep_plan_sha256(plan)
            reordered_keys = dict(reversed(list(plan.items())))
            self.assertEqual(sweep_plan_sha256(reordered_keys), digest)
            for key in ("entries", "capacity_points", "envelope_batches"):
                changed = copy.deepcopy(plan)
                changed[key].reverse()
                self.assertNotEqual(sweep_plan_sha256(changed), digest)
            changed = copy.deepcopy(plan)
            changed["envelope_batches"][1]["requests"].reverse()
            self.assertNotEqual(sweep_plan_sha256(changed), digest)
            for key, value in (
                ("configuration_family_sha256", "d" * 64),
                ("upper_tier_capacity_bytes", 1024),
                ("created_ns", plan["created_ns"] + 1),
            ):
                changed = {**plan, key: value}
                self.assertNotEqual(sweep_plan_sha256(changed), digest)
            changed = copy.deepcopy(plan)
            changed["entries"][0]["prompt_sha256"] = "e" * 64
            self.assertNotEqual(sweep_plan_sha256(changed), digest)

    def test_invalid_identity_version_clock_or_capacity_is_refused(self) -> None:
        """Unsupported versions and ambiguous identities are not accepted."""
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make_plan(Path(tmp))
            for key, value in (
                ("nfs_sweep_plan_version", "99.0.0"),
                ("created_ns", True),
                ("created_ns", -1),
                ("clock", "CLOCK_REALTIME"),
                ("configuration_family_sha256", "a" * 63),
                ("configuration_family_sha256", "A" * 64),
                ("upper_tier_capacity_bytes", True),
                ("upper_tier_capacity_bytes", 0),
                ("upper_tier_capacity_bytes", -1),
                ("upper_tier_capacity_bytes", 1.0),
                ("upper_tier_capacity_bytes", 2**63),
                ("clock_domain", {"boot_id": "unknown", "time_namespace": "time:[2]"}),
                ("clock_domain", {"boot_id": "0" * 36, "time_namespace": "time:[2]"}),
                ("clock_domain", {}),
                ("extra", "ignored?"),
            ):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(NfsSweepPlanError):
                        validate_sweep_plan({**plan, key: value})
            invalid_plans = (
                None, [], {}, {k: v for k, v in plan.items() if k != "entries"}
            )
            for bad in invalid_plans:
                with self.assertRaises(NfsSweepPlanError):
                    validate_sweep_plan(bad)

    def test_incomplete_duplicate_or_unknown_membership_is_refused(self) -> None:
        """Every planned entry/request is explicit, unique and in scope."""
        with tempfile.TemporaryDirectory() as tmp:
            plan = self.make_plan(Path(tmp))
            mutations = [
                lambda p: p.update(entries=[]),
                lambda p: p.update(entries=p["entries"] * 2),
                lambda p: p.update(entries=p["entries"] * 33),
                lambda p: p["entries"][0].update(entry_id="../escape"),
                lambda p: p["entries"][0].update(context_tokens=True),
                lambda p: p["entries"][0].update(expected_kv_bytes=0),
                lambda p: p["entries"][0].update(prompt_sha256="unknown"),
                lambda p: p.update(capacity_points=p["capacity_points"] * 2),
                lambda p: p["capacity_points"][0].update(entry_ids=[]),
                lambda p: p["capacity_points"][0].update(entry_ids=["entry-a"] * 2),
                lambda p: p["capacity_points"][0].update(entry_ids=["unknown"]),
                lambda p: p.update(envelope_batches=p["envelope_batches"] * 2),
                lambda p: p["envelope_batches"][1].update(concurrency=1),
                lambda p: p["envelope_batches"][1].update(concurrency=True),
                lambda p: p["envelope_batches"][0].update(requests=[]),
                lambda p: p["envelope_batches"][1]["requests"][0].update(
                    request_id="r1"
                ),
                lambda p: p["envelope_batches"][1]["requests"][0].update(
                    entry_id="unknown"
                ),
                lambda p: p["envelope_batches"][1]["requests"][0].update(
                    entry_id="entry-b"
                ),
                lambda p: p["envelope_batches"][1]["requests"][0].update(pid=123),
                lambda p: p.update(capacity_points=[], envelope_batches=[]),
                lambda p: p["entries"].append(
                    {**p["entries"][0], "entry_id": "unused"}
                ),
            ]
            for index, mutate in enumerate(mutations):
                changed = copy.deepcopy(plan)
                mutate(changed)
                with self.subTest(case=index), self.assertRaises(NfsSweepPlanError):
                    validate_sweep_plan(changed)

    def test_one_sweep_and_repeated_loads_grant_no_overflow_verdict(self) -> None:
        """A structurally valid schedule grants no execution or capacity result."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for omitted in ("capacity_points", "envelope_batches"):
                source = specification()
                source[omitted] = []
                plan = write_sweep_plan(root / (omitted + ".json"), source)
                self.assertEqual(plan[omitted], [])
            source = specification()
            source["upper_tier_capacity_bytes"] = 4096
            repeated = copy.deepcopy(source["envelope_batches"][1])
            repeated["batch_id"] = "parallel-repeat"
            for index, request in enumerate(repeated["requests"]):
                request["request_id"] = "repeat-" + str(index)
            source["envelope_batches"].append(repeated)
            plan = write_sweep_plan(root / "no-overflow.json", source)
            self.assertEqual(plan["upper_tier_capacity_bytes"], 4096)
            self.assertEqual(len(plan["envelope_batches"]), 3)
            self.assertNotIn("overall", plan)

    def test_writer_reserves_new_file_only_after_validation(self) -> None:
        """Bad inputs create no output, and an existing plan is never replaced."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = self.make_plan(root)
            original = (root / "plan.json").read_bytes()
            with self.assertRaises(FileExistsError):
                write_sweep_plan(root / "plan.json", specification())
            self.assertEqual((root / "plan.json").read_bytes(), original)
            for key, value in (("created_ns", 1), ("upper_tier_capacity_bytes", 0)):
                with self.assertRaises(NfsSweepPlanError):
                    write_sweep_plan(root / "bad.json", {**specification(), key: value})
                self.assertFalse((root / "bad.json").exists())
            with patch("kvprobe.nfs_sweep_plan.time.monotonic_ns", return_value=-1):
                with self.assertRaises(NfsSweepPlanError):
                    write_sweep_plan(root / "bad-clock.json", specification())
            self.assertFalse((root / "bad-clock.json").exists())
            self.assertEqual(validate_sweep_plan(plan), plan)


if __name__ == "__main__":
    unittest.main()

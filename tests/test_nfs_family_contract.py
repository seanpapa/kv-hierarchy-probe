# SPDX-License-Identifier: Apache-2.0
"""Family/role contract tests; synthetic declarations only, no Gate verdict."""

# Standard
import copy
from pathlib import Path
import shutil
import tempfile
from typing import Any
import unittest

# First Party
from kvprobe.nfs_family_contract import (
    NfsFamilyContractError,
    compare_reference_facts,
    family_contract_sha256,
    reference_facts,
    validate_family_contract,
    write_family_contract,
)

SERVING = {
    "active_backends": ["LocalCPUBackend", "LocalDiskBackend"],
    "allocator_buffer_bytes": 16384,
    "block_size": 16,
    "chunk_size": 32,
    "enable_async_loading": False,
    "engine_core_client": "InprocClient",
    "kv_cache_dtype": "auto",
    "local_cpu": True,
    "model_dtype": "torch.bfloat16",
    "prefix_caching": False,
    "retrieve_locations": ["LocalCPUBackend", "LocalDiskBackend"],
    "save_decode_cache": False,
    "save_unfull_chunk": False,
    "store_location": None,
    "tp": 1,
    "use_layerwise": False,
    "use_odirect": True,
}


def specification(**decided: Any) -> dict[str, Any]:
    """Return a synthetic draft; decision fields are null unless given."""
    return {
        "family_id": "tiny-cpu-on-nfs",
        "common": {
            "model_files": {
                "config.json": {"bytes": 10, "sha256": "a" * 64},
                "model.safetensors": {"bytes": 20, "sha256": "b" * 64},
            },
            "runtime_packages": {"vllm": "1.0", "lmcache": "2.0", "torch": "3.0"},
            "serving_runtime": dict(SERVING),
            "upper_tier_bytes": 16384,
            "entry": {"context_tokens": 33, "expected_kv_bytes": 8192},
            "sampling": {
                "max_tokens": 2,
                "n": 1,
                "ignore_eos": True,
                "output_kind": "CUMULATIVE",
            },
            "warmup": {"count": 1, "prompt_token_ids_sha256": "c" * 64},
            "transport": {"mount_proto": "rdma", "io_mode": "direct"},
            "measurement": {
                "quiet_min_ns": decided.get("quiet_min_ns"),
                "allowed_shortfall_bytes": 0,
                "allowed_excess_bytes": 0,
                "rpc_error_or_timeout": "unproven",
                "retransmission": "unproven",
            },
            "correctness": "final_token_ids_equal_cache_disabled_recompute",
        },
        "roles": {
            "recompute": {"cache": "disabled", "process": "separate"},
            "store": {"cache": "enabled", "writes_to": "nfs"},
            "nfs_hit_prepared": {
                "cache": "enabled",
                "preparation": decided.get("preparation"),
            },
            "capacity_retrieve": {
                "cache": "enabled",
                "preparation": "capacity_displacement_no_clear",
            },
            "envelope_batch": {
                "cache": "enabled",
                "preparation": "explicit_upper_tier_clear",
            },
        },
        "gates": {
            "G1": {
                "roles": ["store", "nfs_hit_prepared", "recompute"],
                "axes": {"entries": 1},
            },
            "G2": {
                "roles": ["store", "nfs_hit_prepared", "recompute"],
                "axes": {"context_tokens": decided.get("context_tokens")},
            },
            "G3": {
                "roles": ["recompute", "store", "nfs_hit_prepared"],
                "axes": {"expected_reuses": decided.get("expected_reuses")},
            },
            "G4": {
                "roles": ["store", "capacity_retrieve", "recompute"],
                "axes": {"working_set_entries": [1, 2, 4]},
            },
            "G5": {
                "roles": ["store", "envelope_batch", "recompute"],
                "axes": {"levels": [1, 2]},
            },
        },
        "execution_order": decided.get("execution_order"),
        "prior_results": "not_inherited",
    }


def decided() -> dict[str, Any]:
    """A synthetic draft with every decision field filled."""
    return specification(
        quiet_min_ns=1_000_000_000,
        preparation="explicit_upper_tier_clear",
        context_tokens=[33],
        expected_reuses=2,
        execution_order=["G1", "G2", "G3", "G4", "G5"],
    )


def facts(**changes: Any) -> dict[str, Any]:
    """Synthetic observed facts equal to the decided draft's common block."""
    common = decided()["common"]
    value = {
        "source": "synthetic-run",
        "model_files": common["model_files"],
        "runtime_packages": common["runtime_packages"],
        "serving_runtime": dict(SERVING),
        "upper_tier_bytes": 16384,
        "entries": [{"context_tokens": 33, "expected_kv_bytes": 8192}] * 2,
        "sampling": common["sampling"],
        "warmup": common["warmup"],
        "quiet_min_ns": 1_000_000_000,
        "allowed_shortfall_bytes": 0,
        "allowed_excess_bytes": 0,
        "preparation": "explicit_upper_tier_clear",
    }
    value.update(changes)
    return value


class FamilyContractTests(unittest.TestCase):
    """Validation, freezing and comparison behavior."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_draft_lists_exactly_the_pending_decisions(self) -> None:
        """Null decision fields are reported, not defaulted."""
        self.assertEqual(
            validate_family_contract(specification(), draft=True),
            [
                "common.measurement.quiet_min_ns",
                "roles.nfs_hit_prepared.preparation",
                "gates.G2.axes.context_tokens",
                "gates.G3.axes.expected_reuses",
                "execution_order",
            ],
        )
        self.assertEqual(validate_family_contract(decided(), draft=True), [])

    def test_write_requires_all_decisions_and_refuses_overwrite(self) -> None:
        """A contract is written only when complete; the hash is stable."""
        with self.assertRaisesRegex(NfsFamilyContractError, "pending decisions"):
            write_family_contract(self.tmp / "draft.json", specification())
        self.assertFalse((self.tmp / "draft.json").exists())
        contract = write_family_contract(self.tmp / "family.json", decided())
        self.assertEqual(contract["nfs_family_contract_version"], "0.1.0-experimental")
        self.assertEqual(validate_family_contract(contract), [])
        self.assertEqual(
            family_contract_sha256(contract),
            family_contract_sha256(copy.deepcopy(contract)),
        )
        with self.assertRaises(FileExistsError):
            write_family_contract(self.tmp / "family.json", decided())
        incomplete = copy.deepcopy(contract)
        incomplete["execution_order"] = None
        with self.assertRaisesRegex(NfsFamilyContractError, "pending decisions"):
            validate_family_contract(incomplete)

    def test_refused_contracts(self) -> None:
        """CPU-cache-off, buffered, widened or inheriting contracts are refused."""
        cases = {
            "cpu cache off": lambda s: s["common"]["serving_runtime"].update(
                local_cpu=False
            ),
            "buffered": lambda s: s["common"]["serving_runtime"].update(
                use_odirect=False
            ),
            "tp2": lambda s: s["common"]["serving_runtime"].update(tp=2),
            "prefix caching": lambda s: s["common"]["serving_runtime"].update(
                prefix_caching=True
            ),
            "allocator": lambda s: s["common"]["serving_runtime"].update(
                allocator_buffer_bytes=8192
            ),
            "transport": lambda s: s["common"]["transport"].update(io_mode="buffered"),
            "allowance": lambda s: s["common"]["measurement"].update(
                allowed_excess_bytes=1
            ),
            "rpc fail": lambda s: s["common"]["measurement"].update(
                rpc_error_or_timeout="fail"
            ),
            "recompute shared": lambda s: s["roles"]["recompute"].update(
                process="same"
            ),
            "g4 clears": lambda s: s["roles"]["capacity_retrieve"].update(
                preparation="explicit_upper_tier_clear"
            ),
            "g5 no clear": lambda s: s["roles"]["envelope_batch"].update(
                preparation="capacity_displacement_no_clear"
            ),
            "g4 no bracket": lambda s: s["gates"]["G4"]["axes"].update(
                working_set_entries=[1, 2]
            ),
            "g5 widened": lambda s: s["gates"]["G5"]["axes"].update(levels=[1, 2, 4]),
            "g2 unordered": lambda s: s["gates"]["G2"]["axes"].update(
                context_tokens=[64, 33]
            ),
            "g3 zero": lambda s: s["gates"]["G3"]["axes"].update(expected_reuses=0),
            "roles changed": lambda s: s["gates"]["G1"].update(roles=["store"]),
            "inherits": lambda s: s.update(prior_results="inherited"),
            "order duplicate": lambda s: s.update(
                execution_order=["G1", "G1", "G3", "G4", "G5"]
            ),
            "unknown field": lambda s: s["common"].update(extra=1),
            "hit preparation": lambda s: s["roles"]["nfs_hit_prepared"].update(
                preparation="warm_cache"
            ),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                value = decided()
                change(value)
                with self.assertRaises(NfsFamilyContractError):
                    validate_family_contract(value, draft=True)

    def test_comparison_reports_matches_differences_and_missing(self) -> None:
        """Consistency is a comparison, never a Gate verdict."""
        contract = write_family_contract(self.tmp / "family.json", decided())
        same = compare_reference_facts(contract, facts())
        self.assertEqual(same["status"], "consistent")
        self.assertEqual(same["gate_verdicts"], "not_assessed")
        self.assertEqual(same["prior_results"], "not_inherited")
        other = compare_reference_facts(
            contract,
            facts(runtime_packages={"vllm": "9", "lmcache": "2.0", "torch": "3.0"}),
        )
        self.assertEqual(other["status"], "differs")
        self.assertEqual(other["differences"][0]["field"], "runtime_packages")
        gap = compare_reference_facts(contract, facts(serving_runtime=None))
        self.assertEqual(gap["status"], "incomplete")
        self.assertIn("serving_runtime", gap["missing"])
        entry = compare_reference_facts(
            contract,
            facts(entries=[{"context_tokens": 33, "expected_kv_bytes": 4096}]),
        )
        self.assertEqual(entry["status"], "differs")
        quiet = compare_reference_facts(contract, facts(quiet_min_ns=1))
        self.assertEqual(quiet["differences"][0]["field"], "quiet_min_ns")

    def test_draft_comparison_marks_pending_fields(self) -> None:
        """Against a draft, an undecided field is a difference, not a match."""
        result = compare_reference_facts(specification(), facts(), draft=True)
        self.assertEqual(result["status"], "differs")
        self.assertEqual(
            [d for d in result["differences"] if d["field"] == "quiet_min_ns"][0][
                "contract"
            ],
            "pending_decision",
        )
        self.assertIn("execution_order", result["pending_decisions"])
        with self.assertRaises(NfsFamilyContractError):
            compare_reference_facts(specification(), facts())

    def test_reference_facts_drop_paths_and_keep_unknowns(self) -> None:
        """Run records are reduced to compared fields; missing stays None."""
        bundle = {
            "family": {"model_files": decided()["common"]["model_files"]},
            "plan": {
                "upper_tier_capacity_bytes": 16384,
                "entries": [
                    {
                        "entry_id": "e",
                        "context_tokens": 33,
                        "expected_kv_bytes": 8192,
                        "prompt_sha256": "d" * 64,
                    }
                ],
            },
            "launch": {"warmup_count": 1, "warmup_token_ids": [7] * 31},
        }
        runtime = {**SERVING, "local_disk": "/synthetic/tier"}
        result = reference_facts(
            "synthetic",
            bundle,
            runtime,
            {"vllm": "1.0", "lmcache": "2.0", "torch": "3.0", "python": "x"},
            {
                "max_tokens": 2,
                "n": 1,
                "ignore_eos": True,
                "output_kind": "CUMULATIVE",
                "max_steps": 1,
            },
            quiet_min_ns=None,
            allowed_shortfall_bytes=0,
            allowed_excess_bytes=0,
            preparation=None,
        )
        self.assertNotIn("local_disk", result["serving_runtime"])
        self.assertEqual(set(result["runtime_packages"]), {"vllm", "lmcache", "torch"})
        self.assertEqual(len(result["warmup"]["prompt_token_ids_sha256"]), 64)
        self.assertIsNone(result["quiet_min_ns"])
        partial = reference_facts(
            "synthetic",
            {},
            {"tp": 1},
            {},
            {},
            quiet_min_ns=None,
            allowed_shortfall_bytes=None,
            allowed_excess_bytes=None,
            preparation=None,
        )
        self.assertIsNone(partial["serving_runtime"])
        self.assertIsNone(partial["model_files"])
        self.assertIsNone(partial["warmup"])
        contract = write_family_contract(self.tmp / "family.json", decided())
        self.assertEqual(
            compare_reference_facts(contract, partial)["status"], "incomplete"
        )


if __name__ == "__main__":
    unittest.main()

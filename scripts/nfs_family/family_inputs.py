# SPDX-License-Identifier: Apache-2.0
"""Inputs of one NFS five-gate family run, derived from the operator's model.

The family is the tiny reference: a one-layer BF16 Llama model
(``tiny_model.py``), TP=1, CPU cache on, one 32-token chunk per entry, a
16,384-byte upper tier and an NFS/RDMA lower tier with direct I/O. Every value
here is host-free. The operator's model directory only fills the contract's
``model_files`` inventory; nothing else depends on the host.

* ``contract_specification`` returns the family contract draft for
  ``kvprobe.nfs_family_contract.write_family_contract``.
* ``role_inputs`` and ``role_plan_specification`` return the G1-G3 prompts and
  role plan drafts for ``kvprobe.nfs_role_plan.write_role_plan``.
* ``launch_values`` returns the G1-G3 launch file and the G4/G5 launch
  template, from the operator file and the fixed reference values.
"""

# Standard
from hashlib import sha256
from typing import Any
import copy
import json

#: Warmup prompt of the tiny reference (token 7 is reserved for it).
WARMUP_TOKEN_IDS = [7] * 31
#: Context of one entry: one full 32-token chunk plus one computed token.
CONTEXT_TOKENS = 33
#: Leading token of each G1-G3 prompt; G4/G5 prompts lead with 2.
ROLE_PROMPT_LEAD = {"G1": 3, "G2": 4, "G3": 8}
#: Entries per role Gate: G1 one entry, G2 three pairs, G3 three entries.
ROLE_ENTRIES = {"G1": 1, "G2": 3, "G3": 3}
#: Bounded budgets of every role Gate; a failed run is not retried.
ROLE_BUDGET = {
    "recompute_seconds": 600,
    "serving_seconds": 900,
    "retrieval_seconds": 600,
    "max_retries": 0,
}
#: The separate cache-disabled recompute runs before the serving process.
PROCESS_ORDER = ["recompute", "serving"]
#: Fixed engine and session values shared by every Gate.
REFERENCE_LAUNCH = {
    "gpu_memory_utilization": 0.1,
    "disk_budget_bytes": 67108864,
    "lmcache_namespace": "inprocess.v1",
    "kill_grace_seconds": 5,
    "observation_seconds": 30,
    "max_steps": 128,
    "ready_seconds": 10,
    "warmup_count": 1,
}
#: Extra G4/G5 sweep values (the G4/G5 launch template).
SWEEP_LAUNCH = {
    "group_seconds": 600,
    "campaign_seconds": 1800,
    "envelope_preparation": "prime_then_public_cpu_clear",
    "recovery_seconds": 60,
}
#: Family contract draft without the model inventory.
CONTRACT_TEMPLATE: dict[str, Any] = {
    "family_id": "tiny-bf16-tp1-cpu-on-nfs",
    "prior_results": "not_inherited",
    "execution_order": ["G1", "G2", "G3", "G4", "G5"],
    "common": {
        "correctness": "final_token_ids_equal_cache_disabled_recompute",
        "entry": {"context_tokens": CONTEXT_TOKENS, "expected_kv_bytes": 8192},
        "measurement": {
            "allowed_excess_bytes": 0,
            "allowed_shortfall_bytes": 0,
            "quiet_min_ns": 1_000_000_000,
            "retransmission": "unproven",
            "rpc_error_or_timeout": "unproven",
        },
        "model_files": None,
        "runtime_packages": {
            "lmcache": "0.5.7.post1",
            "torch": "2.14.0",
            "vllm": "0.33.0",
        },
        "sampling": {
            "ignore_eos": True,
            "max_tokens": 2,
            "n": 1,
            "output_kind": "CUMULATIVE",
        },
        "serving_runtime": {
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
        },
        "transport": {"io_mode": "direct", "mount_proto": "rdma"},
        "upper_tier_bytes": 16384,
        "warmup": {"count": 1, "prompt_token_ids_sha256": None},
    },
    "gates": {
        "G1": {"axes": {"entries": 1}, "roles": ["store", "nfs_hit_prepared", "recompute"]},
        "G2": {
            "axes": {"context_tokens": [CONTEXT_TOKENS]},
            "roles": ["store", "nfs_hit_prepared", "recompute"],
        },
        "G3": {
            "axes": {"expected_reuses": 2},
            "roles": ["recompute", "store", "nfs_hit_prepared"],
        },
        "G4": {
            "axes": {"working_set_entries": [1, 2, 4]},
            "roles": ["store", "capacity_retrieve", "recompute"],
        },
        "G5": {"axes": {"levels": [1, 2]}, "roles": ["store", "envelope_batch", "recompute"]},
    },
    "roles": {
        "capacity_retrieve": {
            "cache": "enabled",
            "preparation": "capacity_displacement_no_clear",
        },
        "envelope_batch": {"cache": "enabled", "preparation": "explicit_upper_tier_clear"},
        "nfs_hit_prepared": {
            "cache": "enabled",
            "preparation": "explicit_upper_tier_clear",
        },
        "recompute": {"cache": "disabled", "process": "separate"},
        "store": {"cache": "enabled", "writes_to": "nfs"},
    },
}


def _canonical_sha256(value: Any) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def contract_specification(model_files: dict[str, Any]) -> dict[str, Any]:
    """Return the family contract draft for the operator's model.

    Args:
        model_files: Inventory of the model directory, file name to
            ``{"bytes": int, "sha256": str}`` (``sweep_common.model_inventory``).

    Returns:
        A new draft with ``model_files`` and the warmup digest set; every other
        value is the fixed tiny reference.

    Raises:
        ValueError: The inventory is empty or not a mapping.
    """
    if not isinstance(model_files, dict) or not model_files:
        raise ValueError("model inventory must be a non-empty mapping")
    value = copy.deepcopy(CONTRACT_TEMPLATE)
    value["common"]["model_files"] = copy.deepcopy(model_files)
    value["common"]["warmup"]["prompt_token_ids_sha256"] = _canonical_sha256(
        {"prompt_token_ids": WARMUP_TOKEN_IDS}
    )
    return value


def role_inputs(gate: str) -> dict[str, dict[str, list[int]]]:
    """Return the distinct G1-G3 prompts, entry ID to prompt.

    Args:
        gate: ``G1``, ``G2`` or ``G3``.

    Returns:
        ``ROLE_ENTRIES[gate]`` prompts of 33 tokens. The first 32 tokens are
        distinct within and across the role Gates and never the warmup.

    Raises:
        ValueError: Unknown Gate.
    """
    if gate not in ROLE_ENTRIES:
        raise ValueError("role inputs cover G1-G3 only")
    lead = ROLE_PROMPT_LEAD[gate]
    return {
        f"{gate.lower()}-entry-{i:02d}": {
            "prompt_token_ids": [lead, i, *([5] * (CONTEXT_TOKENS - 3)), 6]
        }
        for i in range(ROLE_ENTRIES[gate])
    }


def _workload(gate: str) -> dict[str, Any]:
    if gate == "G1":
        return {"entries": ROLE_ENTRIES["G1"]}
    if gate == "G2":
        return {"context_tokens": CONTEXT_TOKENS, "pair_count": ROLE_ENTRIES["G2"]}
    return {
        "expected_reuses": 2,
        "entry_count": ROLE_ENTRIES["G3"],
        "reuse_attempts_per_entry": 2,
        "cost_boundary": {"store_end": "ready", "clear": "excluded"},
    }


def role_plan_specification(
    gate: str, family_contract_sha256: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    """Return the role plan draft of one role Gate for a live run.

    Args:
        gate: ``G1``, ``G2`` or ``G3``.
        family_contract_sha256: Digest of the written family contract.
        inputs: ``role_inputs(gate)``.

    Returns:
        Draft with ``controlled_capture`` provenance, the recompute-first
        process order, the fixed budget and ``attempts`` null (derived by
        ``write_role_plan``).

    Raises:
        ValueError: Unknown Gate.
    """
    if gate not in ROLE_ENTRIES:
        raise ValueError("role plans cover G1-G3 only")
    return {
        "family_contract_sha256": family_contract_sha256,
        "gate": gate,
        "provenance": "controlled_capture",
        "entries": [
            {
                "entry_id": entry,
                "prompt_sha256": _canonical_sha256(prompt),
                "context_tokens": CONTEXT_TOKENS,
            }
            for entry, prompt in inputs.items()
        ],
        "workload": _workload(gate),
        "process_order": list(PROCESS_ORDER),
        "budget": dict(ROLE_BUDGET),
        "attempts": None,
    }


def launch_values(operator: dict[str, Any], mountpoint: str) -> dict[str, Any]:
    """Return the G1-G3 launch file (``g123_prepare.LAUNCH_FIELDS``).

    Args:
        operator: Validated operator file (``python``, ``model``,
            ``gpu_uuid``, ``offload_cleanup``).
        mountpoint: The Gate's private mount point (inside its ready
            directory; the mount worker creates it).

    Returns:
        Launch values: the operator's interpreter, model, GPU and offload
        cleanup, the fixed reference values and the warmup prompt.
    """
    return {
        "python": operator["python"],
        "model": operator["model"],
        "gpu_uuid": operator["gpu_uuid"],
        "mountpoint": mountpoint,
        "offload_cleanup": operator["offload_cleanup"],
        **REFERENCE_LAUNCH,
        "warmup_token_ids": list(WARMUP_TOKEN_IDS),
    }


def sweep_launch_template(operator: dict[str, Any]) -> dict[str, Any]:
    """Return the G4/G5 launch template; prepare sets ``mountpoint`` itself.

    Args:
        operator: Validated operator file.

    Returns:
        ``launch_values`` with a placeholder mount point plus the sweep values.
    """
    return {**launch_values(operator, "/nonexistent"), **SWEEP_LAUNCH}

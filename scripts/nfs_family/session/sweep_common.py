# SPDX-License-Identifier: Apache-2.0
"""Bounded sweep inputs and immutable local originals."""

# Standard
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import Any

# First Party
from kvprobe.nfs_sweep_plan import validate_sweep_plan


def canonical(value: Any) -> bytes:
    """Encode finite JSON for a plan/configuration binding."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def read_json(path: Path) -> Any:
    """Read JSON, refusing duplicate keys and nonfinite constants."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(value: str) -> None:
        raise ValueError("nonfinite JSON constant: " + value)

    return json.loads(
        path.read_bytes(), object_pairs_hook=pairs, parse_constant=constant
    )


def write_json(path: Path, value: Any) -> None:
    """Write an original once, without replacing earlier data."""
    data = canonical(value)
    with path.open("xb") as stream:
        stream.write(data)


def digest_file(path: Path) -> str:
    """Hash a regular non-symlink file without loading model weights at once."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("original must be a regular non-symlink file: " + str(path))
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def model_inventory(model: Path) -> dict[str, Any]:
    """Check the narrow existing tiny shape and retain hashes, without a GPU."""
    config = read_json(model / "config.json")
    shape = [
        config.get(key)
        for key in ("num_hidden_layers", "num_key_value_heads", "head_dim")
    ]
    if any(type(x) is not int for x in shape) or shape != [1, 1, 64]:
        raise ValueError("requires the one-layer, one-KV-head, head-dim-64 tiny model")
    files = {
        path.name: {"sha256": digest_file(path), "bytes": path.stat().st_size}
        for path in sorted(model.iterdir())
        if path.suffix in {".json", ".safetensors", ".bin"}
    }
    if not any(name.endswith(".safetensors") for name in files):
        raise ValueError("tiny model weight original missing")
    return files


def validate_launch(value: Any) -> dict[str, Any]:
    """Validate explicit operator inputs; no time/memory budget is invented.

    Args:
        value: Launch object, separate from the sweep plan and source receipt.

    Returns:
        Unmodified input after structural/path/budget checks, without host changes.

    Raises:
        ValueError: Unknown fields or unsupported runtime/policy/budgets.
    """
    fields = {
        "python",
        "model",
        "mountpoint",
        "gpu_uuid",
        "lmcache_namespace",
        "disk_budget_bytes",
        "gpu_memory_utilization",
        "warmup_token_ids",
        "warmup_count",
        "group_seconds",
        "campaign_seconds",
        "kill_grace_seconds",
        "observation_seconds",
        "max_steps",
        "ready_seconds",
        "envelope_preparation",
        "recovery_seconds",
    }
    if not isinstance(value, dict) or set(value) not in (
        fields,
        fields | {"offload_cleanup"},
    ):
        raise ValueError("unexpected or missing launch inputs")
    cleanup = value.get("offload_cleanup", "installed")
    if cleanup not in ("installed", "wakeup_reference"):
        raise ValueError("unsupported explicit offload cleanup mode")
    if cleanup == "wakeup_reference" and value["lmcache_namespace"] != "inprocess.v1":
        raise ValueError("wakeup reference requires inprocess.v1")
    for key in ("python", "model", "mountpoint"):
        if not isinstance(value[key], str) or not Path(value[key]).is_absolute():
            raise ValueError("launch paths must be absolute")
    if not isinstance(value["gpu_uuid"], str) or not value["gpu_uuid"].startswith(
        "GPU-"
    ):
        raise ValueError("an explicit GPU UUID is required")
    if value["lmcache_namespace"] not in ("inprocess.v1", "v1"):
        raise ValueError("unsupported explicit LMCache namespace")
    if value["envelope_preparation"] != "prime_then_public_cpu_clear":
        raise ValueError("this prototype requires explicit public-CPU-clear policy")
    for key, maximum in (
        ("disk_budget_bytes", 2**40),
        ("warmup_count", 16),
        ("group_seconds", 7200),
        ("campaign_seconds", 86400),
        ("kill_grace_seconds", 60),
        ("observation_seconds", 600),
        ("max_steps", 100000),
        ("ready_seconds", 60),
        ("recovery_seconds", 600),
    ):
        if type(value[key]) is not int or not 1 <= value[key] <= maximum:
            raise ValueError("invalid positive bounded launch value: " + key)
    fraction = value["gpu_memory_utilization"]
    if (
        type(fraction) not in (int, float)
        or not 0 < fraction < 1
        or not math.isfinite(fraction)
    ):
        raise ValueError("invalid GPU memory fraction")
    tokens = value["warmup_token_ids"]
    if (
        not isinstance(tokens, list)
        or len(tokens) != 31
        or any(type(token) is not int or token < 0 for token in tokens)
    ):
        raise ValueError("requires an explicit common 31-token warmup")
    return value


def validate_bundle(bundle: Any) -> dict[str, Any]:
    """Bind plan, family and distinct tiny prompts without importing the stack.

    Args:
        bundle: Object with plan/family/inputs/launch fields.

    Returns:
        Unmodified JSON bundle. No allocation, namespace or NFS action occurs.

    Raises:
        ValueError: Plan/config/hash/geometry/prefix/clock declarations contradict.
    """
    if not isinstance(bundle, dict) or set(bundle) != {
        "plan",
        "family",
        "inputs",
        "launch",
    }:
        raise ValueError("unexpected or missing campaign bundle fields")
    plan = validate_sweep_plan(bundle["plan"])
    cfg = validate_launch(bundle["launch"])
    family = bundle["family"]
    if (
        not isinstance(family, dict)
        or sha256(canonical(family)).hexdigest() != plan["configuration_family_sha256"]
    ):
        raise ValueError("common family digest mismatch")
    if family != {
        "launch": cfg,
        "model_files": family.get("model_files"),
        "producer_sources": family.get("producer_sources"),
        "upper_tier_capacity_bytes": plan["upper_tier_capacity_bytes"],
    }:
        raise ValueError(
            "family must bind the complete launch/model/source/capacity inputs"
        )
    if not isinstance(family["model_files"], dict) or not family["model_files"]:
        raise ValueError("model inventory declaration missing")
    if (
        not isinstance(family["producer_sources"], dict)
        or not family["producer_sources"]
    ):
        raise ValueError("producer source declaration missing")
    inputs = bundle["inputs"]
    if not isinstance(inputs, dict) or set(inputs) != {
        e["entry_id"] for e in plan["entries"]
    }:
        raise ValueError("inputs must cover every planned entry exactly")
    prefixes = set()
    for entry in plan["entries"]:
        prompt = inputs[entry["entry_id"]]
        if (
            not isinstance(prompt, dict)
            or set(prompt) != {"prompt_token_ids"}
            or not isinstance(prompt["prompt_token_ids"], list)
        ):
            raise ValueError("invalid tiny prompt")
        tokens = prompt["prompt_token_ids"]
        if (
            len(tokens) != 33
            or entry["context_tokens"] != 33
            or entry["expected_kv_bytes"] != 8192
            or any(type(token) is not int or token < 0 for token in tokens)
            or sha256(canonical(prompt)).hexdigest() != entry["prompt_sha256"]
        ):
            raise ValueError("tiny producer requires one full 32-token BF16 chunk")
        prefix = tuple(tokens[:32])
        if prefix in prefixes or tokens[:31] == cfg["warmup_token_ids"]:
            raise ValueError("shared cacheable prefix or colliding warmup")
        prefixes.add(prefix)
    if plan["upper_tier_capacity_bytes"] % 4096:
        raise ValueError("declared CPU pool must be 4096-byte aligned")
    return bundle


def campaign_groups(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand every point/batch in retained order, with store-all before retrieval.

    Args:
        plan: Valid sweep plan.

    Returns:
        Ordered independent engine groups, each carrying every planned operation.
        Envelope priming is explicit and separate from measured batch retrieval.

    Raises:
        ValueError: Invalid plan.
    """
    validate_sweep_plan(plan)
    groups = []
    for index, point in enumerate(plan["capacity_points"]):
        operations = [
            {"kind": role, "point_id": point["point_id"], "entry_id": entry_id}
            for role in ("capacity_store", "capacity_retrieve")
            for entry_id in point["entry_ids"]
        ]
        groups.append({"group_id": f"capacity-{index:03d}", "operations": operations})
    for index, batch in enumerate(plan["envelope_batches"]):
        operations = [
            {
                "kind": "envelope_prime",
                "batch_id": batch["batch_id"],
                "entry_id": row["entry_id"],
            }
            for row in batch["requests"]
        ] + [{"kind": "envelope", "batch_id": batch["batch_id"]}]
        groups.append({"group_id": f"envelope-{index:03d}", "operations": operations})
    return groups


def source_inventory(root: Path) -> dict[str, str]:
    """Hash producer scripts; this is source identity, not hardware acceptance."""
    return {p.name: digest_file(p) for p in sorted(root.glob("*.py"))}

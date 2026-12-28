# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import json
import math
from hashlib import sha256
from pathlib import Path
from typing import Any

# Local
from .first_output_timing import read_first_output
from .nfs_sweep_capture import replay_sweep_operation
from .nfs_sweep_plan import sweep_plan_sha256, validate_sweep_plan
from .nfs_write_observation import replay_write_window


REFERENCE_CONTROLS = {
    "VLLM_ENABLE_V1_MULTIPROCESSING": "0",
    "VLLM_USE_FLASHINFER_SAMPLER": "0",
    "HF_HUB_OFFLINE": "1",
    "OMP_NUM_THREADS": "1",
    "PYTHONHASHSEED": "0",
    "PYTHONNOUSERSITE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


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


def replay_ready(root: Path, phase: str) -> dict[str, Any]:
    """Recheck callback, write buffer and ordering originals, not a ready flag.

    Raises:
        ValueError: Missing, failed, duplicated or inconsistent tiny store originals.
        OSError: Required original cannot be read.
    """
    receipt = read_json(root / (phase + "-ready.json"))
    if (
        set(receipt)
        != {
            "phase",
            "started_ns",
            "ended_ns",
            "submissions",
            "completions",
            "errors",
            "status",
            "serving_verification",
        }
        or receipt["phase"] != phase
        or receipt["errors"]
        or len(receipt["submissions"]) != 1
        or len(receipt["completions"]) != 1
    ):
        raise ValueError("store callback originals unavailable")
    submission, completion = receipt["submissions"][0], receipt["completions"][0]
    index = submission["index"]
    io = root / "io"
    if (
        type(index) is not int
        or index < 0
        or read_json(io / f"submit-{index:04d}.json") != submission
        or read_json(io / f"complete-{index:04d}.json") != completion
        or completion["submission"] != submission
        or completion["callback_key"] != submission["key"]
        or completion["contains"] is not True
        or completion["pid"] != submission["pid"]
        or submission["phase"] != phase
        or not submission["submitted_ns"]
        <= completion["observed_ns"]
        <= receipt["ended_ns"]
        or not receipt["started_ns"] < receipt["ended_ns"]
    ):
        raise ValueError("store callback identity/order mismatch")
    writes = [(path, read_json(path)) for path in sorted(io.glob("call-*.json"))]
    writes = [
        (path, row)
        for path, row in writes
        if row["phase"] == phase and row["operation"] == "write"
    ]
    if len(writes) != 1:
        raise ValueError("one actual disk write is required")
    path, row = writes[0]
    index = path.stem.removeprefix("call-")
    data = (io / ("buffer-" + index + ".bin")).read_bytes()
    if (
        row["outcome"] != "returned"
        or row["use_odirect"] is not True
        or row["pid"] != submission["pid"]
        or row["requested_bytes"] != 8192
        or len(data) != 8192
        or sha256(data).hexdigest() != row["buffer_sha256"]
        or not submission["submitted_ns"]
        <= row["started_ns"]
        < row["ended_ns"]
        <= completion["observed_ns"]
    ):
        raise ValueError("write/completion/buffer originals mismatch")
    return receipt


def check_runtime(actual: dict[str, Any], requested_bytes: int) -> None:
    """Refuse runtime contradictions before requests, without granting capacity.

    Args:
        actual: Independently queried public runtime/cache/allocator observations.
        requested_bytes: Declared physical CPU pool size; payload overhead is separate.

    Raises:
        ValueError: Required actual observations are absent or disagree.
    """
    expected = {
        "engine_core_client": "InprocClient",
        "prefix_caching": False,
        "tp": 1,
        "block_size": 16,
        "model_dtype": "torch.bfloat16",
        "kv_cache_dtype": "auto",
        "chunk_size": 32,
        "local_cpu": True,
        "use_odirect": True,
        "use_layerwise": False,
        "save_unfull_chunk": False,
        "save_decode_cache": False,
        "enable_async_loading": False,
        "store_location": None,
        "retrieve_locations": ["LocalCPUBackend", "LocalDiskBackend"],
    }
    if any(
        type(actual.get(key)) is not type(value) or actual[key] != value
        for key, value in expected.items()
    ):
        raise ValueError("actual runtime/cache contradicts the new tiny scope")
    if (
        type(actual.get("allocator_buffer_bytes")) is not int
        or actual["allocator_buffer_bytes"] != requested_bytes
    ):
        raise ValueError("actual CPU allocation differs from the declared pool")
    if actual.get("active_backends") != ["LocalCPUBackend", "LocalDiskBackend"]:
        raise ValueError("unexpected backend set or order")


def runtime_signature(root: Path) -> dict[str, Any]:
    """Recheck source originals and versions for cross-group consistency."""
    packages = read_json(root / "runtime-packages.json")
    environment = read_json(root / "runtime-environment.json")
    if environment != REFERENCE_CONTROLS:
        raise ValueError("reference environment originals disagree with the recipe")
    if set(packages) != {"vllm", "lmcache", "torch", "python"} or any(
        not isinstance(value, str) or not value for value in packages.values()
    ):
        raise ValueError("runtime version originals incomplete")
    sources = {}
    for label in (
        "disk-backend",
        "gpu-connector",
        "cpu-backend",
        "allocator",
        "engine",
    ):
        path = root / "io" / (label + ".source")
        original = read_json(path.with_name(path.name + ".json"))
        if digest_file(path) != original["sha256"]:
            raise ValueError("loaded-source original changed")
        sources[label] = original["sha256"]
    return {
        "packages": packages,
        "sources": sources,
        "reference_environment": environment,
    }


def replay_group(
    bundle: dict[str, Any], group: dict[str, Any], root: Path
) -> dict[str, Any]:
    """Read every planned operation again; never trust workload.json success.

    Args:
        bundle: Original complete bundle.
        group: Group independently expanded from the retained plan.
        root: Retained group artifacts, possibly partial.

    Returns:
        All planned selections and collection availability; no economic/serving verdict.

    Raises:
        ValueError: The selected group is not in the retained plan.
    """
    validate_bundle(bundle)
    if group not in campaign_groups(bundle["plan"]):
        raise ValueError("unplanned group")
    expected = {f"op-{index:04d}" for index in range(len(group["operations"]))}
    if root.exists() and any(
        p.name not in expected for p in root.glob("op-*") if p.is_dir()
    ):
        raise ValueError("unplanned operation directory")
    rows = []
    stores: dict[str, list[int]] = {}
    last_end = 0
    try:
        binding = read_json(root / "group-binding.json")
        if binding != {
            "group": group,
            "plan_sha256": sweep_plan_sha256(bundle["plan"]),
            "configuration_family_sha256": bundle["plan"][
                "configuration_family_sha256"
            ],
        }:
            raise ValueError("group binding mismatch")
        check_runtime(
            read_json(root / "actual-runtime.json"),
            bundle["plan"]["upper_tier_capacity_bytes"],
        )
        signature = runtime_signature(root)
        for index in range(bundle["launch"]["warmup_count"]):
            warmup = read_first_output(root / f"warmup-{index}.json")
            prompt = {"prompt_token_ids": bundle["launch"]["warmup_token_ids"]}
            if (
                warmup["status"] != "observed"
                or warmup["input_sha256"] != sha256(canonical(prompt)).hexdigest()
                or warmup["submitted_ns"] <= last_end
            ):
                raise ValueError("common warmup originals unavailable")
            last_end = warmup["completed_ns"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {
            "group_id": group["group_id"],
            "status": "incomplete",
            "operations": [
                {"selection": row, "status": "incomplete"}
                for row in group["operations"]
            ],
            "setup_error": str(exc),
            "serving_verification": "not_assessed",
        }
    for index, selection in enumerate(group["operations"]):
        path = root / f"op-{index:04d}"
        row: dict[str, Any] = {"selection": selection, "status": "incomplete"}
        try:
            if selection["kind"] == "envelope_prime":
                original = read_json(path / "prime.json")
                if (
                    set(original)
                    != {
                        "selection",
                        "window",
                        "plan_sha256",
                        "configuration_family_sha256",
                    }
                    or original["selection"] != selection
                    or original["plan_sha256"] != sweep_plan_sha256(bundle["plan"])
                    or original["configuration_family_sha256"]
                    != bundle["plan"]["configuration_family_sha256"]
                ):
                    raise ValueError("prime plan binding mismatch")
                observed = replay_write_window(path, original["window"])
                capture_interval = observed["capture_interval_ns"]
                timing = read_first_output(path / "timing.json")
                start, end = observed["operation_interval_ns"]
                if (
                    observed["status"] != "observed"
                    or timing["status"] != "observed"
                    or observed["clock_domain"] != bundle["plan"]["clock_domain"]
                    or not start
                    <= timing["submitted_ns"]
                    < timing["completed_ns"]
                    <= end
                ):
                    raise ValueError("prime observation unavailable or outside bracket")
                entry = selection["entry_id"]
                if timing["input_sha256"] != next(
                    e["prompt_sha256"]
                    for e in bundle["plan"]["entries"]
                    if e["entry_id"] == entry
                ):
                    raise ValueError("prime input mismatch")
                stores[entry] = timing["events"][-1]["token_ids"]
                ready = replay_ready(root, f"op-{index:04d}")
                if not start <= ready["started_ns"] < ready["ended_ns"] <= end:
                    raise ValueError("prime completion waiter escapes counter window")
            else:
                observed = replay_sweep_operation(path)
                capture_interval = (
                    [
                        observed["windows"][0]["capture_interval_ns"][0],
                        observed["windows"][-1]["capture_interval_ns"][1],
                    ]
                    if len(observed["windows"]) == 3
                    else [0, 0]
                )
                if (
                    observed["status"] != "observed"
                    or observed["selection"] != selection
                    or observed["plan_sha256"] != sweep_plan_sha256(bundle["plan"])
                ):
                    raise ValueError(
                        "raw operation plan/selection/availability mismatch"
                    )
                if selection["kind"] == "capacity_store":
                    ready = replay_ready(root, f"op-{index:04d}")
                    start, end = observed["windows"][1]["operation_interval_ns"]
                    if not start <= ready["started_ns"] < ready["ended_ns"] <= end:
                        raise ValueError(
                            "store completion waiter escapes counter window"
                        )
                for request in observed["timing"]["requests"]:
                    entry = request["entry_id"]
                    tokens = request["events"][-1]["token_ids"]
                    if selection["kind"] == "capacity_store":
                        stores[entry] = tokens
                    elif entry not in stores or stores[entry] != tokens:
                        raise ValueError("missing store or inconsistent reuse output")
                if selection["kind"] == "envelope":
                    clear = read_json(root / f"op-{index:04d}-cpu-clear.json")
                    if (
                        clear.get("policy") != "prime_then_public_cpu_clear"
                        or clear.get("after_keys") != []
                    ):
                        raise ValueError("explicit CPU clear receipt unavailable")
            if capture_interval[0] <= last_end:
                raise ValueError("operations overlap or differ from plan order")
            last_end = capture_interval[1]
            row["status"] = "observed"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row["error"] = type(exc).__name__ + ": " + str(exc)
        rows.append(row)
    return {
        "group_id": group["group_id"],
        "operations": rows,
        "runtime_signature": signature,
        "status": "observed"
        if all(r["status"] == "observed" for r in rows)
        else "incomplete",
        "serving_verification": "not_assessed",
    }


def verify_source(run: Path, bundle: dict[str, Any]) -> None:
    """Refuse missing/extra/changed source snapshot files before subprocess launch."""
    source = run / "source"
    if source.is_symlink() or any(p.is_symlink() for p in source.rglob("*")):
        raise ValueError("aliased source snapshot")
    actual = {
        p.relative_to(source).as_posix(): digest_file(p)
        for p in source.rglob("*")
        if p.is_file()
    }
    if actual != bundle["family"]["producer_sources"] or actual != read_json(
        run / "source-inventory.json"
    ):
        raise ValueError("prepared source snapshot changed")


def replay_campaign(run: Path) -> dict[str, Any]:
    """Recheck the full retained schedule and seal without live host queries.

    Raises:
        ValueError: Source, inventory or unexpected group paths contradict the plan.
        OSError: Required bundle/source originals cannot be read.
    """
    bundle = validate_bundle(read_json(run / "bundle.json"))
    verify_source(run, bundle)
    groups = campaign_groups(bundle["plan"])
    group_root = run / "groups"
    if group_root.is_symlink():
        raise ValueError("aliased group root")
    if group_root.exists() and any(
        p.name not in {g["group_id"] for g in groups} or p.is_symlink()
        for p in group_root.iterdir()
    ):
        raise ValueError("unexpected or aliased group")
    seal_status = "unavailable"
    if (run / "seal.json").exists():
        original = read_json(run / "seal.json")
        actual = {
            p.relative_to(run).as_posix(): digest_file(p)
            for p in run.rglob("*")
            if p.is_file()
            and p.relative_to(run).as_posix() not in {"controller.log", "seal.json"}
        }
        if (
            any(p.is_symlink() for p in run.rglob("*"))
            or original.get("status") != "sealed"
            or actual != original.get("inventory")
        ):
            raise ValueError("sealed campaign inventory changed")
        seal_status = "checked"
    results = [
        replay_group(bundle, group, group_root / group["group_id"]) for group in groups
    ]
    signatures = [
        row["runtime_signature"] for row in results if row["status"] == "observed"
    ]
    if signatures and any(value != signatures[0] for value in signatures[1:]):
        raise ValueError("retained runtime/source changed between groups")
    return {
        "groups": results,
        "artifact_seal": seal_status,
        "status": "observed"
        if seal_status == "checked"
        and all(row["status"] == "observed" for row in results)
        else "incomplete",
        "serving_verification": "not_assessed",
        "gate4": "not_assessed",
        "gate5": "not_assessed",
    }

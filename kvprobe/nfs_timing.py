# SPDX-License-Identifier: Apache-2.0
"""Retained serial NFS/recompute pairs; no live workload or automatic G1 upgrade."""

# Standard
import copy
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median
import time
from typing import Any, Callable

# Local
from .configuration import validate_configuration
from .first_output_timing import validate_first_output
from .ingest import IngestError
from .nfs_client import replay_client_execution
from .nfs_ingest import build_nfs_document
from .nfs_qualification import contained, read_json


class NfsTimingError(ValueError):
    """A planned comparison is missing or contradicts retained originals."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(value: Any) -> str:
    return sha256(_canonical(value)).hexdigest()


def _keys(value: Any, names: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != names:
        raise NfsTimingError("unexpected or missing " + label + " fields")


def validate_timing_plan(plan: Any) -> dict[str, Any]:
    """Validate the bounded, serial paired schedule declared before execution.

    Args:
        plan: Parsed plan containing ordered pair IDs and common warmup policy.

    Returns:
        The unchanged plan. It declares policy, not successful execution.

    Raises:
        NfsTimingError: Unsupported schedule, clock, IDs or warmup policy.
    """
    _keys(
        plan,
        {
            "nfs_timing_plan_version",
            "created_ns",
            "clock",
            "clock_domain",
            "pair_ids",
            "order",
            "context_tokens",
            "warmup",
            "timing_scope",
        },
        "plan",
    )
    if (
        plan["nfs_timing_plan_version"] != "0.1.0-experimental"
        or plan["clock"] != "CLOCK_MONOTONIC"
        or plan["timing_scope"] != "application_observed_first_output"
        or type(plan["created_ns"]) is not int
        or plan["created_ns"] < 0
        or type(plan["context_tokens"]) is not int
        or plan["context_tokens"] != 33
        or plan["order"] != ["baseline", "nfs"]
    ):
        raise NfsTimingError("unsupported serial timing plan")
    _keys(plan["clock_domain"], {"boot_id", "time_namespace"}, "clock domain")
    for key, pattern in (
        ("boot_id", r"[0-9a-f-]{36}"),
        ("time_namespace", r"time:\[[0-9]+\]"),
    ):
        if not isinstance(plan["clock_domain"][key], str) or not re.fullmatch(
            pattern, plan["clock_domain"][key]
        ):
            raise NfsTimingError("invalid plan clock domain")
    ids = plan["pair_ids"]
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 64
        or any(
            not isinstance(x, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", x)
            for x in ids
        )
        or len(set(ids)) != len(ids)
    ):
        raise NfsTimingError("pair IDs must be unique bounded path components")
    warmup = plan["warmup"]
    _keys(warmup, {"count", "prompt_token_ids"}, "warmup")
    tokens = warmup["prompt_token_ids"]
    if (
        type(warmup["count"]) is not int
        or not 1 <= warmup["count"] <= 16
        or not isinstance(tokens, list)
        or len(tokens) != 31
        or any(type(x) is not int or x < 0 for x in tokens)
    ):
        raise NfsTimingError(
            "requires 1-16 common 31-token warmups below the 32-token chunk"
        )
    return plan


def write_timing_plan(
    output: Path,
    pair_ids: list[str],
    clock_domain: dict[str, str],
    warmup_prompt_token_ids: list[int],
    *,
    warmup_count: int = 1,
) -> dict[str, Any]:
    """Exclusively write a fixed tiny-reference schedule before launching children.

    Args:
        output: New JSON path outside the measured filesystem.
        pair_ids: Ordered attempt IDs; every planned attempt must be retained.
        clock_domain: Actual boot ID and time namespace shared by the children.
        warmup_prompt_token_ids: Common 31-token prompt, disjoint from measured prefix.
        warmup_count: Fixed common count, between one and sixteen.

    Returns:
        Validated plan. No serving process, mount or GPU is accessed.

    Raises:
        NfsTimingError: Unsupported policy.
        OSError: Output exists or cannot be created.
    """
    plan = validate_timing_plan(
        {
            "nfs_timing_plan_version": "0.1.0-experimental",
            "created_ns": time.monotonic_ns(),
            "clock": "CLOCK_MONOTONIC",
            "clock_domain": clock_domain,
            "pair_ids": pair_ids,
            "order": ["baseline", "nfs"],
            "context_tokens": 33,
            "warmup": {
                "count": warmup_count,
                "prompt_token_ids": warmup_prompt_token_ids,
            },
            "timing_scope": "application_observed_first_output",
        }
    )
    with output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(plan, indent=2) + "\n")
    return plan


def _directory(root: Path, name: str) -> Path:
    path = root / name
    # Refuse aliases before resolving, so a dangling alias is an error rather
    # than a missing original that would be recorded as an incomplete attempt.
    if any(p.is_symlink() for p in [path, *path.parents] if p.is_relative_to(root)):
        raise NfsTimingError("pair directories must not be aliases")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root.resolve(strict=True)) or not resolved.is_dir():
        raise NfsTimingError("pair directory escapes campaign or is not a directory")
    return resolved


def _hidden_file(entry: Path) -> bool:
    """Return whether a campaign entry is a hidden regular file.

    Args:
        entry: One entry of the ``pairs`` directory.

    Returns:
        True for a regular, non-alias file whose name starts with ``.``, such
        as a desktop ``.DS_Store``. Planned pair IDs cannot start with ``.``,
        so such a file can never stand in for a pair.
    """
    return entry.name.startswith(".") and not entry.is_symlink() and entry.is_file()


def _arm(root: Path, plan: dict[str, Any], pair_id: str, mode: str) -> dict[str, Any]:
    client = _directory(root, "client")
    replay = replay_client_execution(
        root if (root / "process-manifest.json").exists() else client
    )
    if (
        replay["measurement_evidence"]["status"] != "available"
        or replay["mode"] != mode
    ):
        raise NfsTimingError("completed arm measurement unavailable or wrong mode")
    name = (
        "workload-manifest.json"
        if (client / "workload-manifest.json").exists()
        else "client-manifest.json"
    )
    manifest = read_json(client, name)
    refs = {x["path"]: x["sha256"] for x in manifest["artifacts"]}
    required = [
        "g2-plan.json",
        "g2-pair.json",
        "first-output-timing.json",
        "first_output_timing.py.source",
        "retrieve.json",
        "frozen.json",
        "device.json",
        "stack.json",
        "pre-request.gpu.json",
        "after-request.gpu.json",
        "actual-runtime.json",
    ]
    if mode == "nfs":
        required.append("store.json")
    required += [f"warmup-{i:04d}.json" for i in range(plan["warmup"]["count"])]
    for path in required:
        if (
            path not in refs
            or sha256(contained(client, path).read_bytes()).hexdigest() != refs[path]
        ):
            raise NfsTimingError("timing original missing from client seal: " + path)
    if read_json(client, "g2-plan.json") != plan or read_json(
        client, "g2-pair.json"
    ) != {"pair_id": pair_id}:
        raise NfsTimingError("plan/pair differs from captured child originals")
    frozen = read_json(client, "frozen.json")
    profile = {
        k: frozen[k]
        for k in (
            "model_files",
            "requested_engine",
            "runtime",
            "sampling",
            "source_sha256",
            "copy_source_sha256",
        )
    }
    profile["stack"] = read_json(client, "stack.json")
    profile["device"] = read_json(client, "device.json")
    return {
        "profile": profile,
        "clock_domain": {k: frozen[k] for k in ("boot_id", "time_namespace")},
        "helper_sha256": refs["first_output_timing.py.source"],
        "timing": read_json(client, "first-output-timing.json"),
        "warmups": [
            read_json(client, f"warmup-{i:04d}.json")
            for i in range(plan["warmup"]["count"])
        ],
        "request": read_json(client, "retrieve.json"),
        "original_sha256": refs,
        "stack_health": replay["stack_health"],
        "prime": read_json(client, "store.json") if mode == "nfs" else None,
        "process_binding": {
            "pid": frozen["pid"],
            "before": read_json(client, "pre-request.gpu.json"),
            "after": read_json(client, "after-request.gpu.json"),
            "runtime": read_json(client, "actual-runtime.json"),
        },
    }


def build_nfs_timing_document(
    run_dir: Path, configuration: dict[str, Any], run_id: str
) -> dict[str, Any]:
    """Normalize a complete retained campaign without a workload or legacy upgrade.

    Args:
        run_dir: Extracted root with plan.json and pairs/<id>/{baseline,candidate}.
        configuration: Exact first-pair 0.4.0 NFS configuration. Later pairs may
            change only their fresh tier_path, not model/device/build/policy.
        run_id: Nonempty normalized document identifier.

    Returns:
        Explicit 0.5.0 evidence with all planned attempts, including missing ones.
        Captures without the declared plan and common warmups cannot be promoted.
        Hidden regular files directly under ``pairs`` (such as ``.DS_Store``)
        are ignored.

    Raises:
        NfsTimingError: Contradictory or malformed originals, including an
            unplanned entry under ``pairs`` or an alias (even a dangling one)
            in place of a pair or arm directory.
        IngestError: Nested G1/configuration originals cannot be reconciled.
        OSError: The root or plan is unavailable.
    """
    validate_configuration(configuration, evidence_version="0.4.0")
    root = run_dir.resolve(strict=True)
    plan = validate_timing_plan(read_json(root, "plan.json"))
    rows = []
    expected = copy.deepcopy(configuration)
    expected["arms"][0]["tier_path"] = None
    pairs_root = _directory(root, "pairs")
    entries = {x.name for x in pairs_root.iterdir() if not _hidden_file(x)}
    if entries - set(plan["pair_ids"]):
        raise NfsTimingError("unplanned pair directory")
    for pair_id in plan["pair_ids"]:
        try:
            pair = _directory(root, "pairs/" + pair_id)
            baseline = _arm(_directory(pair, "baseline"), plan, pair_id, "baseline")
            nfs = _arm(_directory(pair, "candidate"), plan, pair_id, "nfs")
            cfg = read_json(pair, "candidate/client/serving/configuration.json")
            if pair_id == plan["pair_ids"][0] and cfg != configuration:
                raise IngestError("first paired configuration differs from caller")
            validate_configuration(cfg, evidence_version="0.4.0")
            common = copy.deepcopy(cfg)
            common["arms"][0]["tier_path"] = None
            if common != expected:
                raise NfsTimingError(
                    "pair configuration changed beyond fresh tier_path"
                )
            baseline_client = pair / "baseline/client"
            copied_client = pair / "candidate/client/baseline"
            for entry in read_json(
                baseline_client,
                "workload-manifest.json"
                if (baseline_client / "workload-manifest.json").exists()
                else "client-manifest.json",
            )["artifacts"]:
                name = entry["path"]
                if (
                    contained(baseline_client, name).read_bytes()
                    != contained(copied_client, name).read_bytes()
                ):
                    raise NfsTimingError(
                        "candidate's baseline copy differs from this paired baseline"
                    )
            g1 = build_nfs_document(pair, cfg, run_id + ":" + pair_id)
            rows.append(
                {
                    "pair_id": pair_id,
                    "status": "complete",
                    "baseline": baseline,
                    "nfs": nfs,
                    "gate1_evidence": g1,
                }
            )
        except FileNotFoundError:
            # Every planned attempt remains in the denominator. Contradictions
            # and permission failures are errors, never converted to missing.
            rows.append(
                {
                    "pair_id": pair_id,
                    "status": "incomplete",
                    "reason": "required_original_unavailable",
                }
            )
    if not isinstance(run_id, str) or not run_id.strip():
        raise NfsTimingError("run ID must be nonempty")
    document = {
        "schema_version": "0.5.0",
        "run_id": run_id,
        "plan": plan,
        "plan_sha256": _digest(plan),
        "pairs": rows,
    }
    # Validate semantic bindings before an adapter can emit normalized evidence.
    # Local import avoids coupling the raw timing helper to the report module.
    from .report import assess_evidence

    assess_evidence(document)
    return document


def validate_timing_arm(
    arm: dict[str, Any], plan: dict[str, Any], *, baseline: bool,
    request_id: str = "retrieve-1",
) -> dict[str, Any]:
    """Validate a normalized serial arm against the shared first-output policy.

    Args:
        arm: Retained profile, request, timing, warmups and original references.
        plan: Valid common timing plan.
        baseline: Require cache-off timings and no prime when True.
        request_id: Exact observer ID; existing paired callers keep retrieve-1.

    Returns:
        Validated timing with derived durations. No serving verdict is granted.

    Raises:
        NfsTimingError: Contradictory profile, timing, warmup or source bindings.
        ValueError: Malformed first-output observation.
    """
    _keys(
        arm,
        {
            "profile",
            "clock_domain",
            "helper_sha256",
            "timing",
            "warmups",
            "request",
            "original_sha256",
            "stack_health",
            "process_binding",
            "prime",
        },
        "arm",
    )
    if arm["clock_domain"] != plan["clock_domain"]:
        raise NfsTimingError("arm clock domain mismatch")
    helper = arm["helper_sha256"]
    if not isinstance(helper, str) or not re.fullmatch(r"[0-9a-f]{64}", helper):
        raise NfsTimingError("invalid helper hash")
    refs = arm["original_sha256"]
    if (
        not isinstance(refs, dict)
        or not refs
        or any(
            not isinstance(k, str)
            or not isinstance(v, str)
            or not re.fullmatch(r"[0-9a-f]{64}", v)
            for k, v in refs.items()
        )
        or refs.get("first_output_timing.py.source") != helper
    ):
        raise NfsTimingError("incomplete timing original hash references")
    required = {
        "g2-plan.json",
        "g2-pair.json",
        "first-output-timing.json",
        "retrieve.json",
        "frozen.json",
        "device.json",
        "stack.json",
        "pre-request.gpu.json",
        "after-request.gpu.json",
        "actual-runtime.json",
    }
    required |= {f"warmup-{i:04d}.json" for i in range(plan["warmup"]["count"])}
    if not required <= set(refs):
        raise NfsTimingError("required timing originals not referenced")
    profile = arm["profile"]
    _keys(
        profile,
        {
            "model_files",
            "requested_engine",
            "runtime",
            "sampling",
            "source_sha256",
            "copy_source_sha256",
            "stack",
            "device",
        },
        "profile",
    )
    _canonical(profile)  # Reject nonfinite or non-JSON nested profile values.
    for source, key in (
        ("reference_client.py.source", "source_sha256"),
        ("reference_copy.py.source", "copy_source_sha256"),
    ):
        if refs.get(source) != profile[key]:
            raise NfsTimingError("profile source differs from sealed original")
    model_files = profile["model_files"]
    if (
        not isinstance(model_files, dict)
        or not model_files
        or "config.json" not in model_files
        or not any(name.endswith(".safetensors") for name in model_files)
    ):
        raise NfsTimingError("missing model file identities")
    for item in model_files.values():
        _keys(item, {"bytes", "sha256"}, "model file")
        if (
            type(item["bytes"]) is not int
            or item["bytes"] <= 0
            or not isinstance(item["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
        ):
            raise NfsTimingError("invalid model file identity")
    if model_files["config.json"]["sha256"] != refs.get("model-config.json"):
        raise NfsTimingError("model configuration differs from its sealed original")
    versions, stack = profile["runtime"], profile["stack"]
    _keys(versions, {"vllm", "lmcache", "torch"}, "package versions")
    _keys(stack, set(versions), "package sources")
    for package, version in versions.items():
        if (
            not isinstance(version, str)
            or not version
            or stack[package]
            != {"version": version, "sha256": refs.get(package + "-init.source")}
            or refs.get(package + "-init.source") is None
        ):
            raise NfsTimingError("package source/version identity mismatch")
    engine = profile["requested_engine"]
    if (
        not isinstance(engine, dict)
        or engine.get("enable_prefix_caching") is not False
        or engine.get("tensor_parallel_size") != 1
        or engine.get("block_size") != 16
        or engine.get("kv_cache_dtype") != "auto"
        or engine.get("dtype") != "bfloat16"
        or "kv_transfer_config" in engine
    ):
        raise NfsTimingError("unsupported common engine configuration")
    sampling = profile["sampling"]
    if (
        not isinstance(sampling, dict)
        or sampling.get("max_tokens") != 2
        or sampling.get("ignore_eos") is not True
    ):
        raise NfsTimingError("unsupported comparison sampling")
    request = arm["request"]
    if not isinstance(request, dict) or not isinstance(request.get("input"), dict):
        raise NfsTimingError("missing actual request")
    tokens = request["input"].get("prompt_token_ids")
    if (
        not isinstance(tokens, list)
        or len(tokens) != plan["context_tokens"]
        or any(type(x) is not int or x < 0 for x in tokens)
    ):
        raise NfsTimingError("request context contradicts plan")
    if baseline and request.get("cached_tokens") != 0:
        raise NfsTimingError("recompute baseline reports cached tokens")
    raw = validate_first_output(arm["timing"])
    if raw["status"] != "observed":
        raise NfsTimingError("first output unavailable")
    if (
        raw["producer_sha256"] != helper
        or raw["input_sha256"] != _digest(request["input"])
        or [raw["submitted_ns"], raw["completed_ns"]] != request.get("interval_ns")
        or raw["events"][-1]["token_ids"] != request.get("output_token_ids")
        or raw["request_id"] != request_id
        or raw["max_tokens"] != sampling["max_tokens"]
    ):
        raise NfsTimingError("timing source/input/interval/output binding mismatch")
    warmups = arm["warmups"]
    if not isinstance(warmups, list) or len(warmups) != plan["warmup"]["count"]:
        raise NfsTimingError("warmup count mismatch")
    if plan["warmup"]["prompt_token_ids"][0] == tokens[0]:
        raise NfsTimingError("warmup must have a disjoint measured prefix")
    prior = plan["created_ns"]
    for i, warm in enumerate(warmups):
        w = validate_first_output(warm)
        if (
            w["status"] != "observed"
            or w["producer_sha256"] != helper
            or w["input_sha256"]
            != _digest({"prompt_token_ids": plan["warmup"]["prompt_token_ids"]})
            or w["request_id"] != f"warmup-{i:04d}"
            or w["max_tokens"] != raw["max_tokens"]
            or w["submitted_ns"] <= prior
            or w["completed_ns"] >= raw["submitted_ns"]
        ):
            raise NfsTimingError("warmup identity/source/clock/order mismatch")
        prior = w["completed_ns"]
    prime = arm["prime"]
    if baseline:
        if prime is not None:
            raise NfsTimingError("baseline must not contain an NFS prime")
    else:
        if not isinstance(prime, dict) or "store.json" not in refs:
            raise NfsTimingError("NFS prime original missing")
        bounds = prime.get("interval_ns")
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or any(type(x) is not int for x in bounds)
            or not prior < bounds[0] < bounds[1] < raw["submitted_ns"]
            or not isinstance(prime.get("input"), dict)
            or prime["input"].get("prompt_token_ids") != tokens[:-1] + [51]
        ):
            raise NfsTimingError(
                "NFS prime must follow common warmup, outside timed retrieval"
            )
    return raw


def assess_nfs_timing(
    payload: dict[str, Any], assess_gate1: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """Judge all planned pairs; faster, equal and slower valid measurements pass G2.

    Args:
        payload: Normalized explicit 0.5.0 campaign.
        assess_gate1: Existing 0.4.0 evaluator, invoked for every complete pair.

    Returns:
        G1/G2 statuses, a directional finding and all attempt outcomes. Overall
        remains PARTIAL after a valid comparison; G3-5 and claims remain withheld.
        Stack health never substitutes for request validity.

    Raises:
        NfsTimingError: Malformed evidence or contradictory pairing/timing bindings.
        ValueError: Nested Gate 1 evidence is malformed.
    """
    _keys(
        payload,
        {"schema_version", "run_id", "plan", "plan_sha256", "pairs"},
        "0.5.0 evidence",
    )
    if (
        payload["schema_version"] != "0.5.0"
        or not isinstance(payload["run_id"], str)
        or not payload["run_id"].strip()
    ):
        raise NfsTimingError("unsupported timing evidence identity")
    plan = validate_timing_plan(payload["plan"])
    if payload["plan_sha256"] != _digest(plan):
        raise NfsTimingError("timing plan hash mismatch")
    rows = payload["pairs"]
    if (
        not isinstance(rows, list)
        or any(not isinstance(row, dict) for row in rows)
        or [row.get("pair_id") for row in rows] != plan["pair_ids"]
    ):
        raise NfsTimingError(
            "planned attempts missing, duplicated, reordered or unplanned"
        )
    outcomes, baseline_times, nfs_times = [], [], []
    common_profile = None
    common_configuration = None
    previous_end = plan["created_ns"]
    statuses = []
    for row in rows:
        if row.get("status") == "incomplete":
            _keys(row, {"pair_id", "status", "reason"}, "incomplete pair")
            if not isinstance(row["reason"], str) or not row["reason"].strip():
                raise NfsTimingError("incomplete attempt requires reason")
            statuses.append("UNPROVEN")
            outcomes.append(
                {
                    "pair_id": row["pair_id"],
                    "status": "UNPROVEN",
                    "reason": row["reason"],
                }
            )
            continue
        _keys(
            row,
            {"pair_id", "status", "baseline", "nfs", "gate1_evidence"},
            "complete pair",
        )
        if (
            row["status"] != "complete"
            or not isinstance(row["gate1_evidence"], dict)
            or row["gate1_evidence"].get("schema_version") != "0.4.0"
        ):
            raise NfsTimingError(
                "complete pair requires independent 0.4.0 Gate 1 evidence"
            )
        base = validate_timing_arm(row["baseline"], plan, baseline=True)
        nfs = validate_timing_arm(row["nfs"], plan, baseline=False)
        if (
            row["baseline"]["profile"] != row["nfs"]["profile"]
            or row["baseline"]["helper_sha256"] != row["nfs"]["helper_sha256"]
            or (
                common_profile is not None
                and common_profile != row["baseline"]["profile"]
            )
        ):
            raise NfsTimingError("model/build/device/sampling/source profile mismatch")
        common_profile = row["baseline"]["profile"]
        if (
            row["baseline"]["request"]["input"] != row["nfs"]["request"]["input"]
            or base["events"][-1]["token_ids"] != nfs["events"][-1]["token_ids"]
        ):
            raise NfsTimingError("paired input/output mismatch")
        if any(
            a["events"][-1]["token_ids"] != b["events"][-1]["token_ids"]
            for a, b in zip(
                row["baseline"]["warmups"], row["nfs"]["warmups"], strict=True
            )
        ):
            raise NfsTimingError("paired warmup output mismatch")
        if (
            row["baseline"]["warmups"][0]["submitted_ns"] <= previous_end
            or row["nfs"]["warmups"][0]["submitted_ns"] <= base["completed_ns"]
        ):
            raise NfsTimingError("pair schedule order or overlap mismatch")
        previous_end = nfs["completed_ns"]
        g1 = assess_gate1(row["gate1_evidence"])
        requests = row["gate1_evidence"]["evidence"]["attribution"].get("requests", [])
        if len(requests) != 1 or requests[0]["id"] != nfs["request_id"]:
            raise NfsTimingError("timing does not name the same G1 request")
        measurement = requests[0]["nfs_measurement"]
        interval = measurement["interval_ns"]
        if (
            not isinstance(interval, list)
            or len(interval) != 4
            or not interval[1]
            <= nfs["submitted_ns"]
            < nfs["completed_ns"]
            <= interval[2]
        ):
            raise NfsTimingError("timing interval differs from G1 request interval")
        # A standalone valid G1 from another model, runtime or target is not a
        # substitute for this pair's frozen identity and sealed request originals.
        configurations = row["gate1_evidence"]["configurations"]
        if len(configurations) != 1:
            raise NfsTimingError("paired reference requires one G1 configuration")
        cfg = configurations[0]["parameters"]
        if (
            len(cfg["arms"]) != 1
            or cfg["arms"][0]["attribution_provider"] != "nfs_mountstats"
            or cfg["measurement"]
            != {
                "contexts": [plan["context_tokens"]],
                "concurrency": [1],
                "samples": 1,
                "warmup": 0,
            }
            or cfg["cache"]["upper_tier_capacity_bytes"] != 0
        ):
            raise NfsTimingError("G1 checkpoint contradicts serial reference scope")
        profile = row["nfs"]["profile"]
        comparable = copy.deepcopy(cfg)
        comparable["arms"][0]["tier_path"] = None
        if common_configuration is not None and common_configuration != comparable:
            raise NfsTimingError("paired configurations changed beyond the fresh path")
        common_configuration = comparable
        if cfg["model"]["root"] != profile["requested_engine"].get("model"):
            raise NfsTimingError("G1 model differs from timing profile")
        for role in ("baseline", "nfs"):
            arm = row[role]
            device = arm["profile"]["device"]
            if (
                not isinstance(device, dict)
                or device.get("exit_code") != 0
                or not isinstance(device.get("stdout"), str)
            ):
                raise NfsTimingError("device inventory failed")
            device_rows = [
                line.split(",")
                for line in device.get("stdout", "").splitlines()
                if line.strip()
            ]
            selected = [
                d
                for d in device_rows
                if len(d) >= 3 and d[0].strip() == str(cfg["runtime"]["gpu_index"])
            ]
            if (
                len(selected) != 1
                or selected[0][2].strip() != cfg["runtime"]["device_id"]
            ):
                raise NfsTimingError(
                    "configured accelerator differs from actual inventory"
                )
            binding = arm["process_binding"]
            _keys(binding, {"pid", "before", "after", "runtime"}, "process binding")
            if type(binding["pid"]) is not int or binding["pid"] <= 0:
                raise NfsTimingError("invalid measured process PID")
            for epoch in ("before", "after"):
                observed = binding[epoch]
                if (
                    not isinstance(observed, dict)
                    or observed.get("exit_code") != 0
                    or not isinstance(observed.get("stdout"), str)
                ):
                    raise NfsTimingError("GPU process inventory unavailable")
                entries = [
                    line.split(",")
                    for line in observed.get("stdout", "").splitlines()
                    if line.strip()
                ]
                matches = [
                    d
                    for d in entries
                    if len(d) == 2 and d[0].strip() == str(binding["pid"])
                ]
                if len(matches) != 1 or matches[0][1].strip() != selected[0][1].strip():
                    raise NfsTimingError(
                        "baseline/NFS process used another accelerator"
                    )
            actual = binding["runtime"]
            if (
                not isinstance(actual, dict)
                or actual.get("prefix_cache_enabled") is not False
                or actual.get("tensor_parallel_size") != 1
                or actual.get("block_size") != 16
                or actual.get("kv_cache_dtype") != "auto"
                or actual.get("kv_connector")
                != (None if role == "baseline" else "LMCacheConnectorV1Dynamic")
                or (role == "baseline" and actual.get("lmcache") is not None)
            ):
                raise NfsTimingError("actual timing runtime/cache mode mismatch")
            if role == "nfs":
                cache, arm_config = actual.get("lmcache"), cfg["arms"][0]
                if (
                    not isinstance(cache, dict)
                    or cache.get("chunk_size") != cfg["kv_geometry"]["chunk_tokens"]
                    or cache.get("local_cpu") is not False
                    or cache.get("use_layerwise") is not False
                    or cache.get("save_unfull_chunk") is not False
                    or cache.get("enable_scheduler_bypass_lookup") is not False
                    or cache.get("store_location") != "LocalDiskBackend"
                    or cache.get("retrieve_locations") != ["LocalDiskBackend"]
                    or type(cache.get("use_odirect")) is not bool
                    or cache["use_odirect"]
                    != (arm_config["tier_identity"]["io_mode"] == "direct")
                    or cache.get("local_disk") != arm_config["tier_path"]
                ):
                    raise NfsTimingError("NFS runtime/cache differs from G1 checkpoint")
        hashes = {
            entry["sha256"]
            for entry in row["gate1_evidence"]["provenance"]["artifacts"]
        }
        if (
            not (
                set(row["nfs"]["original_sha256"].values())
                | set(row["baseline"]["original_sha256"].values())
            )
            <= hashes
        ):
            raise NfsTimingError(
                "timing originals are absent from paired G1 provenance"
            )
        status = g1["gates"][0]["status"]
        statuses.append(status)
        outcomes.append(
            {
                "pair_id": row["pair_id"],
                "status": status,
                "reason": g1["gates"][0]["reason"],
            }
        )
        baseline_times.append(base["ttft_ns"])
        nfs_times.append(nfs["ttft_ns"])
    rank = {"INVALID": 0, "FAIL": 1, "UNPROVEN": 2, "SKIP_UNSUPPORTED": 2, "PASS": 3}
    worst = min(statuses, key=lambda x: rank[x])
    valid = worst == "PASS"
    g1_status = worst if worst != "SKIP_UNSUPPORTED" else "UNPROVEN"
    g2_status = "PASS" if valid else "UNPROVEN"
    finding = "not established"
    if valid:
        b, n = median(baseline_times), median(nfs_times)
        finding = (
            "retrieval faster"
            if n < b
            else "retrieval slower"
            if n > b
            else "equal observed medians"
        )
    names = [
        "Serving Tier Verification",
        "Single-hit retrieval break-even",
        "Admission cost",
        "Capacity justification",
        "Operating envelope",
    ]
    gates = [
        {
            "id": 1,
            "name": names[0],
            "status": g1_status,
            "reason": (
                f"{sum(x == 'PASS' for x in statuses)}/{len(rows)} "
                "planned NFS requests verified"
            ),
            "result": "",
        },
        {
            "id": 2,
            "name": names[1],
            "status": g2_status,
            "reason": "all planned paired first-output measurements valid"
            if valid
            else "complete matched timing and G1 required for every planned attempt",
            "result": finding,
        },
    ]
    gates += [
        {
            "id": i,
            "name": names[i - 1],
            "status": "SKIP_UNSUPPORTED",
            "reason": "not measured by the NFS G1+G2 checkpoint",
            "result": "",
        }
        for i in range(3, 6)
    ]
    return {
        "assessment_version": "0.9.0",
        "run_id": payload["run_id"],
        "overall": "PARTIAL" if valid else g1_status,
        "performance_claims": "suppressed",
        "gates": gates,
        "validated_envelope": {"max_concurrency": None},
        "nfs_pairs": outcomes,
        "timing_scope": plan["timing_scope"],
        "comparison": {
            "planned_pairs": len(rows),
            "complete_pairs": len(baseline_times),
            "finding": finding,
            "crossover": "not established",
            "limitation": (
                "instrumented serial fixed-order tiny reference; "
                "no significance or general performance claim"
            ),
        },
    }

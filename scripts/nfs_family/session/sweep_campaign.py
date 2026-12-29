# SPDX-License-Identifier: Apache-2.0
"""Plan-driven group execution and independent raw operation replay."""

# Standard
from hashlib import sha256
import os
from pathlib import Path
from typing import Any, Callable

# First Party
from kvprobe.first_output_timing import capture_first_output, read_first_output
from kvprobe.nfs_sweep_capture import capture_sweep_operation, replay_sweep_operation
from kvprobe.nfs_sweep_plan import sweep_plan_sha256
from kvprobe.nfs_write_observation import capture_write_window, replay_write_window

# Local
from sweep_common import (
    campaign_groups,
    canonical,
    read_json,
    validate_bundle,
    write_json,
)
from sweep_io import replay_ready


def clock_domain() -> dict[str, str]:
    """Read actual Linux clock provenance without mounting or starting a model."""
    return {
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "time_namespace": os.readlink("/proc/self/ns/time"),
    }


def execute_group(
    bundle: dict[str, Any],
    group: dict[str, Any],
    root: Path,
    tier: Path,
    factory: Callable[..., Any],
) -> dict[str, Any]:
    """Run one fresh engine group and preserve all planned outcomes on failure.

    Args:
        bundle: Validated plan/family/input/launch snapshot.
        group: Exact group from campaign_groups, not a caller-defined schedule.
        root: New local artifact directory.
        tier: New empty directory below the configured NFS mount.
        factory: Actual TinySession constructor; CPU tests use a synthetic session.

    Returns:
        Workload checkpoint written before independent stack shutdown. Later
        operations remain not_started after any failure. No gate is assessed.

    Raises:
        OSError: Even the group checkpoint cannot be written.
        ValueError: Group is not in the retained plan.
    """
    validate_bundle(bundle)
    if group not in campaign_groups(bundle["plan"]):
        raise ValueError("unplanned engine group")
    if clock_domain() != bundle["plan"]["clock_domain"]:
        raise ValueError("group clock differs from the predeclared plan")
    root.mkdir()
    tier.mkdir()
    cfg, plan = bundle["launch"], bundle["plan"]
    state: dict[str, Any] = {
        "group_id": group["group_id"],
        "workload_status": "incomplete",
        "operations": [
            {"selection": row, "status": "not_started"} for row in group["operations"]
        ],
        "error": None,
        "serving_verification": "not_assessed",
    }
    session = None
    stage = "session-setup"
    try:
        session = factory(bundle, root, tier)
        write_json(
            root / "group-binding.json",
            {
                "group": group,
                "plan_sha256": sweep_plan_sha256(plan),
                "configuration_family_sha256": plan["configuration_family_sha256"],
            },
        )
        for index in range(cfg["warmup_count"]):
            observed, final = capture_first_output(
                session.engine,
                f"warmup-{index}",
                cfg["warmup_token_ids"],
                session.params,
                root / f"warmup-{index}.json",
                timeout_seconds=cfg["observation_seconds"],
                max_steps=cfg["max_steps"],
            )
            if observed["status"] != "observed" or final is None:
                raise ValueError("common warmup incomplete")
        store_outputs: dict[str, list[int]] = {}
        for index, row in enumerate(state["operations"]):
            selection = row["selection"]
            label = f"op-{index:04d}"
            stage = label
            row["status"] = "started"
            session.begin(label)
            kind = selection["kind"]
            if kind == "envelope_prime":
                # Priming is explicit in the campaign plan, not a fake envelope
                # operation accepted by the portable capture API.
                entry = selection["entry_id"]
                directory = root / label
                directory.mkdir()

                def prime(
                    entry: str = entry, directory: Path = directory, label: str = label
                ) -> None:
                    timing, final = capture_first_output(
                        session.engine,
                        "prime-" + entry,
                        bundle["inputs"][entry]["prompt_token_ids"],
                        session.params,
                        directory / "timing.json",
                        timeout_seconds=cfg["observation_seconds"],
                        max_steps=cfg["max_steps"],
                    )
                    if timing["status"] != "observed" or final is None:
                        raise ValueError("batch priming observation incomplete")
                    session.ready(label, cfg["ready_seconds"])

                ref = capture_write_window(directory, cfg["mountpoint"], "prime", prime)
                write_json(
                    directory / "prime.json",
                    {
                        "selection": selection,
                        "window": ref,
                        "plan_sha256": sweep_plan_sha256(plan),
                        "configuration_family_sha256": plan[
                            "configuration_family_sha256"
                        ],
                    },
                )
                timing = read_first_output(directory / "timing.json")
                if replay_write_window(directory, ref)["status"] != "observed":
                    raise ValueError("batch prime collection failed")
                replay_ready(root, label)
                store_outputs[entry] = timing["events"][-1]["token_ids"]
            else:
                if kind == "envelope":
                    session.clear_cpu(label)
                    batch = next(
                        b
                        for b in plan["envelope_batches"]
                        if b["batch_id"] == selection["batch_id"]
                    )
                    ids = [item["entry_id"] for item in batch["requests"]]
                else:
                    ids = [selection["entry_id"]]
                capture_sweep_operation(
                    root / label,
                    cfg["mountpoint"],
                    plan,
                    selection,
                    bundle["family"],
                    {key: bundle["inputs"][key] for key in ids},
                    session.engine,
                    session.params,
                    settle=(
                        lambda label=label: session.ready(label, cfg["ready_seconds"])
                    )
                    if kind == "capacity_store"
                    else None,
                    timeout_seconds=cfg["observation_seconds"],
                    max_steps=cfg["max_steps"],
                )
                observation = replay_sweep_operation(root / label)
                if observation["status"] != "observed":
                    raise ValueError("raw operation collection incomplete")
                if kind == "capacity_store":
                    replay_ready(root, label)
                for request in observation["timing"]["requests"]:
                    entry = request["entry_id"]
                    tokens = request["events"][-1]["token_ids"]
                    if kind == "capacity_store":
                        store_outputs[entry] = tokens
                    elif entry not in store_outputs or tokens != store_outputs[entry]:
                        raise ValueError(
                            "reuse output differs from its stored-entry output"
                        )
            session.after(label)
            row["status"] = "observed"
        state["workload_status"] = "observed"
    except Exception as exc:
        state["error"] = {
            "stage": stage,
            "type": type(exc).__name__,
            "message": str(exc),
        }
    # This checkpoint must survive a later teardown crash/timeout.
    write_json(root / "workload.json", state)
    lifecycle: dict[str, Any] = {"status": "not_started"}
    if session is not None:
        try:
            lifecycle = session.shutdown()
        except Exception as exc:
            lifecycle = {
                "status": "error",
                "error": type(exc).__name__ + ": " + str(exc),
            }
    write_json(root / "lifecycle.json", lifecycle)
    return state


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
        from tiny_session import check_runtime, runtime_signature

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

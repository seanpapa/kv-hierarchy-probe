# SPDX-License-Identifier: Apache-2.0
"""Prepare/nohup/group/replay wrapper; no automatic hardware run or gate."""

# Standard
import argparse
from hashlib import sha256
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable
import uuid

# Keep frozen sources unchanged even when the caller omits Python's -B flag.
sys.dont_write_bytecode = True

# First Party
from kvprobe.nfs_observation import parse_mountstats  # noqa: E402
from capacity import write_capacity_plan as write_sweep_plan  # noqa: E402

# Local
from reference_environment import reference_environment  # noqa: E402
from reference_shutdown import termination_observation  # noqa: E402
from sweep_campaign import clock_domain, execute_group, replay_group  # noqa: E402
from sweep_common import (  # noqa: E402
    campaign_groups,
    canonical,
    digest_file,
    model_inventory,
    read_json,
    validate_bundle,
    validate_launch,
    write_json,
)


def prepare(
    run: Path,
    launch: dict[str, Any],
    schedule: dict[str, Any],
    inputs: dict[str, Any],
    sdk: Path,
) -> dict[str, Any]:
    """Snapshot local sources/config and a host-clock plan; start no workload.

    Raises:
        ValueError: Source/model/launch/plan or local artifact placement is invalid.
        OSError: Exclusive snapshot cannot be created.
    """
    validate_launch(launch)
    if (
        not isinstance(schedule, dict)
        or set(schedule)
        != {
            "entry_ids",
            "upper_tier_capacity_bytes",
            "capacity_points",
            "envelope_batches",
        }
        or not isinstance(schedule["entry_ids"], list)
    ):
        raise ValueError("invalid explicit sweep schedule")
    if run.resolve().is_relative_to(Path(launch["mountpoint"]).resolve()):
        raise ValueError("campaign artifacts must be outside the measured mount")
    python = Path(launch["python"])
    # A normal venv interpreter is a symlink; retain its execution path.
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("configured Python is not executable")
    model_files = model_inventory(Path(launch["model"]))
    model_config = read_json(Path(launch["model"]) / "config.json")
    vocab = model_config.get("vocab_size")
    if type(vocab) is not int or vocab <= 0:
        raise ValueError("actual model vocabulary size unavailable")
    declared_tokens = launch["warmup_token_ids"] + [
        token for prompt in inputs.values() for token in prompt["prompt_token_ids"]
    ]
    if any(
        type(token) is not int or not 0 <= token < vocab for token in declared_tokens
    ):
        raise ValueError("declared prompt/warmup token is outside the model vocabulary")
    tools = Path(__file__).parent
    source_files = {p.relative_to(tools).as_posix(): p for p in tools.rglob("*.py")}
    source_files.update(
        {"kvprobe/" + p.name: p for p in (sdk / "kvprobe").glob("*.py")}
    )
    if not {"kvprobe/nfs_sweep_plan.py", "kvprobe/nfs_sweep_capture.py"} <= set(
        source_files
    ):
        raise ValueError("SDK snapshot lacks the required new raw APIs")
    source_hashes = {
        name: digest_file(path) for name, path in sorted(source_files.items())
    }
    family = {
        "launch": launch,
        "model_files": model_files,
        "producer_sources": source_hashes,
        "upper_tier_capacity_bytes": schedule["upper_tier_capacity_bytes"],
    }
    run.mkdir(mode=0o700)
    source = run / "source"
    if source.is_symlink() or any(p.is_symlink() for p in source.rglob("*")):
        raise ValueError("aliased source snapshot")
    source.mkdir()
    for name, path in source_files.items():
        target = source / name
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(path, target)
    entries = [
        {
            "entry_id": key,
            "prompt_sha256": sha256(canonical(inputs[key])).hexdigest(),
            "context_tokens": 33,
            "expected_kv_bytes": 8192,
        }
        for key in schedule["entry_ids"]
    ]
    plan = write_sweep_plan(
        run / "plan.json",
        {
            "clock_domain": clock_domain(),
            "configuration_family_sha256": sha256(canonical(family)).hexdigest(),
            "upper_tier_capacity_bytes": schedule["upper_tier_capacity_bytes"],
            "entries": entries,
            "capacity_points": schedule["capacity_points"],
            "envelope_batches": schedule["envelope_batches"],
        },
    )
    bundle = validate_bundle(
        {"plan": plan, "family": family, "inputs": inputs, "launch": launch}
    )
    write_json(run / "bundle.json", bundle)
    write_json(run / "source-inventory.json", source_hashes)
    return bundle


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


def ensure_gpu_idle(uuid: str) -> None:
    """Read the selected GPU identity/process list; never stop another workload."""
    identity = subprocess.run(
        ["nvidia-smi", "--id=" + uuid, "--query-gpu=uuid", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    if identity.stdout.strip() != uuid:
        raise ValueError("selected GPU UUID unavailable or ambiguous")
    apps = subprocess.run(
        [
            "nvidia-smi",
            "--id=" + uuid,
            "--query-compute-apps=pid",
            "--format=csv,noheader",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    if apps.stdout.strip():
        raise ValueError(
            "selected GPU has a live compute process; no cleanup attempted"
        )


def group_empty(pgid: int) -> bool:
    """Check only the group created by this wrapper; permission errors are not empty."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


def bounded(argv: list[str], log: Path, seconds: float, grace: int) -> dict[str, Any]:
    """Run one child session with a deadline and retain actual exit/kill outcomes.

    Raises:
        OSError: Child/log creation or owned process-group inspection fails.
    """
    timed_out = False
    with log.open("xb") as stream:
        child = subprocess.Popen(
            argv,
            stdout=stream,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            preexec_fn=os.setpgrp,
            env=reference_environment(os.environ),
        )

        def stopped_group() -> bool:
            child.poll()
            try:
                return group_empty(child.pid)
            except PermissionError as exc:
                # Darwin can return EPERM for an unreaped dead group leader.
                # Reap and retry; a genuine permission failure still propagates.
                try:
                    child.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    raise exc from None
                return group_empty(child.pid)

        try:
            write_json(
                log.with_name(log.name + ".process.json"),
                {
                    "pid": child.pid,
                    "process_group": child.pid,
                    "owner_uid": os.geteuid(),
                    "scope": "new child process group owned by this invocation",
                },
            )
            try:
                child.wait(timeout=seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
        finally:
            # Always recover only our own child session, including interruption.
            if not stopped_group():
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + grace
                while time.monotonic() < deadline and not stopped_group():
                    time.sleep(0.05)
                if not stopped_group():
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            child.wait(timeout=grace)
            empty = stopped_group()
    return {
        "pid": child.pid,
        "returncode": child.returncode,
        "timed_out": timed_out,
        "process_group_empty": empty,
    }


def execute_campaign(
    run: Path,
    runner: Callable[..., Any] = bounded,
    idle: Callable[[str], None] = ensure_gpu_idle,
) -> dict[str, Any]:
    """Run every group in plan order, preserving missing future groups on failure.

    Args:
        run: Prepared local snapshot root.
        runner: Bounded subprocess boundary; tests replace it with CPU-only actors.
        idle: Selected-GPU idle boundary; no automatic foreign-process cleanup.

    Returns:
        Workload availability and independent lifecycle facts; never Gate PASS.

    Raises:
        OSError: Completion cannot be saved.
    """
    bundle = validate_bundle(read_json(run / "bundle.json"))
    verify_source(run, bundle)
    cfg = bundle["launch"]
    groups = campaign_groups(bundle["plan"])
    state: dict[str, Any] = {
        "groups": [
            {"group_id": group["group_id"], "status": "not_started"} for group in groups
        ],
        "status": "incomplete",
        "error": None,
        "serving_verification": "not_assessed",
        "gate4": "not_assessed",
        "gate5": "not_assessed",
    }
    deadline = time.monotonic() + cfg["campaign_seconds"]
    cache = None
    signature = None
    try:
        if clock_domain() != bundle["plan"]["clock_domain"]:
            raise ValueError("campaign clock domain mismatch")
        parse_mountstats(Path("/proc/self/mountstats").read_text(), cfg["mountpoint"])
        cache = Path(tempfile.mkdtemp(prefix="kvprobe-sweep-", dir=cfg["mountpoint"]))
        write_json(run / "tier-root.json", {"path": str(cache), "retained": True})
        (run / "groups").mkdir()
        for index, (group, row) in enumerate(zip(groups, state["groups"], strict=True)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("campaign deadline exceeded before next group")
            idle(cfg["gpu_uuid"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("campaign deadline exceeded during readiness check")
            row["status"] = "started"
            row["lifecycle"] = {"process_group_empty": False}
            args = [
                cfg["python"],
                str(run / "source/run_sweep.py"),
                "group",
                "--run",
                str(run),
                "--index",
                str(index),
                "--tier",
                str(cache),
            ]
            row["lifecycle"] = runner(
                args,
                run / (group["group_id"] + ".log"),
                min(cfg["group_seconds"], remaining),
                cfg["kill_grace_seconds"],
            )
            try:
                shutdown_report = read_json(
                    run / "groups" / group["group_id"] / "lifecycle.json"
                )
                if not isinstance(shutdown_report, dict):
                    raise ValueError("shutdown report is not an object")
            except (OSError, ValueError) as exc:
                shutdown_report = {"status": "unavailable", "error": str(exc)}
            row["stack_termination"] = termination_observation(
                row["lifecycle"], shutdown_report
            )
            if row["lifecycle"]["process_group_empty"] is not True:
                raise ValueError("group writers remain; no later group or seal")
            idle(cfg["gpu_uuid"])
            replay = replay_group(bundle, group, run / "groups" / group["group_id"])
            row["replay"] = replay
            if replay["status"] != "observed":
                raise ValueError(
                    "group raw originals incomplete; later groups not launched"
                )
            if signature is not None and replay["runtime_signature"] != signature:
                raise ValueError("loaded runtime/source changed between groups")
            signature = replay["runtime_signature"]
            row["status"] = "observed"
            # A completed workload checkpoint is not erased by later teardown.
            # Before another group, selected-GPU idleness is checked again.
        state["status"] = "observed"
    except Exception as exc:
        state["error"] = type(exc).__name__ + ": " + str(exc)
    write_json(run / "completion.json", state)
    return state


def seal(run: Path) -> dict[str, Any]:
    """Seal stable local originals after child writers stop; never walk NFS cache.

    Raises:
        ValueError: Symlink or file mutation is observed; no sealed flag is emitted.
        OSError: Inventory/archive cannot be written.
    """
    completion = read_json(run / "completion.json")
    outer = read_json(run / "outer.json") if (run / "outer.json").exists() else None
    stopped = (
        outer is not None
        and outer.get("owned_processes_remaining") == []
        and outer.get("unresolved_process_groups") == []
    )
    if not stopped and any(
        not row.get("lifecycle", {}).get("process_group_empty", True)
        for row in completion["groups"]
    ):
        raise ValueError("writers not stopped; archive withheld")
    exclusions = {"controller.log", "seal.json"}
    files = []
    inventory = {}
    for path in sorted(run.rglob("*")):
        if path.is_symlink():
            raise ValueError("symlink in local artifact tree")
        if not path.is_file() or path.relative_to(run).as_posix() in exclusions:
            continue
        before = path.stat()
        digest = digest_file(path)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError("artifact changed while sealing")
        name = path.relative_to(run).as_posix()
        inventory[name] = digest
        files.append(path)
    archive = run.with_name(run.name + ".tar.gz")
    descriptor = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with (
        os.fdopen(descriptor, "wb") as stream,
        tarfile.open(fileobj=stream, mode="w:gz") as tar,
    ):
        for path in files:
            if digest_file(path) != inventory[path.relative_to(run).as_posix()]:
                raise ValueError("artifact changed before archive")
            tar.add(path, arcname=path.relative_to(run).as_posix(), recursive=False)
    # Re-read archive members, so a successful seal refers to the actual bundle.
    with tarfile.open(archive, "r:gz") as tar:
        actual = {
            member.name: sha256(tar.extractfile(member).read()).hexdigest()
            for member in tar.getmembers()
            if member.isfile()
        }
    if actual != inventory:
        raise ValueError("archive bytes differ from stable originals")
    result = {
        "status": "sealed",
        "inventory": inventory,
        "excluded": sorted(exclusions),
        "archive": str(archive),
        "sha256": digest_file(archive),
        "packing": {
            "implementation": "Python tarfile w:gz; no shell pack command",
            "source_sha256": digest_file(Path(__file__)),
            "invocation": sys.argv,
        },
        "serving_verification": "not_assessed",
    }
    write_json(run / "seal.json", result)
    return result


def owned_processes(nonce: str, minimum_ticks: int, uid: int) -> list[int]:
    """Find Linux descendants by unique inherited marker, UID and lifetime.

    Raises:
        OSError: A potentially owned process cannot be inspected; do not call
            unknown scope empty. Vanished processes are harmless races.
    """
    result = []
    marker = ("KVPROBE_SWEEP_NONCE=" + nonce).encode()
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            if path.stat().st_uid != uid:
                continue
            environment = (path / "environ").read_bytes().split(b"\0")
            if marker not in environment:
                continue
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[19]) >= minimum_ticks:
                result.append(int(path.name))
        except (FileNotFoundError, ProcessLookupError):
            # A vanished task or a task without a user mm (e.g. a kernel thread)
            # has no readable environment. Permission/other errors still abort.
            continue
    return sorted(result)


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


def signal_owned(pid: int, signum: int, nonce: str, ticks: int, uid: int) -> None:
    """Signal an owned Linux process through pidfd, never a reused numeric PID."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise ValueError("Linux pidfd recovery support is required")
    try:
        descriptor = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if pid in owned_processes(nonce, ticks, uid):
            try:
                signal.pidfd_send_signal(descriptor, signum)
            except ProcessLookupError:
                pass
    finally:
        os.close(descriptor)


def supervise(run: Path) -> dict[str, Any]:
    """Bound the whole worker, recover only owned children and then seal.

    Raises:
        OSError: Recovery scope or its originals cannot be retained.
    """
    bundle = validate_bundle(read_json(run / "bundle.json"))
    verify_source(run, bundle)
    cfg = bundle["launch"]
    nonce = read_json(run / "launch.json")["nonce"]
    uid = os.geteuid()
    minimum_ticks = int(
        Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    )
    with (run / "worker.log").open("xb") as stream:
        child = subprocess.Popen(
            [
                "/usr/bin/unshare", "--mount", "--propagation", "private",
                cfg["python"],
                str(run / "source/g4_common_quiet.py"),
                "mount-worker",
                "--run",
                str(run),
            ],
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=reference_environment({**os.environ, "KVPROBE_SWEEP_NONCE": nonce}),
        )
        timeout = False
        try:
            child.wait(timeout=cfg["campaign_seconds"] + cfg["recovery_seconds"])
        except subprocess.TimeoutExpired:
            timeout = True
        finally:
            deadline = time.monotonic() + cfg["recovery_seconds"]
            for signum in (signal.SIGTERM, signal.SIGKILL):
                members = owned_processes(nonce, minimum_ticks, uid)
                for pid in members:
                    signal_owned(pid, signum, nonce, minimum_ticks, uid)
                if signum == signal.SIGTERM:
                    until = min(deadline, time.monotonic() + cfg["kill_grace_seconds"])
                    while time.monotonic() < until:
                        child.poll()  # Reap our worker, including a zombie.
                        if not owned_processes(nonce, minimum_ticks, uid):
                            break
                        time.sleep(0.05)
            child.wait(timeout=cfg["kill_grace_seconds"])
            remaining = owned_processes(nonce, minimum_ticks, uid)
    unresolved = []
    for path in sorted(run.glob("*.process.json")):
        registry = read_json(path)
        try:
            empty = group_empty(registry["process_group"])
        except OSError:
            empty = False
        if not empty:
            unresolved.append(registry["process_group"])
    result = {
        "worker_pid": child.pid,
        "returncode": child.returncode,
        "timed_out": timeout,
        "ownership": "uid+unique_nonce+start_ticks",
        "owner_uid": uid,
        "minimum_start_ticks": minimum_ticks,
        "owned_processes_remaining": remaining,
        "unresolved_process_groups": unresolved,
        "serving_verification": "not_assessed",
    }
    write_json(run / "outer.json", result)
    if not (run / "completion.json").exists():
        write_json(
            run / "completion.json",
            {
                "status": "incomplete",
                "error": "worker completion missing",
                "groups": [
                    {"group_id": g["group_id"], "status": "unknown"}
                    for g in campaign_groups(bundle["plan"])
                ],
                "serving_verification": "not_assessed",
            },
        )
    if remaining or unresolved:
        result["seal"] = "withheld_writers_remain"
    else:
        try:
            seal(run)
            result["seal"] = "sealed"
        except Exception as exc:
            write_json(run / "seal-error.json", {"error": str(exc)})
            result["seal"] = "failed"
    return result


def main() -> int:
    """Dispatch explicit prepare/launch/worker/group/replay; help runs no workload."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare_parser = sub.add_parser("prepare")
    for name in ("run", "launch", "schedule", "inputs", "sdk"):
        prepare_parser.add_argument("--" + name, type=Path, required=True)
    for name in ("launch", "supervise", "worker", "group", "replay"):
        command = sub.add_parser(name)
        command.add_argument("--run", type=Path, required=True)
        if name == "group":
            command.add_argument("--index", type=int, required=True)
            command.add_argument("--tier", type=Path, required=True)
    args = parser.parse_args()
    try:
        run = args.run.absolute()
        if args.command == "prepare":
            prepare(
                run,
                read_json(args.launch),
                read_json(args.schedule),
                read_json(args.inputs),
                args.sdk,
            )
            print("PREPARED; no workload started: " + str(run))
            return 0
        bundle = validate_bundle(read_json(run / "bundle.json"))
        verify_source(run, bundle)
        if args.command == "launch":
            with (run / "launch.json").open("xb") as reserve:
                # The reserved launch original makes accidental double launch fail.
                reserve.write(
                    canonical({"launcher_pid": os.getpid(), "nonce": uuid.uuid4().hex})
                )
            with (run / "controller.log").open("xb") as stream:
                child = subprocess.Popen(
                    [
                        bundle["launch"]["python"],
                        str(run / "source/run_sweep.py"),
                        "supervise",
                        "--run",
                        str(run),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=reference_environment(os.environ),
                )
            print(f"RUN={run}\nPID={child.pid}\nNOHUP_STARTED; no Gate PASS")
            return 0
        if args.command == "group":
            from g4_session import CapacitySession as TinySession

            groups = campaign_groups(bundle["plan"])
            if not 0 <= args.index < len(groups):
                raise ValueError("unknown group index")
            group = groups[args.index]
            result = execute_group(
                bundle,
                group,
                run / "groups" / group["group_id"],
                args.tier / group["group_id"],
                TinySession,
            )
            return 0 if result["workload_status"] == "observed" else 2
        if args.command == "supervise":

            def interrupted_supervisor(signum: int, frame: Any) -> None:
                raise InterruptedError(
                    "supervisor interrupted by signal " + str(signum)
                )

            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, interrupted_supervisor)
            result = supervise(run)
            print(canonical(result).decode())
            return 1 if result["seal"] == "sealed" else 2
        if args.command == "worker":

            def interrupted(signum: int, frame: Any) -> None:
                raise InterruptedError("worker interrupted by signal " + str(signum))

            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, interrupted)
            result = execute_campaign(run)
            return 1 if result["status"] == "observed" else 2
        result = replay_campaign(run)
        print(canonical(result).decode())
        return 1 if result["status"] == "observed" else 2
    except Exception as exc:
        print("SWEEP_ERROR: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

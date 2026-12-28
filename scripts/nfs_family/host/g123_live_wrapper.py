# SPDX-License-Identifier: Apache-2.0
"""Bounded root wrapper for one CPU-on G1, G2 or G3 role campaign.

One invocation runs exactly one Gate in its own processes and tier:

``run`` (root)
    -> bounded ``recompute`` child (cache-disabled, separate process)
    -> bounded ``mount-worker`` child in a private mount namespace
         -> new private NFS/RDMA mount, direct-I/O preflight (G5 helper)
         -> bounded ``serving`` child: fresh tier, CPU-on session, attempts
    (order of the two children follows the role plan's ``process_order``)
    -> seal campaign, observed Gate session record, offline assessment, pack.

The NFS export, model, interpreter and GPU come from operator-supplied
``ready/launch.json`` and ``ready/settings.json``; nothing host-specific is in
this file. Collection status and API shutdown status are recorded separately
from the Gate decision.
"""

# Standard
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import json
import os
import signal
import subprocess
import sys
import tarfile
import time

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# Third Party
from g5_hooks import scan_mount_processes, stat_identity  # noqa: E402
from g5_live_run import recorded_sweep_io  # noqa: E402
from g5_live_wrapper import mounted_preflight, with_quiet_delay  # noqa: E402
from g123_hooks import (  # noqa: E402
    RecomputeRoleHooks,
    RoleRecorder,
    ServingRoleHooks,
    gpu_snapshot,
)
from kvprobe import nfs_sweep_capture  # noqa: E402
from kvprobe.nfs_envelope_producer import check_seal, seal_campaign  # noqa: E402
from kvprobe.nfs_role_plan import role_plan_sha256, validate_role_plan  # noqa: E402
from kvprobe.nfs_role_producer import run_role_process  # noqa: E402
from kvprobe.nfs_role_qualification import assess_role_campaign  # noqa: E402
from sweep_campaign import clock_domain  # noqa: E402
from sweep_common import model_inventory, read_json, write_json  # noqa: E402
from operator_mount import mount_options  # noqa: E402
import run_sweep  # noqa: E402
import tiny_session  # noqa: E402

SETTINGS_FIELDS = {"server", "quiet_min_ns", "gate"}


def digest_file(path: Path) -> str:
    """SHA-256 of one file."""
    return sha256(path.read_bytes()).hexdigest()


def load_ready(ready: Path) -> dict[str, Any]:
    """Load and cross-check the prepared run; refuse any drift before launch.

    Args:
        ready: Prepared directory (``g123_prepare.py``).

    Returns:
        ``contract``, ``plan``, ``bundle``, ``settings``, ``inputs``.

    Raises:
        ValueError: Settings fields, Gate, quiet duration or plan/contract
            bindings differ from the frozen family.
    """
    campaign = ready / "campaign"
    contract = read_json(campaign / "family-contract.json")
    plan = read_json(campaign / "role-plan.json")
    validate_role_plan(plan, contract)
    settings = read_json(ready / "settings.json")
    if set(settings) != SETTINGS_FIELDS:
        raise ValueError("settings must have exactly: server, quiet_min_ns, gate")
    if settings["gate"] != plan["gate"]:
        raise ValueError("settings Gate differs from the role plan")
    if settings["quiet_min_ns"] != contract["common"]["measurement"]["quiet_min_ns"]:
        raise ValueError("quiet duration differs from the family contract")
    if plan["provenance"] != "controlled_capture":
        raise ValueError("a live run needs a controlled_capture role plan")
    return {
        "contract": contract,
        "plan": plan,
        "bundle": read_json(campaign / "bundle.json"),
        "settings": settings,
        "inputs": read_json(campaign / "inputs.json"),
    }


def gate_session_record(
    ready: Path, gate_row: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build the observed ``nfs_gate_session_version`` record for this Gate.

    Args:
        ready: Finished run directory.
        gate_row: The matching execution-plan row; when absent the labels are
            the ready directory's name and the plan digest is recomputed.

    Returns:
        Record whose process and tier fields come only from files written by
        the children and by ``run_sweep.bounded``; anything not written stays
        null and is reported by ``verify_gate_separation``.
    """
    campaign = ready / "campaign"
    outer = ready / "outer"
    contract = read_json(campaign / "family-contract.json")
    plan = read_json(campaign / "role-plan.json")

    def observed(kind: str) -> dict[str, Any] | None:
        proc_path = campaign / ("process-" + kind + ".json")
        life_path = outer / (kind + "-lifecycle.json")
        if not proc_path.is_file() or not life_path.is_file():
            return None
        proc, life = read_json(proc_path), read_json(life_path)
        row = {
            "pid": proc["pid"],
            "start_ticks": proc["start_ticks"],
            "started_ns": proc["started_ns"],
            "ended_ns": proc["ended_ns"],
            "returncode": life.get("returncode"),
            "timed_out": life.get("timed_out"),
            "process_group_empty": life.get("process_group_empty"),
        }
        if kind == "recompute":
            row["cache_disabled"] = proc["cache_disabled"]
        return row

    tier_path = outer / "tier.json"
    tier = read_json(tier_path) if tier_path.is_file() else None
    logs = [campaign / ("run-log-" + k + ".json") for k in ("recompute", "serving")]
    if all(p.is_file() for p in logs):
        errors = [
            e for p in logs for a in read_json(p)["attempts"] for e in a["errors"]
        ]
        collection = "observed" if not errors else "stage_errors"
    else:
        collection = "incomplete"
    shutdown_path = outer / "serving-shutdown.json"
    api = read_json(shutdown_path).get("status") if shutdown_path.is_file() else None
    label = ready.name
    return {
        "nfs_gate_session_version": "0.1.0-experimental",
        "gate": plan["gate"],
        "session_label": gate_row["session_label"] if gate_row else label,
        "tier_label": gate_row["tier_label"] if gate_row else "tier-" + label,
        "plan_sha256": gate_row["plan_sha256"]
        if gate_row
        else role_plan_sha256(plan, contract),
        "serving": observed("serving"),
        "recompute": observed("recompute"),
        "tier": tier,
        "collection_status": collection,
        "api_shutdown_status": api,
    }


def recompute(ready: Path) -> int:
    """Separate cache-disabled process: warmup and every recompute attempt."""
    state = load_ready(ready)
    cfg = state["bundle"]["launch"]
    if model_inventory(Path(cfg["model"])) != state["bundle"]["family"]["model_files"]:
        raise ValueError("model originals changed")
    os.environ["CUDA_VISIBLE_DEVICES"] = cfg["gpu_uuid"]
    # Third Party
    from vllm import LLM, SamplingParams
    from vllm.sampling_params import RequestOutputKind

    llm = LLM(
        model=cfg["model"],
        skip_tokenizer_init=True,
        trust_remote_code=False,
        dtype="bfloat16",
        kv_cache_dtype="auto",
        block_size=16,
        max_model_len=128,
        max_num_seqs=1,
        enforce_eager=True,
        enable_prefix_caching=False,
        gpu_memory_utilization=cfg["gpu_memory_utilization"],
        tensor_parallel_size=1,
        seed=0,
        kv_transfer_config=None,
    )
    engine = llm.llm_engine
    params = SamplingParams(
        temperature=0.0,
        max_tokens=state["contract"]["common"]["sampling"]["max_tokens"],
        ignore_eos=True,
        detokenize=False,
        seed=0,
        output_kind=RequestOutputKind.CUMULATIVE,
    )
    runner = run_gpu_query(cfg)
    hooks = RecomputeRoleHooks(engine, lambda: gpu_snapshot(runner, cfg["gpu_uuid"]))
    try:
        run_role_process(
            ready / "campaign",
            "recompute",
            state["inputs"],
            cfg["warmup_token_ids"],
            engine,
            params,
            hooks,
            timeout_seconds=cfg["observation_seconds"],
            max_steps=cfg["max_steps"],
        )
    finally:
        error = None
        try:
            engine.engine_core.shutdown()
        except BaseException as exc:
            error = type(exc).__name__ + ": " + str(exc)
        write_json(ready / "outer/recompute-shutdown.json", {"error": error})
    return 0


def run_gpu_query(cfg: dict[str, Any]) -> Any:
    """Return a runner that executes the GPU inventory command."""

    def run(argv: list[str]) -> str:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20)
        done.check_returncode()
        return done.stdout

    return run


def write_workload_checkpoint(session_root: Path, campaign: Path) -> dict[str, Any]:
    """Write ``session/workload.json`` before the reference API cleanup.

    The shutdown reference refuses to run without this checkpoint. It records
    producer stage completion only; it is not a serving or Gate result.

    Args:
        session_root: The session directory (``campaign/session``).
        campaign: Campaign directory holding ``run-log-serving.json``.

    Returns:
        The checkpoint written.
    """
    log_path = campaign / "run-log-serving.json"
    if log_path.is_file():
        log = read_json(log_path)
        errors = [e for a in log.get("attempts", []) for e in a.get("errors", [])]
        status = "observed" if log.get("attempts") and not errors else "stage_errors"
        digest = digest_file(log_path)
    else:
        status, digest = "incomplete", None
    checkpoint = {
        "producer_run_log_sha256": digest,
        "workload_status": status,
        "scope": "G1-G3 serving producer stage completion, not serving qualification",
        "serving_verification": "not_assessed",
    }
    write_json(session_root / "workload.json", checkpoint)
    return checkpoint


def shutdown_with_records(
    session_root: Path,
    campaign: Path,
    outer: Path,
    cleanup: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Checkpoint, run the API cleanup, and always write its outcome.

    Args:
        session_root: ``campaign/session``.
        campaign: Campaign directory.
        outer: ``ready/outer``; receives ``serving-shutdown.json``.
        cleanup: The reference cleanup call (``TinySession.shutdown``).

    Returns:
        The cleanup result.

    Raises:
        Exception: Whatever the cleanup raised, after the record is written.

    Notes:
        ``serving-shutdown.json`` always has a ``status``: the cleanup's own
        status, ``error`` when it raised, or ``not_reported`` when it returned
        none. This is the API shutdown status, kept apart from the
        collection status in ``workload.json``.
    """
    checkpoint = write_workload_checkpoint(session_root, campaign)
    record: dict[str, Any] = {
        "checkpoint_status": checkpoint["workload_status"],
        "status": None,
        "error": None,
        "result": None,
        "started_ns": time.monotonic_ns(),
        "ended_ns": None,
    }
    try:
        result = cleanup()
        record["result"] = result
        status = result.get("status") if isinstance(result, dict) else None
        record["status"] = (
            status if isinstance(status, str) and status else ("not_reported")
        )
        return result
    except BaseException as exc:
        record["status"] = "error"
        record["error"] = type(exc).__name__ + ": " + str(exc)
        raise
    finally:
        record["ended_ns"] = time.monotonic_ns()
        write_json(outer / "serving-shutdown.json", record)


class RoleSession(tiny_session.TinySession):
    """Tiny session that checkpoints and records the API cleanup outcome."""

    def shutdown(self) -> dict[str, Any]:
        """Checkpoint, call the unchanged cleanup, record its outcome."""
        return shutdown_with_records(
            self.root,
            self.root.parent,
            self.root.parent.parent / "outer",
            super().shutdown,
        )


def serving(ready: Path) -> int:
    """CPU-on session in the private mount namespace on a fresh tier."""
    state = load_ready(ready)
    bundle, settings = state["bundle"], state["settings"]
    if (
        os.readlink("/proc/self/ns/mnt")
        == read_json(ready / "runtime.json")["outer_mount_namespace"]
    ):
        raise ValueError("serving process is not in the private namespace")
    mount = Path(bundle["launch"]["mountpoint"])
    if not os.path.ismount(mount):
        raise ValueError("private tier mount is absent")
    tier = mount / ("g123-tier-" + ready.name)
    tier.mkdir()
    observed = tier.stat()
    write_json(
        ready / "outer/tier.json",
        {
            "device": observed.st_dev,
            "inode": observed.st_ino,
            "entries_at_start": len(os.listdir(tier)),
        },
    )
    if observed.st_dev == (ready / "campaign").stat().st_dev:
        raise ValueError("originals and tier must be on different filesystems")
    owner = stat_identity((Path("/proc") / str(os.getppid()) / "stat").read_text())
    nfs_sweep_capture.capture_write_window = with_quiet_delay(
        nfs_sweep_capture.capture_write_window, settings["quiet_min_ns"] / 1e9
    )
    recorder = RoleRecorder(tier)
    original = tiny_session.SweepIO
    tiny_session.SweepIO = recorded_sweep_io(original, recorder)
    try:
        session_root = ready / "campaign/session"
        session_root.mkdir()
        session = RoleSession(bundle, session_root, tier)
    finally:
        tiny_session.SweepIO = original
    cfg = bundle["launch"]
    runner = run_gpu_query(cfg)
    device = tier.stat().st_dev
    hooks = ServingRoleHooks(
        session,
        recorder,
        lambda attempt_id: scan_mount_processes(device),
        lambda: dict(owner),
        lambda: gpu_snapshot(runner, cfg["gpu_uuid"]),
        ready_seconds=cfg["ready_seconds"],
    )
    try:
        run_role_process(
            ready / "campaign",
            "serving",
            state["inputs"],
            cfg["warmup_token_ids"],
            session.engine,
            session.params,
            hooks,
            mountpoint=str(mount),
            family=bundle["family"],
            timeout_seconds=cfg["observation_seconds"],
            max_steps=cfg["max_steps"],
        )
    finally:
        session.shutdown()
    return 0


def mount_worker(ready: Path) -> int:
    """Mount privately, preflight, run the bounded serving child, unmount."""
    state = load_ready(ready)
    cfg = state["bundle"]["launch"]
    if (
        os.readlink("/proc/self/ns/mnt")
        == read_json(ready / "runtime.json")["outer_mount_namespace"]
    ):
        raise ValueError("mount worker is not in a private namespace")
    mount = Path(cfg["mountpoint"])
    mount.mkdir()
    argv = [
        "/usr/bin/timeout",
        "--signal=TERM",
        "--kill-after=5s",
        "45s",
        "/usr/bin/mount",
        "-t",
        "nfs",
        "-o",
        mount_options(ready),
        state["settings"]["server"],
        str(mount),
    ]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=55)
        write_json(
            ready / "outer/mount.json",
            {"returncode": done.returncode, "stderr": done.stderr},
        )
        done.check_returncode()
        mounted_preflight(ready, mount)
        life = run_sweep.bounded(
            [
                cfg["python"],
                "-B",
                str(ROOT / "g123_live_wrapper.py"),
                "serving",
                "--ready",
                str(ready),
            ],
            ready / "outer/serving.log",
            state["plan"]["budget"]["serving_seconds"],
            cfg["kill_grace_seconds"],
        )
        write_json(ready / "outer/serving-lifecycle.json", life)
        if not child_ok(life):
            raise ValueError("serving child failed or timed out")
    finally:
        if os.path.ismount(mount):
            args = [
                "/usr/bin/timeout",
                "--signal=TERM",
                "--kill-after=5s",
                "15s",
                "/usr/bin/umount",
                str(mount),
            ]
            done = subprocess.run(args, capture_output=True, text=True, timeout=25)
            write_json(
                ready / "outer/unmount.json",
                {"returncode": done.returncode, "stderr": done.stderr},
            )
            done.check_returncode()
    return 0


def child_ok(life: Any) -> bool:
    """A bounded child ended normally: exit 0, no timeout, empty process group."""
    return (
        isinstance(life, dict)
        and life.get("returncode") == 0
        and life.get("timed_out") is False
        and life.get("process_group_empty") is True
    )


def execution_status(ready: Path) -> dict[str, Any]:
    """Summarize whether every process of this run ended normally.

    Args:
        ready: Run directory.

    Returns:
        ``status`` ``clean`` only when the recompute, mount-worker and serving
        children each exited 0 without timeout with an empty process group,
        the unmount exited 0 and the API shutdown record exists; otherwise
        ``not_clean`` with every reason. Independent of the Gate decision.
    """
    outer = ready / "outer"
    reasons = []
    children = {}
    for name in ("recompute", "mount-worker", "serving"):
        path = outer / (name + "-lifecycle.json")
        life = read_json(path) if path.is_file() else None
        children[name] = life
        if life is None:
            reasons.append(name + "_lifecycle_missing")
        elif not child_ok(life):
            reasons.append(name + "_not_normal_exit")
    unmount = outer / "unmount.json"
    if not unmount.is_file() or read_json(unmount).get("returncode") != 0:
        reasons.append("unmount_not_observed_ok")
    shutdown = outer / "serving-shutdown.json"
    api = read_json(shutdown).get("status") if shutdown.is_file() else None
    if api is None:
        reasons.append("api_shutdown_record_missing")
    return {
        "status": "not_clean" if reasons else "clean",
        "reasons": reasons,
        "children": children,
        "api_shutdown_status": api,
    }


def exit_code(decision: str | None, execution: dict[str, Any]) -> int:
    """0 PASS and clean; 1 FAIL/UNPROVEN and clean; 2 otherwise.

    A measured decision with a failed or timed-out process is exit 2, so exit
    0 always means decision PASS and a normal end of every process. The
    decision itself stays unchanged in ``role-report.json``.
    """
    if execution["status"] != "clean" or decision is None:
        return 2
    return 0 if decision == "PASS" else 1


def run(ready: Path) -> int:
    """Root coordinator for one Gate.

    Returns:
        0 for decision PASS with every process ending normally, 1 for
        FAIL/UNPROVEN with every process ending normally, 2 otherwise
        (error, or any child failed/timed out, unmount failed, or no API
        shutdown record). ``execution-status.json`` records the reasons.
    """
    if os.geteuid() != 0:
        raise PermissionError("root coordinator required")
    state = load_ready(ready)
    cfg = state["bundle"]["launch"]
    if clock_domain() != read_json(ready / "campaign/sweep-plan.json")["clock_domain"]:
        raise ValueError("prepared clock domain changed")
    write_json(
        ready / "runtime.json",
        {
            "outer_mount_namespace": os.readlink("/proc/self/ns/mnt"),
            "started_ns": time.monotonic_ns(),
        },
    )
    (ready / "outer").mkdir(exist_ok=True)
    budget = state["plan"]["budget"]
    children = {
        "recompute": (
            [
                cfg["python"],
                "-B",
                str(ROOT / "g123_live_wrapper.py"),
                "recompute",
                "--ready",
                str(ready),
            ],
            budget["recompute_seconds"],
            "recompute",
        ),
        "serving": (
            [
                "/usr/bin/unshare",
                "--mount",
                "--propagation",
                "private",
                cfg["python"],
                "-B",
                str(ROOT / "g123_live_wrapper.py"),
                "mount-worker",
                "--ready",
                str(ready),
            ],
            budget["serving_seconds"] + 90,
            "mount-worker",
        ),
    }
    decision = None
    try:
        for kind in state["plan"]["process_order"]:
            run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
            argv, seconds, log = children[kind]
            life = run_sweep.bounded(
                argv,
                ready / "outer" / (log + ".log"),
                seconds,
                cfg["kill_grace_seconds"],
            )
            write_json(ready / "outer" / (log + "-lifecycle.json"), life)
            if life["timed_out"] or not life["process_group_empty"]:
                raise ValueError(kind + " child did not stop; seal withheld")
        run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
        campaign = ready / "campaign"
        seal_campaign(campaign)
        digest = digest_file(campaign / "seal.json")
        write_json(ready / "seal-digest.json", {"sha256": digest})
        check_seal(campaign, digest)
        write_json(ready / "gate-session.json", gate_session_record(ready))
        report = assess_role_campaign(campaign, digest)
        write_json(ready / "role-report.json", report)
        decision = report["decision"]
    finally:
        execution = execution_status(ready)
        code = exit_code(decision, execution)
        write_json(
            ready / "execution-status.json",
            {
                "decision": decision,
                "execution": execution,
                "coordinator_exit_code": code,
                "meaning": "exit 0 only for decision PASS with every process ending "
                "normally; execution status never changes the decision",
            },
        )
        pack(ready)
    return code


def pack(ready: Path) -> None:
    """Archive stopped local originals (never the NFS tier) and verify it."""
    files = [
        p
        for d in ("campaign", "outer")
        for p in sorted((ready / d).rglob("*"))
        if p.is_file() and not p.is_symlink()
    ]
    files += [
        ready / n
        for n in (
            "settings.json",
            "runtime.json",
            "seal-digest.json",
            "gate-session.json",
            "role-report.json",
            "execution-status.json",
        )
        if (ready / n).is_file()
    ]
    hashes = {p.relative_to(ready).as_posix(): digest_file(p) for p in files}
    archive = ready / "g123-result-bundle.tar.gz"
    with archive.open("xb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for path in files:
            tar.add(path, arcname=path.relative_to(ready).as_posix(), recursive=False)
    write_json(
        ready / "retrieval.json",
        {
            "sha256": digest_file(archive),
            "inventory": hashes,
            "packing_source_sha256": digest_file(Path(__file__)),
        },
    )


def main() -> int:
    """Dispatch one explicit action; import alone performs no workload."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["run", "recompute", "mount-worker", "serving", "session-record"],
    )
    parser.add_argument("--ready", type=Path, required=True)
    args = parser.parse_args()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda n, f: (_ for _ in ()).throw(InterruptedError(n)))
        if args.command == "session-record":
            print(json.dumps(gate_session_record(args.ready.resolve(strict=True))))
            return 0
        return {
            "run": run,
            "recompute": recompute,
            "mount-worker": mount_worker,
            "serving": serving,
        }[args.command](args.ready.resolve(strict=True))
    except Exception as exc:
        print(
            json.dumps(
                {
                    "error": type(exc).__name__ + ": " + str(exc),
                    "decision": "not_assessed",
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

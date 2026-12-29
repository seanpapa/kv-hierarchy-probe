# SPDX-License-Identifier: Apache-2.0
"""Bounded host launcher for the approved c1/c2 controlled G5 run.

Uses the existing G4 bounded process-group recovery. Only the fresh private
mount is unmounted; foreign processes and existing cache trees are untouched.
"""

# Standard
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import json
import mmap
import os
import signal
import subprocess
import sys
import tarfile
import time

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# First Party
from kvprobe import nfs_sweep_capture  # noqa: E402
from kvprobe.first_output_timing import capture_first_output  # noqa: E402
from kvprobe.nfs_envelope_producer import (  # noqa: E402
    assess_sealed_campaign,
    check_seal,
    seal_campaign,
)

# Local
from g5_baseline import record_baselines  # noqa: E402
from g5_hooks import TinySessionHooks, scan_mount_processes, stat_identity  # noqa: E402
import g5_live_run  # noqa: E402
from operator_mount import mount_options  # noqa: E402
import run_sweep  # noqa: E402
from sweep_campaign import clock_domain  # noqa: E402
from sweep_common import (  # noqa: E402
    digest_file,
    model_inventory,
    read_json,
    validate_bundle,
    write_json,
)
from sweep_io import replay_ready  # noqa: E402
import tiny_session  # noqa: E402


def with_quiet_delay(capture: Callable[..., Any], seconds: float) -> Callable[..., Any]:
    """Wrap only quiet-window actions with a real predeclared sleep.

    Args:
        capture: Unchanged raw counter-window collector.
        seconds: Positive approved quiet duration in seconds.
    Returns:
        Collector with identical arguments and real counter/time originals.
    Raises:
        ValueError: The duration is not positive.
    """
    if seconds <= 0:
        raise ValueError("quiet duration must be positive")

    def wrapped(root: Path, mount: str, label: str, action: Callable[[], None]) -> Any:
        def delayed() -> None:
            action()
            time.sleep(seconds)

        return capture(
            root,
            mount,
            label,
            delayed if label in {"quiet-before", "quiet-after"} else action,
        )

    return wrapped


class LiveHooks(TinySessionHooks):
    """Connect real store labels and reuse an already completed priming write."""

    def prime(self, batch_id: str, requests: list[dict[str, str]]) -> None:
        """Prime new entries; bind reused entries to their retained store receipt.

        Args:
            batch_id: Frozen batch ID.
            requests: Distinct-entry planned members.
        Raises:
            ValueError: Prior store evidence/path is missing or a new prime fails.
        """
        for request in requests:
            entry = request["entry_id"]
            prior = self.recorder.stored.get(entry, [])
            label = "prime-" + batch_id + "-" + entry
            if prior:
                if len(prior) != 1 or not Path(prior[0]).is_file():
                    raise ValueError("previous priming file missing or ambiguous")
                receipt = replay_ready(self.session.root, "prime-c1-" + entry)
                self.paths[request["request_id"]] = prior[0]
                write_json(
                    self.session.root / (label + "-reuse.json"),
                    {
                        "entry_id": entry,
                        "path": prior[0],
                        "basis": "previous_completed_store_in_this_session",
                        "receipt_sha256": digest_file(
                            self.session.root / (receipt["phase"] + "-ready.json")
                        ),
                    },
                )
            else:
                self.session.begin(label)
                super().prime(batch_id, [request])
                replay_ready(self.session.root, label)
                self.session.after(label)

    def open_ledger(self, batch_id: str, requests: list[dict[str, str]]) -> Any:
        """Set the real batch I/O label before opening the M1 ledger.

        Args:
            batch_id: Frozen batch ID.
            requests: Planned request/entry bindings.
        Returns:
            Original producer ledger; no completion is invented.
        """
        self.session.begin("batch-" + batch_id)
        return super().open_ledger(batch_id, requests)


class LiveSession(tiny_session.TinySession):
    """Retain the existing producer checkpoint before reference API cleanup."""

    def shutdown(self) -> dict[str, Any]:
        """Write actual collection state, then call the unchanged cleanup API.

        Returns:
            Independent cleanup observations from the existing reference.
        Raises:
            OSError: The exclusive workload checkpoint cannot be written.
        Notes:
            The checkpoint is not a Gate verdict. Missing run logs or stage
            errors remain incomplete, while resource cleanup is still attempted.
        """
        path = self.root.parent / "run-log.json"
        log = read_json(path) if path.is_file() else None
        observed = (
            isinstance(log, dict)
            and bool(log.get("batches"))
            and all(row.get("errors") == [] for row in log["batches"])
        )
        write_json(
            self.root / "workload.json",
            {
                "producer_run_log_sha256": digest_file(path)
                if path.is_file()
                else None,
                "workload_status": "observed" if observed else "incomplete",
                "scope": "G5 producer stage completion, not serving qualification",
                "serving_verification": "not_assessed",
            },
        )
        return super().shutdown()


def baseline(ready: Path) -> int:
    """Write M3 directly in an independent cache-disabled process.

    Args:
        ready: Source-bound prepared run directory.
    Returns:
        Zero after receipts and independent API shutdown observations are written.
    Raises:
        ValueError: Model or actual engine settings disagree.
    """
    bundle = read_json(ready / "campaign/bundle.json")
    cfg = bundle["launch"]
    if model_inventory(Path(cfg["model"])) != bundle["family"]["model_files"]:
        raise ValueError("model originals changed")
    os.environ["CUDA_VISIBLE_DEVICES"] = cfg["gpu_uuid"]
    from vllm import LLM, SamplingParams
    from vllm.sampling_params import RequestOutputKind

    work = ready / "campaign/recompute"
    work.mkdir()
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
    try:
        actual = engine.vllm_config
        runtime = {
            "prefix_caching": actual.cache_config.enable_prefix_caching,
            "kv_transfer_config": repr(actual.kv_transfer_config),
            "engine_core_client": type(engine.engine_core).__name__,
        }
        disabled = (
            actual.cache_config.enable_prefix_caching is False
            and actual.kv_transfer_config is None
        )
        write_json(
            work / "runtime.json",
            {
                **runtime,
                "cache_disabled": disabled,
                "process": stat_identity(Path("/proc/self/stat").read_text()),
            },
        )
        if not disabled or runtime["engine_core_client"] != "InprocClient":
            raise ValueError(
                "independent recompute configuration is not cache-disabled"
            )
        params = SamplingParams(
            temperature=0.0,
            max_tokens=2,
            ignore_eos=True,
            detokenize=False,
            seed=0,
            output_kind=RequestOutputKind.CUMULATIVE,
        )
        for i in range(cfg["warmup_count"]):
            timing, final = capture_first_output(
                engine,
                "baseline-warmup-" + str(i),
                cfg["warmup_token_ids"],
                params,
                work / ("warmup-" + str(i) + ".json"),
                timeout_seconds=cfg["observation_seconds"],
                max_steps=cfg["max_steps"],
            )
            if timing["status"] != "observed" or final is None:
                raise ValueError("baseline warmup incomplete")
        record_baselines(
            engine,
            params,
            bundle["inputs"],
            disabled,
            work,
            ready / "campaign/sources/m3.json",
        )
    finally:
        error = None
        try:
            engine.engine_core.shutdown()
        except BaseException as exc:
            error = type(exc).__name__ + ": " + str(exc)
        write_json(work / "shutdown.json", {"error": error})
    return 0


def tier_path(ready: Path, mount: Path) -> Path:
    """Name a run-specific tier on the shared export, independent of mount ID.

    Args:
        ready: Fresh prepared directory, whose name identifies this attempt.
        mount: Private mount of the persistent NFS export.
    Returns:
        Child path unique to this prepared attempt; existing data is not removed.
    """
    return mount / ("g5-tier-" + ready.name)


def serving(ready: Path) -> int:
    """Run the live session only inside the new private NFS mount namespace.

    Args:
        ready: Prepared local run directory.
    Returns:
        Zero after the producer and independent API lifecycle record complete.
    Raises:
        ValueError: Parent namespace or source-bound clock is unchanged/invalid.
    """
    bundle = read_json(ready / "campaign/bundle.json")
    settings = read_json(ready / "settings.json")
    if (
        os.readlink("/proc/self/ns/mnt")
        == read_json(ready / "runtime.json")["outer_mount_namespace"]
    ):
        raise ValueError("serving process is not in the private namespace")
    mount = Path(bundle["launch"]["mountpoint"])
    if not os.path.ismount(mount):
        raise ValueError("private tier mount is absent")
    tier = tier_path(ready, mount)
    tier.mkdir()
    if tier.stat().st_dev == (ready / "campaign").stat().st_dev:
        raise ValueError("originals and tier must be on different filesystems")
    # Root scans /proc in the serving namespace. Caller identity comes from proc.
    parent = os.getppid()
    owner = stat_identity((Path("/proc") / str(parent) / "stat").read_text())
    g5_live_run.TinySessionHooks = LiveHooks
    nfs_sweep_capture.capture_write_window = with_quiet_delay(
        nfs_sweep_capture.capture_write_window, settings["quiet_min_ns"] / 1e9
    )
    result = g5_live_run.run_first_controlled(
        bundle,
        ready / "campaign",
        tier,
        settings["quiet_min_ns"],
        lambda: dict(owner),
        session_factory=LiveSession,
        sweep_io_module=tiny_session,
        provenance="controlled_capture",
    )
    write_json(ready / "outer/serving-result.json", result)
    return 0


def mounted_preflight(ready: Path, mount: Path) -> None:
    """Record a fresh 8-KiB direct-I/O probe and root scope before the model.

    Args:
        ready: Local evidence directory.
        mount: New private NFS/RDMA mount.
    Raises:
        ValueError: Direct I/O, filesystem separation or scope checks fail.
        OSError: A probe or proc observation cannot complete.
    """
    if mount.stat().st_dev == ready.stat().st_dev:
        raise ValueError("local evidence and tier share a filesystem")
    probe = mount / ("g5-preflight-" + ready.name + "-8192.bin")
    with mmap.mmap(-1, 8192) as buffer:
        buffer[:] = bytes([0x35]) * 8192
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_DIRECT, 0o600)
        try:
            written = os.writev(fd, [buffer])
            os.fsync(fd)
        finally:
            os.close(fd)
        buffer[:] = bytes(8192)
        fd = os.open(probe, os.O_RDONLY | os.O_DIRECT)
        try:
            read = os.readv(fd, [buffer])
        finally:
            os.close(fd)
        correct = buffer[:] == bytes([0x35]) * 8192
    probe.unlink()
    frame = scan_mount_processes(mount.stat().st_dev)
    raw = Path("/proc/self/mountstats").read_text()
    (ready / "outer/preflight-mountstats.txt").write_text(raw)
    write_json(
        ready / "outer/mounted-preflight.json",
        {
            "direct_write_bytes": written,
            "direct_read_bytes": read,
            "payload_matches": correct,
            "scope": frame,
            "no_gate_credit": True,
        },
    )
    if written != 8192 or read != 8192 or not correct:
        raise ValueError("direct-I/O probe failed")
    if frame["collection_errors"] or frame["processes"]:
        raise ValueError("pre-model mount scope is incomplete or occupied")


def mount_worker(ready: Path) -> int:
    """Mount, run a bounded serving child, then unmount in a finally block.

    Args:
        ready: Prepared directory outside the measured NFS filesystem.
    Returns:
        Zero only for a stopped successful child and a successful unmount.
    Raises:
        ValueError: Namespace or child lifetime is invalid.
        subprocess.SubprocessError: A mount operation fails.
    """
    cfg = read_json(ready / "campaign/bundle.json")["launch"]
    settings = read_json(ready / "settings.json")
    mount = Path(cfg["mountpoint"])
    if (
        os.readlink("/proc/self/ns/mnt")
        == read_json(ready / "runtime.json")["outer_mount_namespace"]
    ):
        raise ValueError("mount worker is not in a private namespace")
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
        settings["server"],
        str(mount),
    ]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=55)
        write_json(
            ready / "outer/mount.json",
            {
                "command": argv,
                "returncode": p.returncode,
                "stdout": p.stdout,
                "stderr": p.stderr,
            },
        )
        p.check_returncode()
        mounted_preflight(ready, mount)
        (ready / "outer/mountinfo.txt").write_text(
            Path("/proc/self/mountinfo").read_text()
        )
        p2 = run_sweep.bounded(
            [
                cfg["python"],
                "-B",
                str(ROOT / "g5_live_wrapper.py"),
                "serving",
                "--ready",
                str(ready),
            ],
            ready / "outer/serving.log",
            cfg["group_seconds"],
            cfg["kill_grace_seconds"],
        )
        write_json(ready / "outer/serving-lifecycle.json", p2)
        if p2["timed_out"] or not p2["process_group_empty"] or p2["returncode"] != 0:
            raise ValueError("serving child failed or did not stop")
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
            p3 = subprocess.run(args, capture_output=True, text=True, timeout=25)
            write_json(
                ready / "outer/unmount.json",
                {
                    "command": args,
                    "returncode": p3.returncode,
                    "stdout": p3.stdout,
                    "stderr": p3.stderr,
                },
            )
            p3.check_returncode()
    return 0


def pack(ready: Path) -> None:
    """Retain explicit stopped local files and verify the archive inventory.

    Args:
        ready: Finished run; excludes NFS mount and the active launch log.
    Raises:
        ValueError: An alias, changed original or archive mismatch is found.
    """
    for receipt in (ready / "outer").glob("*.process.json"):
        pgid = read_json(receipt)["process_group"]
        if not run_sweep.group_empty(pgid):
            raise ValueError("owned writer still active; packing withheld")
    files = []
    for directory in ("campaign", "outer", "review"):
        for path in (ready / directory).rglob("*"):
            if path.is_symlink():
                raise ValueError("aliased result original")
            if path.is_file():
                files.append(path)
    files += [
        ready / n
        for n in (
            "settings.json",
            "preparation.json",
            "runtime.json",
            "g5-report.json",
            "seal-digest.json",
        )
        if (ready / n).is_file()
    ]
    hashes = {p.relative_to(ready).as_posix(): digest_file(p) for p in sorted(files)}
    archive = ready / "g5-result-bundle.tar.gz"
    with archive.open("xb") as stream, tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for path in sorted(files):
            tar.add(path, arcname=path.relative_to(ready).as_posix(), recursive=False)
    with tarfile.open(archive) as tar:
        actual = {
            m.name: sha256(tar.extractfile(m).read()).hexdigest()
            for m in tar.getmembers()
        }
    if actual != hashes or any(digest_file(ready / n) != h for n, h in hashes.items()):
        raise ValueError("result inventory changed while packing")
    write_json(
        ready / "retrieval.json",
        {
            "archive": str(archive),
            "sha256": digest_file(archive),
            "inventory": hashes,
            "packing_source_sha256": digest_file(Path(__file__)),
            "invocation": sys.argv,
            "excluded": ["active launch.log", "NFS mount/tier"],
        },
    )


def run(ready: Path) -> int:
    """Bound the independent baseline and mount worker, then seal and assess.

    Args:
        ready: Fresh prepared run directory.
    Returns:
        0 for Gate 5 PASS, 1 for assessed FAIL/UNPROVEN, 2 for execution error.
    Raises:
        ValueError: Source/model/clock or stopped-writer conditions fail.
        PermissionError: Root coordinator is not available.
    """
    if os.geteuid() != 0:
        raise PermissionError("root coordinator required")
    campaign = ready / "campaign"
    bundle = validate_bundle(read_json(campaign / "bundle.json"))
    cfg = bundle["launch"]
    run_sweep.verify_source(campaign, bundle)
    if clock_domain() != bundle["plan"]["clock_domain"]:
        raise ValueError("prepared clock domain changed")
    if model_inventory(Path(cfg["model"])) != bundle["family"]["model_files"]:
        raise ValueError("model originals changed")
    write_json(
        ready / "runtime.json",
        {
            "outer_mount_namespace": os.readlink("/proc/self/ns/mnt"),
            "started_ns": time.monotonic_ns(),
        },
    )
    try:
        run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
        p = run_sweep.bounded(
            [
                cfg["python"],
                "-B",
                str(ROOT / "g5_live_wrapper.py"),
                "baseline",
                "--ready",
                str(ready),
            ],
            ready / "outer/baseline.log",
            cfg["group_seconds"],
            cfg["kill_grace_seconds"],
        )
        write_json(ready / "outer/baseline-lifecycle.json", p)
        if p["timed_out"] or not p["process_group_empty"] or p["returncode"] != 0:
            raise ValueError("independent baseline failed; serving not launched")
        run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
        p = run_sweep.bounded(
            [
                "/usr/bin/unshare",
                "--mount",
                "--propagation",
                "private",
                cfg["python"],
                "-B",
                str(ROOT / "g5_live_wrapper.py"),
                "mount-worker",
                "--ready",
                str(ready),
            ],
            ready / "outer/mount-worker.log",
            cfg["group_seconds"] + 90,
            cfg["kill_grace_seconds"],
        )
        write_json(ready / "outer/mount-worker-lifecycle.json", p)
        run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
        if p["timed_out"] or not p["process_group_empty"]:
            raise ValueError("mount worker still active; seal withheld")
        if not (campaign / "policy.json").exists():
            raise ValueError("no measured campaign policy produced")
        seal_campaign(campaign)
        digest = digest_file(campaign / "seal.json")
        write_json(ready / "seal-digest.json", {"sha256": digest})
        check_seal(campaign, digest)
        report = assess_sealed_campaign(campaign, digest, ready / "review")
        write_json(ready / "g5-report.json", report)
        return 0 if report["gate5"] == "PASS" else 1
    finally:
        pack(ready)


def main() -> int:
    """Dispatch explicit host actions; help/import performs no workload.

    Returns:
        The independent action result or 2 with a retained error original.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["run", "baseline", "mount-worker", "serving"]
    )
    parser.add_argument("--ready", type=Path, required=True)
    args = parser.parse_args()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(
                sig, lambda n, f: (_ for _ in ()).throw(InterruptedError(str(n)))
            )
        return {
            "run": run,
            "baseline": baseline,
            "mount-worker": mount_worker,
            "serving": serving,
        }[args.command](args.ready)
    except Exception as exc:
        error = {"error": type(exc).__name__ + ": " + str(exc), "gate5": "not_assessed"}
        print(json.dumps(error), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

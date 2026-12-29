# SPDX-License-Identifier: Apache-2.0
"""Minimal root coordinator for one reviewed, bounded tiny G4 capacity campaign."""

# Standard
from hashlib import sha256
from pathlib import Path
from types import FrameType
from typing import cast
import argparse
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import uuid

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "scope-collector")]

# Local
from kvprobe.nfs_capacity_capture_baseline import (  # noqa: E402
    capture_baselines,
)
from kvprobe.nfs_capacity_capture_scope import (  # noqa: E402
    begin_scope,
    finish_scope,
    write_policy,
)
from g4_live_session import ServingSession  # noqa: E402
from kvprobe.nfs_capacity_reader import read_g4  # noqa: E402
from kvprobe.nfs_capacity_serving_contract import (  # noqa: E402
    exact,
    prepare_serving_input,
    process_identity,
)
from kvprobe.nfs_capacity_artifacts import file_digest, read_object  # noqa: E402
from kvprobe.nfs_proc_source import Namespace  # noqa: E402
from kvprobe.nfs_scope_collector import (  # noqa: E402
    Binding,
    Recipe,
    assess_collection,
)
from operator_mount import mount_options  # noqa: E402
from sweep_campaign import clock_domain, execute_group  # noqa: E402
from sweep_common import campaign_groups, validate_bundle, write_json  # noqa: E402
import run_sweep  # noqa: E402


def identity(pid: int) -> dict[str, object]:
    """Observe a live PID/start/UID registration from proc, never caller strings.

    Args:
        pid: Process currently connected or its direct parent.
    Returns:
        Exact M1 process identity.
    Raises:
        OSError: Process vanished or cannot be inspected.
        ValueError: Raw stat disagrees with the requested PID.
    """
    root = Path("/proc") / str(pid)
    raw = process_identity((root / "stat").read_text())
    if raw["pid"] != pid:
        raise ValueError("proc PID differs")
    return {"pid": pid, "uid": root.stat().st_uid, "start_ticks": raw["start_ticks"]}


def namespace(pid: int) -> Namespace:
    """Acquire mount namespace identity for a registered live process.

    Args:
        pid: Live registered process.
    Returns:
        Observed namespace device/inode/readlink identity.
    Raises:
        OSError: Namespace cannot be opened or resolved.
    """
    path = Path("/proc") / str(pid) / "ns/mnt"
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        return Namespace(stat.st_dev, stat.st_ino, os.readlink(path))


def reference(path: Path, owner: Path) -> dict[str, str] | None:
    """Reference an acquired immutable JSON, preserving a missing role as null.

    Args:
        path: Actual acquired original, not a constructed evidence value.
        owner: Sidecar input's directory.
    Returns:
        Canonical relative path/SHA pair or null.
    Raises:
        ValueError: Original is aliased or outside the sidecar directory.
        OSError: Existing original is unreadable.
    """
    if path.is_symlink():
        raise ValueError("aliased witness")
    if not path.exists():
        return None
    return {"path": path.relative_to(owner).as_posix(), "sha256": file_digest(path)}


def interrupted(signum: int, frame: FrameType | None) -> None:
    """Let the existing supervisor's finally recovery run on SIGTERM/SIGINT.

    Args:
        signum: Delivered termination signal.
        frame: Interpreter signal frame, unused.
    Raises:
        InterruptedError: Always, to enter owned-process recovery.
    """
    raise InterruptedError("G4 coordinator interrupted: " + str(signum))


def group_runner(
    argv: list[str], log: Path, seconds: float, grace: int
) -> dict[str, object]:
    """Reuse the existing bounded child/owned-group cleanup for the live session.

    Args:
        argv: Existing execute_campaign group command.
        log: Exclusive group log; existing runner also records owner UID/PID.
        seconds: Remaining group/campaign wall-clock budget.
        grace: Existing recovery grace.
    Returns:
        Unchanged child lifecycle observations.
    Raises:
        OSError: Child or bounded recovery fails.
    """
    command = list(argv)
    command[1] = str(Path(command[1]).with_name("g4_live_wrapper.py"))
    return run_sweep.bounded(command, log, seconds, grace)


def mount_worker(run: Path, server: str) -> int:
    """Mount only in the supervisor-created private namespace, then run groups.

    Args:
        run: Reviewed prepared campaign.
        server: Frozen exact NFS export from live-settings.json.
    Returns:
        One for diagnostic collection complete, two for error; never Gate PASS.
    Raises:
        ValueError: Namespace/mount/clock/source differs.
        OSError: Mount or child execution fails.
    """
    bundle = validate_bundle(read_object(run / "bundle.json"))
    run_sweep.verify_source(run, bundle)
    outer = read_object(run.parent / "live-runtime.json")
    if os.readlink("/proc/self/ns/mnt") == outer["outer_mount_namespace"]:
        raise ValueError("mount worker is not in a private namespace")
    cfg = bundle["launch"]
    mount = Path(cfg["mountpoint"])
    mount.mkdir(exist_ok=False)
    options = mount_options(run.parent)
    command = [
        "/usr/bin/timeout",
        "--signal=TERM",
        "--kill-after=5s",
        "45s",
        "/usr/bin/mount",
        "-t",
        "nfs",
        "-o",
        options,
        server,
        str(mount),
    ]
    record = run.parent / "outer"
    process = subprocess.run(command, capture_output=True, text=True, timeout=55)
    write_json(
        record / "mount.json",
        {
            "command": command,
            "returncode": process.returncode,
            "stdout": process.stdout,
            "stderr": process.stderr,
        },
    )
    try:
        process.check_returncode()
        (record / "mountinfo.txt").write_text(Path("/proc/self/mountinfo").read_text())
        result = run_sweep.execute_campaign(run, runner=group_runner)
        return 1 if result["status"] == "observed" else 2
    finally:
        cleanup = [
            "/usr/bin/timeout",
            "--signal=TERM",
            "--kill-after=5s",
            "15s",
            "/usr/bin/umount",
            str(mount),
        ]
        stopped = subprocess.run(cleanup, capture_output=True, text=True, timeout=25)
        write_json(
            record / "unmount.json",
            {
                "command": cleanup,
                "returncode": stopped.returncode,
                "stdout": stopped.stdout,
                "stderr": stopped.stderr,
            },
        )


def pack_results(run: Path, side: Path) -> None:
    """Pack stopped originals, sidecars and verdict without walking the NFS tier.

    Args:
        run: Campaign already sealed by the unchanged supervisor.
        side: Stopped raw witness directory with its independent seal.
    Raises:
        ValueError: Any selected original changed or is aliased.
        OSError: Exclusive bundle/inventory cannot be written.
    """
    ready = run.parent
    files = [
        ready / "campaign.tar.gz",
        run / "seal.json",
        ready / "serving-seal.json",
        ready / "g4-report.json",
        ready / "live-settings.json",
        ready / "live-runtime.json",
    ]
    files += [
        p
        for directory in (side, ready / "outer")
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    ]
    if any(p.is_symlink() for p in files):
        raise ValueError("aliased packing original")
    hashes = {p.relative_to(ready).as_posix(): file_digest(p) for p in files}
    destination = ready / "g4-result-bundle.tar.gz"
    with (
        destination.open("xb") as stream,
        tarfile.open(fileobj=stream, mode="w:gz") as tar,
    ):
        for path in files:
            if file_digest(path) != hashes[path.relative_to(ready).as_posix()]:
                raise ValueError("original changed before packing")
            tar.add(path, arcname=path.relative_to(ready).as_posix(), recursive=False)
    with tarfile.open(destination) as tar:
        archived = {}
        for member in tar.getmembers():
            stream = tar.extractfile(member)
            if stream is None or member.name in archived:
                raise ValueError("invalid packed original")
            archived[member.name] = sha256(stream.read()).hexdigest()
    if archived != hashes:
        raise ValueError("archive differs from original inventory")
    if any(file_digest(ready / name) != sha for name, sha in hashes.items()):
        raise ValueError("original changed while packing")
    write_json(
        ready / "retrieval.json",
        {
            "archive": str(destination),
            "sha256": file_digest(destination),
            "inventory": hashes,
            "packing": {
                "implementation": "Python tarfile w:gz; explicit local files only",
                "source_sha256": file_digest(Path(__file__)),
                "invocation": sys.argv,
            },
            "excluded": ["active launch.log", "NFS mount and tier contents"],
        },
    )


class ScopeCoordinator:
    """One local bounded root-acquisition thread, alive only during this campaign."""

    def __init__(self, run: Path, side: Path, endpoint: Path) -> None:
        """Bind exact campaign and acquired peer identity; create no process yet.

        Args:
            run: Prepared immutable campaign.
            side: Fresh serving witness directory.
            endpoint: Local AF_UNIX socket outside the measured tier.
        """
        self.run, self.side, self.endpoint = run, side, endpoint
        self.bundle = read_object(run / "bundle.json")
        self.nonce = read_object(run / "launch.json")["nonce"]
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.stop = threading.Event()
        self.active: dict[tuple[str, str], tuple[Binding, Recipe, Path]] = {}
        self.errors: list[str] = []
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def start(self) -> None:
        """Start the campaign-local socket; existing endpoints are refused.

        Raises:
            OSError: Socket path is occupied, aliased or inaccessible.
        """
        self.server.bind(str(self.endpoint))
        os.chmod(self.endpoint, 0o600)
        self.server.listen(1)
        self.server.settimeout(0.2)
        self.thread.start()

    def close(self) -> bool:
        """Stop the collector and report whether every possible sidecar writer stopped.

        Returns:
            False if a blocked acquisition remains; callers must withhold sealing.
        """
        self.stop.set()
        self.thread.join(timeout=1)
        if self.thread.is_alive():
            return False
        self.server.close()
        self.endpoint.unlink()
        return True

    def acquire(self, pid: int, uid: int, request: dict[str, object]) -> None:
        """Acquire raw scope only for a nonce-owned planned retrieval's actual peer.

        Args:
            pid: Kernel SO_PEERCRED PID, never taken from request JSON.
            uid: Kernel peer UID.
            request: Exact group/phase/action; no saved success fields.
        Raises:
            ValueError: Unplanned, foreign, duplicate or incomplete acquisition.
            OSError: Root proc acquisition failed.
        """
        exact(request, {"group", "phase", "action"}, "live scope request")
        group, phase, action = (request[key] for key in ("group", "phase", "action"))
        rows = prepare_serving_input(self.run)["requests"]
        if not any(
            row["group_id"] == group and row["operation_id"] == phase for row in rows
        ):
            raise ValueError("scope request is not a planned retrieval")
        marker = ("KVPROBE_SWEEP_NONCE=" + self.nonce).encode()
        if marker not in (Path("/proc") / str(pid) / "environ").read_bytes().split(
            b"\0"
        ):
            raise ValueError("scope peer is not owned by this campaign")
        actor = identity(pid)
        if actor["uid"] != uid:
            raise ValueError("peer UID differs from proc")
        parent = process_identity((Path("/proc") / str(pid) / "stat").read_text())[
            "parent_pid"
        ]
        key = (cast(str, group), cast(str, phase))
        if action == "before":
            if key in self.active:
                raise ValueError("duplicate before acquisition")
            owner, collector = identity(parent), identity(os.getpid())
            target, outer = namespace(pid), namespace(os.getpid())
            if namespace(parent) != target:
                raise ValueError("actor and owning worker namespaces differ")
            domain = clock_domain()
            binding = Binding(
                file_digest(self.run / "bundle.json"),
                key[0],
                key[1],
                uuid.uuid4().hex,
                domain["boot_id"],
                domain["time_namespace"],
                target,
                outer,
                owner,
                actor,
                collector,
                (owner, actor),
            )
            directory = self.side / (key[0] + "-" + key[1])
            recipe = Recipe()
            begin_scope(binding, recipe, directory)
            self.active[key] = (binding, recipe, directory)
            checked = assess_collection(
                read_object(directory / "before.json"), binding, recipe
            )
        elif action == "after":
            if key not in self.active:
                raise ValueError("after acquisition has no matching before")
            binding, recipe, directory = self.active.pop(key)
            if binding.actor != actor or binding.owner != identity(parent):
                raise ValueError("registered actor/owner changed")
            finish_scope(directory)
            checked = assess_collection(
                read_object(directory / "after.json"), binding, recipe
            )
        else:
            raise ValueError("unsupported scope action")
        if checked["collection_status"] != "complete":
            raise ValueError(
                "scope acquisition incomplete: " + ",".join(checked["findings"])
            )

    def serve(self) -> None:
        """Process one finite peer request at a time; retain all acquisition errors."""
        while not self.stop.is_set():
            try:
                peer, _ = self.server.accept()
            except socket.timeout:
                continue
            with peer:
                peer.settimeout(5)
                try:
                    pid, uid, _ = struct.unpack(
                        "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    )
                    with peer.makefile("rb") as reader:
                        data = reader.readline(8193)
                    if len(data) > 8192 or not data.endswith(b"\n"):
                        raise ValueError("scope request missing or oversized")
                    self.acquire(pid, uid, json.loads(data))
                    result = {"acquired": True, "error": None}
                except Exception as exc:
                    self.errors.append(type(exc).__name__ + ": " + str(exc))
                    result = {"acquired": False, "error": self.errors[-1]}
                try:
                    peer.sendall(json.dumps(result).encode() + b"\n")
                except OSError as exc:
                    self.errors.append("scope acknowledgment failed: " + str(exc))


def assemble_input(run: Path, side: Path) -> dict[str, object]:
    """Reference only acquired roles and keep every planned request.

    Args:
        run: Campaign after supervisor sealing or an explicitly partial campaign.
        side: Serving sidecar directory; nothing is written inside the campaign.
    Returns:
        Complete-population input with actual hashes or explicit missing roles.
    Raises:
        ValueError: Sidecar paths are invalid.
        OSError: Existing raw originals are unreadable.
    """
    packet = prepare_serving_input(run)
    packet["policy"] = reference(side / "policy.json", side)
    for row in packet["requests"]:
        folder = side / (row["group_id"] + "-" + row["operation_id"])
        row["baseline"] = reference(
            side / "baseline" / (row["entry_id"] + ".json"), side
        )
        row["scope"] = reference(folder / "scope.json", side)
        row["io"] = reference(folder / "io.json", side)
    return packet


def run_live(run: Path) -> int:
    """Execute baseline and existing supervisor, then assess all acquired originals.

    Args:
        run: Fresh reviewed campaign with explicit live-settings.json beside it.
    Returns:
        Zero only for G4 PASS; one for complete FAIL/UNPROVEN; two for execution or
        malformed evidence. Cleanup and collection remain independent observations.
    Raises:
        ValueError: Root/source/freshness/clock controls fail before launch.
        OSError: Originals, owned process recovery or acquisition fail.
    """
    if os.geteuid() != 0:
        raise PermissionError("live G4 requires the root coordinator")
    bundle = validate_bundle(read_object(run / "bundle.json"))
    run_sweep.verify_source(run, bundle)
    if clock_domain() != bundle["plan"]["clock_domain"]:
        raise ValueError("prepared host boot/clock changed")
    cfg = bundle["launch"]
    settings = exact(
        read_object(run.parent / "live-settings.json"),
        {"server", "quiet_min_ns"},
        "live settings",
    )
    run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
    side = run.parent / "serving"
    side.mkdir(exist_ok=False)
    outer = run.parent / "outer"
    outer.mkdir(exist_ok=False)
    write_json(
        run / "launch.json", {"nonce": uuid.uuid4().hex, "launcher_pid": os.getpid()}
    )
    write_json(
        run.parent / "live-runtime.json",
        {"outer_mount_namespace": os.readlink("/proc/self/ns/mnt")},
    )
    write_policy(run, side / "policy.json", settings["quiet_min_ns"])
    baseline = run_sweep.bounded(
        [
            cfg["python"],
            "-B",
            str(ROOT / "g4_live_wrapper.py"),
            "baseline",
            "--run",
            str(run),
        ],
        outer / "baseline.log",
        min(cfg["group_seconds"], cfg["campaign_seconds"]),
        cfg["kill_grace_seconds"],
    )
    write_json(outer / "baseline-lifecycle.json", baseline)
    run_sweep.ensure_gpu_idle(cfg["gpu_uuid"])
    if baseline["process_group_empty"] is not True or baseline["returncode"] != 0:
        raise ValueError("independent baseline failed; capacity workload not launched")
    endpoint = run.parent / "scope.sock"
    collector = ScopeCoordinator(run, side, endpoint)
    collector.start()
    os.environ["KVPROBE_G4_SCOPE_SOCKET"] = str(endpoint)
    os.environ["KVPROBE_G4_SERVING_DIR"] = str(side)
    try:
        supervised = run_sweep.supervise(run)
    finally:
        stopped = collector.close()
        write_json(
            outer / "scope-lifecycle.json",
            {
                "writer_stopped": stopped,
                "errors": collector.errors,
                "unfinished_operations": [list(k) for k in collector.active],
            },
        )
    if not stopped:
        raise ValueError("scope writer remains; sidecar seal and report withheld")
    write_json(outer / "supervisor-result.json", supervised)
    packet = assemble_input(run, side)
    write_json(side / "input.json", packet)
    # All baseline, actor and collector writers are stopped before hashing.
    if any(p.is_symlink() for p in side.rglob("*")):
        raise ValueError("aliased serving original")
    inventory = {
        p.relative_to(side).as_posix(): file_digest(p)
        for p in sorted(side.rglob("*"))
        if p.is_file()
    }
    write_json(
        run.parent / "serving-seal.json",
        {
            "inventory": inventory,
            "status": "sealed",
            "packing": "sidecar JSON originals; existing supervisor archives campaign",
        },
    )
    report = read_g4(run, Path(cfg["model"]) / "config.json", side / "input.json")
    write_json(run.parent / "g4-report.json", report)
    pack_results(run, side)
    print(
        json.dumps(
            {
                "gate4": report["gate4"],
                "report": str(run.parent / "g4-report.json"),
                "cleanup": "inspect outer lifecycle files independently",
            }
        ),
        flush=True,
    )
    return 0 if report["gate4"] == "PASS" else 1


def main() -> int:
    """Dispatch only explicit prepared campaign, baseline, worker or group commands.

    Returns:
        Zero/one/two according to run_live; child modes retain their own status.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["run", "baseline", "mount-worker", "group"])
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--index", type=int)
    parser.add_argument("--tier", type=Path)
    args = parser.parse_args()
    try:
        run = args.run.resolve(strict=True)
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, interrupted)
        if args.command == "run":
            return run_live(run)
        if args.command == "baseline":
            capture_baselines(run, run.parent / "serving/baseline")
            return 0
        if args.command == "mount-worker":
            settings = read_object(run.parent / "live-settings.json")
            return mount_worker(run, settings["server"])

        bundle = validate_bundle(read_object(run / "bundle.json"))
        run_sweep.verify_source(run, bundle)
        groups = campaign_groups(bundle["plan"])
        if args.index is None or not 0 <= args.index < len(groups) or args.tier is None:
            raise ValueError("planned group index and tier required")
        group = groups[args.index]
        result = execute_group(
            bundle,
            group,
            run / "groups" / group["group_id"],
            args.tier / group["group_id"],
            ServingSession,
        )
        return 0 if result["workload_status"] == "observed" else 2
    except Exception as exc:
        error = {"error": type(exc).__name__ + ": " + str(exc), "gate4": "not_assessed"}
        print(json.dumps(error), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

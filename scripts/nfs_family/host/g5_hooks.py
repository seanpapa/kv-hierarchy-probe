# SPDX-License-Identifier: Apache-2.0
"""Host hooks that make the tiny session write G5 M1/M2/M4/M5 records directly.

Implements ``kvprobe.nfs_envelope_producer.EnvelopeHooks`` for the controlled
tiny reference session (``TinySession``). Records are produced while the batch
runs; nothing is converted from G4 capture records (decision N3).

* M1: ``DirectReadRecorder`` replaces ``LocalDiskBackend.read_file`` with a
  strict ``O_DIRECT`` read that records completed bytes, FD flags and file
  device into the batch ``ReadLedger``. Attribution uses the stored file path
  captured at priming by the same recorder's ``write_file`` hook.
* M2: ``scan_mount_processes`` lists processes with a descriptor, working
  directory or mapping on the measured device. It must run with permission to
  read every ``/proc/<pid>``; unreadable processes are reported as collection
  errors, which keep the batch UNPROVEN.
* M4/M5: runtime values, process identity, engine worker and the public CPU
  cache clear come from the running session.
"""

# Standard
from collections.abc import Callable
import fcntl
import os
from pathlib import Path
import threading
import time
from typing import Any

# First Party
from kvprobe.first_output_timing import capture_first_output
from kvprobe.nfs_envelope_producer import ReadLedger


def self_identity(proc: Path = Path("/proc")) -> dict[str, int]:
    """Return this process's ``{pid, start_ticks}`` from ``/proc/self/stat``.

    Args:
        proc: Proc root, replaceable in tests.

    Returns:
        PID and start time in clock ticks (stat field 22).

    Raises:
        OSError: ``/proc/self/stat`` is unreadable.
        ValueError: The stat line is malformed.
    """
    return stat_identity((proc / "self" / "stat").read_text())


def stat_identity(stat: str) -> dict[str, int]:
    """Parse ``{pid, start_ticks}`` from one ``/proc/<pid>/stat`` line.

    Args:
        stat: Raw stat text.

    Returns:
        PID and start ticks.

    Raises:
        ValueError: The line is malformed.
    """
    pid = int(stat[: stat.index("(")])
    fields = stat[stat.rindex(")") + 1 :].split()
    return {"pid": pid, "start_ticks": int(fields[19])}


def device_text(st_dev: int) -> str:
    """Format a Linux ``st_dev`` as ``major:minor``.

    Args:
        st_dev: Device number from ``os.stat``.

    Returns:
        Decimal ``major:minor`` as in ``/proc/self/mountinfo``.
    """
    major = ((st_dev >> 8) & 0xFFF) | ((st_dev >> 32) & 0xFFFFF000)
    minor = (st_dev & 0xFF) | ((st_dev >> 12) & 0xFFFFFF00)
    return f"{major}:{minor}"


def scan_mount_processes(
    mount_device: int, proc: Path = Path("/proc")
) -> dict[str, Any]:
    """Return an M2 scope frame of processes using the measured device.

    Args:
        mount_device: ``os.stat(mountpoint).st_dev`` of the measured mount.
        proc: Proc root, replaceable in tests.

    Returns:
        ``{observed_ns, processes, collection_errors}``. A process is listed
        when one of its descriptors, its working directory or a mapping is on
        the device. A process that exits during the scan is skipped; any
        other read failure is recorded as a collection error.
    """
    wanted = device_text(mount_device)
    processes = []
    errors = []
    for entry in sorted(proc.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        try:
            identity = stat_identity((entry / "stat").read_text())
            hit = False
            for link in [entry / "cwd", *sorted((entry / "fd").iterdir())]:
                try:
                    if os.stat(link).st_dev == mount_device:
                        hit = True
                        break
                except FileNotFoundError:
                    continue
            if not hit:
                for line in (entry / "maps").read_text().splitlines():
                    fields = line.split()
                    if len(fields) >= 5:
                        major, minor = fields[3].split(":")
                        if (
                            f"{int(major, 16)}:{int(minor, 16)}" == wanted
                            and fields[4] != "0"
                        ):
                            hit = True
                            break
            if hit:
                processes.append(identity)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            errors.append(entry.name + ": " + type(exc).__name__)
    return {
        "observed_ns": time.monotonic_ns(),
        "processes": processes,
        "collection_errors": errors,
    }


class DirectReadRecorder:
    """Disk-backend hooks: strict direct reads into the ledger, prime paths.

    Install with ``install(LocalDiskBackend)`` before ``SweepIO.install`` so the
    existing invocation/buffer records stay in place around this hook.
    """

    def __init__(self, tier: Path, proc: Path = Path("/proc")) -> None:
        """Bind the measured tier directory.

        Args:
            tier: Fresh measured directory; reads outside it are refused.
            proc: Proc root, replaceable in tests.
        """
        self.tier = tier.resolve(strict=True)
        self.proc = proc
        self.ledger: ReadLedger | None = None
        self.priming: str | None = None
        self.stored: dict[str, list[str]] = {}
        self.lock = threading.Lock()

    def install(self, backend: type) -> None:
        """Replace ``read_file`` and wrap ``write_file`` on the backend class.

        Args:
            backend: Disk backend class with public ``read_file(key, buffer,
                path)``, ``write_file(buffer, path)`` and ``use_odirect``.
        """
        original_read, original_write = backend.read_file, backend.write_file
        recorder = self

        def read(instance: Any, key: Any, buffer: Any, path: str) -> Any:
            if recorder.ledger is None:
                return original_read(instance, key, buffer, path)
            recorder.read(instance, buffer, path)
            return None

        def write(instance: Any, buffer: Any, path: str) -> Any:
            result = original_write(instance, buffer, path)
            with recorder.lock:
                if recorder.priming is not None:
                    recorder.stored.setdefault(recorder.priming, []).append(path)
            return result

        backend.read_file, backend.write_file = read, write

    def read(self, backend: Any, buffer: Any, path: str) -> None:
        """Read one stored entry with ``O_DIRECT`` and record it in the ledger.

        Args:
            backend: Backend instance; ``use_odirect`` must be True.
            buffer: Writable contiguous buffer of the full chunk.
            path: Stored file below the tier.

        Raises:
            ValueError: Not direct I/O, path outside the tier, or short read.
            OSError: Open/read/stat fails. The attempt is still recorded.
        """
        ledger = self.ledger
        if ledger is None or backend.use_odirect is not True:
            raise ValueError("direct-I/O read ledger required")
        target = Path(path)
        if target.is_symlink() or not target.resolve(strict=True).is_relative_to(
            self.tier
        ):
            raise ValueError("read path escapes the measured tier")
        view = memoryview(buffer)
        identity = self_identity(self.proc)
        row: dict[str, Any] = {
            "key": str(target),
            "pid": identity["pid"],
            "start_ticks": identity["start_ticks"],
            "path": str(target),
            "fd_flags": 0,
            "file_major_minor": device_text(target.stat().st_dev),
            "requested_bytes": view.nbytes,
            "completed_bytes": None,
            "outcome": "incomplete",
            "started_ns": time.monotonic_ns(),
        }
        fd = None
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_DIRECT", 0))
            row["fd_flags"] = fcntl.fcntl(fd, fcntl.F_GETFL)
            row["file_major_minor"] = device_text(os.fstat(fd).st_dev)
            completed = os.readv(fd, [view])
            row["completed_bytes"] = completed
            row["outcome"] = "returned"
            if completed != view.nbytes:
                raise ValueError("short direct read")
        except BaseException:
            if row["outcome"] != "returned":
                row["outcome"] = "raised"
                row["completed_bytes"] = None
            raise
        finally:
            if fd is not None:
                os.close(fd)
            row["ended_ns"] = time.monotonic_ns()
            ledger.record(**row)
            view.release()


class TinySessionHooks:
    """``EnvelopeHooks`` for one running tiny reference session."""

    def __init__(
        self,
        session: Any,
        recorder: DirectReadRecorder,
        inputs: dict[str, Any],
        scope_frame: Callable[[str], dict[str, Any]],
        scope_owner: Callable[[], dict[str, int] | None],
        *,
        ready_seconds: int = 30,
        proc: Path = Path("/proc"),
    ) -> None:
        """Bind the session, recorder and root-side scope callables.

        Args:
            session: Running session exposing ``engine``, ``params``, ``cpu``,
                ``root`` and ``ready(label, seconds)``.
            recorder: Recorder installed on the session's disk backend.
            inputs: Entry ID to ``prompt_token_ids`` object.
            scope_frame: Returns an M2 frame (``scan_mount_processes`` run
                with permission to read every process).
            scope_owner: Returns the controlling owner's identity.
            ready_seconds: Bound for waiting on store completion at priming.
            proc: Proc root, replaceable in tests.
        """
        self.session, self.recorder, self.inputs = session, recorder, inputs
        self.frame, self.owner = scope_frame, scope_owner
        self.ready_seconds, self.proc = ready_seconds, proc
        self.paths: dict[str, str] = {}

    def prime(self, batch_id: str, requests: list[dict[str, str]]) -> None:
        """Store each batch entry once and remember its single stored file.

        Raises:
            ValueError: Priming did not complete or did not store exactly one
                file for an entry.
        """
        for request in requests:
            entry = request["entry_id"]
            label = "prime-" + batch_id + "-" + entry
            self.recorder.priming = entry
            self.recorder.stored.pop(entry, None)
            try:
                timing, final = capture_first_output(
                    self.session.engine,
                    label,
                    self.inputs[entry]["prompt_token_ids"],
                    self.session.params,
                    self.session.root / (label + ".json"),
                )
                if timing["status"] != "observed" or final is None:
                    raise ValueError("priming request incomplete: " + entry)
                self.session.ready(label, self.ready_seconds)
            finally:
                self.recorder.priming = None
            stored = self.recorder.stored.get(entry, [])
            if len(stored) != 1:
                raise ValueError("priming stored no file or several: " + entry)
            self.paths[request["request_id"]] = str(Path(stored[0]))

    def clear_upper_tier(self, batch_id: str) -> bool:
        """Clear the CPU cache; True only when no key remains afterwards."""
        self.session.cpu.clear()
        return not list(self.session.cpu.get_keys())

    def open_ledger(self, batch_id: str, requests: list[dict[str, str]]) -> ReadLedger:
        """Create the ledger keyed by primed file paths and activate the hook."""
        ledger = ReadLedger(
            batch_id,
            {
                self.paths[r["request_id"]]: (r["request_id"], r["entry_id"])
                for r in requests
            },
        )
        self.recorder.ledger = ledger
        return ledger

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Deactivate the hook.

        Returns:
            True: every read through the disk backend's ``read_file`` was
            recorded. Reads outside that API are not seen; the batch counter
            range bounds them.
        """
        active = self.recorder.ledger is ledger
        self.recorder.ledger = None
        return True if active else None

    def scope_frame(self, batch_id: str) -> dict[str, Any]:
        """Delegate to the root-side scope source."""
        return self.frame(batch_id)

    def scope_owner(self) -> dict[str, int] | None:
        """Delegate to the root-side owner identity."""
        return self.owner()

    def serving_process(self) -> dict[str, int] | None:
        """Return this session process identity."""
        return self_identity(self.proc)

    def worker_id(self) -> str | None:
        """Return the engine-core client type and process."""
        core = getattr(self.session.engine, "engine_core", None)
        if core is None:
            return None
        return type(core).__name__ + "@" + str(os.getpid())

    def runtime(self) -> dict[str, Any]:
        """Return runtime values from the session's own actual-runtime record."""
        import json

        actual = json.loads((self.session.root / "actual-runtime.json").read_bytes())
        odirect = actual.get("use_odirect")
        config = getattr(self.session.engine, "vllm_config", None)
        scheduler = getattr(config, "scheduler_config", None)
        seqs = getattr(scheduler, "max_num_seqs", None)
        return {
            "io_mode": "direct"
            if odirect is True
            else None
            if odirect is None
            else "buffered",
            "tensor_parallel_size": actual.get("tp"),
            "local_cpu": actual.get("local_cpu"),
            "allocator_bytes": actual.get("allocator_buffer_bytes"),
            "max_num_seqs": seqs if type(seqs) is int else None,
        }

# SPDX-License-Identifier: Apache-2.0
"""Opt-in strict reference READ completion ledger; not native-path performance.

Copied whole from the maintainer's reviewed capture code; imports point at the
SDK. Records name their role (for example ``scope_capture.py``); the file that
fills each role is listed in ``kvprobe.nfs_capacity_capture_profile``. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import fcntl
import os
import threading
import time
from hashlib import sha256
from pathlib import Path
from typing import Callable, Protocol, cast

# Local
from .nfs_capacity_artifacts import file_digest
from .nfs_capacity_replay import write_json
from .nfs_capacity_serving_contract import integer, process_identity


def actor_context() -> dict[str, object]:
    """Read actual actor stat and monotonic clock domain without environment secrets.

    Returns:
        PID, raw stat and boot/time namespace originals for the current actor.
    Raises:
        OSError: Linux proc identity is unavailable.
    """
    return {
        "pid": os.getpid(),
        "stat": Path("/proc/self/stat").read_text(),
        "clock_domain": {
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "time_namespace": os.readlink("/proc/self/ns/time"),
        },
    }


class CacheKey(Protocol):
    """Public cache-key identity used by the reference backend."""

    def to_string(self) -> str:
        """Return the backend's stable key text."""
        ...


class Backend(Protocol):
    """Public direct-IO policy observed before replacing a reference read method."""

    use_odirect: bool


class IOCompletionCapture:
    """Record exact os.readv returns and offsets for a serial reference operation.

    Install the hook before the existing SweepIO wrapper so both independent
    invocation/buffer and completed-IO originals are retained. This intentionally
    changes the tiny reference read implementation and fails on short reads;
    it is not an observation-only hook or native backend performance evidence.
    """

    def __init__(self, tier: Path) -> None:
        """Bind the fresh tier path, leaving capture inactive until begin.

        Args:
            tier: Canonical measured directory; only reads beneath it are allowed.
        Raises:
            OSError: Tier cannot be resolved.
        """
        self.tier = tier.resolve(strict=True)
        self.phase = ""
        self.started_ns = 0
        self.calls: list[dict[str, object]] = []
        self.context: dict[str, object] = {}
        self.lock = threading.Lock()
        self.active = False

    def begin(self, phase: str) -> None:
        """Begin one operation ledger before its first quiet/counter capture.

        Args:
            phase: Planned op-NNNN identity supplied by the coordinator.
        Raises:
            ValueError: A prior ledger is active or the phase is invalid.
            OSError: Actual process/clock identity cannot be captured.
        """
        import re

        if self.active or not re.fullmatch(r"op-[0-9]{4}", phase):
            raise ValueError("invalid or overlapping IO ledger")
        self.context = actor_context()
        self.phase, self.started_ns = phase, time.monotonic_ns()
        self.calls = []
        self.active = True

    def read(self, backend: Backend, key: CacheKey, buffer: object, path: str) -> None:
        """Perform one strict direct read and retain its actual count/FD originals.

        Args:
            backend: Reference backend with observed use_odirect=True.
            key: Public backend key object.
            buffer: Existing writable contiguous full-chunk buffer.
            path: Existing file below the fresh measured tier.
        Raises:
            ValueError: Capture is inactive, policy/path/offset/size is unsupported,
                the read is short or file identity changed.
            OSError: Open/read/fstat/close fails; the failed ledger is retained.
        """
        if not self.active or backend.use_odirect is not True:
            raise ValueError("active direct-IO reference capture required")
        target = Path(path)
        if target.is_symlink() or not target.resolve(strict=True).is_relative_to(
            self.tier
        ):
            raise ValueError("read path escapes reference tier")
        view = memoryview(cast(memoryview, buffer))
        row: dict[str, object] = {
            "key": key.to_string(),
            "path": str(target),
            "requested_bytes": view.nbytes,
            "started_ns": time.monotonic_ns(),
            "outcome": "incomplete",
            "error": None,
        }
        fd = None
        try:
            fd = os.open(target, os.O_RDONLY | os.O_DIRECT)
            before = os.fstat(fd)
            row.update(
                fd_flags=fcntl.fcntl(fd, fcntl.F_GETFL),
                file_before={
                    "device": before.st_dev,
                    "inode": before.st_ino,
                    "size": before.st_size,
                },
                offset_before=os.lseek(fd, 0, os.SEEK_CUR),
            )
            completed = os.readv(fd, [view])
            row.update(
                completed_bytes=completed,
                offset_after=os.lseek(fd, 0, os.SEEK_CUR),
                buffer_sha256=sha256(view).hexdigest(),
            )
            after = os.fstat(fd)
            row["file_after"] = {
                "device": after.st_dev,
                "inode": after.st_ino,
                "size": after.st_size,
            }
            if (
                completed != view.nbytes
                or row["offset_before"] != 0
                or before.st_size != view.nbytes
                or row["file_before"] != row["file_after"]
            ):
                raise ValueError("short read, nonzero offset or file change")
            row["outcome"] = "returned"
        except BaseException as exc:
            row.update(outcome="raised", error=type(exc).__name__ + ": " + str(exc))
            raise
        finally:
            try:
                if fd is not None:
                    os.close(fd)
            except OSError as exc:
                row.update(outcome="raised", error="close: " + str(exc))
                raise
            finally:
                row["ended_ns"] = time.monotonic_ns()
                with self.lock:
                    self.calls.append(row)
                view.release()

    def finish(self, output: Path) -> None:
        """End the ledger after quiet-after and write it exclusively outside the tier.

        Args:
            output: New JSON outside measured storage.
        Raises:
            ValueError: Capture inactive, actor changed or output is on the tier.
            OSError: Context or exclusive output cannot be retained.
        """
        if not self.active or output.resolve().is_relative_to(self.tier):
            raise ValueError("invalid IO ledger output")
        after_context = actor_context()
        if (
            after_context["pid"] != self.context["pid"]
            or after_context["clock_domain"] != self.context["clock_domain"]
            or process_identity(after_context["stat"])
            != process_identity(self.context["stat"])
        ):
            raise ValueError("IO actor/clock identity changed")
        end = time.monotonic_ns()
        integer(end, "IO ledger end", self.started_ns + 1)
        write_json(
            output,
            {
                "g4_io_capture_version": "0.1.0-experimental",
                "source_sha256": file_digest(Path(__file__)),
                "phase": self.phase,
                "context": self.context,
                "interval_ns": [self.started_ns, end],
                "calls": self.calls,
            },
        )
        self.active = False

    def hook(
        self, original: Callable[[Backend, CacheKey, object, str], object]
    ) -> Callable[[Backend, CacheKey, object, str], object]:
        """Return an explicit opt-in read hook, preserving inactive behavior.

        Args:
            original: Reviewed backend read method to call outside measured capture.
        Returns:
            Wrapper installed by the caller's coordinator before SweepIO.install.
        """

        def read(backend: Backend, key: CacheKey, buffer: object, path: str) -> object:
            if not self.active:
                return original(backend, key, buffer, path)
            self.read(backend, key, buffer, path)
            return None

        return read

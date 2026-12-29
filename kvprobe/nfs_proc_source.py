# SPDX-License-Identifier: Apache-2.0
"""Read-only Linux proc acquisition; M1 tests inject synthetic IO, never live proc.

Copied whole from the maintainer's reviewed capture code; imports point at the
SDK. Records name their role (for example ``scope_capture.py``); the file that
fills each role is listed in ``kvprobe.nfs_capacity_capture_profile``. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import errno
import os
import select
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterator, Protocol


@dataclass(frozen=True)
class Namespace:
    """Namespace FD device/inode and observed readlink label; not an IO filter."""

    device: int
    inode: int
    label: str


@dataclass(frozen=True)
class ProcError:
    """Actual failed acquisition stage/errno; never normalize ENOENT to ESRCH."""

    stage: str
    errno: int | None
    message: str


class AcquisitionError(OSError):
    """An actual OS error with its precise stable-handle acquisition stage."""

    def __init__(self, stage: str, error: OSError) -> None:
        """Preserve original errno and stage; never reinterpret a missing proc path.

        Args:
            stage: pidfd_open, proc_root_open or proc_dir_open.
            error: Original OS failure.
        """
        super().__init__(error.errno, str(error))
        self.stage = stage


@dataclass(frozen=True)
class Observation:
    """Raw identity brackets, pinned liveness and any partial acquisition error."""

    pid: int
    stat_before: str | None = None
    namespace_before: Namespace | None = None
    status: str | None = None
    mountinfo: str | None = None
    stat_after: str | None = None
    namespace_after: Namespace | None = None
    alive_after: bool | None = None
    error: ProcError | None = None
    liveness_error: ProcError | None = None


@dataclass(frozen=True)
class HostContext:
    """Raw collector identity and actual boot/time-namespace provenance."""

    collector: Observation
    boot_id: str
    time_namespace: str


class ProcHandle(Protocol):
    """A source-owned stable PID/proc handle; caller must close it."""

    def stat(self) -> str:
        """Read raw stat; raise OSError on acquisition failure."""
        ...

    def status(self) -> str:
        """Read raw status for inside processes only."""
        ...

    def namespace(self) -> Namespace:
        """Open/retain a mount-namespace FD and return its observed identity."""
        ...

    def mountinfo(self) -> str:
        """Read only the pinned owner's proc mountinfo, never a tier file."""
        ...

    def alive(self) -> bool:
        """Query pinned pidfd liveness, not existence of a numeric PID path."""
        ...

    def close(self) -> None:
        """Close only FDs owned by this handle."""
        ...


class ProcIO(Protocol):
    """Explicit IO injection boundary for synthetic FD/race testing."""

    def pids(self) -> Iterator[int]:
        """Enumerate every numeric proc PID, without UID/nonce filtering."""
        ...

    def pin(self, pid: int) -> ProcHandle:
        """Open stable handles; report actual acquisition errors."""
        ...


class CaptureRole(Enum):
    """Only the namespace owner supplies the frame's mountinfo original."""

    MEMBER = "member"
    OWNER = "owner"


def observe_process(
    io: ProcIO, pid: int, target: Namespace, role: CaptureRole = CaptureRole.MEMBER
) -> Observation:
    """Acquire identity twice, resolving namespace before any UID/status read.

    Args:
        io: Real Linux IO or a synthetic implementation of ProcIO.
        pid: Enumerated PID to pin and observe.
        target: Expected target namespace FD identity.
        role: Owner role additionally reads proc mountinfo within identity brackets.

    Returns:
        Raw Observation, including actual errno/stage and pinned exit evidence.
        Outside observations omit status; no environment/command line is read.

    Raises:
        ValueError: PID is not a positive nonboolean integer.
        OSError: Closing an owned handle fails; never silently call that success.
    """
    if type(pid) is not int or pid <= 0:
        raise ValueError("positive PID required")
    handle = None
    values: dict[str, object] = {"pid": pid}
    stage = "pin"
    try:
        handle = io.pin(pid)
        for stage, reader in [
            ("stat_before", handle.stat),
            ("namespace_before", handle.namespace),
        ]:
            values[stage] = reader()
        if values["namespace_before"] == target:
            stage = "status"
            values["status"] = handle.status()
            if role is CaptureRole.OWNER:
                stage = "mountinfo"
                values["mountinfo"] = handle.mountinfo()
        stage = "stat_after"
        values["stat_after"] = handle.stat()
        stage = "namespace_after"
        values["namespace_after"] = handle.namespace()
        stage = "pidfd_poll"
        values["alive_after"] = handle.alive()
    except OSError as exc:
        actual_stage = exc.stage if isinstance(exc, AcquisitionError) else stage
        values["error"] = ProcError(actual_stage, exc.errno, str(exc))
        if handle is not None and stage != "pidfd_poll":
            try:
                values["alive_after"] = handle.alive()
            except OSError as poll_error:
                # The original acquisition error remains; liveness stays unknown.
                values["alive_after"] = None
                values["liveness_error"] = ProcError(
                    "pidfd_poll", poll_error.errno, str(poll_error)
                )
    finally:
        if handle is not None:
            handle.close()
    return Observation(**values)


class LinuxHandle:
    """Own a pidfd, proc directory FD and every namespace FD opened through it."""

    def __init__(self, pid: int) -> None:
        """Pin PID before opening proc; close partial acquisitions on failure.

        Args:
            pid: Positive nonboolean Linux PID.
        Raises:
            ValueError: PID is not a positive nonboolean integer.
            OSError: PID/proc handle cannot be opened.
        """
        self.resources = ExitStack()
        if type(pid) is not int or pid <= 0:
            raise ValueError("positive nonboolean PID required")
        stage = "pidfd_open"
        try:
            self.pidfd = os.pidfd_open(pid, 0)
            self.resources.callback(os.close, self.pidfd)
            stage = "proc_root_open"
            root = os.open(
                "/proc", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
            )
            self.resources.callback(os.close, root)
            stage = "proc_dir_open"
            self.directory = os.open(
                str(pid),
                os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=root,
            )
            self.resources.callback(os.close, self.directory)
        except OSError as exc:
            self.resources.close()
            raise AcquisitionError(stage, exc) from exc
        except BaseException:
            self.resources.close()
            raise

    def text(self, name: str) -> str:
        """Read one fixed proc text member, capped at 64 KiB as an IO guard.

        Args:
            name: Only stat, status or mountinfo; never a user-selected path.
        Returns:
            Original text, with surrogateescape preserving non-UTF-8 bytes.
        Raises:
            ValueError: Non-proc member requested.
            OSError: Read fails or exceeds the per-file resource guard.
        """
        if name not in ("stat", "status", "mountinfo"):
            raise ValueError("only stat/status/mountinfo are readable")
        fd = os.open(
            name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=self.directory
        )
        try:
            data = bytearray()
            while True:
                part = os.read(fd, 65537 - len(data))
                if not part:
                    break
                data.extend(part)
                if len(data) > 65536:
                    raise OSError(errno.EFBIG, "proc text exceeds 64 KiB guard")
            return bytes(data).decode("utf-8", "surrogateescape")
        finally:
            os.close(fd)

    def stat(self) -> str:
        """Read raw stat through the pinned proc directory."""
        return self.text("stat")

    def status(self) -> str:
        """Read raw credentials through the pinned proc directory."""
        return self.text("status")

    def mountinfo(self) -> str:
        """Read the pinned owner's mount metadata without opening tier paths."""
        return self.text("mountinfo")

    def namespace(self) -> Namespace:
        """Retain the opened namespace FD; reject label/FD identity races."""
        fd = os.open("ns/mnt", os.O_RDONLY | os.O_CLOEXEC, dir_fd=self.directory)
        self.resources.callback(os.close, fd)
        info = os.fstat(fd)
        label = os.readlink("ns/mnt", dir_fd=self.directory)
        if label != f"mnt:[{info.st_ino}]":
            raise OSError(errno.ESTALE, "namespace label differs from opened FD")
        return Namespace(info.st_dev, info.st_ino, label)

    def alive(self) -> bool:
        """Poll the pinned pidfd without sending a signal."""
        poll = select.poll()
        poll.register(self.pidfd, select.POLLIN | select.POLLHUP | select.POLLERR)
        events = poll.poll(0)
        if any(mask & (select.POLLERR | select.POLLNVAL) for _, mask in events):
            raise OSError(errno.EIO, "pidfd poll error")
        return not events

    def close(self) -> None:
        """Release this handle's owned descriptors, never signal a process."""
        self.resources.close()


class LinuxProcIO:
    """Explicit Linux-only read backend; construction does not enumerate proc."""

    def __init__(self) -> None:
        """Require Linux pidfd support; no numeric-PID fallback is provided.

        Raises:
            RuntimeError: Required OS APIs are unavailable.
        """
        if (
            sys.platform != "linux"
            or not hasattr(os, "pidfd_open")
            or not hasattr(select, "poll")
        ):
            raise RuntimeError(
                "Linux pidfd/poll support required; M2 acceptance pending"
            )

    def pids(self) -> Iterator[int]:
        """Yield all visible numeric proc entries without credential prefiltering."""
        with os.scandir("/proc") as entries:
            for entry in entries:
                if entry.name.isascii() and entry.name.isdecimal():
                    yield int(entry.name)

    def pin(self, pid: int) -> ProcHandle:
        """Open a real stable handle only when explicitly called by a live user."""
        return LinuxHandle(pid)

    def context(self) -> HostContext:
        """Read actual collector context only during explicitly requested acquisition.

        Returns:
            Raw collector observation and boot/time namespace, without trust credit.
        Raises:
            OSError: A Linux identity cannot be read.
        """
        pid = os.getpid()
        handle = self.pin(pid)
        try:
            namespace = handle.namespace()
        finally:
            handle.close()
        return HostContext(
            observe_process(self, pid, namespace),
            Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            os.readlink("/proc/self/ns/time"),
        )

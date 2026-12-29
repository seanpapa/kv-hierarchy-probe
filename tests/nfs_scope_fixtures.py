# SPDX-License-Identifier: Apache-2.0
"""Synthetic proc/FD/clock fixtures; no real process, namespace or clock samples.

The maintainer's reviewed scope-collector fixtures, with imports pointed at
the SDK copies.
"""

# Standard
from typing import Iterator

# First Party
from kvprobe.nfs_proc_source import HostContext, Namespace, Observation, ProcHandle
from kvprobe.nfs_scope_collector import Binding

TARGET = Namespace(1, 77, "mnt:[77]")
OUTER = Namespace(1, 11, "mnt:[11]")


def stat(pid: int, parent: int, start: int) -> str:
    """Return fabricated stat text for parser contract tests."""
    return f"{pid} (synthetic proc) " + " ".join(
        ["S", str(parent)] + ["0"] * 17 + [str(start)]
    )


def status(pid: int, parent: int, uid: int) -> str:
    """Return fabricated status text with an exact UID quartet."""
    return f"Pid:\t{pid}\nPPid:\t{parent}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"


def binding() -> Binding:
    """Build a wholly synthetic static registration; hashes identify fixture bytes."""
    from hashlib import sha256

    owner = {"pid": 10, "uid": 0, "start_ticks": 100}
    actor = {"pid": 20, "uid": 1000, "start_ticks": 120}
    collector = {"pid": 99, "uid": 0, "start_ticks": 90}
    return Binding(
        sha256(b"synthetic bundle, never measured").hexdigest(),
        "synthetic-group",
        "op-0002",
        "synthetic-transaction",
        "11111111-1111-4111-8111-111111111111",
        "time:[7]",
        TARGET,
        OUTER,
        owner,
        actor,
        collector,
        (owner, actor),
    )


class Clock:
    """Deterministic test nanoseconds, not a hardware clock observation."""

    def __init__(self, step: int = 1) -> None:
        self.value = 1000
        self.step = step

    def now(self) -> int:
        """Advance the fake clock by its configured fixture step."""
        self.value += self.step
        return self.value


class Handle:
    """Scripted owned handle; all calls/errors are synthetic and inspectable."""

    def __init__(
        self, pid: int, parent: int, start: int, uid: int, namespace: Namespace
    ) -> None:
        self.pid = pid
        self.parent = parent
        self.start = start
        self.uid = uid
        self.stats: list[str | OSError] = [stat(pid, parent, start)] * 2
        self.namespaces: list[Namespace | OSError] = [namespace] * 2
        self.status_value: str | OSError = status(pid, parent, uid)
        self.alive_value: bool | OSError = True
        self.mount_value = (
            "1 0 0:9 / /synthetic rw - nfs4 fixture:/export "
            "rw,proto=rdma,nosharecache\n"
        )
        self.calls: list[str] = []
        self.closed = False

    def stat(self) -> str:
        """Read the next fake stat bracket."""
        self.calls.append("stat")
        value = self.stats.pop(0)
        if isinstance(value, OSError):
            raise value
        return value

    def status(self) -> str:
        """Read fake credentials only when the observer decides inside first."""
        self.calls.append("status")
        if isinstance(self.status_value, OSError):
            raise self.status_value
        return self.status_value

    def namespace(self) -> Namespace:
        """Read the next fake namespace FD identity."""
        self.calls.append("namespace")
        value = self.namespaces.pop(0)
        if isinstance(value, OSError):
            raise value
        return value

    def mountinfo(self) -> str:
        """Read fake owner metadata, never a measured filesystem."""
        self.calls.append("mountinfo")
        return self.mount_value

    def alive(self) -> bool:
        """Read the fake pinned-liveness result."""
        self.calls.append("alive")
        if isinstance(self.alive_value, OSError):
            raise self.alive_value
        return self.alive_value

    def close(self) -> None:
        """Mark only this fake handle closed."""
        self.closed = True


class Source:
    """Two explicit synthetic PID scans; no UID-filtered acquisition path exists."""

    def __init__(self) -> None:
        self.lists: list[list[int | OSError]] = [[30, 20, 10], [10, 30, 20]]
        self.pass_index = 0
        self.pin_counts: dict[int, int] = {}
        self.handles: list[Handle] = []
        self.plans: dict[int, list[Handle | OSError]] = {}
        raw = Observation(
            99,
            stat(99, 0, 90),
            OUTER,
            status(99, 0, 0),
            None,
            stat(99, 0, 90),
            OUTER,
            True,
            None,
        )
        self.contexts = [
            HostContext(raw, binding().boot_id, binding().time_namespace)
        ] * 2
        self.context_index = 0

    def pids(self) -> Iterator[int]:
        """Yield a full fixture enumeration, including outside/foreign processes."""
        rows = self.lists[min(self.pass_index, len(self.lists) - 1)]
        self.pass_index += 1
        for value in rows:
            if isinstance(value, OSError):
                raise value
            yield value

    def pin(self, pid: int) -> ProcHandle:
        """Return a scripted fake handle or the actual scripted OS error."""
        count = self.pin_counts.get(pid, 0)
        self.pin_counts[pid] = count + 1
        if pid in self.plans:
            plan = self.plans[pid]
            value = plan[min(count, len(plan) - 1)]
            if isinstance(value, OSError):
                raise value
            handle = value
        else:
            handle = Handle(
                pid,
                0 if pid in (10, 30) else 10,
                {10: 100, 20: 120, 30: 130}.get(pid, 140),
                {10: 0, 20: 1000, 30: 777}.get(pid, 1001),
                OUTER if pid == 30 else TARGET,
            )
        self.handles.append(handle)
        return handle

    def context(self) -> HostContext:
        """Return fake collector clock/credential provenance."""
        result = self.contexts[min(self.context_index, len(self.contexts) - 1)]
        self.context_index += 1
        return result

# SPDX-License-Identifier: Apache-2.0
"""Parent-side process and tier observations for Gate session records.

Used by the G4 common-quiet adapter and the G5 family adapter during a live
run. It adds observations; it changes no command, timeout or cleanup.

* ``observed_bounded`` wraps ``run_sweep.bounded``. It reads the monotonic
  clock before the call and after it returns, and reads the child's start
  ticks from ``/proc/<pid>/stat`` while the child runs (the pid comes from the
  ``<log>.process.json`` receipt that ``bounded`` writes right after start).
  The times are outer bounds: the child starts after ``started_ns`` and has
  been reaped before ``ended_ns``. One JSON file per call is written
  exclusively to the record directory as ``<log name>.json``.
* ``observe_tier`` stats a tier directory and counts its entries. Callers use
  it after the tier is created and before the first serving process starts.

Nothing here decides a Gate.
"""

# Standard
from collections.abc import Callable
from pathlib import Path
from typing import Any
import json
import os
import threading
import time

OBSERVER_VERSION = "0.1.0-experimental"
POLL_SECONDS = 0.005


def start_ticks(stat: str) -> int:
    """Return field 22 (start time in clock ticks) of one ``/proc/<pid>/stat``.

    Args:
        stat: Raw stat text.

    Returns:
        Start ticks.

    Raises:
        ValueError: The line is malformed.
    """
    fields = stat[stat.rindex(")") + 1 :].split()
    return int(fields[19])


def _write_new(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _watch(
    receipt: Path, proc: Path, found: dict[str, Any], stop: threading.Event
) -> None:
    """Fill ``found`` with pid and start ticks while the child is alive."""
    while not stop.is_set():
        try:
            pid = json.loads(receipt.read_bytes())["pid"]
        except (OSError, ValueError, KeyError):
            time.sleep(POLL_SECONDS)
            continue
        found["pid"] = pid
        try:
            found["start_ticks"] = start_ticks((proc / str(pid) / "stat").read_text())
        except (OSError, ValueError):
            found["start_ticks"] = None
        return


def observed_bounded(
    bounded: Callable[..., dict[str, Any]],
    record_dir: Path,
    proc: Path = Path("/proc"),
    clock: Callable[[], int] = time.monotonic_ns,
) -> Callable[..., dict[str, Any]]:
    """Wrap ``run_sweep.bounded`` to record process identity and times.

    Args:
        bounded: The unchanged bounded runner.
        record_dir: Directory for the records; created (one level) on first
            write. Its parent must already exist.
        proc: Proc root (tests replace it).
        clock: Monotonic clock in ns (tests replace it).

    Returns:
        A runner with the same arguments and return value. After the call,
        ``<record_dir>/<log name>.json`` holds ``pid`` and ``start_ticks``
        (null when not read while the child ran), ``started_ns``,
        ``ended_ns``, ``clock`` and ``lifecycle_pid`` (the pid ``bounded``
        returned, or null when it raised). The record is written even when
        ``bounded`` raises; the exception still propagates.

    Raises:
        FileExistsError: A record for the same log name exists.
    """

    def run(argv: list[str], log: Path, seconds: float, grace: int) -> dict[str, Any]:
        log = Path(log)
        found: dict[str, Any] = {"pid": None, "start_ticks": None}
        stop = threading.Event()
        watcher = threading.Thread(
            target=_watch,
            args=(log.with_name(log.name + ".process.json"), proc, found, stop),
            daemon=True,
        )
        started = clock()
        watcher.start()
        result = None
        try:
            result = bounded(argv, log, seconds, grace)
            return result
        finally:
            ended = clock()
            stop.set()
            watcher.join()
            _write_new(
                record_dir / (log.name + ".json"),
                {
                    "session_observer_version": OBSERVER_VERSION,
                    "log": log.name,
                    "pid": found["pid"],
                    "start_ticks": found["start_ticks"],
                    "started_ns": started,
                    "ended_ns": ended,
                    "clock": "CLOCK_MONOTONIC",
                    "lifecycle_pid": None if result is None else result.get("pid"),
                    "bounds": "parent clock before start and after reaping",
                },
            )

    return run


def observe_tier(tier: Path, record: Path) -> dict[str, Any]:
    """Stat a fresh tier and write ``{device, inode, entries_at_start}``.

    Args:
        tier: Tier directory, already created, before any serving process.
        record: New JSON path (written exclusively).

    Returns:
        The written observation.

    Raises:
        OSError: The tier cannot be read or the record exists.
    """
    stat = os.stat(tier)
    value = {
        "session_observer_version": OBSERVER_VERSION,
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "entries_at_start": len(os.listdir(tier)),
    }
    _write_new(Path(record), value)
    return value

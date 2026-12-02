# SPDX-License-Identifier: Apache-2.0
"""Experimental NFS WRITE observations; no store-ready or serving verdict."""

# Standard
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

# Local
from .nfs_bundle import capture_snapshot, read_artifact, read_snapshot
from .nfs_observation import (
    RPC_FIELDS,
    MountCounters,
    NfsObservationError,
    counter_delta,
    parse_mountstats,
)

WRITE_RPC_FIELDS = tuple(name.replace("read_", "write_", 1) for name in RPC_FIELDS)


@dataclass(frozen=True)
class WriteMountCounters:
    """A validated READ/byte snapshot and its separate nine WRITE RPC counters."""

    mount: MountCounters
    write_rpc_counts: tuple[int, ...]


def _decoded_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise NfsObservationError("duplicate write-window JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise NfsObservationError("non-finite write-window JSON value: " + value)


def _interval(value: Any) -> tuple[int, int]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(type(x) is not int or x < 0 for x in value)
        or value[0] >= value[1]
    ):
        raise NfsObservationError("invalid write-window interval")
    return value[0], value[1]


def _write_counters(root: Path, snapshot: dict[str, Any]) -> WriteMountCounters:
    try:
        text = read_artifact(root, snapshot["raw"]["mountstats"]).decode()
    except UnicodeError as exc:
        raise NfsObservationError("mountstats is not UTF-8") from exc
    return parse_write_mountstats(text, snapshot["mountpoint"])


def parse_write_mountstats(text: str, mountpoint: str) -> WriteMountCounters:
    """Read WRITE RPC counters from exactly one statvers=1.1 RDMA mount.

    Args:
        text: Original Linux mountstats text, including READ and WRITE rows.
        mountpoint: Exact decoded mountpoint; a parent path does not match.

    Returns:
        Existing READ/byte observations plus the selected mount's WRITE row.
        Missing WRITE counters are unavailable, never synthesized as zero.

    Raises:
        NfsObservationError: Invalid mount identity/transport, unsupported
            READ layout, or a missing, duplicated or malformed WRITE row.

    Notes:
        The sixth bytes counter is server-write payload. WRITE RPC sent bytes
        include protocol overhead and cannot replace it. Neither is a claim
        of server-media persistence or entry readiness.
    """
    if not isinstance(text, str) or not isinstance(mountpoint, str):
        raise NfsObservationError("mountstats and mountpoint must be text")
    mount = parse_mountstats(text, mountpoint)
    header = re.compile(
        r"^device (.+) mounted on (.+) with fstype (\S+)(?: statvers=(\S+))?$"
    )
    selected = False
    rows: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("device "):
            match = header.fullmatch(line)
            selected = bool(match and _decoded_path(match[2]) == mountpoint)
        elif selected and line.split()[:1] == ["WRITE:"]:
            rows.append(line.split()[1:])
    if len(rows) != 1:
        raise NfsObservationError("expected one WRITE RPC row for the selected mount")
    values = rows[0]
    if len(values) != 9 or any(not re.fullmatch(r"[0-9]+", x) for x in values):
        raise NfsObservationError(
            "unsupported WRITE RPC layout: expected nine counters"
        )
    return WriteMountCounters(mount, tuple(int(x) for x in values))


def write_counter_delta(
    before: WriteMountCounters, after: WriteMountCounters
) -> dict[str, int]:
    """Recompute byte, READ and WRITE changes without qualifying a store.

    Args:
        before: Parsed snapshot before the caller's controlled interval.
        after: Parsed snapshot after that interval on the same mount.

    Returns:
        Separate byte/READ/WRITE deltas, including WRITE errors/timeouts and
        transmissions. Retransmissions are not hidden or subtracted away.

    Raises:
        NfsObservationError: Mount/options/transport/age changes or a backwards
            byte, READ or WRITE counter. No negative delta is clamped to zero.
    """
    delta = counter_delta(before.mount, after.mount)
    values = [
        b - a
        for a, b in zip(before.write_rpc_counts, after.write_rpc_counts, strict=True)
    ]
    if any(x < 0 for x in values):
        raise NfsObservationError("WRITE counter reset or backwards counter")
    delta.update(zip(WRITE_RPC_FIELDS, values, strict=True))
    return delta


def capture_write_window(
    bundle_dir: Path,
    mountpoint: str,
    request_id: str,
    operation: Callable[[], None],
) -> dict[str, str]:
    """Retain a controlled callback bracket with original WRITE proc snapshots.

    Args:
        bundle_dir: Existing writable directory outside the measured mount.
        mountpoint: Exact NFS/RDMA mountpoint.
        request_id: Alphanumeric/underscore/hyphen prefix, at most 64 characters.
        operation: Synchronous callback returning None. The caller separately
            records first-output timing and any asynchronous store-ready proof,
            and includes all relevant waits in this bracket. Use an outer
            process deadline: this helper cannot interrupt a blocked callback.

    Returns:
        Hash-bound reference to an exclusive write-window JSON record. Callback
        errors are recorded with both snapshots; a returned reference does not
        indicate that the callback succeeded or that the entry was stored.

    Raises:
        NfsObservationError: Unsafe ID, malformed snapshot or unavailable WRITE
            counters. Initial WRITE availability is checked before the callback.
        OSError: Proc/output access failure or an existing artifact. Partial
            originals are retained; an existing record is never replaced.
    """
    if (
        not isinstance(request_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", request_id)
        or not callable(operation)
    ):
        raise NfsObservationError("invalid write-window ID or callback")
    root = Path(bundle_dir).resolve(strict=True)
    if (
        not isinstance(mountpoint, str)
        or not mountpoint.startswith("/")
        or root.is_relative_to(Path(mountpoint).resolve())
    ):
        raise NfsObservationError("unsafe write-window output or mountpoint")
    name = request_id + ".write-window.json"
    # Reserve before any callback or snapshot; failed preparations stay visible.
    with (root / name).open("xb") as stream:
        before = capture_snapshot(root, mountpoint, request_id + "-write-before")
        _write_counters(root, read_snapshot(root, before))
        started = time.monotonic_ns()
        error = None
        try:
            if operation() is not None:
                raise NfsObservationError("write-window callback must return None")
        except Exception as exc:
            error = type(exc).__name__ + ": " + str(exc)
        ended = time.monotonic_ns()
        after = capture_snapshot(root, mountpoint, request_id + "-write-after")
        record = {
            "nfs_write_capture_version": "0.1.0-experimental",
            "kind": "nfs_write_window",
            "request_id": request_id,
            "before": before,
            "after": after,
            "operation_interval_ns": [started, ended],
            "callback_error": error,
            "serving_verification": "not_assessed",
            "gate3": "not_assessed",
        }
        data = (json.dumps(record, indent=2, allow_nan=False) + "\n").encode()
        stream.write(data)
    return {"path": name, "sha256": sha256(data).hexdigest()}


def replay_write_window(bundle_dir: Path, reference: dict[str, str]) -> dict[str, Any]:
    """Reparse retained WRITE originals without querying the replay host.

    Args:
        bundle_dir: Extracted artifact directory; no archive is extracted here.
        reference: Hash-bound write-window record returned by capture.

    Returns:
        Recomputed deltas, original intervals and callback-error status. This is
        observation only: no expected-byte tolerance, file/KV/source ownership,
        namespace exclusion, store-ready, G1 or G3 verdict is inferred.

    Raises:
        NfsObservationError: Malformed or unsupported records, unsafe paths,
            changed hashes, interval/clock/namespace/mount changes or resets.
        OSError: Required originals are unavailable.
    """
    root = Path(bundle_dir).resolve(strict=True)
    try:
        record = json.loads(
            read_artifact(root, reference),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, UnicodeError) as exc:
        raise NfsObservationError("unreadable write-window record") from exc
    fields = {
        "nfs_write_capture_version",
        "kind",
        "request_id",
        "before",
        "after",
        "operation_interval_ns",
        "callback_error",
        "serving_verification",
        "gate3",
    }
    if not isinstance(record, dict) or set(record) != fields:
        raise NfsObservationError("unexpected or missing write-window fields")
    if (
        record["nfs_write_capture_version"] != "0.1.0-experimental"
        or record["kind"] != "nfs_write_window"
        or record["serving_verification"] != "not_assessed"
        or record["gate3"] != "not_assessed"
        or not isinstance(record["request_id"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", record["request_id"])
        or (
            record["callback_error"] is not None
            and (
                not isinstance(record["callback_error"], str)
                or not record["callback_error"]
            )
        )
    ):
        raise NfsObservationError("unsupported write-window contract")
    before = read_snapshot(root, record["before"])
    after = read_snapshot(root, record["after"])
    for key in ("clock_domain", "mount_namespace", "mountpoint", "identity"):
        if before[key] != after[key]:
            raise NfsObservationError("write-window clock, namespace or mount changed")
    start, end = _interval(record["operation_interval_ns"])
    if (
        not before["capture_interval_ns"][1]
        <= start
        < end
        <= after["capture_interval_ns"][0]
    ):
        raise NfsObservationError("write operation is outside its snapshot interval")
    delta = write_counter_delta(
        _write_counters(root, before), _write_counters(root, after)
    )
    return {
        "nfs_write_capture_version": "0.1.0-experimental",
        "request_id": record["request_id"],
        "status": "callback_error"
        if record["callback_error"] is not None
        else "observed",
        "callback_error": record["callback_error"],
        "operation_interval_ns": record["operation_interval_ns"],
        "capture_interval_ns": [
            before["capture_interval_ns"][0],
            after["capture_interval_ns"][1],
        ],
        "clock_domain": before["clock_domain"],
        "mount_namespace": before["mount_namespace"],
        "identity": before["identity"],
        "counter_delta": delta,
        "serving_verification": "not_assessed",
        "gate3": "not_assessed",
    }

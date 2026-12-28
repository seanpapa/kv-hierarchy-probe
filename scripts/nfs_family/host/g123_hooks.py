# SPDX-License-Identifier: Apache-2.0
"""Host hooks for the CPU-on G1-G3 role campaign.

Implements ``kvprobe.nfs_role_producer.RoleHooks`` for the tiny reference
session and for the separate cache-disabled recompute process. Records are
produced while each attempt runs; nothing is converted from G4/G5 captures.

* Reads: the G5 strict ``O_DIRECT`` recorder, plus the digest of the buffer
  each read filled (physical-KV check against the stored buffer).
* Writes: each store's disk-backend write with its buffer digest. The
  completed byte count is the stored file size after the write returned,
  recorded as such (the backend API does not return a count).
* GPU: compute processes on the selected GPU from an injected command runner.
"""

# Standard
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any
import json
import os
import threading
import time

# Third Party
from g5_hooks import DirectReadRecorder, self_identity
from kvprobe.nfs_envelope_producer import ReadLedger

GPU_QUERY = [
    "nvidia-smi",
    "--query-compute-apps=pid,gpu_uuid",
    "--format=csv,noheader",
]


def gpu_snapshot(run: Callable[[list[str]], str], gpu_uuid: str) -> dict[str, Any]:
    """Return ``{observed_ns, pids}`` for compute processes on one GPU.

    Args:
        run: Executes the query and returns stdout; raises on failure.
        gpu_uuid: Selected GPU.

    Returns:
        Sorted PIDs on that GPU and the observation time.

    Raises:
        ValueError: A malformed inventory row.
    """
    out = run(list(GPU_QUERY))
    observed = time.monotonic_ns()
    pids = []
    for line in out.splitlines():
        if not line.strip():
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != 2:
            raise ValueError("malformed GPU inventory row")
        if fields[1] == gpu_uuid:
            pids.append(int(fields[0]))
    return {"observed_ns": observed, "pids": sorted(pids)}


class RoleRecorder(DirectReadRecorder):
    """G5 direct-read recorder plus write capture and read-buffer digests."""

    def __init__(self, tier: Path, proc: Path = Path("/proc")) -> None:
        """Bind the measured tier.

        Args:
            tier: Fresh measured directory.
            proc: Proc root, replaceable in tests.
        """
        super().__init__(tier, proc)
        self.capturing: str | None = None
        self.writes: list[dict[str, Any]] = []
        self.buffers: dict[str, str] = {}
        self.write_lock = threading.Lock()

    def install(self, backend: type) -> None:
        """Install the G5 read/write hooks, then wrap writes for capture.

        Args:
            backend: Disk backend class with ``write_file(buffer, path)``.
        """
        super().install(backend)
        inner = backend.write_file
        recorder = self

        def write(instance: Any, buffer: Any, path: str) -> Any:
            if recorder.capturing is None:
                return inner(instance, buffer, path)
            view = memoryview(buffer)
            row: dict[str, Any] = {
                "path": str(Path(path)),
                "requested_bytes": view.nbytes,
                "completed_bytes": None,
                "outcome": "raised",
                "buffer_sha256": sha256(view).hexdigest(),
                "started_ns": time.monotonic_ns(),
                "ended_ns": None,
            }
            view.release()
            try:
                result = inner(instance, buffer, path)
                row["outcome"] = "returned"
                return result
            finally:
                row["ended_ns"] = time.monotonic_ns()
                with recorder.write_lock:
                    recorder.writes.append(row)

        backend.write_file = write

    def read(self, backend: Any, buffer: Any, path: str) -> None:
        """Strict direct read (G5 recorder), then keep the buffer digest.

        Args:
            backend: Backend instance with ``use_odirect=True``.
            buffer: Filled buffer.
            path: Stored file.
        """
        ledger = self.ledger
        super().read(backend, buffer, path)
        if ledger is not None:
            self.buffers[ledger.batch_id] = sha256(memoryview(buffer)).hexdigest()


class ServingRoleHooks:
    """``RoleHooks`` for the CPU-on serving session."""

    def __init__(
        self,
        session: Any,
        recorder: RoleRecorder,
        scope_frame: Callable[[str], dict[str, Any]],
        scope_owner: Callable[[], dict[str, int] | None],
        gpu: Callable[[], dict[str, Any]],
        *,
        ready_seconds: int,
        proc: Path = Path("/proc"),
    ) -> None:
        """Bind the session and host callables.

        Args:
            session: Running session with ``engine``, ``cpu``, ``root``,
                ``begin(label)``, ``ready(label, seconds)``, ``after(label)``.
            recorder: Recorder installed on the session's disk backend.
            scope_frame: Root-side M2 frame source.
            scope_owner: Controlling owner identity.
            gpu: Returns a GPU snapshot.
            ready_seconds: Store completion bound.
            proc: Proc root, replaceable in tests.
        """
        self.session, self.recorder = session, recorder
        self.frame, self.owner, self.gpu = scope_frame, scope_owner, gpu
        self.ready_seconds, self.proc = ready_seconds, proc
        self.label: str | None = None

    def process_identity(self) -> dict[str, int]:
        """This process identity from /proc."""
        return self_identity(self.proc)

    def cache_disabled(self) -> bool | None:
        """Not a recompute process."""
        return None

    def serving_runtime(self) -> dict[str, Any]:
        """The session's actual runtime record."""
        return json.loads((self.session.root / "actual-runtime.json").read_bytes())

    def gpu_snapshot(self) -> dict[str, Any]:
        """Selected-GPU compute processes."""
        return self.gpu()

    def begin_store(self, attempt: dict[str, str]) -> None:
        """Start a labelled store phase and capture its writes."""
        self.label = "store-" + attempt["attempt_id"]
        self.session.begin(self.label)
        self.recorder.writes = []
        self.recorder.capturing = attempt["entry_id"]

    def finish_store(self, attempt: dict[str, str]) -> dict[str, Any]:
        """Wait for store completion and return the writes and readiness."""
        label = self.label or "store-" + attempt["attempt_id"]
        try:
            self.session.ready(label, self.ready_seconds)
            ready = time.monotonic_ns()
        finally:
            self.recorder.capturing = None
            self.session.after(label)
        calls = []
        for row in self.recorder.writes:
            path = Path(row["path"])
            size = path.stat().st_size if path.is_file() else None
            calls.append({**row, "completed_bytes": size})
        return {"write_calls": calls, "ready_ns": ready}

    def clear_upper_tier(self, attempt_id: str) -> bool:
        """Public CPU-cache clear; True only when no key remains."""
        self.session.cpu.clear()
        return not list(self.session.cpu.get_keys())

    def open_ledger(
        self, attempt: dict[str, str], stored_path: str | None
    ) -> ReadLedger:
        """Label the hit phase and key the ledger by the stored path."""
        self.session.begin("hit-" + attempt["attempt_id"])
        keys = (
            {}
            if stored_path is None
            else {str(Path(stored_path)): (attempt["attempt_id"], attempt["entry_id"])}
        )
        ledger = ReadLedger(attempt["attempt_id"], keys)
        self.recorder.ledger = ledger
        return ledger

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Remove the hook; True when it was active for this ledger."""
        active = self.recorder.ledger is ledger
        self.recorder.ledger = None
        self.session.after("hit-" + ledger.batch_id)
        return True if active else None

    def read_buffer_sha256(self, attempt_id: str) -> str | None:
        """Buffer digest recorded for this attempt's read."""
        return self.recorder.buffers.get(attempt_id)

    def scope_frame(self, attempt_id: str) -> dict[str, Any]:
        """Root-side scope frame."""
        return self.frame(attempt_id)

    def scope_owner(self) -> dict[str, int] | None:
        """Owner identity."""
        return self.owner()

    def worker_id(self) -> str | None:
        """Engine-core client type and process."""
        core = getattr(self.session.engine, "engine_core", None)
        return None if core is None else type(core).__name__ + "@" + str(os.getpid())

    def runtime(self) -> dict[str, Any]:
        """M4 runtime values from the actual-runtime record."""
        actual = self.serving_runtime()
        odirect = actual.get("use_odirect")
        scheduler = getattr(
            getattr(self.session.engine, "vllm_config", None), "scheduler_config", None
        )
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


class RecomputeRoleHooks:
    """``RoleHooks`` subset for the separate cache-disabled recompute process."""

    def __init__(
        self,
        engine: Any,
        gpu: Callable[[], dict[str, Any]],
        proc: Path = Path("/proc"),
    ) -> None:
        """Bind the recompute engine.

        Args:
            engine: Public engine; its config is read for ``cache_disabled``.
            gpu: Returns a GPU snapshot.
            proc: Proc root, replaceable in tests.
        """
        self.engine, self.gpu, self.proc = engine, gpu, proc

    def process_identity(self) -> dict[str, int]:
        """This process identity from /proc."""
        return self_identity(self.proc)

    def cache_disabled(self) -> bool | None:
        """True only when prefix caching is off and no KV transfer is set."""
        config = getattr(self.engine, "vllm_config", None)
        cache = getattr(config, "cache_config", None)
        if config is None or cache is None:
            return None
        return (
            getattr(cache, "enable_prefix_caching", None) is False
            and getattr(config, "kv_transfer_config", "unknown") is None
        )

    def serving_runtime(self) -> None:
        """Not a serving process."""
        return None

    def gpu_snapshot(self) -> dict[str, Any]:
        """Selected-GPU compute processes."""
        return self.gpu()

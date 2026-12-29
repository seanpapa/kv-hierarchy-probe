# SPDX-License-Identifier: Apache-2.0
"""Synthetic G1-G3 role campaigns; nothing here is measured.

A synthetic family contract (quiet 1 ns so tests do not sleep), fake engine,
fake host hooks and mocked /proc counters drive the real producer, seal and
offline qualification. Any decision reached is a synthetic decision.
"""

# Standard
from hashlib import sha256
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

# First Party
from kvprobe.nfs_envelope_producer import ReadLedger, seal_campaign
from kvprobe.nfs_family_contract import family_contract_sha256, write_family_contract
from kvprobe.nfs_role_plan import write_role_plan
from kvprobe.nfs_role_producer import prepare_campaign, run_role_process

# Local
from nfs_envelope_fixtures import (
    BOOT,
    DIRECT_READ,
    FAMILY,
    INPUTS,
    MOUNT,
    OWNER,
    RECOMPUTE,
    SERVER,
    TOKENS,
    params,
    proc,
)
from test_nfs_family_contract import SERVING, decided

ENTRY = 8192
WARMUP = [7] * 31
DOMAIN = {"boot_id": BOOT, "time_namespace": "time:[200]"}


def encoded(value: Any) -> bytes:
    """Canonical JSON bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def contract(root: Path, **measurement: Any) -> dict[str, Any]:
    """Write a synthetic family contract for the tiny G4/G5 geometry."""
    spec = decided()
    spec["common"]["warmup"]["prompt_token_ids_sha256"] = sha256(
        encoded({"prompt_token_ids": WARMUP})
    ).hexdigest()
    spec["common"]["measurement"]["quiet_min_ns"] = measurement.get("quiet_min_ns", 1)
    return write_family_contract(root / "family.json", spec)


def plan_spec(
    family: dict[str, Any], gate: str, entries: list[str], **workload: Any
) -> dict[str, Any]:
    """A role plan specification; workload values default to small synthetic ones."""
    if gate == "G1":
        load = {"entries": 1}
    elif gate == "G2":
        load = {"context_tokens": 33, "pair_count": workload.get("pair_count", 2)}
    else:
        load = {
            "expected_reuses": 2,
            "entry_count": workload.get("entry_count", len(entries)),
            "reuse_attempts_per_entry": workload.get("reuse_attempts_per_entry", 2),
            "cost_boundary": workload.get(
                "cost_boundary", {"store_end": "ready", "clear": "excluded"}
            ),
        }
    return {
        "family_contract_sha256": family_contract_sha256(family),
        "gate": gate,
        "provenance": workload.get("provenance", "synthetic"),
        "entries": [
            {
                "entry_id": e,
                "prompt_sha256": sha256(encoded(INPUTS[e])).hexdigest(),
                "context_tokens": 33,
            }
            for e in entries
        ],
        "workload": load,
        "process_order": ["recompute", "serving"],
        "budget": {
            "recompute_seconds": 60,
            "serving_seconds": 60,
            "retrieval_seconds": 60,
            "max_retries": 0,
        },
        "attempts": None,
    }


class Hooks:
    """Fake host hooks. ``faults`` names stages or behaviours to break."""

    def __init__(
        self, kind: str, state: dict[str, Any], faults: tuple[str, ...] = ()
    ) -> None:
        self.kind, self.state, self.faults = kind, state, faults
        self.identity = dict(SERVER if kind == "serving" else RECOMPUTE)
        self.storing: str | None = None
        self.writes: list[dict[str, Any]] = []
        self.ledger: ReadLedger | None = None
        self.paths: dict[str, str] = {}
        self.buffers: dict[str, str] = {}
        self.attempt: str | None = None

    def process_identity(self) -> dict[str, int]:
        """Return the fake identity."""
        return dict(self.identity)

    def cache_disabled(self) -> bool | None:
        """Recompute cache state."""
        return None if "cache-unknown" in self.faults else True

    def serving_runtime(self) -> dict[str, Any] | None:
        """Actual runtime record."""
        return None if "runtime-missing" in self.faults else dict(SERVING)

    def gpu_snapshot(self) -> dict[str, Any] | None:
        """Only this process on the GPU, unless a fault adds another."""
        if "gpu-missing" in self.faults:
            return None
        pids = [self.identity["pid"]]
        if "gpu-shared" in self.faults:
            pids.append(9999)
        return {"observed_ns": time.monotonic_ns(), "pids": pids}

    def begin_store(self, attempt: dict[str, str]) -> None:
        """Start recording writes."""
        self.storing = attempt["entry_id"]
        self.writes = []

    def write(self, entry: str) -> None:
        """Called by the engine while storing."""
        start = time.monotonic_ns()
        path = MOUNT + "/" + entry + ".kv"
        self.paths[entry] = path
        complete = "short-write" not in self.faults
        self.writes.append(
            {
                "path": path,
                "requested_bytes": ENTRY,
                "completed_bytes": ENTRY if complete else ENTRY // 2,
                "outcome": "returned",
                "buffer_sha256": sha256(entry.encode()).hexdigest(),
                "started_ns": start,
                "ended_ns": time.monotonic_ns(),
            }
        )

    def finish_store(self, attempt: dict[str, str]) -> dict[str, Any]:
        """Return the recorded write and readiness."""
        self.storing = None
        ready = None if "no-ready" in self.faults else time.monotonic_ns()
        if "late-ready" in self.faults:
            ready = time.monotonic_ns() + 10**15
        return {"write_calls": list(self.writes), "ready_ns": ready}

    def clear_upper_tier(self, attempt_id: str) -> bool:
        """Report the clear."""
        if "clear-fails" in self.faults:
            raise RuntimeError("synthetic clear failure")
        return "clear-left" not in self.faults

    def open_ledger(self, attempt: dict[str, str], stored: str | None) -> ReadLedger:
        """Ledger keyed by the stored path."""
        self.attempt = attempt["attempt_id"]
        keys = (
            {}
            if stored is None
            else {stored: (attempt["attempt_id"], attempt["entry_id"])}
        )
        self.ledger = ReadLedger(attempt["attempt_id"], keys)
        return self.ledger

    def read(self, entry: str) -> None:
        """Called by the engine during an NFS-hit request."""
        if "no-read" in self.faults:
            return
        start = time.monotonic_ns()
        time.sleep(0.0005)
        path = self.paths.get(entry, MOUNT + "/" + entry + ".kv")
        size = ENTRY // 2 if "short-read" in self.faults else ENTRY
        self.state["read"] = self.state.get("read", 0) + size
        self.state["read_ops"] = self.state.get("read_ops", 0) + 1
        self.state["read_trans"] = self.state.get("read_trans", 0) + 1
        if "rpc-timeout" in self.faults:
            self.state["read_timeouts"] = self.state.get("read_timeouts", 0) + 1
        other = "foreign-read" in self.faults
        assert self.ledger is not None
        self.ledger.record(
            key=path,
            pid=9999 if other else SERVER["pid"],
            start_ticks=1 if other else SERVER["start_ticks"],
            path=path,
            fd_flags=DIRECT_READ,
            file_major_minor="0:55",
            requested_bytes=ENTRY,
            completed_bytes=size,
            outcome="returned",
            started_ns=start,
            ended_ns=time.monotonic_ns(),
        )
        digest = sha256(("other" if "wrong-bytes" in self.faults else entry).encode())
        self.buffers[self.attempt or ""] = digest.hexdigest()

    def close_ledger(self, ledger: ReadLedger) -> bool | None:
        """Every read seen."""
        self.ledger = None
        return True

    def read_buffer_sha256(self, attempt_id: str) -> str | None:
        """Buffer digest of the attempt's read."""
        return self.buffers.get(attempt_id)

    def scope_frame(self, attempt_id: str) -> dict[str, Any]:
        """Owner and server only, unless a stranger fault is set."""
        processes = [dict(OWNER), dict(SERVER)]
        if "stranger" in self.faults:
            processes.append({"pid": 9999, "start_ticks": 1})
        return {
            "observed_ns": time.monotonic_ns(),
            "processes": processes,
            "collection_errors": [],
        }

    def scope_owner(self) -> dict[str, int]:
        """Owner identity."""
        return dict(OWNER)

    def worker_id(self) -> str:
        """Worker identity."""
        return "engine-core-0"

    def runtime(self) -> dict[str, Any]:
        """M4 runtime values."""
        return {
            "io_mode": "direct",
            "tensor_parallel_size": 1,
            "local_cpu": True,
            "allocator_bytes": 16384,
            "max_num_seqs": 1,
        }


class Engine:
    """Fake engine: stores, reads or recomputes in the first step."""

    def __init__(self, hooks: Hooks, wrong: bool = False, slow: bool = False) -> None:
        self.hooks, self.wrong, self.slow = hooks, wrong, slow
        self.pending: list[tuple[str, str, str | None]] = []
        self.frames = 0
        self.entries = {tuple(v["prompt_token_ids"]): k for k, v in INPUTS.items()}

    def has_unfinished_requests(self) -> bool:
        """Queue state."""
        return bool(self.pending)

    def add_request(self, request_id: str, prompt: Any, sampling: Any) -> str:
        """Queue a request."""
        entry = self.entries.get(tuple(prompt["prompt_token_ids"]))
        self.pending.append((request_id, "engine-" + request_id, entry))
        self.frames = 0
        return "engine-" + request_id

    def step(self) -> list[Any]:
        """Do the I/O in frame 1; finish in frame 2."""
        time.sleep(0.003 if self.slow else 0.001)
        self.frames += 1
        if self.frames == 1:
            for _, _, entry in self.pending:
                if entry is None:
                    continue
                if self.hooks.storing:
                    self.hooks.write(entry)
                elif self.hooks.ledger is not None:
                    self.hooks.read(entry)
        finished = self.frames == 2
        tokens = ([5, 7] if self.wrong else TOKENS) if finished else TOKENS[:1]
        rows = [
            SimpleNamespace(
                request_id=internal,
                finished=finished,
                outputs=[SimpleNamespace(token_ids=tokens)],
            )
            for _, internal, _ in self.pending
        ]
        if finished:
            self.pending = []
        time.sleep(0.001)
        return rows

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Clear the queue."""
        self.pending = []


def campaign(
    root: Path,
    gate: str,
    entries: list[str],
    *,
    faults: tuple[str, ...] = (),
    recompute_faults: tuple[str, ...] = (),
    wrong: bool = False,
    slow_serving: bool = False,
    skip: tuple[str, ...] = (),
    quiet_min_ns: int = 1,
    **workload: Any,
) -> tuple[Path, str, dict[str, Any]]:
    """Run recompute then serving through the real producer and seal."""
    root.mkdir(parents=True, exist_ok=True)
    family = contract(root, quiet_min_ns=quiet_min_ns)
    plan = write_role_plan(
        root / "role-plan.json", plan_spec(family, gate, entries, **workload), family
    )
    camp = root / "campaign"
    prepare_campaign(camp, family, plan, DOMAIN, FAMILY)
    inputs = {e: INPUTS[e] for e in entries}
    if "recompute" not in skip:
        hooks = Hooks("recompute", {}, recompute_faults)
        run_role_process(
            camp, "recompute", inputs, WARMUP, Engine(hooks), params(), hooks
        )
    if "serving" not in skip:
        state: dict[str, Any] = {}
        if "quiet-rpc" in faults:

            def bump(values: dict[str, Any]) -> None:
                values["read_ops"] = values.get("read_ops", 0) + 1
                values["read_trans"] = values.get("read_trans", 0) + 1

            state["on_stats"] = bump
        hooks = Hooks("serving", state, faults)
        with proc(state):
            run_role_process(
                camp,
                "serving",
                inputs,
                WARMUP,
                Engine(hooks, wrong=wrong, slow=slow_serving),
                params(),
                hooks,
                mountpoint=MOUNT,
                family=FAMILY,
            )
    seal_campaign(camp)
    return camp, sha256((camp / "seal.json").read_bytes()).hexdigest(), plan

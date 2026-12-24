# SPDX-License-Identifier: Apache-2.0
"""Synthetic G5 campaigns and M1-M5 source records; nothing here is measured.

Campaigns are built from mocked /proc counters and a fake engine through the
public capture, policy and adapter APIs. A decision reached on them is a
synthetic decision and never a hardware result.
"""

# Standard
from contextlib import contextmanager
import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from unittest.mock import patch

# First Party
from kvprobe.nfs_envelope import (
    assess_batch,
    envelope_policy_sha256,
    validate_batch_witness,
    write_batch_witness,
    write_envelope_policy,
    write_retained_replay_policy,
)
from kvprobe.nfs_envelope_adapter import witness_specification_from_sources
from kvprobe.nfs_sweep_capture import capture_sweep_operation, replay_sweep_operation
from kvprobe.nfs_sweep_plan import sweep_plan_sha256, write_sweep_plan

MOUNT = "/mnt/nfs-envelope-test"
INFO = f"10 1 0:55 / {MOUNT} rw - nfs4 storage.invalid:/export rw\n".encode()
BOOT = "00000000-0000-0000-0000-000000000001"
ENTRY_BYTES = 512
CAPACITY = 1024
G4_ENTRY_BYTES = 8192
G4_CAPACITY = 16384
SERVER = {"pid": 4242, "start_ticks": 100}
OWNER = {"pid": 4000, "start_ticks": 50}
RECOMPUTE = {"pid": 5151, "start_ticks": 200}
DIRECT_READ = 0o40000 | os.O_RDONLY
TOKENS = [5, 6]
ROLES = ("m1", "m2", "m3", "m4", "m5")
PROFILES = {
    "m1": "completed_direct_read_ledger",
    "m2": "batch_scope_frames",
    "m3": "recompute_baselines",
    "m4": "runtime_membership",
    "m5": "upper_tier_clear",
}


def encoded(value: Any) -> bytes:
    """Encode with the canonical JSON representation used by the capture API."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def stats(state: dict[str, Any]) -> str:
    """Build synthetic mountstats with separate READ payload and RPC counts."""
    read, write = state.get("read", 0), state.get("write", 0)
    ops, trans = state.get("read_ops", 0), state.get("read_trans", 0)
    timeouts, errors = state.get("read_timeouts", 0), state.get("read_errors", 0)
    return (
        f"device storage.invalid:/export mounted on {MOUNT} with fstype nfs4"
        " statvers=1.1\n opts: rw,vers=4.2,proto=rdma,nosharecache\n age: 10\n"
        f" bytes: 0 0 {read} {write} {read} {write} 0 0\n xprt: rdma 0 0\n"
        f" READ: {ops} {trans} {timeouts} {ops * 100} {read + ops * 100}"
        f" 0 0 0 {errors}\n WRITE: 0 0 0 0 0 0 0 0 0\n"
    )


@contextmanager
def proc(state: dict[str, Any]) -> Iterator[None]:
    """Mock Linux proc sources while leaving artifact I/O real."""
    original_bytes, original_text = Path.read_bytes, Path.read_text
    original_link = os.readlink

    def read_bytes(path: Path) -> bytes:
        if str(path) == "/proc/self/mountstats":
            state["reads_of_stats"] = state.get("reads_of_stats", 0) + 1
            hook = state.get("on_stats")
            if hook is not None:
                hook(state)
            return stats(state).encode()
        if str(path) == "/proc/self/mountinfo":
            return INFO
        return original_bytes(path)

    def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if str(path) == "/proc/sys/kernel/random/boot_id":
            return BOOT
        return original_text(path, *args, **kwargs)

    links = {"/proc/self/ns/mnt": "mnt:[100]", "/proc/self/ns/time": "time:[200]"}

    def readlink(path: str, *args: Any, **kwargs: Any) -> str:
        if str(path) in links:
            return links[str(path)]
        return original_link(path, *args, **kwargs)

    with (
        patch.object(Path, "read_bytes", read_bytes),
        patch.object(Path, "read_text", read_text),
        patch("kvprobe.nfs_bundle.os.readlink", side_effect=readlink),
    ):
        yield


class Engine:
    """Submit a whole batch, then read each entry once and finish in two frames."""

    def __init__(self, state: dict[str, Any], read_bytes: int, wrong: bool = False):
        self.state, self.read_bytes, self.wrong = state, read_bytes, wrong
        self.pending: list[str] = []
        self.frames = 0

    def has_unfinished_requests(self) -> bool:
        """Report the synthetic queue."""
        return bool(self.pending)

    def add_request(self, request_id: str, prompt: Any, sampling: Any) -> str:
        """Queue a request and return its internal identity."""
        self.pending.append("internal-" + request_id)
        return "internal-" + request_id

    def step(self) -> list[Any]:
        """First frame reads payload; second frame finishes every request."""
        time.sleep(0.002)
        self.frames += 1
        if self.frames == 1:
            count = len(self.pending)
            self.state["read"] = self.state.get("read", 0) + self.read_bytes
            self.state["read_ops"] = self.state.get("read_ops", 0) + count
            self.state["read_trans"] = self.state.get("read_trans", 0) + count
        finished = self.frames == 2
        tokens = ([5, 7] if self.wrong else TOKENS) if finished else TOKENS[:1]
        rows = [
            SimpleNamespace(
                request_id=identity,
                finished=finished,
                outputs=[SimpleNamespace(token_ids=tokens)],
            )
            for identity in self.pending
        ]
        if finished:
            self.pending.clear()
        time.sleep(0.002)
        return rows

    def abort_request(self, request_ids: list[str], internal: bool = False) -> None:
        """Clear the queue after a failure."""
        self.pending.clear()


def params() -> SimpleNamespace:
    """Return public-shaped synthetic sampling parameters."""
    return SimpleNamespace(
        n=1,
        max_tokens=2,
        ignore_eos=True,
        output_kind=SimpleNamespace(name="CUMULATIVE"),
    )


INPUTS = {
    "entry-a": {"prompt_token_ids": list(range(33))},
    "entry-b": {"prompt_token_ids": list(range(40, 73))},
    "entry-c": {"prompt_token_ids": list(range(80, 113))},
}
FAMILY = {"scope": "synthetic fixture, not runtime evidence"}
BATCHES = {
    "c1": [("r1", "entry-a")],
    "c2": [("r2", "entry-a"), ("r3", "entry-b")],
    "c3": [("r4", "entry-a"), ("r5", "entry-b"), ("r6", "entry-c")],
}


def plan_specification(
    levels: tuple[str, ...], entry_bytes: int = ENTRY_BYTES, capacity: int = CAPACITY
) -> dict[str, Any]:
    """Declare a synthetic distinct-entry envelope plan for the given batches."""
    used = sorted({e for name in levels for _, e in BATCHES[name]})
    return {
        "clock_domain": {"boot_id": BOOT, "time_namespace": "time:[200]"},
        "configuration_family_sha256": sha256(encoded(FAMILY)).hexdigest(),
        "upper_tier_capacity_bytes": capacity,
        "entries": [
            {
                "entry_id": entry,
                "prompt_sha256": sha256(encoded(INPUTS[entry])).hexdigest(),
                "context_tokens": 33,
                "expected_kv_bytes": entry_bytes,
            }
            for entry in used
        ],
        "capacity_points": [],
        "envelope_batches": [
            {
                "batch_id": name,
                "concurrency": len(BATCHES[name]),
                "requests": [
                    {"request_id": rid, "entry_id": entry}
                    for rid, entry in BATCHES[name]
                ],
            }
            for name in levels
        ],
    }


def policy_specification(
    plan: dict[str, Any], required: list[int], **changes: Any
) -> dict[str, Any]:
    """Freeze the plan's expected bytes with zero allowance and diagnostics."""
    sizes = {e["entry_id"]: e["expected_kv_bytes"] for e in plan["entries"]}
    entries = {r["entry_id"] for b in plan["envelope_batches"] for r in b["requests"]}
    value = {
        "provenance": "synthetic",
        "required_levels": required,
        "byte_policy": {
            "name": "expected_entry_mapping_v1",
            "expected_read_bytes": {entry: sizes[entry] for entry in sorted(entries)},
            "allowed_shortfall_bytes": 0,
            "allowed_excess_bytes": 0,
        },
        "quiet_min_ns": 1,
        "diagnostic_candidates": {
            "min_expected_fraction": 0.95,
            "max_recompute_first_output_ratio": 0.5,
        },
    }
    value.update(changes)
    return value


def source_records(
    batch_id: str, replay: dict[str, Any], entry_bytes: int, capacity: int
) -> dict[str, Any]:
    """Derive complete, consistent synthetic M1-M5 records for one batch."""
    windows = replay["windows"]
    epoch = (
        windows[0]["capture_interval_ns"][0],
        windows[-1]["capture_interval_ns"][1],
    )
    requests = replay["timing"]["requests"]
    return {
        "m1": {
            "role": "m1_read_ledger",
            "batch_id": batch_id,
            "interval_ns": [epoch[0] - 2, epoch[1] + 2],
            "complete": True,
            "calls": [
                {
                    "request_id": r["request_id"],
                    "entry_id": r["entry_id"],
                    "pid": SERVER["pid"],
                    "start_ticks": SERVER["start_ticks"],
                    "path": MOUNT + "/" + r["entry_id"] + ".kv",
                    "fd_flags": DIRECT_READ,
                    "file_major_minor": "0:55",
                    "requested_bytes": entry_bytes,
                    "completed_bytes": entry_bytes,
                    "outcome": "returned",
                    "started_ns": r["submitted_ns"] + 1,
                    "ended_ns": r["completed_ns"] - 1,
                }
                for r in requests
            ],
        },
        "m2": {
            "role": "m2_scope",
            "batch_id": batch_id,
            "owner": dict(OWNER),
            "before": {
                "observed_ns": epoch[0] - 1,
                "processes": [dict(OWNER), dict(SERVER)],
                "collection_errors": [],
            },
            "after": {
                "observed_ns": epoch[1] + 1,
                "processes": [dict(OWNER), dict(SERVER)],
                "collection_errors": [],
            },
        },
        "m3": {
            "role": "m3_recompute_baselines",
            "entries": {
                entry: {
                    "pid": RECOMPUTE["pid"],
                    "start_ticks": RECOMPUTE["start_ticks"],
                    "cache_disabled": True,
                    "token_ids": list(TOKENS),
                    "submitted_ns": 1_000,
                    "first_output_ns": 1_000 + 10**12,
                    "completed_ns": 2_000 + 10**12,
                }
                for entry in sorted(INPUTS)
            },
        },
        "m4": {
            "role": "m4_runtime_membership",
            "batch_id": batch_id,
            "runtime": {
                "io_mode": "direct",
                "tensor_parallel_size": 1,
                "local_cpu": True,
                "allocator_bytes": capacity,
                "max_num_seqs": 4,
            },
            "requests": [
                {
                    "request_id": r["request_id"],
                    "internal_request_id": r["internal_request_id"],
                    "pid": SERVER["pid"],
                    "start_ticks": SERVER["start_ticks"],
                    "worker_id": "engine-core-0",
                }
                for r in requests
            ],
        },
        "m5": {
            "role": "m5_upper_tier_clear",
            "batch_id": batch_id,
            "cleared": True,
            "completed_ns": epoch[0] - 10,
        },
    }


def write_sources(
    directory: Path, records: dict[str, Any], prefix: str = ""
) -> dict[str, Any]:
    """Write each record once and return its path/hash/profile reference."""
    directory.mkdir(parents=True, exist_ok=True)
    refs: dict[str, Any] = {}
    for role in ROLES:
        record = records.get(role)
        if record is None:
            refs[role] = None
            continue
        path = directory / (role + ".json")
        path.write_bytes(encoded(record))
        refs[role] = [
            {
                "path": prefix + role + ".json",
                "sha256": sha256(path.read_bytes()).hexdigest(),
                "profile": PROFILES[role],
            }
        ]
    return refs


class Campaign:
    """A synthetic retained campaign directory built through the public APIs."""

    def __init__(
        self,
        root: Path,
        levels: tuple[str, ...] = ("c1", "c2"),
        required: list[int] | None = None,
        read_bytes: dict[str, int] | None = None,
        wrong: tuple[str, ...] = (),
        skip: tuple[str, ...] = (),
        policy_changes: dict[str, Any] | None = None,
        entry_bytes: int = ENTRY_BYTES,
        capacity: int = CAPACITY,
    ) -> None:
        self.root = root
        self.entry_bytes, self.capacity = entry_bytes, capacity
        self.plan = write_sweep_plan(
            root / "plan.json", plan_specification(levels, entry_bytes, capacity)
        )
        specification = policy_specification(
            self.plan, required or [1, 2], **(policy_changes or {})
        )
        if specification["provenance"] == "retained_replay":
            del specification["provenance"]
            self.policy = write_retained_replay_policy(
                root / "policy.json", self.plan, specification
            )
        else:
            self.policy = write_envelope_policy(
                root / "policy.json", self.plan, specification
            )
        self.replays: dict[str, dict[str, Any]] = {}
        for batch in self.plan["envelope_batches"]:
            name = batch["batch_id"]
            if name in skip:
                continue
            directory = root / "batches" / name
            directory.mkdir(parents=True)
            state: dict[str, Any] = {}
            default = entry_bytes * batch["concurrency"]
            engine = Engine(
                state, (read_bytes or {}).get(name, default), wrong=name in wrong
            )
            with proc(state):
                capture_sweep_operation(
                    directory / "operation",
                    MOUNT,
                    self.plan,
                    {"kind": "envelope", "batch_id": name},
                    FAMILY,
                    {r["entry_id"]: INPUTS[r["entry_id"]] for r in batch["requests"]},
                    engine,
                    params(),
                )
            self.replays[name] = replay_sweep_operation(directory / "operation")

    def records(self, name: str) -> dict[str, Any]:
        """Return fresh synthetic M1-M5 records for one batch."""
        return source_records(name, self.replays[name], self.entry_bytes, self.capacity)

    def sources(
        self, name: str, record_change: Callable[[dict[str, Any]], None] | None = None
    ) -> dict[str, Any]:
        """Write M1-M5 records under sources/<batch>/ and return references."""
        records = self.records(name)
        if record_change is not None:
            record_change(records)
        directory = self.root / "sources" / name
        if directory.exists():
            for path in directory.iterdir():
                path.unlink()
        return write_sources(directory, records, name + "/")

    def spec(
        self, name: str, record_change: Callable[[dict[str, Any]], None] | None = None
    ) -> dict[str, Any]:
        """Map this batch's M1-M5 records through the adapter."""
        return witness_specification_from_sources(
            self.plan, name, self.root / "sources", self.sources(name, record_change)
        )

    def witness(self, name: str, change: Any = None) -> dict[str, Any]:
        """Write a witness for one batch, optionally edited before validation."""
        spec = self.spec(name)
        if change is not None:
            change(spec)
        return write_batch_witness(
            self.root / "batches" / name, self.plan, self.policy, name, spec
        )

    def witnesses(self, **changes: Any) -> None:
        """Write a witness for every captured batch."""
        for name in self.replays:
            self.witness(name, changes.get(name))

    def manifest(self, name: str) -> str:
        """Digest one batch's operation manifest bytes."""
        path = self.root / "batches" / name / "operation" / "manifest.json"
        return sha256(path.read_bytes()).hexdigest()

    def bind(self, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        """Add the version and binding fields that write_batch_witness assigns."""
        return {
            **spec,
            "nfs_envelope_batch_version": "0.1.0-experimental",
            "plan_sha256": sweep_plan_sha256(self.plan),
            "policy_sha256": envelope_policy_sha256(self.policy),
            "batch_id": name,
            "operation_manifest_sha256": self.manifest(name),
        }

    def batch(
        self,
        name: str,
        change: Any = None,
        replay_change: Any = None,
        record_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Assess one batch in memory with optional record/witness/replay edits."""
        spec = self.spec(name, record_change)
        if change is not None:
            change(spec)
        witness = validate_batch_witness(
            self.bind(name, spec), self.plan, self.policy, name
        )
        replay = copy.deepcopy(self.replays[name])
        if replay_change is not None:
            replay_change(replay)
        return assess_batch(
            self.plan, self.policy, name, replay, witness, self.manifest(name)
        )

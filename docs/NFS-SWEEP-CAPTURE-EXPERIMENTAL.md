# Experimental NFS sweep raw capture and replay

`kvprobe.nfs_sweep_capture` collects one operation selected from a retained
[sweep plan](NFS-SWEEP-PLAN-EXPERIMENTAL.md). It uses an already configured, idle
public synchronous engine and Linux NFS/RDMA proc snapshots. It is a Python API,
not a configured live runner, evidence adapter or Gate 4/5 assessment.
See the [independent raw contract](VERSIONING.md).

## Operation selection

| Selection | What the callback submits |
|---|---|
| `{"kind": "capacity_store", "point_id": ..., "entry_id": ...}` | One entry declared in that working set |
| `{"kind": "capacity_retrieve", "point_id": ..., "entry_id": ...}` | The same selection with a separate retrieval request identity |
| `{"kind": "envelope", "batch_id": ...}` | All distinct-entry requests declared in that batch |

Capacity request IDs are `store-<point index>-<entry index>` and
`read-<point index>-<entry index>` using zero-based retained plan positions.
Envelope request IDs come directly from the plan. All selected inputs must
match their declared prompt hashes and context lengths. No undeclared input
or extra request is accepted. Selecting a store role does not prove a store ran.

For a batch, the observer calls public `add_request` for every planned request
before the first public `step`. It retains external/internal IDs, submission
times, each cumulative output observation, final token IDs and completion times.
This is application-observed first output, not HTTP TTFT. Queuing the batch does
not prove simultaneous execution, worker placement or a particular cache route.

## Capture

```python
from pathlib import Path

from kvprobe.nfs_sweep_capture import (
    capture_sweep_operation,
    replay_sweep_operation,
)

# plan, family, inputs, engine and params are supplied by the producer.
manifest = capture_sweep_operation(
    Path("new-operation"),
    mountpoint,
    plan,
    {"kind": "envelope", "batch_id": batch_id},
    family,
    inputs,
    engine,
    params,
)
observation = replay_sweep_operation(Path("new-operation"))
```

The caller supplies a common configuration object whose canonical JSON SHA-256
matches `configuration_family_sha256`. This is a retained declaration, not an
audit of actual engine settings or allocation. Inputs map each selected entry ID
to `{"prompt_token_ids": [...]}` using the plan's canonical prompt hash.
Sampling requires `n=1`, 2–64 output tokens, `ignore_eos=True` and CUMULATIVE output.

Use a new operation directory outside the measured filesystem. Capture saves
the plan, inputs, family declaration, observer source and PID, sampling/loop
bounds, raw timing and the following READ/WRITE snapshot brackets:

```text
quiet-before -> operation (all requests + optional completion wait) -> quiet-after
```

The quiet brackets submit no work. They have no enforced minimum quiet duration
and do not establish isolation; a producer must separately freeze and qualify its
quiet/cache-state policy. Snapshot provenance, namespace, mount options and clock
domain are checked independently on replay. Counter resets and contradictory
bindings are refused. Payload bytes remain separate from RPC accounting.

An optional `settle` callback can wait for asynchronous store completion inside
the operation bracket. Its return is not store-ready proof: source/key/file/range
and completion originals still need independent capture and qualification.
Keep stack shutdown outside this callback and record lifecycle health separately.

## Failure preservation and offline replay

Every planned request has a timing row, including requests not submitted after an
earlier failure. A failed submission/step, missing output or observation limit
keeps partial events and explicit errors. Public abort calls and abort errors are
retained. Completed generation originals survive a later completion-wait failure.

Ordinary counter/setup failures retain partial files and a failure manifest when
artifact storage remains writable. Loop limits cannot interrupt a blocked engine
or waiter: the caller must use a bounded parent process. Abrupt termination or
artifact-write failure may leave partial files without a complete manifest; that
is unavailable evidence, never an implicit successful capture.

Replay reads only the retained flat directory. It verifies the exact file
inventory, hashes and containment; rejects symlinks, missing/extra/changed files,
duplicate JSON keys, unknown versions and invented verdict fields; rechecks plan,
family, input and request membership; and re-derives output sequence/interval and
READ/WRITE deltas from originals. Rehashing an inconsistent receipt does not make
its timestamps or membership acceptable. A directory hash does not authenticate
execution or the producer.

`status=observed` means this operation's raw observations are available. Errors
or missing windows/timings produce `incomplete` or a replay refusal. Neither
status establishes correctness against a baseline, cache capacity, target-tier
service, actual concurrency, a whole-campaign completion or a performance claim.
`serving_verification`, `gate4` and `gate5` remain `not_assessed`.

## Remaining integration

The trusted tiny producer must still configure and record actual CPU cache
allocation, model/source/runtime and process/GPU facts, distinct cache key/prefix
bindings, warmup/eviction/readiness controls and a bounded whole-campaign schedule.
Each capacity point needs all planned stores before all planned retrievals;
one operation cannot establish that the rest ran. A campaign reader must account
for every planned entry/batch and outcome before qualification or assessment.

New-condition G1–G3 qualification, new normalized evidence and a G4 report remain
unimplemented here. A separate [Gate 5 envelope API](NFS-ENVELOPE-EXPERIMENTAL.md)
adds a byte policy and batch qualification over these operations. No live NFS
workload or hardware acceptance accompanies the synthetic engine/proc tests.

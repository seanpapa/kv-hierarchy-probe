# Experimental NFS Gate 5 envelope qualification

The Python API in `kvprobe.nfs_envelope` decides whether each planned
distinct-entry request batch was served from NFS over RDMA with correct output,
and reports the contiguous range of qualified load levels. It is a separate
qualification path. It does not read or change evidence 0.4.0/0.5.0/0.6.0, the
NFS reference client, its serial-only qualification, `ingest` or `report`.
There is no CLI adapter and no normalized evidence output yet.

Contract versions are in the [registry](VERSIONING.md). The first controlled
run is produced by the [producer API](NFS-ENVELOPE-PRODUCER-EXPERIMENTAL.md). The schedule comes from
the [sweep plan API](NFS-SWEEP-PLAN-EXPERIMENTAL.md) and each batch's raw
counters and request timing come from the [raw operation API](NFS-SWEEP-CAPTURE-EXPERIMENTAL.md).

## Why a new path

The existing NFS client and its qualification accept one serial request with the
local CPU cache off. Gate 5 needs concurrent requests and, for the planned
campaign, an enabled upper tier that is explicitly cleared before each batch. Widening the
existing acceptance would change what earlier evidence means. This module adds
its own policy, witness and assessment instead.

## Flow

```
write_sweep_plan        plan.json      (levels in order, e.g. c1 then c2)
write_envelope_policy   policy.json    (frozen before the first batch)
for each planned batch, in plan order:
    clear upper tier, then capture_sweep_operation  -> batches/<id>/operation/
    build_batch_witness (M1-M5 records)             -> batches/<id>/witness.json
read_envelope(root)     -> per-batch status, ordered levels, envelope, decision
```

```python
from pathlib import Path
from kvprobe.nfs_envelope import read_envelope, write_envelope_policy

policy = write_envelope_policy(Path("campaign/policy.json"), plan, {
    "provenance": "controlled_capture",
    "required_levels": [1, 2],
    "byte_policy": {
        "name": "expected_entry_mapping_v1",
        "expected_read_bytes": {"entry-a": 8192, "entry-b": 8192},
        "allowed_shortfall_bytes": 0,
        "allowed_excess_bytes": 0,
    },
    "quiet_min_ns": 1_000_000_000,
    "diagnostic_candidates": {
        "min_expected_fraction": 0.95,
        "max_recompute_first_output_ratio": 0.5,
    },
})
# ... capture every batch and write its witness ...
report = read_envelope(Path("campaign"))
```

The numbers above illustrate the field shapes. They are not chosen values.

## Policy

`write_envelope_policy` assigns the version, clock, creation time, plan digest
and `io_mode=direct`. The policy must be created after the plan and before the
first batch's quiet window; `assess_batch` refuses a later policy.

| Field | Rule |
|---|---|
| `provenance` | `synthetic`, `controlled_capture` or `retained_replay`. Only `controlled_capture` copies the decision into `gate5` |
| `required_levels` | Starts at 1 and strictly increases |
| `byte_policy.expected_read_bytes` | Exactly the entries used by envelope batches; each value equals the plan's `expected_kv_bytes` and is positive |
| `allowed_shortfall_bytes`, `allowed_excess_bytes` | Explicit nonnegative bounds around the batch sum; a shortfall that would accept zero bytes is refused |
| `quiet_min_ns` | Minimum duration of each adjacent quiet control |
| `diagnostic_candidates` | Reported as `diagnostic_only_never_qualifies`; never used for qualification |

The plan's envelope batches must be in nondecreasing level order.

`controlled_capture` is limited to the first measured run:
plan levels and `required_levels` exactly `[1, 2]` (one c1 batch, then one c2
batch), zero shortfall and excess allowances, a 16,384 B upper tier and
8,192 B per entry, the G4 tiny geometry. Other values are refused until a
later decision widens them. The actual runtime must also show an enabled CPU
tier of 16,384 B; an explicitly disabled tier is refused. Unknown runtime
flag/capacity or missing clear evidence remains UNPROVEN. `synthetic` accepts
any valid values.

`retained_replay` is only for replaying a campaign that was captured without an
ex-ante Gate 5 policy. Only `write_retained_replay_policy` writes it;
`write_envelope_policy` refuses it. Its creation time is not compared with the
plan or batches, every batch gets `policy_post_capture_not_ex_ante`, nothing
qualifies, the report carries `retained_replay_decision` and `gate5` stays
`not_assessed`. `assess_envelope` refuses a QUALIFIED batch result under such a
policy, so a replay cannot be combined with batches from a controlled run.

## Batch witness

One `witness.json` per planned batch, written beside its `operation/`
directory by the [M1–M5 adapter](NFS-ENVELOPE-ADAPTER-EXPERIMENTAL.md). It
binds the plan, policy, batch ID and the operation manifest's digest. Unknown
values are `null`; a `null` becomes an UNPROVEN reason, never zero or success.

| Field | Content |
|---|---|
| `runtime` | `io_mode` (must be `direct`), `tensor_parallel_size` (must be 1), `local_cpu`, actual `upper_tier_capacity_bytes`, `max_num_seqs` |
| `upper_tier_preparation` | Whether the upper tier was cleared and when |
| `members` | Per planned request, in plan order: `request_id`, `entry_id`, `internal_request_id`, `process` (`pid`, `start_ticks`), `worker_id` |
| `read_ledger` | Covered interval, completeness flag, and every read on the mount: request, entry, process, path, FD flags, file device, requested and completed bytes, outcome, start and end |
| `scope` | Owner process and before/after frames listing processes with the mount open, with collection errors |
| `baselines` | Per entry: separate cache-disabled recompute process, output tokens and first-output timing |
| `sources` | M1–M5 relative path, SHA-256 and profile of every record used; `null` for a role not supplied (`source_role_missing:<role>`) |
| `source_gaps` | Gaps the adapter found, for example a legacy M1 profile; each becomes a `source_gap:` reason |

Concurrency is the number of member requests that were in flight together. It
is never the number of PIDs: two requests in one process count as two.

## Decisions

A batch is `QUALIFIED` only when all of the following hold:

- every request is a member with known process, worker and engine request ID;
- every request was submitted before any request completed;
- each request has exactly one returned direct read of its expected bytes, on
  the measured filesystem, by its own process, inside its own request interval;
- each output equals its independent recompute output;
- the batch's READ payload is within the policy range, with no write payload,
  RPC error, timeout or retransmission;
- both quiet controls carry no payload, READ RPC operations or READ RPC
  transmissions and last at least `quiet_min_ns`;
- scope frames bracket the batch and list only members and the owner at those
  observations (they are not continuous process monitoring);
- the read ledger is complete and covers the batch;
- an enabled upper tier was explicitly cleared, and the clear completed before
  the batch's first quiet window.

The clear is how this check sets up NFS service. A qualified batch shows the
requests were served from NFS after the clear. It is not evidence about
whether the working set would overflow the upper tier on its own; natural
overflow is not tested here (that is Gate 4).

A completed output that differs from a valid recompute output makes the batch
`FAILED`. Anything else missing or contradicting the rules leaves it `UNPROVEN`
with every reason. Malformed or contradictory originals raise `NfsEnvelopeError`.

The batch counter is evidence for the batch only. It is never divided among
requests. A request without an attributable completed read keeps an inferred
class (`upper_tier_hit_inferred` or `fallback_inferred`, from first-output
timing against recompute) with its confidence and receives no credit.

Levels are walked in plan order. A level is `QUALIFIED` when all its batches
are, `FAILED` when any is, and `NOT_PLANNED` when a required level has no batch.
The walk stops at the first non-qualified level, so a later success never
extends the envelope.

| `decision` | When |
|---|---|
| `PASS` | Every required level is inside the envelope |
| `FAIL` | The first non-qualified level at or before the last required level is `FAILED` |
| `UNPROVEN` | Otherwise, including a required level that was not planned or captured |

A failure above the last required level bounds the envelope and is recorded in
`envelope_note`; it does not change the decision.

Example: a plan with only a c2 batch and `required_levels=[1, 2]`:

```json
{"planned_levels": [2], "missing_levels": [1], "qualified_envelope": null,
 "gaps": ["envelope_level_not_planned:1"], "decision": "UNPROVEN"}
```

## Evidence boundary

- `gate5` equals `decision` only for `controlled_capture` provenance. Synthetic
  inputs report `synthetic_decision`, retained replays report
  `retained_replay_decision`; both keep `gate5=not_assessed`.
- G1–G4 and `overall` stay `not_assessed`; numeric performance claims stay
  suppressed.
- Hashes bind bytes. They do not authenticate the producer. The witness is
  trusted under the same controlled-producer assumption as the raw capture.
- Only direct I/O is in scope. Buffered I/O, shared-entry batches and read
  coalescing are not handled.
- The checkout includes synthetic GPU-free tests. The maintainer has assessed
  private controlled tiny c1→c2 campaigns; their originals are not in this
  repository and cannot be independently replayed from this checkout. The
  maintainer's decision record for that result is private as well.
- `assess_sealed_campaign` additionally checks the sealed producer run log.
  A missing log/batch outcome or any stage error becomes an UNPROVEN source gap;
  malformed or duplicate records are refused. The standalone witness reader
  does not independently inspect a producer run log.
- Offline reassessment of a campaign with its original ex-ante
  `controlled_capture` policy retains that provenance. It is distinct from
  assigning a new `retained_replay` policy to older material without one.

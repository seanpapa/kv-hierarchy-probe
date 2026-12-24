# Experimental NFS Gate 5 witness adapter (M1–M5 inputs)

`kvprobe.nfs_envelope_adapter` turns five producer records per batch into the
batch witness used by the [Gate 5 envelope API](NFS-ENVELOPE-EXPERIMENTAL.md).
It reads each record in place, checks its SHA-256 against the value the caller
supplies, and never edits it. The witness keeps every record's relative path,
hash and profile in `sources`.

The input records are part of the `nfs_envelope_batch_version` contract in the
[registry](VERSIONING.md); they have no version field of their own.

## Why an adapter

The private producers (I/O ledger, scope collector, recompute baseline, tiny
session runtime, sweep CPU clear) each write their own record. The adapter is
the one place that maps them onto witness fields, so the assessment never reads
producer formats and a missing record always shows up the same way.

## Calling it

```python
from pathlib import Path
from kvprobe.nfs_envelope_adapter import build_batch_witness, check_witness_sources

sources = {
    "m1": [{"path": "c1/m1.json", "sha256": "<64 hex>", "profile": "completed_direct_read_ledger"}],
    "m2": [{"path": "c1/m2.json", "sha256": "<64 hex>", "profile": "batch_scope_frames"}],
    "m3": [{"path": "baselines.json", "sha256": "<64 hex>", "profile": "recompute_baselines"}],
    "m4": [{"path": "c1/m4.json", "sha256": "<64 hex>", "profile": "runtime_membership"}],
    "m5": None,  # not supplied: recorded as missing, never filled in
}
witness = build_batch_witness(
    Path("campaign/batches/c1"), plan, policy, "c1", Path("campaign-sources"), sources
)
check_witness_sources(witness, Path("campaign-sources"))  # later re-hash check
```

`sources` has exactly the keys `m1`–`m5`. Each value is `null` (not supplied)
or a list of `{path, sha256, profile}` references. Paths are canonical POSIX
paths relative to the source root: no absolute path, `.`/`..` or symlink.
Each record is strict JSON up to 8 MiB without duplicate keys or nonfinite
numbers.

## Missing data

There are two kinds of missing data, and they are handled differently:

| Case | Behavior |
|---|---|
| A role is `null` | The witness fields it would fill stay null. The assessment adds `source_role_missing:<role>` and the specific reason (for example `read_ledger_missing`). Nothing is taken from another role |
| A record leaves a value `null` (for example `completed_bytes`) | The value stays null in the witness and becomes an UNPROVEN reason (for example `completed_read_count_missing:r1`) |
| A present record lacks a required key, has an unknown key or the wrong `role` | Refused with `NfsEnvelopeError`: the record is malformed, not incomplete |
| Hash differs, path escapes or aliases | Refused with `NfsEnvelopeError` |
| Referenced file does not exist | `FileNotFoundError` |

For example, the engine request ID comes only from M4. If M4 is absent the
member's `internal_request_id` stays null, even though the raw timing contains
an ID.

## M1 — read ledger

Profile `completed_direct_read_ledger`, exactly one record:

| Field | Required content |
|---|---|
| `role` | `m1_read_ledger` |
| `batch_id` | The batch this ledger covers |
| `interval_ns` | `[start, end]` the ledger observed; a ledger that does not cover the whole batch epoch leaves the batch UNPROVEN |
| `complete` | `true` when every read on the mount in that interval is listed; `null` if unknown |
| `calls[]` | One row per read: `request_id` (attribution), `entry_id`, `pid`, `start_ticks`, `path`, `fd_flags` (must include `O_DIRECT`, read-only), `file_major_minor`, `requested_bytes`, `completed_bytes` (`null` if not recorded), `outcome` (`returned`/`raised`/`incomplete`), `started_ns`, `ended_ns` |

A read that appears twice (same process, path, start and end) is refused. Two
different reads attributed to one request leave the batch UNPROVEN
(`multiple_reads_for_request`). A read with no `request_id`, another process or
another device is contamination.

Profile `legacy_sweep_io_call`, one or more records: the retained sweep I/O
wrapper's `call-NNNN.json` read records (`buffer_sha256`, `ended_ns`, `key`,
`operation`, `outcome`, `path`, `phase`, `pid`, `requested_bytes`,
`started_ns`, `thread_id`, `use_odirect`). They are hashed and listed, but they
carry no completed byte count, FD flags, file device or request attribution.
The witness ledger stays null with the source gap
`m1_legacy_profile_lacks_completed_bytes_fd_flags_file_device_and_request_attribution`.
A write record or a backwards interval is refused.

## M2 — scope frames

Profile `batch_scope_frames`, one record: `role=m2_scope`, `batch_id`, `owner`
(`{pid, start_ticks}` or `null`), `before` and `after`. Each frame is `null` or
`{observed_ns, processes[{pid, start_ticks}], collection_errors[]}` and lists
every process with the mount open. `before` must precede the batch epoch and
`after` follow it; reversed frames are refused. A process that is neither a
member nor the owner is contamination.

## M3 — recompute baselines

Profile `recompute_baselines`, one record: `role=m3_recompute_baselines` and
`entries`, mapping entry ID to `pid`, `start_ticks` (both `null` or both set),
`cache_disabled`, `token_ids`, `submitted_ns`, `first_output_ns`,
`completed_ns`. The record may cover more entries than the batch; only batch
entries are used. A missing entry is `recompute_baseline_missing`. Timestamps
must increase. A mismatch is a FAIL only when the baseline is cache-disabled
and its process is known and differs from the serving process.

## M4 — runtime and membership

Profile `runtime_membership`, one record: `role=m4_runtime_membership`,
`batch_id`, `runtime` (`io_mode`, `tensor_parallel_size`, `local_cpu`,
`allocator_bytes`, `max_num_seqs`) and `requests[]` with `request_id`,
`internal_request_id`, `pid`, `start_ticks`, `worker_id`. A request outside
the batch, a repeated request or a partial process identity is refused. A
planned request without a row gets null identity and the gap
`m4_request_not_recorded:<id>`. Concurrency is read from request timing, never
from the number of PIDs.

## M5 — upper-tier clear

Profile `upper_tier_clear`, one record: `role=m5_upper_tier_clear`,
`batch_id`, `cleared` and `completed_ns`. With `local_cpu=true`, the clear must
complete before the batch's first quiet window. A clear at or after that point,
or no record, leaves the batch UNPROVEN. A request with no NFS read after the
clear is UNPROVEN, not FAIL.

## Limits

The adapter checks record shape, bindings and hashes. It does not
authenticate producers or reparse `/proc`; that remains the private producers'
job. Only synthetic records are used in this repository's tests.

# Experimental NFS sweep schedules

The Python API in `kvprobe.nfs_sweep_plan` freezes a declared capacity or
concurrency schedule before a future producer starts. It does not run a workload,
qualify retained originals, add a CLI adapter, or assess NFS Gates 4–5.
A separate [raw operation API](NFS-SWEEP-CAPTURE-EXPERIMENTAL.md) can execute
selected engine requests and retain snapshots; trusted-producer integration and
assessment remain follow-up work.
The existing NFS evidence/report paths and package version are unchanged.
See the [contract registry](VERSIONING.md) for the independent plan version.

## Declare, freeze, bind

1. Supply a clock domain, the digest of a retained common configuration family,
   a declared positive upper-tier capacity, and each entry's prompt digest,
   context length and expected KV bytes. These values are inputs, not observations.
2. List each capacity point's working-set entry IDs in execution order. For each
   envelope batch, list every request ID and entry ID, and declare concurrency.
   Concurrency must equal the request count. Request IDs are unique across the
   plan; each batch uses distinct entry IDs. Process count is a separate runtime
   observation. Shared-entry/read-coalescing batches are outside this first scope.
3. Call `write_sweep_plan` with a new local output path outside the measured
   filesystem. The writer assigns the creation time/version and refuses overwrite.
4. Use `sweep_plan_sha256` to bind future originals to the entire retained plan.
   Recompute that digest from the saved plan when reading a future receipt.

```python
import json
from pathlib import Path

from kvprobe.nfs_sweep_plan import (
    sweep_plan_sha256,
    write_sweep_plan,
)

# Prepared by the caller; not collected or verified by this API.
specification = json.loads(Path("sweep-specification.json").read_text())
plan = write_sweep_plan(Path("sweep-plan.json"), specification)
plan_sha256 = sweep_plan_sha256(plan)
```

The specification has exactly these fields:

| Field | Meaning |
|---|---|
| `clock_domain` | `boot_id` and `time_namespace` declarations for the producer |
| `configuration_family_sha256` | Digest of the retained common configuration family |
| `upper_tier_capacity_bytes` | Declared positive capacity; actual allocation remains unverified |
| `entries` | Ordered objects with `entry_id`, `prompt_sha256`, `context_tokens`, `expected_kv_bytes` |
| `capacity_points` | Ordered objects with `point_id` and unique `entry_ids` |
| `envelope_batches` | Ordered objects with `batch_id`, `concurrency`, and `requests`; each request has `request_id` and `entry_id` |

Lists have at most 64 elements, IDs are bounded ASCII path components, and every
declared entry must be scheduled. Either sweep may be empty, but at least one
must be present. A producer may retain repeated load levels using separate batch
and request IDs. The validator preserves order; it neither sorts nor completes
the schedule. It does not decide which load sequence establishes an envelope.

## Evidence boundary

The plan's canonical hash includes creation/clock declarations, the family digest,
capacity, inputs, all requests and array ordering. Object-key ordering and JSON
indentation do not change the hash. A hash is neither execution evidence nor
authentication or proof that the file existed before the workload.

A valid plan does not prove model geometry, actual usable cache capacity, distinct
cache keys/prefixes, process/GPU binding, simultaneous execution or NFS service.
A future producer/reader must retain and independently bind those originals,
warmup/cache-state policy, source identities, per-point configurations, intervals
and all attempt outcomes. An entry ID alone cannot establish a unique cache key.
Declared expected bytes are not counter observations or qualified batch credit.

Even a plan whose working sets never exceed its declared capacity is structurally
valid: missing the planned overflow must remain an unproven capacity result in
the future assessment, rather than being rejected as malformed plan data or
converted to PASS. No such assessment is implemented here.

Only synthetic GPU-free API tests accompany this helper. No live acceptance,
new normalized evidence format, overall PASS or performance claim is established.

## Version 0.2.0 (read only)

The reviewed G4 package writes its capacity plans as `0.2.0-experimental`:
the 0.1.0 schema, with up to 256 entries per plan and per working set (other
list limits stay 64). `validate_sweep_plan` and `sweep_plan_sha256` accept
both versions; `write_sweep_plan` still writes only 0.1.0. The module is
byte-identical to the SDK file inside that package (which applies the same
edits to the 0.1.0 module), so both compute the same plan digest. Without
this, the family execution plan could not bind a G4 plan the package had
prepared (integration step 4, P3).

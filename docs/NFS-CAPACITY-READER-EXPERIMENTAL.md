# Experimental G4 capacity reader (SDK port)

Decision F5 moves the reviewed private G4 reader into the SDK as the
family binding's default G4 reverifier. `kvprobe.nfs_capacity_reader.read_g4`
re-reads a retained capacity campaign offline and reports G4 exactly as the
reviewed reader does, with one rule changed (decision F5-1 (b), below). Only
synthetic GPU-free tests accompany it, and no measured campaign has been
assessed with it.

## What was ported

Only reader-side code: every top-level function, class and constant that the
reviewed `read_g4` and `PendingServingVerifier` use, copied in order by a
generator in the private analysis repository (`port_g4_reader.py`, which
also records the digest of each private source file). Producer code (launch,
capture, cleanup, mount handling) is not ported.

| SDK module | From the reviewed reader |
|---|---|
| `nfs_capacity_reader` | `read_g4`, `PendingServingVerifier` |
| `nfs_capacity_policy` | G4 policy: plan, observations, `assess_g4` |
| `nfs_capacity_serving`, `nfs_capacity_serving_checks`, `nfs_capacity_serving_contract` | Retained-originals serving verifier |
| `nfs_capacity_read_association`, `nfs_capacity_store_binding` | Read association and store binding replay |
| `nfs_capacity_collector`, `nfs_capacity_scope_capture` | Scope receipt replay |
| `nfs_capacity_artifacts`, `nfs_capacity_replay` | Original references, integrity check, campaign/group replay |

The record versions it reads (serving policy and input, scope/IO/recompute
captures, read association, store binding) are those of the reviewed private
G4 path. They become SDK contracts only with the public producer (step 5).

## Source identity: F5-1 (b)

The reviewed reader checks that recorded producer digests equal the digests
of **its own imported files**. A port changes those files, so the port
compares the recorded digests with the campaign's **own source snapshot**
instead: `bundle.json` `family.producer_sources`, which `verify_source` has
already checked against `source/` and `source-inventory.json`.

| Recorded digest | Compared with snapshot entry |
|---|---|
| serving policy `capture_sources`, raw scope/IO/recompute `source_sha256` | `g4_capture/scope_capture.py`, `io_capture.py`, `baseline_capture.py` |
| serving policy `m1_sources`, scope receipts `source_sha256` | `scope-collector/metadata_collector.py`, `proc_source.py` |
| warmup and recompute timing `producer_sha256` | `kvprobe/first_output_timing.py` |

A snapshot without an entry gives null, which never equals a recorded digest,
so the reviewed reader's "unsupported capture source profile" (UNPROVEN) or
mismatch outcome follows.

**Limit.** The check now shows only that the recorded digests and the
retained snapshot agree. A campaign produced by modified producer code that
records its own digests consistently passes this check; the reviewed reader
would withhold it. **What remains:** the snapshot is retained with every
campaign, so the producer code that actually ran can be compared with the
reviewed files afterwards, file by file.

## Example

```python
from pathlib import Path
from kvprobe.nfs_capacity_reader import read_g4

report = read_g4(Path("campaign"), Path("config.json"), Path("serving/input.json"))
report["gate4"]   # PASS / FAIL / UNPROVEN; overall stays not_assessed
```

## Verification

- `tests/test_nfs_capacity_policy.py`: the reviewed policy suite, imports
  pointed at the port.
- `tests/test_nfs_capacity_identity.py`: snapshot lookups, null for absent or
  malformed entries, no port module reads its own files.
- Private analysis repository: every reviewed reader and serving test runs
  with each `read_g4` call sent to both readers on the same synthetic fixture
  and requires identical reports or the same refusal; separate cases show the
  two outcomes that differ by design (a snapshot without the helpers; a
  self-consistent modified helper).

# Experimental G4 capacity reader

`kvprobe.nfs_capacity_reader.read_g4` re-reads a retained G4 capacity
campaign offline and reports G4. It is the family binding's default G4
reader. It contains reader-side code only: replay of the campaign and its
groups, the retained-originals serving verifier and the G4 policy. Launch,
capture, cleanup and mount handling are not part of it.

| Module | Role |
|---|---|
| `nfs_capacity_reader` | `read_g4`, `PendingServingVerifier` |
| `nfs_capacity_policy` | G4 policy: plan, observations, `assess_g4` |
| `nfs_capacity_serving`, `nfs_capacity_serving_checks`, `nfs_capacity_serving_contract` | Retained-originals serving verifier |
| `nfs_capacity_read_association`, `nfs_capacity_store_binding` | Read association and store binding replay |
| `nfs_capacity_collector`, `nfs_capacity_scope_capture` | Scope receipt replay |
| `nfs_capacity_artifacts`, `nfs_capacity_replay` | Original references, integrity check, campaign/group replay |

The record versions it reads (serving policy and input, scope/IO/recompute
captures, read association, store binding) are those written by the G4
capture path. They are not public contracts yet; they become ones with a
public producer.

## Source identity

The reader checks that each recorded producer digest equals the digest of
the same file in the campaign's **own source snapshot**: `bundle.json`
`family.producer_sources`, which `verify_source` has already checked against
`source/` and `source-inventory.json`.

| Recorded digest | Compared with snapshot entry |
|---|---|
| serving policy `capture_sources`, raw scope/IO/recompute `source_sha256` | `g4_capture/scope_capture.py`, `io_capture.py`, `baseline_capture.py` |
| serving policy `m1_sources`, scope receipts `source_sha256` | `scope-collector/metadata_collector.py`, `proc_source.py` |
| warmup and recompute timing `producer_sha256` | `kvprobe/first_output_timing.py` |

A snapshot without an entry gives null, which never equals a recorded digest,
so the result is "unsupported capture source profile" (UNPROVEN) or a
mismatch.

**Limit.** The check shows only that the recorded digests and the retained
snapshot agree. A campaign produced by modified producer code that records
its own digests consistently passes it. **What remains:** the snapshot is
retained with every campaign, so the producer code that actually ran can be
compared with reviewed files afterwards, file by file.

## Example

```python
from pathlib import Path
from kvprobe.nfs_capacity_reader import read_g4

report = read_g4(Path("campaign"), Path("config.json"), Path("serving/input.json"))
report["gate4"]   # PASS / FAIL / UNPROVEN; overall stays not_assessed
```

## Verification

- `tests/test_nfs_capacity_policy.py`: G4 policy cases (plan, observations,
  displacement, verdicts).
- `tests/test_nfs_capacity_identity.py`: snapshot lookups, null for absent or
  malformed entries, and no module hashes its own source.
- The maintainer ran their own G4 reader and this one on the same synthetic
  campaigns and required identical reports or the same refusal, after
  mapping that reader's `g4_assessment_version` key to this reader's
  `nfs_g4_assessment_version`. Otherwise the two differ by design only where
  the snapshot rule above applies.

**Measured use.** The maintainer ran one controlled tiny-reference family
series on their own hardware. At run time, G4 was judged by the maintainer's
own G4 reader. The family report was then built with this package: every
Gate was re-read from its originals, G4 with this package's capacity reader,
and the maintainer's G4 reader, run again on the same originals, gave the
same G4 report and the same family report. Since that comparison, the
port's report names its version key `nfs_g4_assessment_version`; that key
name is the only difference. The result is G1–G5 and `overall` PASS for
that tiny-reference family only, with Gate separation `enforced`. G3 is
`not_economical`, so numeric performance claims stay suppressed. The Gate 5
measured PASS covers envelope c1–c2 only, after an explicit upper-tier
clear. No earlier PASS was carried over. The originals are private, so this
cannot be checked from this repository, and it is not an independent
reproduction.

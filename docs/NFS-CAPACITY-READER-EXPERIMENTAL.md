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
capture path. The capture modules below write them; they become complete
public contracts with the public producer.

## Capture modules

The producer side of G4 capture is in this package as library code. Each
module is a whole copy of the maintainer's reviewed capture code with its
imports pointed at the SDK, so a campaign it records is read by the same
reader rules. None of them starts a process, mounts or runs a workload by
itself; a caller's host program drives them.

| Module | Role name in records | What it captures |
|---|---|---|
| `nfs_capacity_capture_scope` | `scope_capture.py` | Root-side scope receipts before and after one operation |
| `nfs_capacity_capture_io` | `io_capture.py` | Strict READ completion ledger around the backend read |
| `nfs_capacity_capture_baseline` | `baseline_capture.py` | Cache-disabled recompute baselines in a separate engine |
| `nfs_scope_collector` | `metadata_collector.py` | Bounded process/namespace metadata and its replay |
| `nfs_proc_source` | `proc_source.py` | Read-only Linux `/proc` acquisition |

**Capture profiles.** Records name the producer file by role and record its
SHA-256; the reader looks the role up in the campaign's source snapshot
under the campaign's profile (`kvprobe.nfs_capacity_capture_profile`):

| Profile | Snapshot paths | Chosen when |
|---|---|---|
| `maintainer` | `g4_capture/<role>`, `scope-collector/<role>` | the snapshot holds any of these paths (or no profile path) |
| `public_v1` | `kvprobe/nfs_capacity_capture_*.py`, `kvprobe/nfs_scope_collector.py`, `kvprobe/nfs_proc_source.py` | the snapshot holds only public paths |

Campaigns recorded with the maintainer's capture package read exactly as
before. A producer using these modules records
`nfs_capacity_capture_profile.local_sources(...)` and must retain the same
files under the `public_v1` paths in its snapshot. The source identity
limit below applies to both profiles.

**Session and sweep tool profile.** The store binding and read association
also recognize the producer's session and sweep tools by exact digest. Besides
the maintainer's tools they recognize the public copies in
`scripts/nfs_family/session/` (`PUBLIC_V1_TOOLS` in
`kvprobe.nfs_capacity_capture_profile`, kept equal to those files by a test).
A snapshot must match one profile completely; a mix of the two is not
recognized and the campaign stays UNPROVEN.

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

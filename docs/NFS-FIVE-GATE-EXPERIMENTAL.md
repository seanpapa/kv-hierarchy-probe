# Experimental NFS five-gate family: readers, report and producer

This page says what the experimental NFS five-gate family code in package 0.4.0 does, what it
does not do yet, and what the maintainer's own measurement shows. The
readers, assessments, evidence 0.7.0 with `ingest`/`report`, the producer
and capture libraries, and the host programs that collect a family run are
here. The maintainer has run these host programs once through the
tiny-reference workflow on their own host (see
[producer](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md)).

## What is included

All of it is experimental. Evidence 0.7.0 is read by `kvprobe ingest` and
`kvprobe report`; the rest is Python APIs and scripts.

| Part | Module | Guide |
|---|---|---|
| Frozen family contract: what G1–G5 share and each Gate's axes | `kvprobe/nfs_family_contract.py` | [family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md) |
| G1–G3 with the CPU cache on: role plans, producer API, offline assessment, Gate separation | `kvprobe/nfs_role_plan.py`, `nfs_role_producer.py`, `nfs_role_qualification.py` | [role path](NFS-ROLE-QUALIFICATION-EXPERIMENTAL.md) |
| G4 capacity reader | `kvprobe/nfs_capacity_*.py` | [capacity reader](NFS-CAPACITY-READER-EXPERIMENTAL.md) |
| G5 envelope: plan, policy, witness adapter, producer API, assessment | `kvprobe/nfs_sweep_*.py`, `nfs_envelope*.py` | [envelope](NFS-ENVELOPE-EXPERIMENTAL.md) |
| Family binding: re-read every Gate's originals and bind them to one contract and execution plan | `kvprobe/nfs_family_binding.py` | [family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md) |
| Family report: G1–G5 and `overall`, economics apart | `kvprobe/nfs_family_report.py` | [family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) |
| Evidence 0.7.0: `ingest --adapter nfs-family` and `report` | `kvprobe/nfs_family_evidence.py` | [family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md) |
| Producer: root coordinator, Gate drivers, stack preflight (not installed) | `scripts/nfs_family/` | [producer](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md) |

Every module ships with synthetic GPU-free tests (`python -m unittest
discover -s tests`). Synthetic results are tests, not measurements.

## What is not included yet

- **A run of the public producer beyond one host.** The Gate drivers in
  `scripts/nfs_family/` are the host programs of the maintainer's measured
  run with host values from an operator file and the installed offload
  server (below). The maintainer has run that combination on their own host
  only; no run on another host or by anyone else is recorded.
- **Offload cleanup and API shutdown.** The public session
  (`scripts/nfs_family/session/`) runs LMCache's installed offload server
  only (`offload_cleanup: installed`) and refuses `wakeup_reference`. The
  maintainer's measured run used a private wake-up-and-join offload server
  in all five Gates; it replaces the serving-long receiver, not only cleanup.
  By source comparison its request handling is the same apart from a running
  check. It avoids an abort in the installed `ZMQOffloadServer.close()`
  (closing a socket while the receiver thread is blocked in `recv`). It does
  not fix the recorded incomplete API shutdown. In every Gate a non-daemon
  `asyncio_0` thread remained after about five seconds of drain, while the
  public shutdown API returned, the cache registry entry was absent and child
  processes exited 0 with no timeout. Both need an LMCache upstream fix. The
  incomplete shutdown stays recorded; no thread is allowlisted and no
  criterion is relaxed. Gate judgement does not read shutdown or exit
  results; Gate separation requires an integer exit code and an empty
  process group.
- **Planning and demo commands.** There is no `kvprobe` command to plan a
  family run or show a demo. The bundled synthetic examples with `report`
  and the coordinator's `dry-run` stand in for them. The release anchor of
  the producer source is recorded as `not_checked`.
- **Other configurations.** Only the tiny reference condition of the frozen
  contract has been exercised.

## What the maintainer's measurement shows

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
It is not a result for other models, stacks or sizes.

**Public producer run.** The maintainer then collected the same
tiny-reference family with the [producer](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md)
in this repository, on the same host, with LMCache's installed offload
server. `ingest` and `report` on the collected run, with no change to it,
gave the same result: G1–G5 and `overall` PASS, Gate separation `enforced`,
G3 `not_economical` with numeric performance claims suppressed, and Gate 5
c1–c2 for this tiny reference only. Abnormal shutdowns stay recorded
separately. These originals are private too.

# Experimental NFS five-gate family: readers and report (partial, unreleased)

This page says what the unreleased NFS five-gate family code does, what it
does not do yet, and what the maintainer's own measurement shows. It is a
**partial publication**: the readers, assessments and the producer and
capture libraries are here; the host programs that drive those libraries and
collect the originals are not.

## What is included

All of it is experimental, Python-only and outside `kvprobe report`.

| Part | Module | Guide |
|---|---|---|
| Frozen family contract: what G1–G5 share and each Gate's axes | `kvprobe/nfs_family_contract.py` | [family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md) |
| G1–G3 with the CPU cache on: role plans, producer API, offline assessment, Gate separation | `kvprobe/nfs_role_plan.py`, `nfs_role_producer.py`, `nfs_role_qualification.py` | [role path](NFS-ROLE-QUALIFICATION-EXPERIMENTAL.md) |
| G4 capacity reader | `kvprobe/nfs_capacity_*.py` | [capacity reader](NFS-CAPACITY-READER-EXPERIMENTAL.md) |
| G5 envelope: plan, policy, witness adapter, producer API, assessment | `kvprobe/nfs_sweep_*.py`, `nfs_envelope*.py` | [envelope](NFS-ENVELOPE-EXPERIMENTAL.md) |
| Family binding: re-read every Gate's originals and bind them to one contract and execution plan | `kvprobe/nfs_family_binding.py` | [family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md) |
| Family report: G1–G5 and `overall`, economics apart | `kvprobe/nfs_family_report.py` | [family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) |

Every module ships with synthetic GPU-free tests (`python -m unittest
discover -s tests`). Synthetic results are tests, not measurements.

## What is not included yet

- **Host programs.** The host programs that run the G1–G5 workloads, mount the
  NFS export and write the originals are the maintainer's private code. The
  producer and capture libraries they drive are included and act only
  through hooks the caller implements: `nfs_role_producer` (`RoleHooks`),
  `nfs_envelope_producer` (`EnvelopeHooks`) and `nfs_sweep_capture` (a
  caller-supplied engine). With this checkout you can run the tests, assess
  retained originals you already have and drive those libraries with your
  own hooks; no ready-to-run host program collects new originals. A
  generalized public producer is a separate, later pull request.
- **Evidence and CLI.** There is no normalized evidence version, `ingest`
  adapter or `report` dispatch for the family; the family report is a Python
  API. A normalized evidence version is planned with the public producer.
  Evidence 0.4.0, 0.5.0 and 0.6.0 and their reports are unchanged.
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

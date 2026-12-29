# Versioning

This repository versions two kinds of thing separately, and they change independently:

- the **package** — the installable `kv-hierarchy-probe`, versioned per release;
- each **data contract** — a JSON or CSV format that a command writes or reads, versioned on its own.

A `0.3.0` in one contract says nothing about a `0.3.0` in another. The product terms **V1 candidate**
and **V2** name a claim scope, not a number in any file; see [PROFILES.md](PROFILES.md).

## Rules

| Rule | |
|---|---|
| Format | `MAJOR.MINOR.PATCH`. The package follows PEP 440 (`0.1.0` is the first public release). |
| Before 1.0 | An **incompatible** change bumps MINOR (`0.2.x` → `0.3.0`). A new evidence version also bumps MINOR, even when it is compatible (`0.3.x` → `0.4.0` added evidence `0.7.0`). Any other compatible addition, or a correction, bumps PATCH. |
| Verdicts | A change that alters the verdict or exit status of a document the report already accepts is incompatible. A change to the wording of a reason or result alone is a correction. |
| From 1.0 | Semantic versioning: incompatible → MAJOR, compatible addition → MINOR, correction → PATCH. |
| `-experimental` | Marks a contract whose producer has not passed acceptance. Removing the suffix is itself a recorded change. |
| Readers | Every reader states the versions it accepts and refuses others with a message naming the version. |
| Dropping a version | Recorded in the history below, in the same change that drops it. |
| One registry | The table below is the only list of version fields. Other documents link here instead of restating it. |
| Checked | `tests/test_versioning.py` compares this table with the code: every version field the code writes must be listed, and the versions written must match. |
| Releases | A release bumps the package version and lists the contract versions it ships. |

## Registry

| Field | Written | Also read | What it versions | Defined in |
|---|---|---|---|---|
| `version` | `0.4.0` | — | The package | `pyproject.toml` |
| `schema_version` | `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`, `0.7.0` | `0.3.0`, `0.3.1`, `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`, `0.7.0` | Legacy local evidence, NFS G1-only, paired NFS G1+G2, explicit retained NFS G1+G2+G3 admission envelope, or experimental NFS five-gate family document | `kvprobe/ingest.py`, `kvprobe/report.py`, `kvprobe/scope_contract.py`, `kvprobe/nfs_timing.py`, `kvprobe/nfs_admission.py`, `kvprobe/nfs_family_evidence.py`, [EVIDENCE.md](EVIDENCE.md#versioned-contracts) |
| `assessment_version` | `0.8.0` (existing paths), `0.9.0` (paired NFS), `0.11.0` (admission NFS), `0.12.0` (NFS family) | — | The JSON that `report` emits | `kvprobe/report.py` (`ASSESSMENT_VERSION`), `kvprobe/nfs_timing.py`, `kvprobe/nfs_admission.py`, `kvprobe/nfs_family_evidence.py` |
| `normalized_by.version` | `0.4.3`, `0.1.0-experimental` | — | Legacy context adapter / experimental NFS reference adapter | `kvprobe/ingest.py` (`ADAPTER_VERSION`), `kvprobe/nfs_ingest.py` (`NFS_ADAPTER_VERSION`) |
| `manifest_version` | `0.2.1` | — | The `doctor` capability manifest | `kvprobe/doctor.py` |
| `tier_check_version` | `0.2.1` | — | The `tier-check` result: read-only host conditions for a local PCIe NVMe run; each check records `required_for_ready`, and a required `SKIP` blocks readiness. Not Gate 1 evidence | `kvprobe/tier_check.py`, `schemas/tier-check-v0.2.1.schema.json` |
| `geometry_version` | `0.2.0` | — | The `geometry` output | `kvprobe/geometry.py` |
| `nfs_client_version` | `0.2.0-experimental` (workload checkpoint) | `0.1.0-experimental` (complete client), `0.2.0-experimental` (parent-bound workload) | Request originals can be evaluated before/without stack shutdown; lifecycle health is separate | `kvprobe/nfs_client.py`, `kvprobe/nfs_client_process.py` |
| `nfs_client_observation_version` | `0.1.0-experimental` | — | Raw client observation view separates measurement availability from stack health; teardown is not a Gate 1 condition | `kvprobe/nfs_client.py` |
| `nfs_client_process_version` | `0.1.0-experimental` | `0.1.0-experimental` | Parent-observed wait/signal/timeout, logs and artifact seal; actual stack outcome is independent of measurement availability | `kvprobe/nfs_client_process.py` |
| `scope_inventory_version` | — | `0.1.0-experimental` | Root-side trusted namespace/membership originals read by the experimental NFS reference adapter | `kvprobe/nfs_qualification.py` |
| `nfs_path_binding_version` | `0.1.0-experimental` | `0.1.0-experimental` | Read-only process/path-to-counter-filesystem metadata; matched is not serving verification or exclusive/export-subtree proof | `kvprobe/nfs_path_binding.py` |
| `nfs_serving_capture_version` | `0.1.0-experimental` | `0.1.0-experimental` | Raw serving-callback candidate capture and replay; client/baseline provenance and competing I/O remain unqualified, no serving verdict | `kvprobe/nfs_serving.py` |
| `nfs_capture_version` | `0.1.0-experimental` | `0.1.0-experimental` | Raw NFS snapshot, operation and file-I/O bundle manifests; observation only, not normalized serving evidence | `kvprobe/nfs_bundle.py` |
| `nfs_sweep_capture_version` | `0.1.0-experimental` | `0.1.0-experimental` | Plan-bound raw capacity-entry/batch capture and offline replay; no runtime, service or Gate 4/5 qualification | `kvprobe/nfs_sweep_capture.py`, [raw operation API and limits](NFS-SWEEP-CAPTURE-EXPERIMENTAL.md) |
| `nfs_sweep_plan_version` | `0.1.0-experimental` | `0.1.0-experimental`, `0.2.0-experimental` | Declared capacity working sets and distinct-entry concurrent request schedules; no execution, qualification or Gate 4/5 verdict. 0.2.0 is the capacity-plan version of G4 capacity campaigns: the 0.1.0 schema with up to 256 entries per plan and per working set; the SDK reads it and writes only 0.1.0 | `kvprobe/nfs_sweep_plan.py`, [schedule API and limits](NFS-SWEEP-PLAN-EXPERIMENTAL.md) |
| `nfs_envelope_policy_version` | `0.1.0-experimental` | `0.1.0-experimental` | Ex-ante NFS Gate 5 policy: required levels, direct I/O, expected byte mapping with explicit shortfall/excess bounds, quiet duration; diagnostic candidates never qualify | `kvprobe/nfs_envelope.py`, [envelope API and limits](NFS-ENVELOPE-EXPERIMENTAL.md) |
| `nfs_envelope_batch_version` | `0.1.0-experimental` | `0.1.0-experimental` | Per-batch witness: runtime, upper-tier clear, request/process/worker membership, completed direct-read ledger, scope frames, recompute baselines, M1–M5 source path/hash inventory. Also covers the M1–M5 adapter input records, which carry no version field. `sources`, `source_gaps` and nullable runtime/ledger fields were added inside `0.1.0-experimental` while it was in development, before it reached the default branch; any later change of this kind needs a new version | `kvprobe/nfs_envelope.py`, `kvprobe/nfs_envelope_adapter.py`, `kvprobe/nfs_envelope_producer.py`, [adapter inputs](NFS-ENVELOPE-ADAPTER-EXPERIMENTAL.md) |
| `nfs_envelope_assessment_version` | `0.1.0-experimental` | — | Ordered batch/level qualification and contiguous envelope; `gate5` only for `controlled_capture`, G1–G4/overall not assessed | `kvprobe/nfs_envelope.py` |
| `nfs_family_contract_version` | `0.1.0-experimental` | `0.1.0-experimental` | Five-gate family and role contract declared before an integrated run; comparison with retained runs only, no Gate verdict or inherited result | `kvprobe/nfs_family_contract.py`, [family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md) |
| `nfs_role_plan_version` | `0.1.0-experimental` | `0.1.0-experimental` | G1–G3 role plan bound to a frozen family contract: entries, decided workload and cost boundary, process order, budget and the derived attempt list | `kvprobe/nfs_role_plan.py`, [role path](NFS-ROLE-QUALIFICATION-EXPERIMENTAL.md) |
| `nfs_execution_plan_version` | `0.1.0-experimental` | `0.1.0-experimental` | Per-Gate order, plan digests and session/tier labels for the integrated five-gate run | `kvprobe/nfs_role_plan.py` |
| `nfs_gate_session_version` | — | `0.1.0-experimental`, `0.2.0-experimental` | Observed per-Gate session record written by the caller's host wrapper; checked for fresh, separate, sequential sessions and tiers. 0.2.0 replaces the single `serving` process with `serving_processes` (labelled list, each with its own collection and API shutdown status) for Gates with several serving processes such as G4 | `kvprobe/nfs_role_plan.py` |
| `nfs_role_attempt_version` | `0.1.0-experimental` | `0.1.0-experimental` | One planned role attempt as run: status, error, timing receipt, GPU snapshots, store writes, read buffer digest, clear interval | `kvprobe/nfs_role_producer.py`, `kvprobe/nfs_role_qualification.py` |
| `nfs_role_process_version` | `0.1.0-experimental` | `0.1.0-experimental` | Serving or recompute process record: identity, actual runtime or cache-disabled state, sampling, warmup receipts | `kvprobe/nfs_role_producer.py`, `kvprobe/nfs_role_qualification.py` |
| `nfs_role_assessment_version` | `0.1.0-experimental` | — | CPU-cache-on G1/G2/G3 decision from a sealed role campaign; `gateN` only for `controlled_capture`; other Gates and overall not assessed | `kvprobe/nfs_role_qualification.py` |
| `nfs_family_binding_version` | `0.1.0-experimental` | — | Per-Gate re-verification of retained originals bound to one frozen family and execution plan, with every block to a five-gate PASS listed by kind; `overall` and `gateN` not assessed | `kvprobe/nfs_family_binding.py`, [family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md) |
| `nfs_family_report_version` | `0.1.0-experimental` | — | G1–G5 and `overall` from one family binding record: Gate PASS only when unblocked, overall PASS only with all Gates PASS, separation `enforced` and one clock domain; economics reported apart; claims only for PASS and an `economical` G3 outcome. Not read by `kvprobe report` | `kvprobe/nfs_family_report.py`, [family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) |
| `nfs_family_run_version` | — | `0.1.0-experimental` | Family run manifest `family-run.json` that `ingest --adapter nfs-family` reads: contract, execution plan, session records and per-Gate campaign paths inside the run | `kvprobe/nfs_family_evidence.py`, [family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md) |
| `g4_io_capture_version` | `0.1.0-experimental` | — | Raw G4 READ completion ledger written by `kvprobe/nfs_capacity_capture_io.py`. The other capture records of the same modules (`g4_scope_capture_version`, `g4_recompute_runtime_version`, `g4_recompute_entry_version`, `scope_collection_record_version`) are written at `0.1.0-experimental` through a module constant. Field names are shared with the maintainer's capture records, so the capacity reader reads both | `kvprobe/nfs_capacity_capture_io.py`, `kvprobe/nfs_capacity_capture_scope.py`, `kvprobe/nfs_capacity_capture_baseline.py`, `kvprobe/nfs_scope_collector.py`, [capacity reader](NFS-CAPACITY-READER-EXPERIMENTAL.md#capture-modules) |
| `nfs_g4_assessment_version` | `0.1.0-experimental` | — | G4 report of the SDK port of the maintainer's reviewed capacity reader: the same report as that reader except for the name of this version key; source identity from the campaign's snapshot | `kvprobe/nfs_capacity_policy.py`, [capacity reader](NFS-CAPACITY-READER-EXPERIMENTAL.md) |
| `nfs_admission_plan_version` | `0.1.0-experimental` | `0.1.0-experimental` | Ex-ante tiny admission schedule with separate store/reuse recompute arms, common timing plan and declared expected reuses; not execution or Gate 3 proof | `kvprobe/nfs_admission_plan.py` |
| `nfs_write_capture_version` | `0.1.0-experimental` | `0.1.0-experimental` | Raw WRITE callback window with retained proc originals; no store-ready, serving or Gate 3 verdict | `kvprobe/nfs_write_observation.py` |
| `nfs_timing_plan_version` | `0.1.0-experimental` | `0.1.0-experimental` | Predeclared bounded serial pair IDs, clock domain and common warmup policy; not execution proof | `kvprobe/nfs_timing.py` |
| `first_output_timing_version` | `0.1.0-experimental` | `0.1.0-experimental` | Raw serial application-first-output timing prototype; neither serving verification nor Gate 2 assessment | `kvprobe/first_output_timing.py` |
| `diagnostic_version` | — | `0.1.0-experimental` | Legacy NFS file-I/O diagnostic input; missing snapshot provenance stays unavailable | `kvprobe/nfs_bundle.py` |
| `trace_plan_version` | `0.1.0` | — | The `gate1 plan` output | `kvprobe/nvme_plan.py` |
| `collector_version` | `0.3.0-experimental` | — | The `gate1 capture` collector | `kvprobe/nvme_capture.py` |
| `trace_contract_version` | `0.2.0` | `0.2.0` | The capture files `gate1 analyze` reads | `kvprobe/nvme_capture.py`, `kvprobe/nvme_trace.py` |
| `trace_observation_version` | `0.2.0`, `0.3.0` | — | The `gate1 analyze` output: `0.2.0` under strict ordering, `0.3.0` under opt-in causal ordering | `kvprobe/nvme_trace.py` |
| `verification_contract_version` | — | `0.1.0` | The operator review JSON that `gate1 verify` reads; written by the operator, not the code | `kvprobe/serving_verification.py` |
| `serving_verification_version` | `0.1.0-experimental` | — | The `gate1 verify` output | `kvprobe/serving_verification.py` |
| `phase_export_version` | `0.1.0-experimental` | — | The g5 client's phase export metadata | `scripts/g5_controlled_kv_experiment.py` |
| `baseline_version` | `0.1.0` | — | The regression-summary format produced by `scripts/tools/summarize_runs.py` and compared by `scripts/tools/verify_against_baseline.py`; separate from normalized evidence | `examples/baselines/`, `scripts/tools/summarize_runs.py` |

## History

The registry above is the current state of `main`. Each release below lists the contract versions it
ships; a package release does not reset them. The [changelog](../CHANGELOG.md) describes what changed
for a user.

### 0.4.0 — 2026-12-29

- **Package:** `0.3.0` → `0.4.0`. Every change is compatible; the minor bump follows the
  new-evidence-version rule above.
- **Evidence:** written `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`, `0.7.0`; read `0.3.0`, `0.3.1`,
  `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`, `0.7.0`. Default ingest remains local `0.3.2`.
- **Assessments:** existing paths `0.8.0`, paired NFS `0.9.0`, admission NFS `0.11.0`,
  NFS family `0.12.0`. The contracts added below start at `0.1.0-experimental` (the Gate
  session record is also read at `0.2.0-experimental`, and the sweep plan at
  `0.2.0-experimental`); the registry lists them all. Contracts not named below keep their
  `0.3.0` versions.

- Add an experimental NFS sweep plan contract for ordered working sets and explicit
  distinct-entry batches. It declares future attempts without executing them.
- Add an experimental raw operation capture/replay contract binding those plans to
  per-request engine observations and NFS counter originals. No configured live
  runner, service qualification or NFS G4/G5 assessment is added. Existing
  contracts are unchanged.
- Add experimental NFS Gate 5 policy, batch witness and assessment contracts. They
  qualify plan-ordered distinct-entry batches and report the contiguous envelope
  through a new path; evidence 0.4.0/0.5.0/0.6.0, the NFS client qualification and
  existing assessments are unchanged.
- Add an M1–M5 adapter that writes the Gate 5 batch witness from producer records
  under the same `nfs_envelope_batch_version`, and a `retained_replay` policy
  provenance that never qualifies a batch.
- `nfs_envelope_batch_version` `0.1.0-experimental` gained `sources`,
  `source_gaps` and nullable runtime/ledger fields while it was in development,
  before it reached the default branch. This exception covers only that period;
  any later change of this kind is recorded as a new version. The M1–M5 records have
  no version field of their own and follow this version.
- Add an experimental five-gate family contract. It declares
  the common model/runtime/tier/geometry/measurement rules, roles and per-Gate
  axes before an integrated run and compares retained runs with it. No Gate
  verdict is produced and no earlier result is inherited.
- Add experimental CPU-cache-on G1–G3 role contracts: role
  plan, execution plan, observed Gate session record, attempt and process records,
  and the role assessment. A separate path; evidence 0.4.0/0.5.0/0.6.0, the NFS
  client qualification and the G5 envelope are unchanged.
- Before the G5 contracts reached the default branch, tighten their assessment:
  sealed producer stage errors or missing outcomes are source gaps; quiet READ
  RPC operations/transmissions prevent qualification; the controlled profile
  requires an actual enabled 16,384 B upper tier. No field or legacy contract
  changes. These corrections were made within the three G5
  `0.1.0-experimental` contracts during their development; they do not
  permit changing frozen meanings afterwards. Original campaign bytes and stored reports are preserved;
  corrected reassessments are separate records.
- Add experimental evidence `0.7.0` (NFS five-gate family document, read by
  the new family assessment) and the family run manifest it is ingested from.
  Reports for 0.3.x–0.6.0 are unchanged byte for byte, checked against
  recorded digests of every bundled example.

### 0.3.0 — 2026-12-04

- **Package:** `0.2.1` → `0.3.0`. The legacy scope refusal below is incompatible under
  the pre-1.0 rule. Evidence/assessment contract numbers are not package versions.
- **Evidence:** written `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`; read `0.3.0`, `0.3.1`,
  `0.3.2`, `0.4.0`, `0.5.0`, `0.6.0`. Default ingest remains local `0.3.2`.
- **Assessments:** existing paths `0.8.0`, paired NFS `0.9.0`, admission NFS `0.11.0`.
  The registry above lists all raw/helper contracts; unchanged contracts retain their
  `0.2.1` versions. NFS reference normalization adds `0.1.0-experimental`, while the
  legacy adapter stays `0.4.3`.

- Explicit `ingest --adapter nfs-admission` writes a new 0.6.0 envelope with a frozen
  admission plan, unchanged 0.5.0 reuse evidence and retained S-baseline/store originals.
  Its report uses the new admission assessment 0.11.0; existing 0.3.x/0.4.0/0.5.0
  assessments stay unchanged.
  Report independently checks store completion/source/physical originals and all planned
  attempts before computing admission economics. Completion-source qualification accepts
  only the reviewed save method's exact shape, including its NVTX and zero-argument
  `torch.inference_mode()` decorators. WRITE snapshots carrying `capture_error` or
  `context_after`, even with null values, or unsupported snapshot/proc-reference fields
  are refused with exit 2. An original absent from the retained inventory keeps its
  attempt unproven; a present original that lacks a contract field is refused with exit 2.
  A valid unfavorable measurement can pass G3 with NOT_ECONOMICAL. Unknown non-target
  routes remain unproven.
- G4/5 remain unsupported for the admission envelope, so even G1–G3 PASS is overall PARTIAL:
  performance claims and numeric metrics stay withheld. Examples/CPU fixtures are synthetic.
  The maintainer's three-entry admission run is described in [EVIDENCE](EVIDENCE.md). See
  [the admission contract](NFS-ADMISSION-EXPERIMENTAL.md).

- Experimental admission plans freeze separate store/reuse recompute roles and an ex-ante
  reuse estimate; they do not establish execution or a Gate 3 result.
- Experimental WRITE capture/replay adds a separate raw window contract. Existing snapshot,
  read-only operation contracts remain unchanged. The raw helper itself grants no Gate 3
  assessment or live acceptance; the explicit admission envelope above is assessed separately.

- Explicit NFS reference ingest writes 0.4.0 and report judges Gate 1; Gates 2–5 remain
  unmeasured. G1-only success is overall PARTIAL with performance claims suppressed.
- The raw NFS client reader accepts buffered mode only when the recorded actual runtime and
  configured NFS mode agree; local reference controls keep their original direct-I/O requirement.
- Incompatible assessment boundary: new `target_scope`, NFS provider or tier identity declarations
  inside 0.3.x now raise an input error, including fatal runs. Previously accepted legacy examples
  keep their complete assessments apart from the assessment version field. This refusal includes
  scope-mixing documents that the old reader accepted despite violating their old schema.
- Existing-path `assessment_version` advances from `0.7.1` to `0.8.0`.
  No existing schema file, canonical legacy configuration bytes or default ingest output changes.
- Explicit configuration APIs accept `evidence_version="0.4.0"`; `fingerprint --evidence-version`
  and `ingest --adapter nfs-reference` select the new path. Existing defaults remain legacy.
  New NFS arm identity binds opaque scope/service/export/client IDs, RDMA transport and I/O mode.
  Explicit 0.4.0 permits zero upper-tier reusable capacity for a controlled
  cache-disabled setup; 0.3.x validation and schema files keep requiring a positive capacity.
- Correction: `tier_check_version` `0.2.0` → `0.2.1`. Only the T6 finding text changes, when `io`
  is not yet enabled for child cgroups: it now says `io` is expected once Docker runs, instead of
  saying the runtime enables it as it starts a container. Statuses, readiness and exit codes are
  unchanged. New schema file `schemas/tier-check-v0.2.1.schema.json`; `tier-check-v0.2.0.schema.json`
  stays for earlier results.

- **Paired NFS:** evidence 0.5.0 wraps a declared timing plan and independently assessed
  0.4.0 G1 documents. `ingest --adapter nfs-paired` selects it; default and legacy
  configuration versions do not change. Warmup/timing originals and every planned
  attempt are required for G2 PASS. G3–5 remain unmeasured on this path and claims
  suppressed even when G1+G2 pass. The maintainer's three-pair run has unpublished raw
  data; bundled examples are synthetic. Broader qualification remains pending.

### 0.2.1 — 2026-11-26

- **Unchanged:** every contract keeps the version it had in `0.2.0`; only the package version moves.

### 0.2.0 — 2026-11-19

- **Changed, incompatible:** `assessment_version` `0.6.2` → `0.7.1` (two Gate 3 and Gate 4 verdicts
  changed for documents the report already accepted; `0.7.1` is a wording correction on top);
  `geometry_version` `0.1.1` → `0.2.0` (unsupported declared layouts now exit 2);
  `tier_check_version` `0.1.0` → `0.2.0` (thirteen checks, new schema file
  `schemas/tier-check-v0.2.0.schema.json`; `tier-check-v0.1.0.schema.json` stays for earlier
  results).
- **Changed, compatible:** `schema_version` written `0.3.1` → `0.3.2` (an optional pair of Gate 4
  counts), read `0.3.0`, `0.3.1` and `0.3.2`; `normalized_by.version` `0.4.2` → `0.4.3`.
- **Unchanged:** every other contract keeps the version it had in `0.1.1`.

### 0.1.1 — 2026-11-15

- **New:** `tier_check_version` `0.1.0`, the `tier-check` result
  ([TIER-CHECK](TIER-CHECK.md#5-output-and-exit-codes)).
- **Unchanged:** every other contract keeps the version it had in `0.1.0`.

### 0.1.0 — 2026-11-13 (first public release)

The data-contract numbers below were reached in private development and kept at release. The public
changelog summarizes the implemented behavior rather than replaying unpublished development releases.

- **Evidence:** ingest writes `0.3.1`; report reads `0.3.0` and `0.3.1`. Both bind measured evidence
  to configuration fingerprints. `0.3.1` can name Gate 5's cacheable tokens per request. Unsupported
  evidence versions are refused with guidance to normalize measurement outputs using `kvprobe ingest`.
- **Assessment and adapter:** assessment `0.6.2` reports Gate 5 at batch scope and does not read a
  Gate 4 store write as proof that the entry reached the target device. Adapter `0.4.2`
  credits a batch only when its byte check and every response's correctness agree; input size is
  retained when consistently recorded. Missing evidence still withholds performance claims.
- **Geometry and capability inventory:** geometry `0.1.1` records config provenance and derived KV
  bytes; doctor `0.2.1` records capability observations. Neither is a serving verification.
- **NVMe observation:** input `0.2.0` requires CPU-bearing setup and completion records. Inputs with
  no CPU field are refused, not upgraded by guessing CPU provenance. The bundled trace is synthetic.
  Strict observation output is `0.2.0`; opt-in causal output is `0.3.0`. The collector, phase exporter
  and serving review remain experimental under the registry's explicit labels and scope limits.
- **Regression summaries:** `baseline_version: "0.1.0"` identifies the summary format and is separate
  from the evidence document's `schema_version`. It does not change recorded measurement values.

`schemas/evidence-v0.2.0.schema.json` supplies shared definitions referenced by the accepted evidence
schemas; its presence does not make standalone `0.2.0` evidence a supported report input.

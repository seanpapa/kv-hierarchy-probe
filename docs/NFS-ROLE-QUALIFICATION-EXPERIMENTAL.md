# Experimental CPU-cache-on G1–G3 role qualification

Integration step 2. Three modules let G1–G3 be measured again under the frozen
[family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md): CPU cache on, NFS
service **after an explicit upper-tier clear**, a separate cache-disabled
recompute. This is a new path. Evidence 0.4.0/0.5.0/0.6.0, the CPU-cache-off
NFS client qualification and the G5 envelope are not used or changed, and
their earlier results are not inherited.

Only synthetic GPU-free tests accompany these modules. No campaign has been
assessed with them.

## Why a separate path

The earlier G1–G3 results used a CPU-cache-off serial reference with a
different warmup. They cannot serve as evidence for the CPU-on family, so the
roles are collected again. The low-level capture, replay and M1–M5 adapter
from the G5 work are reused as they are. Each NFS-hit attempt is captured as a
concurrency-1 batch, which is a recording format here, not a G5 envelope.

## Role plan (`kvprobe.nfs_role_plan`)

| Field | Content |
|---|---|
| `family_contract_sha256` | Digest of the frozen contract |
| `gate`, `provenance` | `G1`/`G2`/`G3`; `synthetic` or `controlled_capture` |
| `entries` | Entry ID, planned prompt digest, context (must equal the contract) |
| `workload` | G1 `entries` (from contract); G2 `context_tokens` (contract) and `pair_count`; G3 `expected_reuses` (contract assumption), `entry_count`, `reuse_attempts_per_entry`, `cost_boundary` |
| `process_order` | `["recompute","serving"]` or `["serving","recompute"]` |
| `budget` | `recompute_seconds`, `serving_seconds`, `retrieval_seconds`, `max_retries` |
| `attempts` | Derived by `write_role_plan`; any edit is refused |

Values that are not fixed by the contract have no default. A draft lists them
(`validate_role_plan(..., draft=True)`), and `write_role_plan` refuses to
freeze until they are set.

Derived attempts:

```
G1  per entry: recompute, store, nfs_hit
G2  per pair : recompute, store, nfs_hit           (one entry per pair)
G3  per entry: recompute_s, store_s, then k times: recompute_r, reuse_r
```

`expected_reuses` (2) is the contract's ex-ante workload assumption.
`reuse_attempts_per_entry` is the measured attempt count. They are separate
fields and the assessment reports both.

## Producer (`kvprobe.nfs_role_producer`)

`prepare_campaign` copies the contract and plan and writes the derived sweep
plan. `run_role_process` runs one process kind, so the two kinds always run in
separate processes:

- **recompute**: cache disabled. Each recompute attempt is a first-output
  receipt bracketed by GPU snapshots.
- **serving**: CPU cache on.
  - Each store attempt is a first-output receipt plus the host's write calls
    and readiness.
  - Each NFS-hit attempt runs: clear (M5 with its interval) → scope before →
    read ledger → raw quiet/request/quiet capture → ledger end (M1) → GPU
    snapshots → read buffer digest → scope after (M2) → runtime/membership (M4).

A failed stage is recorded in the attempt with its error. Later attempts still
run, so every planned row remains. The host implements `RoleHooks`.

## Assessment (`kvprobe.nfs_role_qualification.assess_role_campaign`)

`assess_role_campaign(campaign, seal_sha256)` checks the seal, contract, plan
and derived sweep plan, then rereads every original.

- **Process checks**: actual serving runtime equal to the contract; recompute
  observed cache-disabled; contract sampling; complete warmup receipts with the
  contract warmup input; the planned process order observed.
- **G1**: each NFS hit is QUALIFIED only when all of these hold:
  - quiet windows at least the contract duration, with no payload and no READ RPC
  - READ payload exactly one entry, no write payload, no RPC error, timeout or retransmission
  - the clear completed after the store was ready and before the request
  - one returned direct read of the stored file by the serving process, inside the request
  - the read buffer equal to the stored buffer
  - complete scope frames
  - output equal to a valid recompute

  A different output against a valid recompute is FAILED. Anything missing is
  UNPROVEN.
- **G2**: a pair is valid when both arms qualify and both have GPU snapshots
  listing only their own process and bracketing the request. The latency is
  first output minus submission, never completion. A slower or equal retrieval
  is reported as such.
- **G3**: store cost is the store-S metric (`first_output`, `completion` or
  `ready`, as the plan says) minus the recompute-S first output. Each reuse
  saving is recompute-R minus reuse-R first output, minus the clear interval
  when the boundary includes it. `outcome` is `economical` or
  `not_economical`; both are kept.

| Decision | When |
|---|---|
| PASS | Every planned attempt QUALIFIED and the process order observed |
| FAIL | Any attempt FAILED (wrong output against a valid recompute) |
| UNPROVEN | Otherwise, including attempts that were never recorded |

`gateN` is written only for `controlled_capture` plans. Synthetic plans
report `synthetic_decision`. Other Gates and `overall` stay `not_assessed`,
`numeric_performance_claims` stays `suppressed`, and `prior_results` stays
`not_inherited`.

## Gate separation (S5)

`write_execution_plan` lists the Gates in the contract's order with a plan
digest and unique session/tier labels. `verify_gate_separation(plan, contract,
records)` reads the wrapper's observed `nfs_gate_session_version` records and
reports one status:

- `enforced`: every Gate's processes and tier are distinct, the tier was empty
  at start, the recompute was cache-disabled, and the Gates did not overlap.
- `violated`: a process or tier was reused, a tier was not empty at start, or
  Gates overlapped.
- `not_established`: a record or an observation is missing.

The plan alone never makes a session fresh. Collection and API shutdown status
are copied per Gate and kept separate.

Record version 0.1.0 holds one `serving` process. Version 0.2.0 replaces it
with `serving_processes`, a labelled list, for Gates with several serving
processes (G4 runs one per capacity group). Each listed process is checked
like the single one, and a Gate's interval runs from its earliest start to its
latest end. Both versions may appear in one check. Times are compared as
recorded, so all records must come from one clock domain; the
[family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md) reports whether they do.

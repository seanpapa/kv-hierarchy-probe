# Experimental five-gate family binding

Integration step 3, first part. `kvprobe.nfs_family_binding.bind_family_runs`
takes one retained run per Gate, re-reads each with that Gate's own assessor,
and checks that all of them belong to one frozen
[family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md) and one execution plan.
It lists every reason the set cannot count toward a five-gate PASS.

It does **not** produce a five-gate verdict. `overall` and `gate1`–`gate5`
stay `not_assessed` here and `overall_rule` is `nfs_family_report`: the
[family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) decides them from this
record. Evidence 0.4.0/0.5.0/0.6.0, `kvprobe report` and `kvprobe ingest`
are unchanged. Only synthetic GPU-free tests accompany this module.

## Why re-read instead of collect reports

A saved `PASS` string says nothing about which contract, plan or originals it
came from. So the module never reads a stored report. It calls the assessor on
the originals and recomputes the binding digests itself:

| Gate | Assessor (default) | Digests recomputed from originals |
|---|---|---|
| G1–G3 | `assess_role_campaign(campaign, seal_sha256)` | contract in `family-contract.json`, `role_plan_sha256` of `role-plan.json` |
| G4 | `read_g4` of the [SDK port](NFS-CAPACITY-READER-EXPERIMENTAL.md) of the reviewed reader, with the run's optional `model_config` and `serving_input` (a caller may still pass another reader) | file SHA-256 of `bundle.json`, `sweep_plan_sha256` of its `plan` |
| G5 | sealed live campaign (run has `seal_sha256`): `assess_sealed_campaign` in a temporary review directory; otherwise `read_envelope(root)` on a review layout | `sweep_plan_sha256` of `plan.json` |

Each recomputed plan digest must equal the execution-plan row for that Gate,
and a G1–G3 campaign's contract must be the frozen contract. The report must
agree with the originals it was derived from (Gate, plan digest, contract or
bundle digest).

G4/G5 sweep plans do not carry the contract. Their family consistency comes
only from `compare_reference_facts` on facts the caller supplies, one record
or a list (for example one per G4 capacity group). Every record must be
`consistent`; without facts the row is blocked with
`family_consistency_not_compared`.

## Example

```python
from kvprobe.nfs_family_binding import bind_family_runs

result = bind_family_runs(
    contract,            # frozen family contract
    execution_plan,      # written execution plan for it
    {
        "G1": {"originals": g1_campaign, "seal_sha256": g1_seal},
        "G4": {"originals": g4_campaign, "model_config": config, "serving_input": packet},
        "G5": {"originals": g5_campaign},
    },
    reference_facts={"G4": g4_facts, "G5": g5_facts},
    separation=verify_gate_separation(execution_plan, contract, records),
)
result["blocking"]
# ['G2:originals_missing', 'G3:originals_missing', ...]
```

## Output

| Field | Content |
|---|---|
| `gates[]` | One row per contract Gate: `availability` (`reverified`, `missing`, `reverifier_unavailable`, `refused` with `refusal`), `reverified_decision`, `evidence_provenance`, `binding` (recomputed digests and `conflicts`), `family_comparison` (one result per facts record), `measured_result` (G2/G3 `result`, G4 `capacity_basis`, G5 required levels and qualified envelope), `report_sha256`, `blocks` |
| `blocking` | Every block as `<gate>:<reason>` |
| `overall_pass_blocked` | True when `blocking` is not empty. False does **not** mean PASS |
| `separation`, `separation_status` | `verify_gate_separation` result copied as given, never upgraded |
| `overall`, `gate1`–`gate5` | `not_assessed` |
| `numeric_performance_claims`, `prior_results` | `suppressed`, `not_inherited` |

Block kinds keep gaps apart from wrong output:

| Kind | Reasons |
|---|---|
| `gap` | `originals_missing`, `reverifier_unavailable`, `reverification_refused` (unreadable, malformed or seal-conflicting originals), `decision_unproven`, `family_consistency_not_compared`, `family_facts_incomplete` |
| `conflict` | `plan_sha256_differs_from_execution_plan`, `family_contract_sha256_differs_from_contract`, `report_*_differs_from_originals`, `report_gate_differs` |
| `family` | `family_facts_differ` |
| `provenance` | `provenance_<value>` for anything other than `controlled_capture` |
| `fail` | `decision_fail`: a complete run whose assessor decided FAIL |

A slow G2 retrieval or a G3 `NOT_ECONOMICAL` result is a measured result in
`measured_result`, not a block, as long as the Gate decision is PASS.

## Decided elsewhere

- How the Gate decisions, separation and economics combine into `overall`:
  [family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) (decisions F2, F3).
- A normalized evidence version dispatched by `kvprobe report`: step 5 (F1).

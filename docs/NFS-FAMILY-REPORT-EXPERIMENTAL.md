# Experimental five-gate family report

Integration step 3. `kvprobe.nfs_family_report.assess_family` decides G1–G5
and `overall` from one [family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md)
record. It reads nothing else: every fact comes from the binding, which
re-read each Gate's originals. It is an experimental API; `kvprobe report`
and evidence 0.4.0/0.5.0/0.6.0 do not read it (decision F1). Only synthetic
GPU-free tests accompany it, and no measured series has been assessed with it.

## Rules

| Item | Rule | Decision |
|---|---|---|
| Gate | PASS when its binding row has no block and its re-derived decision is PASS. FAIL when the re-derived decision is FAIL and nothing else blocks the row. Otherwise UNPROVEN | — |
| `overall` | PASS only when all five Gates are PASS, separation is `enforced` and `clock_domains_consistent` is true. FAIL when any Gate is FAIL. Otherwise UNPROVEN | F2 |
| Economics | `economics` copies the G2 comparison and the G3 cost result. They never change a verdict | F3 |
| Claims | `numeric_performance_claims` is `allowed` only when `overall` is PASS and the G3 outcome is `economical`; otherwise `suppressed`. Allowed means the measured numbers may be stated, not that NFS is faster | F3 |
| Execution status | Per-Gate collection and API shutdown status are copied from the separation result into `execution_status` and never change a verdict | — |

Why a FAIL from a blocked row is UNPROVEN: a FAIL from a missing, unbound,
foreign-family or synthetic run says nothing about this family.

Why one clock domain: separation compares monotonic start and end times
across Gates. Times from different boots or time namespaces cannot be
ordered, so the check is only meaningful when every Gate's plan names the
same `clock_domain`.

## Example

```python
from kvprobe.nfs_family_binding import bind_family_runs
from kvprobe.nfs_family_report import assess_family

binding = bind_family_runs(contract, plan, runs, reverifiers=..., reference_facts=...,
                           separation=verify_gate_separation(plan, contract, records))
report = assess_family(binding)
report["overall"], report["overall_reasons"]
# ('UNPROVEN', ['G5:UNPROVEN', 'separation_not_established'])
```

## Output

| Field | Content |
|---|---|
| `gate1`–`gate5`, `overall` | PASS / FAIL / UNPROVEN |
| `gate_reasons`, `overall_reasons` | Why a Gate or `overall` is not PASS (`<kind>:<reason>` from the binding, `separation_<status>`, `clock_domains_differ`/`clock_domains_unknown`) |
| `economics` | `g2_comparison`, `g3_cost`, `g3_outcome` as measured |
| `numeric_performance_claims` | `allowed` or `suppressed` |
| `execution_status` | Per Gate `collection_status`, `api_shutdown_status` |
| `family_contract_sha256`, `execution_plan_sha256` | From the binding |
| `prior_results` | `not_inherited` |

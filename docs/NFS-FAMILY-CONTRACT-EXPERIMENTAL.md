# Experimental NFS five-gate family contract

`kvprobe.nfs_family_contract` fixes, before any integrated run, what Gates 1–5
share and how each role prepares the cache. It is step 1 of the five-gate
integration. It declares and compares only: it runs no workload, reads no
evidence 0.4.0/0.5.0/0.6.0 and produces no Gate verdict.

Why a contract first: earlier Gate results come from different conditions.
G1–G3 used a CPU-cache-off serial reference, while G4 and G5 used CPU cache on.
A Gate result can count toward an overall result only if it was measured under
one declared family. The contract states that family before anything runs, so
nothing is assigned to it afterwards.

## What it fixes

| Block | Content |
|---|---|
| `common` | Model file hashes, vLLM/LMCache/torch versions, serving runtime (CPU cache on, direct I/O, TP=1, prefix caching off, allocator = upper tier), upper-tier bytes, entry geometry, sampling, warmup, RDMA + direct transport, measurement rules, correctness rule |
| `roles` | `recompute` (cache disabled, separate process), `store`, `nfs_hit_prepared`, `capacity_retrieve` (real displacement, no clear), `envelope_batch` (explicit upper-tier clear) |
| `gates` | Roles used by each Gate and its only varying axes: G1 entries, G2 context points, G3 expected reuses, G4 working sets (must bracket the upper tier below/at/above), G5 levels `[1, 2]` |
| `execution_order` | Order of the Gates in the integrated run |
| `prior_results` | Always `not_inherited` |

Measurement rules are fixed to zero byte allowances and UNPROVEN for RPC
errors, timeouts and retransmissions. `capacity_retrieve` must displace entries
without a clear. `envelope_batch` must clear explicitly, and an envelope result
is NFS service after that clear, not evidence of natural overflow.

## Draft, decisions, freeze

```python
from kvprobe.nfs_family_contract import (
    compare_reference_facts, validate_family_contract, write_family_contract,
)

pending = validate_family_contract(draft, draft=True)   # list of undecided fields
contract = write_family_contract(Path("family.json"), draft)  # refuses if pending
```

A draft may leave these fields null; they are listed by `validate_family_contract`
and must be decided before `write_family_contract` accepts the draft:

- `common.measurement.quiet_min_ns`
- `roles.nfs_hit_prepared.preparation`
- `gates.G2.axes.context_tokens`
- `gates.G3.axes.expected_reuses`
- `execution_order`

## Comparing retained runs

`reference_facts(...)` reduces one run's `bundle.json`, `actual-runtime.json`,
`runtime-packages.json` and capture settings to the compared fields and drops
paths. `compare_reference_facts(contract, facts)` returns `consistent`,
`differs` or `incomplete`, with every match, difference and missing field.
Against a draft, an undecided field is a difference marked `pending_decision`.
The result always carries `gate_verdicts=not_assessed` and
`prior_results=not_inherited`. Being consistent with the family is not a Gate
result.

Only synthetic tests accompany this module.

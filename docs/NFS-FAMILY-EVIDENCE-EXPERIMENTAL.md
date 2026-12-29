# Experimental NFS five-gate family evidence (0.7.0)

Evidence `0.7.0` is one document per five-gate family run. `kvprobe ingest
--adapter nfs-family` writes it from a family run directory; `kvprobe report`
decides G1–G5 and `overall` from it. It is experimental, Python-only on the
producer side, and separate from evidence 0.4.0, 0.5.0 and 0.6.0, whose
reports do not change.

**Why one document per family:** a family PASS needs all five Gates bound to
one frozen contract and one execution plan, with Gate separation and one
clock domain. Five separate documents could each pass while the family does
not, so the unit of evidence is the family run.

## The two steps

```
family run directory
  -> kvprobe ingest --adapter nfs-family RUN --configuration CONTRACT --run-id ID --output family.json
       re-reads each Gate's originals with that Gate's reader (family binding),
       derives G4/G5 family facts and Gate separation from the run's records,
       writes the binding, contract, execution plan and a digest of every file
  -> kvprobe report family.json
       checks the document is self-consistent, then applies the family rules
```

`ingest` is where originals are read, as for 0.4.0–0.6.0. The document stores
no verdict: its binding keeps `gate1`–`gate5` and `overall` at
`not_assessed`, and `report` refuses a document that carries one.
`--configuration` is the frozen family contract you expect; ingest refuses a
run whose contract differs from it.

## Family run directory

Every path in `family-run.json` is relative, stays inside the run directory
and must not be a symbolic link:

```json
{
  "nfs_family_run_version": "0.1.0-experimental",
  "family_contract": "family-contract.json",
  "execution_plan": "execution-plan.json",
  "session_records": ["sessions/G1.json", "sessions/G2.json"],
  "gates": {
    "G1": {"campaign": "G1", "seal_sha256": "<64 hex>"},
    "G4": {"campaign": "G4/campaign", "serving_policy": "G4/serving/policy.json",
           "model_config": "G4/model/config.json", "serving_input": "G4/serving/input.json"},
    "G5": {"campaign": "G5/campaign", "seal_sha256": "<64 hex>"}
  }
}
```

A Gate left out of `gates` is `missing` (never inherited from another run).
G1–G3 need their seal digest. Without session records, Gate separation is
unknown and `overall` cannot pass.

## What report decides

| Condition | Result |
|---|---|
| Every Gate PASS, separation `enforced`, one clock domain, every Gate `controlled_capture` | `overall` PASS |
| A Gate FAIL with no other block | that Gate FAIL, `overall` FAIL |
| Anything missing, refused, conflicting, from another family, or not a controlled capture | UNPROVEN |
| Run not a controlled capture (`provenance` other than `controlled_capture`) | `overall` never PASS; reason `non_controlled_provenance`; banner "NOT A MEASUREMENT". Each Gate row still shows that Gate's own re-verification: in a `mixed` run, a Gate re-verified as a controlled capture can show PASS |

Numeric performance claims are allowed only for an overall PASS with an
`economical` G3 outcome; otherwise they stay suppressed and the report shows
no numbers. The validated envelope is set only for an overall PASS.

The document's `provenance` is derived from the re-verified Gates, not
declared: `controlled_capture` only when all five were re-verified with that
provenance. Report refuses a document whose `provenance`, block list,
contract or plan digests, or file inventory do not follow from its own
content. That includes each Gate row: a missing or refused Gate that still
carries re-verified facts, a row whose plan digest differs from the execution
plan without listing the conflict, a row whose blocks do not follow from its
facts, a family comparison status other than `consistent`, `differs` or
`incomplete`, and a separation status without its separation record. Report
does not re-read originals, so these checks find contradictions inside the
document; they do not authenticate it.

## Examples

`examples/nfs-family/` holds synthetic ingest outputs only (`synthetic-*`);
both report UNPROVEN with the banner:

```bash
kvprobe report examples/nfs-family/synthetic-all-gates.json
kvprobe report examples/nfs-family/synthetic-g4-missing.json
```

## Limits

- `report` judges the document; it does not re-read the originals. The
  inventory lets a reviewer who has the run directory check every file's
  digest.
- The release anchor of the producer source is recorded as `not_checked`
  in this version.
- The maintainer's measured family run is not an example here; its originals
  are private and cannot be checked from this repository.

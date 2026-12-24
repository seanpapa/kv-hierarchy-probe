# Experimental NFS Gate 5 producer (first controlled run)

`kvprobe.nfs_envelope_producer` runs the planned envelope batches and writes the
M1/M2/M4/M5 records around and during each batch. M3 comes from a separate
cache-disabled recompute process. It does not convert older capture
records. The reason: a conversion would have to reconstruct which request a read
belonged to, and in what order things happened, after the fact. That evidence
could be lost or filled in by guesswork.

It feeds the [M1–M5 adapter](NFS-ENVELOPE-ADAPTER-EXPERIMENTAL.md) and the
[envelope assessment](NFS-ENVELOPE-EXPERIMENTAL.md). The host-specific actions are
supplied by an `EnvelopeHooks` implementation; this repository ships only the
protocol and synthetic test hooks.

## Run order

```
on the host                                   offline, after retrieval
-----------                                   ------------------------
write_sweep_plan        plan.json             check_seal(campaign, seal_sha256)
write_envelope_policy   policy.json           check sealed run-log; copy to review/
run_envelope_campaign   per batch, in order:  M1-M5 + stage gaps -> witness
  hooks.prime             store entries       read_envelope(review)
  hooks.clear_upper_tier  -> M5
  hooks.scope_frame       (before)
  ReadLedger.begin
  capture_sweep_operation quiet, batch, quiet
  ReadLedger.finish       -> M1
  hooks.scope_frame       (after) -> M2
  hooks.runtime, identity -> M4
write_recompute_baselines  -> M3 (separate cache-disabled process)
seal_campaign             seal.json; record its SHA-256 separately
```

`assess_sealed_campaign(campaign, seal_sha256, review)` performs the whole offline
column and never writes into the campaign.

## First controlled run policy

`first_run_policy_specification(plan, quiet_min_ns, provenance)` builds the only
`controlled_capture` policy accepted now: levels `[1, 2]`, zero shortfall and
excess bytes, 8,192 B per entry on a 16,384 B upper tier. `quiet_min_ns` and
`provenance` have no default. Dry runs pass `synthetic`, so a dry run can
never write `gate5`. Controlled qualification also requires the actual runtime to
report the enabled 16,384 B CPU tier and the required clear evidence; a disabled
tier is refused and unknown evidence cannot qualify.

## Attribution and identity

- `ReadLedger` takes a source-to-request map fixed before the batch. The source
  is whatever the read hook sees, for example the file path stored at priming.
  A read with an unknown source is kept with a null request (contamination).
- `RecordingEngine` keeps the engine's own request ID returned by
  `add_request`. Nothing is copied from timing records later.
- A stage that raises is logged in `run-log.json` and the next batch still runs.
  Even if partial progress left apparently complete M1–M5 records,
  `assess_sealed_campaign` adds `producer_stage_error:<stage>` to that batch's
  `source_gaps` and withholds credit. It stays UNPROVEN unless a valid recompute
  reference independently proves an output failure (FAILED).
- Every planned batch needs a run-log outcome with an `errors` list. A missing
  log or batch outcome is UNPROVEN; duplicate/foreign batch IDs, malformed errors,
  duplicate JSON keys or a stored `gate5` other than the producer's
  `not_assessed` sentinel are refused. No stored verdict grants credit.
- This check belongs to `assess_sealed_campaign`. Calling the M1–M5 adapter and
  witness reader alone does not check the producer run log. API shutdown and
  actual process exit remain separate lifecycle observations.

## Campaign layout

```
campaign/
  plan.json  policy.json  run-log.json  seal.json
  batches/<batch_id>/operation/        raw capture (nfs_sweep_capture)
  sources/<batch_id>/m1.json m2.json m4.json m5.json
  sources/m3.json
```

## Limits

The checkout includes synthetic GPU-free dry runs. Private measured campaign
originals remain outside this repository, and so does the maintainer's
private decision record for them.
The seal detects changes after sealing; it does not authenticate the host or
producer. Reassessment with an original ex-ante `controlled_capture` policy
preserves that provenance; it does not create another hardware measurement.

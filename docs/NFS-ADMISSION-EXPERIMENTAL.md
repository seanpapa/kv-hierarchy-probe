# NFS admission evidence: try a report, then ingest retained originals

Use a checkout listing `nfs-admission` in `python3 -m kvprobe ingest --help`.
This explicit 0.6.0 path is implemented and unreleased. It assesses newly instrumented
retained originals; earlier paired-only captures are not admission evidence.

## 1. See the decisions without a GPU

The examples use **fabricated counters, model identities, outputs and timestamps**.
No model download, GPU, NFS service, root permission or test dependency is required.
They demonstrate report policy; they do not measure the host or reproduce a hardware run.

```bash
python3 -m kvprobe report examples/nfs-admission/valid-economical.json --no-readings
python3 -m kvprobe report examples/nfs-admission/valid-not-economical.json --no-readings
python3 -m kvprobe report examples/nfs-admission/missing-attempt.json --no-readings
python3 -m kvprobe report examples/nfs-admission/unknown-completion-source.json --no-readings
```

| Example | G1 / G2 / G3 | Overall | Finding |
|---|---|---|---|
| `valid-economical.json` | PASS / PASS / PASS | PARTIAL | ECONOMICAL under the synthetic declared reuse input |
| `valid-not-economical.json` | PASS / PASS / PASS | PARTIAL | Retrieval slower; NOT_ECONOMICAL |
| `missing-attempt.json` | UNPROVEN / UNPROVEN / UNPROVEN | UNPROVEN | INDETERMINATE; one of two planned entries is absent |
| `unknown-completion-source.json` | PASS / PASS / UNPROVEN | UNPROVEN | INDETERMINATE; verified reuse alone does not qualify the store |

All commands return **exit 1**, an assessed non-all-pass result. G4/5 remain unsupported,
and performance claims/numeric metrics remain withheld. See [example origin and regeneration](../examples/nfs-admission/README.md).

**Hardware run.** The maintainer has run one three-entry admission campaign on their own
hardware: Gates 1–3 passed, retrieval was slower and admission NOT_ECONOMICAL, and the
overall result was PARTIAL with no performance claim. The raw data is not published, so the
run cannot be checked from this repository. The synthetic examples above are not that
campaign, and this small serial reference is not an independent reproduction or a general
NFS performance result.

## 2. What the report decides

- **G1:** the reuse request's independent NFS serving evidence.
- **G2:** its valid paired application-first-output comparison with recompute-R.
- **G3:** store-S versus separate recompute-S, actual completion and the same entry's
  qualified reuse; every planned attempt remains in the denominator.
- **G4/5:** unsupported by this envelope. Even G1–G3 PASS is overall PARTIAL, report
  exit 1, with numeric performance metrics and claims withheld.

A valid G3 measurement may find **NOT_ECONOMICAL**. PASS describes measurement
validity, not a speedup. For each qualified target-tier attempt, admission cost is
`max(0, store_S - recompute_S)` and saving is `recompute_R - reuse_R`. Repayment is
the all-attempt mean cost divided by mean saving, only for positive mean saving.
The ex-ante expected-reuse input determines the economic finding; pilot count does
not substitute for it. Missing/unknown observations withhold that finding: an absent
original keeps its attempt UNPROVEN, while a present original that lacks a contract
field is refused (report exit 2).

The current producer qualifies one direct-I/O chunk in a trusted serial BF16 TP=1
tiny reference. Non-target/fallback routes remain UNPROVEN; zero remote bytes alone
cannot establish a fallback. Timing includes instrumentation overhead and observes
first output, not HTTP TTFT, total generation time, server-media latency or durability.

## 3. Required retained inputs

```text
campaign/
  plan.json                     # existing common paired timing plan
  admission-plan.json           # declared before any arm
  pairs/<declared-entry-id>/
    scope-before.json
    scope-after.json
    outer-mount-namespace.txt
    store-baseline/client/      # separate recompute-S originals and seal
    baseline/client/            # separate recompute-R originals and seal
    candidate/client/
      store-baseline/           # exact copy of separate S-baseline originals
      baseline/                 # exact copy of separate R-baseline originals
      admission-plan.json
      admission-role.json
      store-first-output-timing.json
      store.json
      store-controls.json       # before / request / after WRITE window refs
      admission-write/          # raw proc snapshots, intervals and window records
      io/                       # every submission, write, callback and source
      proof/                    # physical KV copy originals
      serving/                  # original reuse G1 capture/configuration
      ...                       # frozen/runtime/device/warmup/timing/seal originals
```

This is a reference format, not a template to fill with verdicts or aggregate costs.
Missing or contradictory originals cannot be repaired by adding a ready Boolean.
The complete admission plan freezes all entry IDs, role order, shared clock domain,
common warmup and expected reuses before measurement. Three separate engine processes
supply recompute-S, recompute-R and store-S/reuse-R for each fresh entry.

Store submission/write/completion source and same-key/file/physical-KV binding must
be recomputed. WRITE-capable quiet controls and gaps must be idle; resets, RPC
errors/timeouts, retries or later writes prevent qualification. A snapshot with recorded
capture/context failure (`capture_error` or `context_after`) is refused, even if a marker
is null. Unsupported snapshot/proc-reference fields are also refused; matching bytes or
outputs cannot repair a failed capture. Target-file inspection is outside these controls. Retained source is parsed for recognized AST shapes and
never executed by ingest/report. Hashes check consistency of trusted originals;
they do not authenticate execution. Source/stack/layout changes need qualification.

## 4. Offline ingest and report

Set `CAMPAIGN` to an already extracted qualified capture and `FIRST_ENTRY` to the first ID
in its `plan.json`. No live mount, serving
process, root permission or model download is used by these commands.

```bash
CAMPAIGN="/path/to/extracted-campaign"
FIRST_ENTRY="entry-1"
OUTPUT_DIR="$(mktemp -d)"

python3 -m kvprobe ingest "$CAMPAIGN" --adapter nfs-admission \
  --configuration "$CAMPAIGN/pairs/$FIRST_ENTRY/candidate/client/serving/configuration.json" \
  --run-id admission-reference --output "$OUTPUT_DIR/evidence.json"

python3 -m kvprobe report "$OUTPUT_DIR/evidence.json" --no-readings
```

Ingest writes the explicit 0.6.0 envelope using the captured first candidate's 0.4.0
configuration. Default ingest and existing local/NFS adapters are unchanged.
Expected reuses comes only from the frozen admission plan; this adapter accepts no
CLI override. Ingest exit 0 means JSON was written, not that a gate passed. Output
must be new; overwrite is refused. Report exit 2 means input cannot be assessed.

The envelope embeds paired reuse evidence and descriptors of every required S/store
original. Exact metadata/source text is retained so report can check it again;
physical KV/file/buffer bytes stay external, represented by lengths and digests bound
to the paired G1 inventory. Both raw and normalized artifacts can disclose paths,
process identities, source and model details: retain them in access-controlled storage.
No measured campaign is published in this repository.

See [NFS scope](NFS-RDMA-EXPERIMENTAL.md), [paired originals](NFS-PAIRED-QUICKSTART.md)
and [VERSIONING](VERSIONING.md). A generic live setup/collection runbook and integrated
non-target/client-cache-negative qualification remain follow-up work. The shipped reference
tools do not yet collect this complete admission format as a turnkey workflow.

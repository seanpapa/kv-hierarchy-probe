# Paired NFS evidence: try a report, then ingest retained originals

Use a checkout that lists `nfs-paired` in `python3 -m kvprobe ingest --help`.
This path is included in package 0.3.0. Run the commands from the repository root.

## 1. See the two decisions without a GPU

These examples contain **fabricated counters, model identities and timestamps**. They test
report behavior; running them leaves your host and NFS path unmeasured. No model download,
GPU, NFS server, root permission or test dependency is required.

```bash
python3 -m kvprobe report examples/nfs-paired/valid-slower.json --no-readings
python3 -m kvprobe report examples/nfs-paired/missing-attempt.json --no-readings
```

| Example | G1 | G2 | Overall | What to notice |
|---|---|---|---|---|
| `valid-slower.json` | PASS | PASS | PARTIAL | `Result: retrieval slower`. A valid comparison can find low efficiency; G3-5 remain unmeasured. |
| `missing-attempt.json` | UNPROVEN | UNPROVEN | UNPROVEN | `1/2 planned NFS requests verified`. The absent planned attempt stays in the report. |

Both commands return **exit 1**, an assessed non-all-pass result. This is expected. Neither
example permits performance claims. `--no-readings` keeps the display focused on decisions;
it does not change verdicts. Example details are in [the example README](../examples/nfs-paired/README.md).

## 2. Ingest a campaign you already collected

This is offline processing of a **qualified tiny-reference capture**, not live NFS setup.
Set `CAMPAIGN` to the extracted campaign directory and `FIRST_PAIR` to the first ID in its
`plan.json`. For the reference `pair-1` layout:

```bash
CAMPAIGN="/path/to/extracted-campaign"
FIRST_PAIR="pair-1"
OUTPUT_DIR="$(mktemp -d)"

python3 -m kvprobe ingest "$CAMPAIGN" --adapter nfs-paired \
  --configuration "$CAMPAIGN/pairs/$FIRST_PAIR/candidate/client/serving/configuration.json" \
  --run-id paired-reference --output "$OUTPUT_DIR/evidence.json"

python3 -m kvprobe report "$OUTPUT_DIR/evidence.json" --no-readings
```

Continue to `report` after ingest returns 0. Ingest writing JSON is not a gate verdict.
The output path must be new; the adapter refuses to overwrite it or change capture files.

The configuration above is the **captured first-pair 0.4.0 G1 configuration**. The adapter
writes a separate **0.5.0 paired envelope**; it does not relabel that configuration as 0.5.0.
Every planned pair must stay represented, even when its capture is incomplete.

| Retained input | Purpose |
|---|---|
| `plan.json` | Pair IDs/order, shared clock domain and common warmup policy declared before execution |
| `pairs/<id>/baseline/` and `candidate/` | Client seals, actual input/output/runtime/device originals, first-output and warmup receipts; parent receipts where collected |
| `candidate/client/baseline/` | Byte-for-byte copy of that pair's separate baseline originals |
| Candidate G1 originals and per-pair scope files | NFS snapshots, source/file/KV proofs, path binding, `scope-before.json`, `scope-after.json`, `outer-mount-namespace.txt` |

Under `pairs/`, hidden regular files such as `.DS_Store` are ignored. Any other entry that is not a
planned pair ID is refused. A pair or arm directory replaced by a symbolic link is refused too, even
when the link points nowhere; it is not counted as a missing attempt. Both refusals exit 2.

Missing or contradictory evidence cannot be repaired by filling in a template. Generic NFS
logs or a latency CSV do not supply this reference format. Live producer setup guidance
remains follow-up work; see [reference APIs and qualification](NFS-RDMA-EXPERIMENTAL.md).

## 3. Read the outcome

- **G1+G2 PASS / PARTIAL:** each planned NFS request is qualified and its paired first-output
  comparison is valid. Read the directional result separately from PASS.
- **UNPROVEN / FAIL / INVALID:** inspect the report's reason. Source timing and stack teardown
  are separate; a completed wrapper or a clean process exit cannot establish a gate.
- **Exit 2:** input could not be read or assessed. Inspect the error and retain the originals.

G3-5 remain unsupported in this checkpoint. Even a G1+G2 PASS keeps performance claims
suppressed and report exit 1. Timing is application-observed first output on an instrumented
serial tiny reference, not a general NFS benchmark, crossover curve, server SSD latency or
GPU-direct proof. The existing local five-gate workflow and 0.4.0 G1-only adapter are unchanged.

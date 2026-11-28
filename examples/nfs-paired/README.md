# Synthetic paired NFS report examples

**Serving facts here are synthetic: counters, model/device identities and timestamps.**
These normalized 0.5.0 examples are generated from mock raw fixtures, not redacted hardware
measurements. Public helper-source hashes are retained for internal consistency. They demonstrate
report decisions without validating the machine that runs the command.

From the repository root:

```bash
python3 -m kvprobe report examples/nfs-paired/valid-slower.json --no-readings
python3 -m kvprobe report examples/nfs-paired/missing-attempt.json --no-readings
```

| File | Expected result | Decision |
|---|---|---|
| [valid-slower.json](valid-slower.json) | G1/G2 PASS, overall PARTIAL, exit 1 | A valid slower retrieval is a finding, not a failed measurement. |
| [missing-attempt.json](missing-attempt.json) | G1/G2 UNPROVEN, overall UNPROVEN, exit 1 | One of two planned pairs is absent; it remains in the denominator. |

Both withhold performance claims and leave G3-5 unmeasured. Raw timestamps are illustrative
contract data, not performance numbers to compare against another system. `SYNTHETIC` run IDs
keep the example's origin visible in the report.

These files are ready for **report**, not **ingest**: ingest needs a retained campaign's
originals, plan and captured first-pair configuration. See [the paired NFS quickstart](../../docs/NFS-PAIRED-QUICKSTART.md)
for that separate procedure and its input requirements.

## Maintainer regeneration

The checked-in examples run with the standard-library CLI; test modules are not needed to
report them. The maintainer generator reuses mock fixture builders to normalize internally
consistent synthetic originals. It creates no model/GPU/NFS workload and writes only to a
new output directory:

```bash
python3 scripts/tools/generate_nfs_paired_examples.py --output-dir /tmp/kvprobe-nfs-examples-new
```

Compare the generated files with this directory before updating them. The generator uses
fixed synthetic clocks and refuses an existing output directory. It is not a live producer.

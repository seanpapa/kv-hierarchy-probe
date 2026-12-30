# NFS/RDMA quickstart: check your export as a KV tier

Start here if you have an NFS/RDMA export and want to know whether it can
serve as LMCache's lower KV tier on your host. This page gives the order of
the steps and what each result means. The commands and their details are in
the [family producer guide](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md); this page
links to it instead of repeating it. Everything on this path is
experimental.

## What a run answers

A family run starts vLLM with LMCache on your host, mounts your export over
RDMA as the lower tier, and runs a fixed tiny reference through all five
gates. `kvprobe report` then decides, for that tiny reference on your host
and export:

- **Gate 1:** whether each request's KV data was served from the export,
  judged from NFS-service payload counters aligned to the request, with
  correct output.
- **Gates 2–5:** single-hit retrieval break-even, admission cost, capacity
  and operating envelope, each judged from the run's own originals.
- **`overall`:** PASS only when all five Gates pass, the Gates were kept
  apart in one clock domain, and every Gate is a controlled capture.

A run does not answer:

- anything about your own model, prompts, sizes or serving stack. The
  family contract fixes the model, prompts, budgets and versions, and a
  passing run says nothing beyond them;
- performance numbers, unless the family passes and Gate 3 is
  `economical`. Otherwise the report shows no numbers.

## Which NFS path to use

| You have | Use |
|---|---|
| An NFS/RDMA export and a host to run on | This page: the five-gate family path (evidence 0.7.0) |
| Retained originals from an earlier reference, paired or admission campaign | [NFS/RDMA reference checkpoints](NFS-RDMA-EXPERIMENTAL.md) (evidence 0.4.0–0.6.0) |

## 1. Read a report first (no GPU)

From the repository root:

```bash
python3 -m kvprobe report examples/nfs-family/synthetic-all-gates.json
```

The bundled example is synthetic, so it cannot pass. The first lines show
how a family report is laid out:

```text
NOT A MEASUREMENT: this family run is not a controlled capture (provenance synthetic); the family cannot pass and no number may be read. A Gate passes only if its own originals were re-verified as a controlled capture.
Run: synthetic-family
Overall: UNPROVEN
Performance claims: SUPPRESSED
Gate 1 Serving Tier Verification: UNPROVEN — provenance:provenance_synthetic
```

- Each Gate row gives the decision, then the reasons after `—`.
- Exit 1 means the report is valid but `overall` is not PASS. It is a
  verdict, not an error. Exit 2 means the evidence could not be read.
- `examples/nfs-family/synthetic-g4-missing.json` shows a Gate without
  originals: its row reads `gap:originals_missing`.

[What report decides](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md#what-report-decides)
lists every rule.

## 2. Check what you need

The producer guide's [What you need](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md#what-you-need)
gives the reason for each item.

- [ ] Linux with `sudo`, and `/usr/bin/unshare`, `/usr/bin/mount`,
      `/usr/bin/umount`, `/usr/bin/timeout`.
- [ ] An NFS client with RDMA transport and an RDMA path to the server.
- [ ] An export that this host can write as root, used by nothing else
      during the run. The coordinator does not configure the server.
- [ ] One NVIDIA GPU that nothing else uses, its UUID from `nvidia-smi -L`,
      and `nvidia-smi` on `PATH`.
- [ ] A Python interpreter with exactly vLLM 0.33.0, LMCache 0.5.7.post1,
      torch 2.14.0, and `transformers`. Install them in whatever way you
      normally do. Step 3 of the producer guide (`preflight`) checks the
      interpreter before anything is prepared and names any difference.
- [ ] A work directory on a local filesystem, not on the export.
- [ ] Time for the run, in one terminal that stays open, with no reboot
      between `prepare` and `run`. The Gates run one after another, and
      each is stopped at its bound. In this version, G1, G2 and G3 are
      bounded at 2,190 seconds each, and G4 and G5 at 2,400 seconds each:
      11,370 seconds in total. Stopping what is left of a Gate after it
      ends takes extra time on top of that. `dry-run` lists each Gate's
      bound as `timeout_seconds`.

## 3. Run the family

Follow the producer guide's [Steps](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md#steps)
from the repository root. Only `run`, `collect` and `ingest` need root.

```text
 step  command                                  root    GPU      mounts
 1     tiny_model.py <model dir>                 -       -        -
 2     write operator.json                       -       -        -
 3     coordinator.py preflight                  -       -        -
 4     coordinator.py prepare --work <dir>       -       visible  -
 5     coordinator.py dry-run                    -       -        -
 6     coordinator.py run                        yes     used     one fresh mount
       (coordinator.py collect if run asks)                       per Gate
 7     kvprobe ingest, then kvprobe report       ingest  -        -
```

- `prepare` writes one ready directory per Gate. A work directory runs only
  once. To repeat, prepare a new directory.
- A Gate's FAIL or UNPROVEN is a result: `run` neither retries nor stops for
  it.
- `run` exits 0 when every Gate ended, no Gate left processes it could not
  stop, and the collection finished, whatever the Gate decisions are. The
  decisions come only from `kvprobe report`.

## 4. Read your result

| `overall` | What it means | Next |
|---|---|---|
| PASS | Your export served the tiny reference through all five Gates as a controlled capture | Read Gate 3: only `economical` allows numbers. Also check the shutdown records (below) |
| FAIL | One Gate's own originals show a failure | Read that Gate's reasons; the run is a valid negative result |
| UNPROVEN | Something is missing, refused, inconsistent or not a controlled capture | Read each Gate's reasons, for example `gap:originals_missing` after an interrupted run. Fix the cause and run again with a new work directory |

Shutdown is recorded apart from the decisions. With the pinned stack,
every Gate can record API shutdown `incomplete`, and the installed offload
server can abort while it closes. Neither changes a Gate decision. An
`overall` PASS does not show a clean shutdown. See
[Limitations](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md#limitations).

## When a step refuses

| Symptom | Where to look |
|---|---|
| `preflight` refuses | Its message names the version, class, call shape or attribute that differs |
| `prepare` refuses | The Gate's log under `<work>/prepare-logs/` |
| `run` exits 2 | `<work>/run-status.json`. If collection failed, fix the cause and run `collect`; no Gate runs again |
| `run-status.json` is empty | It is also empty while `run` is running, or after an interruption during its write. Check the logs and the collected outputs |

## Further reading

| Topic | Page |
|---|---|
| Commands, operator file, `run` behaviour, limitations | [Family producer](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md) |
| Evidence 0.7.0, `ingest` and `report` rules | [Family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md) |
| What the family path includes and the maintainer's own result | [Five-gate family](NFS-FIVE-GATE-EXPERIMENTAL.md) |
| How each Gate is read | [Role path (G1–G3)](NFS-ROLE-QUALIFICATION-EXPERIMENTAL.md), [capacity reader (G4)](NFS-CAPACITY-READER-EXPERIMENTAL.md), [envelope (G5)](NFS-ENVELOPE-EXPERIMENTAL.md) |
| How the family is bound and reported | [Family contract](NFS-FAMILY-CONTRACT-EXPERIMENTAL.md), [family binding](NFS-FAMILY-BINDING-EXPERIMENTAL.md), [family report](NFS-FAMILY-REPORT-EXPERIMENTAL.md) |

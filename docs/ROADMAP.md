# Roadmap and known limitations

> Reviewed: 2026-12-29. This page states what the probe does not verify yet and what is planned.
> It is not a schedule. Items move or close through pull requests that update this page.

**Verified today:** the established five-gate operational workflow uses local NVMe. A controlled,
serialized NFS/RDMA reference request has also passed Gate 1; its adapter is included in package 0.3.0
and assesses Gate 1 only. See [Scope — what is verified today](../README.md#scope--what-is-verified-today).
The separate 0.5.0 paired contract is also included in package 0.3.0. Package 0.4.0 adds the
experimental five-gate family path (evidence 0.7.0), described under [Next](#next).

The maintainer has run a paired NFS campaign (Gates 1 and 2 passed) and an admission
campaign (Gates 1–3 passed) on their own hardware, both overall PARTIAL. Their raw data is
not published; [EVIDENCE](EVIDENCE.md) says what these runs do and do not show.

The sections below separate known limits from follow-up work. Planned work does not extend that scope.

A valid measurement that shows a tier is not worth it is a useful result. Reports from other hardware
and stacks are welcome as GitHub issues, including results that do not pass; please leave out host
names and internal paths.

## Next

**NFS admission: live collection guidance and non-target qualification.** Explicit offline
G1–G3 assessment and [four GPU-free synthetic reports](NFS-ADMISSION-EXPERIMENTAL.md) are
included in package 0.3.0. The maintainer's admission campaign above does not provide a turnkey
collection workflow or qualify other stacks/layouts. Remaining work is a public live
setup/collection runbook and evidence-backed non-target outcomes. G4/5 and unknown
non-target routes remain unsupported. Earlier paired captures are not admission evidence.

**NFS/RDMA follow-up: producer guidance and live negative coverage.** The reference-originals
adapter and Gate 1 assessment are included in package 0.3.0 (see [completed work](#recently-completed-on-main)),
as is the paired G1+G2 checkpoint (evidence 0.5.0).
The remaining work is repeatable live producer setup guidance and integrated client-cache-negative
coverage. The paired G1+G2 path includes [synthetic reports and retained-campaign ingest
guidance](NFS-PAIRED-QUICKSTART.md). Broader repetition is a separate scope decision. The maintainer's paired run does not close the live client-cache-negative or live
producer-setup follow-up.
See [reference APIs and remaining work](NFS-RDMA-EXPERIMENTAL.md).

- **Closes when:** the producer setup and collection procedure are documented, and a controlled live
  client-cache retrieval records zero remote payload and is distinguished from NFS service by the
  integrated adapter/report. Synthetic negative cases already test the policy. This follow-up is
  separate from recognizing the qualified reference request's G1 PASS. A new positive run is needed
  for missing evidence or changed collection/measurement conditions.

**NFS five-gate family: public producer and evidence.** Experimental readers for all five
Gates, producer and capture libraries driven by caller hooks, a family binding and a family
report, evidence 0.7.0 with `ingest`/`report` and a producer are included in package 0.4.0
([readers, report and producer](NFS-FIVE-GATE-EXPERIMENTAL.md)).
The maintainer's tiny-reference family series passed G1–G5 for that family only, with Gate 3
`not_economical` and claims suppressed; its originals are not published. The maintainer then
collected and reported one tiny-reference family run with the public producer on their own
host, following its [guide](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md) alone, with the same result;
those originals are not published either. No run on another host is recorded.
Planned next: a `kvprobe` command to plan a family run
and to run a demo; a release anchor that ties a run to a released version; Gate drivers rewritten
as general code instead of the maintainer's host programs; a `run-status.json` write that a
repeated interruption cannot leave empty; Gate driver exit codes and run summaries that agree
across Gates and report an abnormal child shutdown apart from the Gate decision; and synthetic
family examples that regenerate identically from fixed synthetic metadata.
- **Closes when:** a public user can collect, read and report one tiny-reference family run by
  following the documentation alone.

### Follow-up: TP=1 on a multi-GPU host

**Check TP=1 on a multi-GPU host.** The reference runs place the measured TP=1 endpoint on one
selected GPU of a host with several. Run that endpoint on one GPU and then on another, and confirm that the GPU the configuration names is the one
the process and container actually use, and that controlled work on the other GPU stays out of the
request evidence.

- **Closes when:** recorded runs on two GPU choices show that the configured GPU, the device in use
  and the configuration record agree, and that changing the GPU changes the record; the effect of
  controlled work on another GPU on attribution and timing is recorded; the gates keep valid
  measurements, observed violations and missing evidence apart as documented; and any code fix comes
  with a regression test. A TP>1 worker group stays out of scope.

## Recently completed on main

**Release** names the first release that ships each row; `unreleased` means merged on main but not
in a release yet. Details are in the [CHANGELOG](../CHANGELOG.md).

| Change | What improved | Merged in | Release |
|---|---|---|---|
| Gate 1 next steps | A `FAIL` or `UNPROVEN` report names each finding, why it matters and what to check next ([GATE1](GATE1.md#next-steps-in-the-report)) | #18 | `0.2.0` |
| Gate 4 fallback kinds | Complete per-request records let the report split fallbacks beyond capacity by earlier observed store writes of the same entry and suggest where to look first ([METHOD](METHOD.md#gate-4--capacity-crossover)) | #19 | `0.2.0` |
| Evidence-version field checks | The reporter refuses version-specific fields in documents whose declared version does not define them, covering Gate 4's split and Gate 5's input size ([EVIDENCE](EVIDENCE.md#versioned-contracts)) | #19, #20 | `0.2.0` |
| GDS staging-pool cause investigation | Source review and a controlled CPU-cache-on/off comparison support the explanation for pool space held after a completed load ([FAILURE-CATALOG §13](FAILURE-CATALOG.md#staging-buffer-full)). This closed the cause-finding item only; the pass-condition review is the next row | #22 | `0.2.0` |
| Gate 3 and Gate 4 pass-condition review | Retaining every attempt and the classification counts is enough to prevent a false `PASS`; evidence without them was not covered. A Gate 3 block of successful samples only and a Gate 4 overflow with target-tier service but no counts are now `UNPROVEN`; overflow with no service remains `FAIL`, and evidence with every attempt and the counts is judged as before ([METHOD](METHOD.md#gate-3--admission-cost)) | #23 | `0.2.0` |
| Staging-pool cause in the Gate 4 text | Fallbacks beyond capacity now carry a note that a held staging pool can cause them, so the counts alone do not show a device fault, unless every fallback points to the store path; METHOD states that the same cause can raise Gate 3's reuses needed. No verdict changed ([METHOD](METHOD.md#gate-4--capacity-crossover)) | #24 | `0.2.0` |
| `geometry` layout refusal | Explicit `layer_types` must declare full attention for every layer; mixed, uniform non-full-attention and malformed declarations and known hybrid markers are refused instead of answered with the standard formula ([GEOMETRY](GEOMETRY.md#fail-closed-boundaries)) | #25 | `0.2.0` |
| `tier-check` Docker access | T13 checks that this user reaches a Docker daemon on this host with the NVIDIA runtime registered; a host without Docker no longer reads ready ([TIER-CHECK](TIER-CHECK.md#4-the-checks)) | #26 | `0.2.0` |
| Gate 5 without GDS | The controlled launcher's `concurrency-posix` sweep runs the POSIX arm alone, so a host without `nvidia-fs` can produce Gate 5; `preflight posix` and `preflight recompute` skip `gdscheck` ([runbook step 5](../scripts/README.md#minimal-runbook--all-five-gates-one-configuration)) | #28 | `0.2.1` |
| Preparing a host | The runbook says what to install and check for each arm, which gates a host with one GPU and no GDS produces and how to size the fillers; its image check now loads torch first ([scripts/README](../scripts/README.md#preparing-a-host)) | #29 | `0.2.1` |
| Gate 1 walkthrough | [GATE1](GATE1.md) goes from three synthetic verdicts through preparation, collection, `ingest` and `report`, and explains why a Gate 1/2-only run is `PARTIAL` | #30 | `0.2.1` |
| Licence metadata | The package declares `Apache-2.0` as an SPDX expression, which clears setuptools' deprecation warning; the shipped LICENSE and NOTICE are unchanged | #31 | `0.2.1` |
| NFS/RDMA Gate 1 reference path | An explicit `ingest --adapter nfs-reference` normalizes qualified retained originals. A controlled, serialized reference request passed Gate 1. The report assesses G1 only: a G1 PASS keeps the overall result `PARTIAL`; adverse measurements retain their FAIL, UNPROVEN or INVALID verdicts. Legacy NFS scope mixing is refused. Producer guidance and live negative coverage remain [follow-up work](#next) ([reference path](NFS-RDMA-EXPERIMENTAL.md)) | #33 | `0.3.0` |
| Paired NFS Gate 2 checkpoint | An explicit `ingest --adapter nfs-paired` (evidence 0.5.0) binds a declared serial schedule, common warmup and first-output receipts to each pair's qualified Gate 1 evidence. A valid comparison passes Gate 2 whether retrieval is faster, equal or slower, and every planned attempt stays in the report. Gates 3–5 remain unmeasured, so the overall result stays `PARTIAL` with performance claims suppressed ([paired quickstart](NFS-PAIRED-QUICKSTART.md)) | #35 | `0.3.0` |
| Small corrections | The README points a host with one GPU and no GDS to the POSIX path for Gates 1, 2 and 5; the `tier-check` T6 finding now matches [TIER-CHECK](TIER-CHECK.md#4-the-checks) (`io` is expected once Docker runs); paired NFS ingest ignores hidden regular files such as `.DS_Store` directly under `pairs/` and refuses symbolic links, including dangling ones, in place of a pair or arm directory ([paired quickstart](NFS-PAIRED-QUICKSTART.md)) | #41 | `0.3.0` |
| NFS admission evidence | An explicit `ingest --adapter nfs-admission` (evidence 0.6.0) checks store completion, physical entry binding, WRITE/READ controls and every planned attempt before judging Gate 3 validity and admission economics; a valid slower or `NOT_ECONOMICAL` result can pass Gate 3. Four GPU-free synthetic examples show the decisions. Gates 4–5 remain unsupported, so the overall result stays `PARTIAL` ([admission guide](NFS-ADMISSION-EXPERIMENTAL.md)) | #43 | `0.3.0` |
| NFS five-gate family readers (partial) | Experimental Python readers and offline assessments for G1–G5 under one frozen family contract, a family binding that re-reads every Gate's originals, and a family report that keeps economics apart from validity. Producer and capture libraries driven by caller hooks are included; host programs, an evidence version and `report` dispatch are not yet. Synthetic tests only. The maintainer's tiny-reference family series passed G1–G5 for that family only, with Gate 3 `not_economical` and claims suppressed ([readers and report](NFS-FIVE-GATE-EXPERIMENTAL.md)) | #46 | `0.4.0` |
| NFS five-gate family evidence and producer | Evidence 0.7.0: `ingest --adapter nfs-family` re-reads every Gate's originals into one document and `report` decides G1–G5 and `overall`; a run that is not a controlled capture never passes. A root coordinator with the Gate drivers collects one tiny-reference family run from an operator file, after a preflight that refuses an unpinned vLLM/LMCache/torch stack. The maintainer completed the documented tiny-reference workflow once on one host they control; the producer Status gives the bounded result and remaining limits ([producer](NFS-FAMILY-PRODUCER-EXPERIMENTAL.md), [family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md)) | #47 | `0.4.0` |
| Small corrections after 0.4.0 | The README NFS row says which paths are serialized single-chunk requests and that the family run reaches Gate 5 at c1–c2; a test pattern no longer raises a `SyntaxWarning` | #49 | `unreleased` |
| NFS/RDMA quickstart | One page says what a five-gate family run on your own export answers, the order of the producer steps and how to read the result; the README and the documentation index link to it ([NFS/RDMA quickstart](NFS-FAMILY-QUICKSTART.md)) | #50 | `unreleased` |

The Gate 4 write counter is host-wide; an observed write does not place the entry on the target
device. A Gate 3 `fallback` remains unsplit, as a documented limit
([METHOD, Gate 3](METHOD.md#gate-3--admission-cost)); its break-even result is unchanged.

## Known limitations in the verified path

### Gate 4: the one-entry staging rule conflicts with backends that need headroom

Gate 4 needs a staging buffer no larger than one entry; otherwise a hit served from the GPU-resident
buffer reads zero device bytes and is misclassified as an upper-tier hit. The GDS backend in
[FAILURE-CATALOG §13](FAILURE-CATALOG.md#staging-buffer-full) needs headroom above one entry to move
entries reliably, consistent with the source-supported retention mechanism documented there. Until
this is resolved, record both the pool size and the entry size and read the Gate 4 counts, not only
the crossover.

- **Open question:** a way to classify GPU-buffer hits that does not depend on a one-entry pool.
- **Closes when:** a method is proposed, tested on synthetic cases, and either adopted with a hardware
  check or rejected with the reason written down.

## Beyond the verified scope

### Other stacks, other machines, multi-GPU hosts

The gates have passed on hardware only for the configurations in
[Scope](../README.md#scope--what-is-verified-today). [EXTERNAL-RUNS](EXTERNAL-RUNS.md) describes how
to produce evidence on a stack without reference scripts. Open: another serving stack (for example
Dynamo KVBM), other NIXL modes, other GPUs or SSDs — recording what breaks, not only what passes.

A host with several GPUs is not the same as a request using several GPUs:

1. **TP=1 on a multi-GPU host** (the [Next](#next) item): the measured GPU must match the selected
   one inside the container, and work on another GPU must stay out of the evidence.
2. **TP>1:** the evidence does not encode a worker group's placement or collectives
   ([multi-GPU worker groups](CONFIGURATION.md#multi-gpu-worker-groups)). A TP=1 result does not cover it.

### An evidence source for a CPU-memory (DRAM) tier

DRAM is the upper tier that Gates 3 and 4 compare against, but its service **cannot be established by
Gate 1 in the current reference implementation**: the probe has no supported per-request external
evidence source for that memory tier, so a DRAM hit is only inferred. Gate 1 needs evidence from outside
the serving framework that the intended memory allocation served a given request in a controlled interval. A
framework hit count, memory-capacity usage or host-wide memory bandwidth alone is not enough. On
unified-memory hosts, a logical CPU cache is not necessarily separate physical memory
([unified-memory lessons](reference/UNIFIED-MEMORY-LESSONS.md)).

- **Direction:** observation methods that could attribute a memory-tier hit to a request — for example
  tracing the copy from the CPU cache allocation to the GPU — with their limits.
- **Closes when:** a method separates a memory-tier hit from recompute and from a GPU-resident hit on a
  controlled run and is expressed as an ingest provider with tests. Until then DRAM stays inferred.

### REMOTE block attachment: NVMe-oF hardware check

An NVMe-oF namespace mounted on the GPU server is a local block device, so in principle the local-NVMe
counters apply. NVMe-oF is **not hardware-verified**; the verified block-device paths use
single-path local NVMe. The separate NFS-service reference does not qualify a block attachment.

- Native GDS over the fabric depends on platform, filesystem and transport; the POSIX arm does not need it.
- With fabric multipath, it is unverified on which device number cgroup `io.stat` records the bytes.
- Initiator bytes show transfer from the target, not whether the target served them from cache or media.
- **Plan:** run the five gates on an NVMe-oF namespace over RDMA and over TCP, single path and multipath,
  with the device mapping recorded.
- **Closes when:** those runs are documented and the scope table states what they established and what
  they did not.

### REMOTE file/object attachment: an evidence adapter

NFS over RDMA, object storage and network KV stores do not expose the target storage as a local block
device on the GPU server. The current block-device counter cannot establish their KV payload transfer,
so it cannot by itself establish Gate 1. A remote attachment can still be evaluated as a component tier
at one serving endpoint if suitable evidence is provided. Shared-cache or prefill/decode handoff
validation requires additional correlation and path evidence
([PROFILES, V2](PROFILES.md#v2-disaggregated-path-qualification)).

- **Needed:** an evidence source that counts per-request bytes at the client, the connection or the
  store, with an identity that ties them to the request. NIC totals include other traffic and protocol
  overhead; logical KV bytes, encoded payload and wire bytes can differ and need their own expected values.
- **Included in package 0.3.0:** the NFS/RDMA [reference adapter](NFS-RDMA-EXPERIMENTAL.md)
  provides mount-scoped ingest and G1-only assessment, including a qualified controlled reference
  request. The separate paired contract (evidence 0.5.0) adds G1+G2 assessment of qualified
  paired evidence, and the admission contract (evidence 0.6.0) adds G3 for qualified retained
  store/reuse evidence; Gates 4–5 remain unsupported. Broader NFS stacks/layouts, object storage
  and network KV stores need their own qualification.
- **Closes for each additional path when:** its adapter normalizes scoped evidence, synthetic cases
  cover complete/missing/partial transfers, and a controlled run establishes the attachment's limits.
  The NFS producer-guidance and live-negative follow-up is listed under [Next](#next).

## Keeping this page current

A pull request that changes the status of an item updates this page in the same change: it moves the
item, states what was established, or removes it with the reason. Work in progress may get its own
GitHub issue; this page links to it while it is open.

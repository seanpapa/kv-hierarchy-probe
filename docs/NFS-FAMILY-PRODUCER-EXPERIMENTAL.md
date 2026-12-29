# Experimental NFS five-gate family producer (unreleased)

This page explains how to collect one tiny-reference five-gate family run on
your own host. The collected run is the directory that `kvprobe ingest
--adapter nfs-family` reads (see [family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md)).
Everything here is experimental and not installed with the package. It runs
as root and mounts an NFS export.

**Status.** The Gate drivers are the host programs that produced the
maintainer's measured family result, with two changes: host values come from
an operator file, and LMCache's installed offload server replaces the
maintainer's private one. The maintainer has run this combination through
the documented tiny-reference workflow on one host they control, with the
stack pinned on that host. `ingest` and `report` on the collected run, with
no change to it, gave G1–G5 and `overall` PASS for that tiny-reference
family. Gate 5 qualified c1–c2 only, after an explicit upper-tier clear.
Gate 3 was `not_economical`, so numeric performance claims stay suppressed.
Abnormal shutdowns stay recorded separately (see
[Limitations](#limitations)); `overall` PASS does not show a clean
shutdown. The originals are private. This is not an independent
reproduction and not a result for other hosts, stacks, models or sizes.
Checks without a GPU
cover `preflight`, `prepare`, `dry-run`, `collect`, `ingest` and `report` on
synthetic inputs. They do not start a Gate.

## What you need

**This host**

| Item | Why |
|---|---|
| Linux with root (`sudo`) for `run` | Each Gate mounts the export in its own mount namespace and starts bounded processes |
| `/usr/bin/unshare`, `/usr/bin/mount`, `/usr/bin/umount`, `/usr/bin/timeout` | Private mount per Gate; time-bounded children |
| An NFS client with RDMA transport and an RDMA path to the server | `mount_options` must include `proto=rdma`; anything else is refused |
| One NVIDIA GPU, named by UUID (`nvidia-smi -L`), that nothing else uses; `nvidia-smi` on `PATH` | Serving and recompute processes run on it; GPU process snapshots are part of the evidence |
| A Python interpreter with exactly vLLM 0.33.0, LMCache 0.5.7.post1 and torch 2.14.0 (and `transformers`) | The family contract pins these versions; `preflight` refuses any other version |
| A work directory on a local filesystem, not on the export | It holds the plans, the originals and the run manifest |
| No reboot between `prepare` and `run` | All five Gate plans must name one clock domain (boot id and time namespace) |

**The NFS server**

- Exports one directory over NFS/RDMA to this host, read-write.
- Root on this host must be able to create directories and files in it.
  Each Gate creates a fresh tier directory there. This works, for example,
  with a directory the squashed user can write, or with no root squashing
  for this host.
- Nothing else on this host uses that export during the run.
- The coordinator does not configure the server, and nothing runs on it.

## Steps

Run every command from the repository root. Replace each `<...>` with your
own value. `<python>` is the absolute path of the interpreter described
above.

**1. Write the tiny model.** It is a one-layer bf16 Llama with fixed weights
(seed 0). The command refuses an existing directory.

```bash
<python> scripts/nfs_family/tiny_model.py <absolute model directory>
```

**2. Write the operator file.** Every key is required, and none has a
default.

```json
{
  "nfs_family_operator_version": "0.2.0-experimental",
  "export": "<server>:/<exported path>",
  "mount_options": "proto=rdma,<other options>",
  "model": "<absolute model directory>",
  "python": "<python>",
  "gpu_uuid": "GPU-<uuid>",
  "offload_cleanup": "installed"
}
```

`offload_cleanup` must be `installed`; other values are refused.

**3. Check the stack.**

```bash
<python> scripts/nfs_family/coordinator.py preflight --operator operator.json
```

`preflight` reads the installed versions and source files without importing
the packages. It checks every class, call shape and attribute that the
drivers hook. Any difference refuses, with a message naming it. Passing does
not show runtime behaviour; only the run exercises that.

**4. Prepare** (as your user, GPU visible, no root):

```bash
<python> scripts/nfs_family/coordinator.py prepare --operator operator.json --work <new absolute work directory>
```

`prepare` repeats the preflight and then writes:

- the family contract;
- the G1–G3 prompts and role plans;
- a source package of this checkout;
- one ready directory per Gate;
- the execution plan.

It mounts nothing and starts no workload. If a Gate's prepare step refuses,
`prepare` stops and names that Gate's log under `prepare-logs/`.

**5. Look at what will run.**

```bash
<python> scripts/nfs_family/coordinator.py dry-run --work <work directory> --output dry-run.json
```

The output lists each Gate's command line and time bound in order. It
executes nothing.

**6. Run.** This can take hours; use a terminal that stays open.

```bash
sudo <python> scripts/nfs_family/coordinator.py run --work <work directory>
```

- `run` first repeats the preflight. If the stack changed, it refuses, and
  the directory can still be run once the stack is fixed.
- The Gates then run one after another.
- A Gate's FAIL or UNPROVEN is a result: `run` neither retries nor stops for
  it.
- If a Gate does not end (time bound reached, no exit code), later Gates are
  not started, and the family cannot pass.
- Every process a Gate starts carries a token for that Gate in its
  environment. Processes that started before `run` are not looked at. When the Gate's programs end, when its time bound passes, or
  when `run` is interrupted (Ctrl-C or SIGTERM), `run` stops what is left of
  that Gate's processes. It asks first, so the Gate's own recovery can
  unmount, and force-stops later. It signals no other process. The program
  `run` started itself (the Gate's wrapper or launcher) is stopped through
  its own child handle. Every other leftover process is signalled through a
  Linux pidfd, and the token is checked again after the pidfd is opened, so
  a reused process ID is never signalled; without pidfd, no leftover process
  is signalled. If it cannot confirm that none is left, later Gates are not
  started and `run` exits 2.
- An interrupted `run` starts no later Gate and writes `run-status.json`.
  The status names the Gate, or `between_gates` when no Gate was running. An
  interruption during the cleanup leaves that cleanup unconfirmed. Writing
  the status is not itself protected: an interruption while it is being
  prepared or written can leave the file empty. An empty `run-status.json`
  does not show whether the run finished or why the status is incomplete:
  the file is also empty while `run` is still running, and a write error can
  leave it empty. Check the logs and the retained collection outputs to
  judge cleanup and collection.
- A work directory runs once. To repeat, start again from step 4 with a new
  directory.
- At the end, `run` writes the session records and `family-run.json`. If
  that step fails, `run-status.json` records why and `run` exits 2. The
  originals are unchanged. Fix the cause and repeat only the collection; no
  Gate runs again:

  ```bash
  sudo <python> scripts/nfs_family/coordinator.py collect --work <work directory>
  ```

  Do the same after an interrupted `run`. A Gate that stopped early may
  have no sealed originals, incomplete originals or no complete session
  record. The report then shows it as missing, as not re-verified or not
  compared with the family, or its separation as not established, and the
  family does not pass.

**7. Ingest and report.**

```bash
sudo <python> -m kvprobe ingest <work directory> --adapter nfs-family --configuration <work directory>/family-contract.json --run-id <your id> --output evidence.json
```

```bash
<python> -m kvprobe report evidence.json
```

Run `ingest` as root: `run` writes the originals as root, without read
access for other users.
[Family evidence](NFS-FAMILY-EVIDENCE-EXPERIMENTAL.md#what-report-decides)
explains what the report decides.

## Limitations

- **Tiny reference only.** The model, prompts, budgets and versions are
  fixed by the frozen family contract. No other model, stack or size is
  supported, and a passing run says nothing about them.
- **API shutdown.** In the maintainer's measured run, every Gate left a
  non-daemon `asyncio_0` thread after drain, while the public shutdown API
  returned. The producer records this as `incomplete`; it is not a Gate
  criterion and needs an LMCache upstream fix.
- **Installed offload server.** The maintainer's measured run used a private
  offload server. It avoids an abort in the installed
  `ZMQOffloadServer.close()`. In each of the maintainer's runs of this
  producer on hardware, the installed server aborted while closing in some
  or all of the Gates that started serving, after that Gate's requests had
  completed. Which Gates aborted differed between runs. The Gate decisions
  and seals were not affected. An abort is kept in that Gate's lifecycle records,
  where the serving process ends by a signal. Gates 1–3 then record their
  execution as `not_clean`. The Gate 5 wrapper can still exit 0 for a
  verified decision, so its exit code does not show a clean shutdown.
  Details:
  [five-gate page](NFS-FIVE-GATE-EXPERIMENTAL.md#what-is-not-included-yet).
- **Fragile hook points.** The drivers replace LMCache backend methods to
  record direct reads. An LMCache change can break them. `preflight` refuses
  instead of guessing, but it reads source text only: imports, decorators
  and native code are exercised only by the run.
- **Economics.** On the maintainer's measured run, Gate 3 was
  `not_economical`, so the report showed no numbers. A run on your host may
  differ; the report decides.
- **Source identity.** The campaign keeps a snapshot of the producer source,
  and the reader compares the recorded digests with that snapshot. This does
  not show which code actually ran. The release anchor is recorded as
  `not_checked`.
- **Run status.** Writing `run-status.json` is not protected against an
  interruption: a signal while the status is prepared or written can leave
  the file empty. Then check the logs and the retained collection outputs
  (see [Steps](#steps)).
- **Not in this version.** There is no `kvprobe` command for planning or a
  demo. Use the bundled synthetic examples with `report`, and the
  coordinator's `dry-run`.

# SPDX-License-Identifier: Apache-2.0
"""Root coordinator for one NFS five-gate family run (experimental, not installed).

Five steps, each a subcommand, all on one host:

``preflight``
    Checks the operator's installed vLLM/LMCache/torch against the versions
    the family pins and the API shapes the drivers hook (``preflight.py``).
    ``prepare`` and ``run`` repeat it and refuse on any difference.
``prepare`` (no root, no mount, no workload; needs the GPU visible)
    From the operator file and the operator's tiny model (``tiny_model.py``):
    writes the family contract, the G1-G3 prompts and role plans, one source
    package of this checkout, and one fresh ready directory per Gate through
    that Gate's own prepare program (``g123_prepare``, ``g4q_prepare``,
    ``g5f_prepare``). Then, before anything is launched, it checks that all
    five prepared plans share one clock domain and writes the execution plan.
``dry-run``
    Lists the exact commands ``run`` would execute; executes nothing.
``run`` (root)
    Runs the Gates one after another in execution-plan order. Each Gate's own
    driver makes a new private NFS/RDMA mount from the operator's mount
    options, a fresh tier on the export, and separate serving and
    cache-disabled recompute processes; it seals its originals and writes its
    exit code. The next Gate starts only after the previous one has ended.
    A Gate's FAIL or UNPROVEN is a result, not a reason to stop or retry.
    Each Gate is bounded in time, and what is left of its processes is
    stopped and checked after it (``run_gate``). ``run`` ends with
    ``collect``.
``collect``
    Writes the observed Gate session records and the family run manifest
    (``family-run.json``), so the work directory is the run that
    ``kvprobe ingest --adapter nfs-family`` reads. Until the manifest exists
    it can be repeated; it never re-runs a Gate.

Every host value (NFS export, mount options, model, interpreter, GPU, offload
cleanup) comes from the operator file; there is no default host, path or
address. ``offload_cleanup`` must be ``installed``: the public session refuses
``wakeup_reference``. The work directory must be on a local filesystem, not
on the NFS export.

Usage::

    python scripts/nfs_family/coordinator.py preflight --operator operator.json
    python scripts/nfs_family/coordinator.py prepare --operator operator.json --work <new dir>
    python scripts/nfs_family/coordinator.py dry-run --work <dir> --output dry-run.json
    sudo <python> scripts/nfs_family/coordinator.py run --work <dir>
    python -m kvprobe ingest <dir> --adapter nfs-family \\
        --configuration <dir>/family-contract.json --run-id <id> --output evidence.json
    python -m kvprobe report evidence.json
"""

# Standard
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any
import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parents[1]
for _path in (CHECKOUT, HERE / "session", HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

# First Party
from kvprobe.nfs_family_contract import (  # noqa: E402
    family_contract_sha256,
    write_family_contract,
)
from kvprobe.nfs_role_plan import (  # noqa: E402
    role_plan_sha256,
    validate_gate_session_record,
    write_execution_plan,
    write_role_plan,
)
from kvprobe.nfs_sweep_plan import sweep_plan_sha256  # noqa: E402

# Third Party
from family_inputs import (  # noqa: E402
    CONTRACT_TEMPLATE,
    REFERENCE_LAUNCH,
    ROLE_BUDGET,
    SWEEP_LAUNCH,
    contract_specification,
    launch_values,
    role_inputs,
    role_plan_specification,
    sweep_launch_template,
)
from package import build_package  # noqa: E402
from preflight import PreflightError, preflight  # noqa: E402
from session_records import g4_record, g5_record  # noqa: E402
from sweep_common import model_inventory  # noqa: E402

#: Version of the operator file this coordinator reads.
OPERATOR_VERSION = "0.2.0-experimental"
#: Version of the coordinator state and dry-run records it writes.
STATE_VERSION = "0.1.0-experimental"
OPERATOR_KEYS = {
    "nfs_family_operator_version",
    "export",
    "mount_options",
    "model",
    "python",
    "gpu_uuid",
    "offload_cleanup",
}
GATES = ("G1", "G2", "G3", "G4", "G5")
ROLE_GATES = ("G1", "G2", "G3")
#: Extra seconds a Gate may take beyond its own bounded budget.
MARGIN_SECONDS = 600
#: Seconds between checks for a G4/G5 exit code.
POLL_SECONDS = 5
#: Environment variable that marks every process a Gate starts. Its value is
#: a fresh random token per Gate, inherited by every descendant, so the
#: processes carrying it are this Gate's and no one else's.
OWNER_VARIABLE = "KVPROBE_FAMILY_GATE_OWNER"
#: Seconds a Gate's own programs get to finish their own recovery after the
#: outer boundary asks them to stop (the drivers' sweep recovery budget).
RECOVERY_SECONDS = SWEEP_LAUNCH["recovery_seconds"]
#: Seconds between SIGTERM and SIGKILL, and after SIGKILL, for owned
#: processes still left (the drivers' kill grace).
KILL_GRACE_SECONDS = REFERENCE_LAUNCH["kill_grace_seconds"]
#: Seconds between checks while waiting for owned processes to leave.
RECOVERY_POLL_SECONDS = 0.1
#: The Linux process table read by ``owned_processes``.
PROC = Path("/proc")
KNOWN_LIMITS = [
    "API shutdown is recorded incomplete while a non-daemon asyncio_0 thread "
    "remains after drain; an LMCache upstream fix is needed",
    "the maintainer's measured run used a private wake-up-and-join offload "
    "server that this coordinator does not have",
]


class CoordinatorError(ValueError):
    """The operator file, work directory or request cannot be used without guessing."""


def _read(path: Path) -> Any:
    try:
        return json.loads(Path(path).read_bytes())
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError("cannot read " + Path(path).name) from exc


def _write(path: Path, value: Any) -> None:
    with Path(path).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _digest(path: Path) -> str:
    return sha256(Path(path).read_bytes()).hexdigest()


def read_operator(path: Path) -> dict[str, Any]:
    """Validate the operator file; nothing has a default.

    Args:
        path: ``operator.json``.

    Returns:
        The operator values.

    Raises:
        CoordinatorError: Missing or extra keys, an export that is not
            ``<host>:/<path>``, mount options without ``proto=rdma``, a
            relative path, a GPU UUID not of the ``nvidia-smi -L`` form
            ``GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx``, or
            ``offload_cleanup`` other than ``installed``.
    """
    value = _read(path)
    if not isinstance(value, dict) or set(value) != OPERATOR_KEYS:
        raise CoordinatorError(
            "operator file needs exactly " + ", ".join(sorted(OPERATOR_KEYS))
        )
    if value["nfs_family_operator_version"] != OPERATOR_VERSION:
        raise CoordinatorError("unsupported operator file version")
    if not isinstance(value["export"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9.\-]*:/[A-Za-z0-9_./\-]+", value["export"]
    ):
        raise CoordinatorError("export must be <host>:/<path>")
    options = value["mount_options"]
    if not isinstance(options, str) or "proto=rdma" not in options.split(","):
        raise CoordinatorError("mount_options must include proto=rdma")
    if any(not o or any(c.isspace() for c in o) for o in options.split(",")):
        raise CoordinatorError("mount_options are malformed")
    for key in ("model", "python"):
        item = value[key]
        if not isinstance(item, str) or not PurePosixPath(item).is_absolute():
            raise CoordinatorError(key + " must be an absolute path")
        if ".." in PurePosixPath(item).parts:
            raise CoordinatorError(key + " must not contain ..")
    if not isinstance(value["gpu_uuid"], str) or not re.fullmatch(
        r"GPU-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value["gpu_uuid"]
    ):
        raise CoordinatorError(
            "gpu_uuid must be GPU-<8>-<4>-<4>-<4>-<12 hex>, as nvidia-smi -L shows it"
        )
    if value["offload_cleanup"] != "installed":
        raise CoordinatorError(
            "offload_cleanup must be installed; the public session refuses "
            + str(value["offload_cleanup"])
        )
    return value


def checkout_commit() -> str:
    """Return this checkout's commit, recorded in the G5 preparation.

    Returns:
        ``git rev-parse HEAD`` of the checkout.

    Raises:
        CoordinatorError: Not a git checkout (pass ``--source-commit``).
    """
    try:
        done = subprocess.run(
            ["git", "-C", str(CHECKOUT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise CoordinatorError(
            "not a git checkout; pass --source-commit with the commit you installed"
        ) from exc
    return done.stdout.strip()


def child_environment(package: Path) -> dict[str, str]:
    """Environment of every Gate program: the package's tools and SDK only.

    Args:
        package: Package root (``tools/``, ``sdk/``).

    Returns:
        The inherited environment without ``PYTHONHOME``, with ``PYTHONPATH``
        set to the package and bytecode writing off.
    """
    env = {k: v for k, v in os.environ.items() if k != "PYTHONHOME"}
    env["PYTHONPATH"] = os.pathsep.join([str(package / "tools"), str(package / "sdk")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def prepare_commands(
    work: Path, operator: dict[str, Any], labels: dict[str, str], commit: str
) -> dict[str, list[str]]:
    """Return each Gate's prepare command, in execution order.

    Args:
        work: Work directory.
        operator: Validated operator file.
        labels: Gate to session label (also the ready directory name).
        commit: Source commit recorded by the G5 preparation.

    Returns:
        Gate to argument list.
    """
    tools = work / "package/tools"
    python = operator["python"]
    commands = {}
    for gate in ROLE_GATES:
        commands[gate] = [
            python,
            "-B",
            str(tools / "g123_prepare.py"),
            "--contract",
            str(work / "family-contract.json"),
            "--role-plan",
            str(work / "role-plans" / (gate + ".json")),
            "--launch",
            str(work / "launch" / (gate + ".json")),
            "--inputs",
            str(work / "inputs" / (gate + ".json")),
            "--server-file",
            str(work / "server.txt"),
            "--ready",
            str(work / labels[gate]),
        ]
    commands["G4"] = [
        python,
        "-B",
        str(tools / "g4q_prepare.py"),
        "--ready",
        str(work / labels["G4"]),
        "--launch",
        str(work / "launch/G4.json"),
        "--server-file",
        str(work / "server.txt"),
        "--contract",
        str(work / "family-contract.json"),
        "--package-json",
        str(work / "package.json"),
    ]
    commands["G5"] = [
        python,
        "-B",
        str(tools / "g5f_prepare.py"),
        "--source",
        str(work / "package"),
        "--ready",
        str(work / labels["G5"]),
        "--contract",
        str(work / "family-contract.json"),
        "--settings",
        str(work / "g5-settings.json"),
        "--sdk-commit",
        commit,
        "--analysis-commit",
        commit,
    ]
    return commands


def launch_entry(
    work: Path, operator: dict[str, Any], gate: str, label: str
) -> dict[str, Any]:
    """Return how ``run`` starts one prepared Gate and how long it may take.

    Args:
        work: Work directory.
        operator: Validated operator file.
        gate: Gate name.
        label: Its session label (ready directory name).

    Returns:
        ``gate``, ``ready``, ``kind`` (``foreground`` for the G1-G3 wrapper,
        ``launcher`` for the G4/G5 nohup launchers, which write
        ``exit_code_file``), ``command`` and ``timeout_seconds``.
    """
    ready = work / label
    if gate in ROLE_GATES:
        return {
            "gate": gate,
            "ready": label,
            "kind": "foreground",
            "command": [
                operator["python"],
                "-B",
                str(work / "package/tools/g123_live_wrapper.py"),
                "run",
                "--ready",
                str(ready),
            ],
            "timeout_seconds": ROLE_BUDGET["recompute_seconds"]
            + ROLE_BUDGET["serving_seconds"]
            + 90
            + MARGIN_SECONDS,
        }
    launcher = "launch_g4q.sh" if gate == "G4" else "launch_g5f.sh"
    return {
        "gate": gate,
        "ready": label,
        "kind": "launcher",
        "command": ["/usr/bin/bash", str(ready / launcher)],
        "exit_code_file": str(ready / "exit-code.txt"),
        "timeout_seconds": sweep_launch_template(operator)["campaign_seconds"]
        + MARGIN_SECONDS,
    }


def shared_clock_domain(work: Path, labels: dict[str, str]) -> dict[str, Any]:
    """Return the one clock domain every prepared Gate plan names.

    Args:
        work: Work directory.
        labels: Gate to ready directory name.

    Returns:
        The shared ``clock_domain``.

    Raises:
        CoordinatorError: A plan names none, or two differ (a reboot or
            another time namespace between preparations).
    """
    domains = {}
    for gate in GATES:
        campaign = work / labels[gate] / "campaign"
        if gate in ROLE_GATES:
            domains[gate] = _read(campaign / "sweep-plan.json").get("clock_domain")
        else:
            domains[gate] = _read(campaign / "bundle.json")["plan"].get("clock_domain")
    values = {json.dumps(d, sort_keys=True) for d in domains.values()}
    if None in domains.values() or len(values) != 1:
        raise CoordinatorError("prepared Gates do not share one clock domain")
    return next(iter(domains.values()))


def check_stack(
    operator: dict[str, Any], runtime_packages: dict[str, str]
) -> dict[str, Any]:
    """Run the stack preflight for the operator's interpreter.

    Args:
        operator: Validated operator file.
        runtime_packages: The family's pinned versions.

    Returns:
        The ``preflight`` record.

    Raises:
        PreflightError: Versions or API shapes differ.
    """
    return preflight(
        operator["python"], runtime_packages, REFERENCE_LAUNCH["lmcache_namespace"]
    )


def prepare(operator_path: Path, work: Path, commit: str | None = None) -> dict[str, Any]:
    """Prepare every Gate and write the execution plan; nothing is launched.

    Args:
        operator_path: Operator file.
        work: New absolute directory on a local filesystem.
        commit: Commit of this checkout; read with git when None.

    Returns:
        The coordinator state written to ``<work>/coordinator.json``: the run
        ID, the source commit, the shared clock domain and each Gate's ready
        directory and launch command, in plan order.

    Raises:
        CoordinatorError: Invalid operator file, an existing or relative work
            directory, a Gate whose prepare program refuses, or prepared
            Gates in different clock domains.
        PreflightError: The installed stack differs (checked before anything
            is written).
        ValueError: The model is not the tiny family shape.
        OSError: The work directory exists or cannot be written.
    """
    operator = read_operator(operator_path)
    if not work.is_absolute():
        raise CoordinatorError("work directory must be absolute")
    commit = commit or checkout_commit()
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        raise CoordinatorError("source commit must be a hexadecimal commit id")
    specification = contract_specification(model_inventory(Path(operator["model"])))
    checked = check_stack(operator, specification["common"]["runtime_packages"])
    work.mkdir()
    shutil.copyfile(operator_path, work / "operator.json")
    _write(work / "preflight.json", checked)
    contract = write_family_contract(work / "family-contract.json", specification)
    digest = family_contract_sha256(contract)
    run_id = secrets.token_hex(6)
    labels = {gate: gate.lower() + "-" + run_id for gate in GATES}
    template = sweep_launch_template(operator)
    build_package(work / "package", work / "package.json", template)
    (work / "server.txt").write_text(operator["export"] + "\n")
    _write(
        work / "g5-settings.json",
        {
            "server": operator["export"],
            "quiet_min_ns": contract["common"]["measurement"]["quiet_min_ns"],
        },
    )
    for name in ("inputs", "role-plans", "launch", "prepare-logs"):
        (work / name).mkdir()
    _write(work / "launch/G4.json", template)
    for gate in ROLE_GATES:
        inputs = role_inputs(gate)
        _write(work / "inputs" / (gate + ".json"), inputs)
        write_role_plan(
            work / "role-plans" / (gate + ".json"),
            role_plan_specification(gate, digest, inputs),
            contract,
        )
        _write(
            work / "launch" / (gate + ".json"),
            launch_values(operator, str(work / labels[gate] / "nfsmount")),
        )
    env = child_environment(work / "package")
    for gate, argv in prepare_commands(work, operator, labels, commit).items():
        log = work / "prepare-logs" / (gate + ".log")
        with log.open("x") as stream:
            done = subprocess.run(
                argv, stdout=stream, stderr=subprocess.STDOUT, env=env, check=False
            )
        if done.returncode != 0:
            raise CoordinatorError(
                gate
                + " prepare refused (exit "
                + str(done.returncode)
                + "); see prepare-logs/"
                + gate
                + ".log"
            )
        shutil.copyfile(work / "operator.json", work / labels[gate] / "operator.json")
    domain = shared_clock_domain(work, labels)
    rows = []
    for gate in GATES:
        campaign = work / labels[gate] / "campaign"
        if gate in ROLE_GATES:
            kind = "role_plan"
            plan_digest = role_plan_sha256(_read(campaign / "role-plan.json"), contract)
        else:
            kind = "sweep_plan"
            plan_digest = sweep_plan_sha256(_read(campaign / "bundle.json")["plan"])
        rows.append(
            {
                "gate": gate,
                "plan_kind": kind,
                "plan_sha256": plan_digest,
                "session_label": labels[gate],
                "tier_label": "tier-" + labels[gate],
            }
        )
    write_execution_plan(
        work / "execution-plan.json",
        {"family_contract_sha256": digest, "gates": rows},
        contract,
    )
    state = {
        "nfs_family_coordinator_version": STATE_VERSION,
        "run_id": run_id,
        "source_commit": commit,
        "clock_domain": domain,
        "gates": [launch_entry(work, operator, g, labels[g]) for g in GATES],
        "known_limits": KNOWN_LIMITS,
    }
    _write(work / "coordinator.json", state)
    return state


def _state(work: Path) -> dict[str, Any]:
    state = _read(work / "coordinator.json")
    if state.get("nfs_family_coordinator_version") != STATE_VERSION:
        raise CoordinatorError("unsupported coordinator state")
    if not (work / "execution-plan.json").is_file():
        raise CoordinatorError("no execution plan; run prepare first")
    if [g.get("gate") for g in state.get("gates", [])] != list(GATES):
        raise CoordinatorError("coordinator state does not list G1-G5 in order")
    return state


def dry_run(work: Path) -> dict[str, Any]:
    """List what ``run`` would execute for a prepared work directory.

    Args:
        work: Directory written by ``prepare``.

    Returns:
        ``executed: false``, what ``run`` requires (it repeats the stack
        preflight first), each Gate's command and bound in order, the
        shell-quoted command lines and the known limits.

    Raises:
        CoordinatorError: The directory was not prepared.
    """
    state = _state(work)
    return {
        "nfs_family_dry_run_version": STATE_VERSION,
        "executed": False,
        "run_requires": {"root": True, "mount": True, "gpu": True, "network": True},
        "offload_cleanup": "installed",
        "known_limits": state["known_limits"],
        "gates": state["gates"],
        "command_lines": [shlex.join(g["command"]) for g in state["gates"]],
        "gate_verdicts": "not_assessed",
    }


def _wait_exit_code(path: Path, deadline: float) -> int | None:
    while time.monotonic() < deadline:
        if path.is_file():
            text = path.read_text().strip()
            if text:
                return int(text)
        time.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
    return None


#: File mode mask for every Gate child: what it writes is not readable by
#: other users (the G4/G5 launchers also set it themselves).
CHILD_UMASK = 0o027


class GateInterrupted(CoordinatorError):
    """``run`` was interrupted during a Gate; the Gate's row is attached."""

    def __init__(self, row: dict[str, Any]) -> None:
        super().__init__("interrupted during " + row["gate"])
        self.row = row


def _stat_fields(path: Path) -> list[str]:
    """The fields of ``<path>/stat`` after the command name (state first)."""
    return (path / "stat").read_text().rsplit(")", 1)[1].split()


def owned_processes(marker: str) -> dict[int, int]:
    """Live processes of this real user whose environment carries ``marker``.

    On Linux, where ``run`` runs, the process table is ``/proc``
    (``environ`` and ``stat``). A process that started before this one
    cannot be a Gate's, since every Gate process is a descendant of this
    process; as in the Gate drivers, such a process is skipped by its start
    time, before its environment is read. A login session's processes of
    the same user, whose environment may be unreadable, are therefore not
    an error. Elsewhere (tests only) it is ``ps -E``, which shows the
    environment of this user's processes except system binaries protected
    by the OS, so it can miss those; there, what is found is never signalled
    (``_signal_owned`` needs a pidfd). Zombies are not live.

    Args:
        marker: ``OWNER_VARIABLE=<token>`` as given to one Gate.

    Returns:
        PID -> parent PID.

    Raises:
        OSError: A process of this user that started no earlier than this
            one cannot be inspected, or the process table cannot be read; an
            unknown scope is never called empty.
    """
    uid = os.getuid()
    found: dict[int, int] = {}
    if (PROC / "self" / "environ").is_file():
        entry = marker.encode()
        own_start = int(_stat_fields(PROC / "self")[19])
        for path in PROC.iterdir():
            if not path.name.isdigit():
                continue
            try:
                if path.stat().st_uid != uid:
                    continue
                fields = _stat_fields(path)
                if int(fields[19]) < own_start:
                    continue
                if entry not in (path / "environ").read_bytes().split(b"\0"):
                    continue
            except (FileNotFoundError, ProcessLookupError):
                continue
            if fields[0] != "Z":
                found[int(path.name)] = int(fields[1])
        return found
    listed = subprocess.run(
        ["/bin/ps", "-E", "-ww", "-A", "-o", "pid=,ppid=,uid=,state=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        raise OSError("ps could not list processes")
    for line in listed.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5 or int(parts[2]) != uid or parts[3].startswith("Z"):
            continue
        if marker in parts[4].split():
            found[int(parts[0])] = int(parts[1])
    return found


def _signal_owned(pids: list[int], signum: int, marker: str) -> None:
    """Signal the processes in ``pids`` that are still owned, never a reused PID.

    As the Gate drivers do (``signal_owned``), each PID is first opened as a
    pidfd, which stays bound to the process it named; ownership is then
    checked again, and only a pidfd whose PID is still owned is signalled.
    A PID reused before the pidfd was opened fails the check; a process
    that ends after it was opened is not replaced behind its pidfd.

    Raises:
        OSError: This system has no pidfd (only Linux has it), so nothing is
            signalled; or the process table cannot be read.
    """
    if not pids:
        return
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise OSError("pidfd is not available; no process was signalled")
    handles: dict[int, int] = {}
    try:
        for pid in pids:
            try:
                handles[pid] = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
        if not handles:
            return
        owned = owned_processes(marker)
        for pid, handle in handles.items():
            if pid in owned:
                try:
                    signal.pidfd_send_signal(handle, signum)
                except ProcessLookupError:
                    continue
    finally:
        for handle in handles.values():
            os.close(handle)


def _wait_gone(marker: str, seconds: float) -> dict[int, int]:
    """Wait up to ``seconds`` for the owned processes to leave; return the rest."""
    until = time.monotonic() + seconds
    left = owned_processes(marker)
    while left and time.monotonic() < until:
        time.sleep(RECOVERY_POLL_SECONDS)
        left = owned_processes(marker)
    return left


def recover_owned(marker: str) -> dict[str, Any]:
    """Stop what is left of one Gate's processes and check that none remain.

    Only processes carrying ``marker`` are signalled, through a pidfd opened
    before their ownership is checked again (``_signal_owned``), never by a
    bare PID. Without pidfd (not Linux) nothing is signalled and anything
    left is ``unresolved``. A process that
    cleared its own environment is not recognised (the Gate drivers pass
    their environment on to every child they start). The topmost
    ones (whose parent is not owned) get SIGTERM first, so a Gate driver's
    own recovery can stop its children and unmount, for up to
    ``RECOVERY_SECONDS``; new topmost processes are signalled as they appear.
    Anything still left then gets SIGTERM, and after ``KILL_GRACE_SECONDS``
    SIGKILL.

    Args:
        marker: ``OWNER_VARIABLE=<token>`` as given to one Gate.

    Returns:
        ``status`` (``nothing_left``; ``recovered`` when owned processes were
        found and none is left; ``unresolved`` when some are left or the
        process table could not be read or there is no pidfd), ``found``
        and ``left`` (counts) and ``error`` (null, or why).
    """
    try:
        found = owned_processes(marker)
        if not found:
            return {"status": "nothing_left", "found": 0, "left": 0, "error": None}
        signalled: set[int] = set()
        until = time.monotonic() + RECOVERY_SECONDS
        left = found
        while left and time.monotonic() < until:
            tops = [p for p, parent in left.items() if parent not in left]
            _signal_owned(
                [p for p in tops if p not in signalled], signal.SIGTERM, marker
            )
            signalled.update(tops)
            time.sleep(RECOVERY_POLL_SECONDS)
            left = owned_processes(marker)
        for signum in (signal.SIGTERM, signal.SIGKILL):
            if left:
                _signal_owned(sorted(left), signum, marker)
                left = _wait_gone(marker, KILL_GRACE_SECONDS)
    except OSError as exc:
        return {
            "status": "unresolved",
            "found": None,
            "left": None,
            "error": type(exc).__name__ + ": " + str(exc),
        }
    return {
        "status": "recovered" if not left else "unresolved",
        "found": len(found),
        "left": len(left),
        "error": None,
    }


def _stop_child(child: subprocess.Popen[bytes]) -> None:
    """SIGTERM a direct child, wait for its own recovery, then SIGKILL it."""
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=RECOVERY_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def _bounded_child(
    command: list[str], env: dict[str, str], deadline: float
) -> tuple[int | None, bool]:
    """Run one direct child until it exits or ``deadline``.

    Returns:
        The exit code (None when the deadline passed) and whether the child
        itself is gone. On the deadline or an interruption the child gets
        SIGTERM, ``RECOVERY_SECONDS`` for its own recovery, then SIGKILL.

    Raises:
        KeyboardInterrupt: After the child was stopped.
    """
    child = subprocess.Popen(command, env=env, umask=CHILD_UMASK)
    try:
        code = child.wait(timeout=max(0.0, deadline - time.monotonic()))
        return code, True
    except subprocess.TimeoutExpired:
        _stop_child(child)
        return None, child.poll() is not None
    except KeyboardInterrupt:
        _stop_child(child)
        raise


def run_gate(entry: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    """Run one prepared Gate to its end, within its bound, and clean up after it.

    Every child starts with ``CHILD_UMASK`` whatever the caller's mask is, so
    the originals it writes give other users no access, and with
    ``OWNER_VARIABLE`` set to a fresh token. The bound
    (``timeout_seconds``) covers the foreground wrapper, or the launcher and
    the wait for its exit code together. When the Gate's programs have ended,
    or the bound passed, or the run is interrupted, ``recover_owned`` stops
    and counts what is left of this Gate's processes; other processes are
    never signalled.

    Args:
        entry: The Gate's ``launch_entry``.
        env: Child environment (without ``OWNER_VARIABLE``).

    Returns:
        ``gate``, ``exit_code`` (0 PASS, 1 FAIL/UNPROVEN, 2 not clean or
        error, as the Gate's driver defines; null when none was written),
        ``ended`` (False when the bound passed without an exit code) and
        ``outer_recovery`` (the ``recover_owned`` result). A launcher that
        refuses to start adds ``launcher_exit_code``; a launcher that does
        not return within the bound adds ``launcher_exit_code`` null.

    Raises:
        GateInterrupted: SIGINT or SIGTERM arrived during the Gate or during
            its recovery; carries the Gate's row. A recovery that was itself
            interrupted is recorded ``unresolved`` with that reason.
    """
    deadline = time.monotonic() + entry["timeout_seconds"]
    gate = entry["gate"]
    marker = OWNER_VARIABLE + "=" + secrets.token_hex(16)
    child_env = {**env, OWNER_VARIABLE: marker.split("=", 1)[1]}
    row: dict[str, Any] = {"gate": gate, "exit_code": None, "ended": False}
    interrupted: KeyboardInterrupt | None = None
    try:
        if entry["kind"] == "foreground":
            code, _ = _bounded_child(entry["command"], child_env, deadline)
            row.update(exit_code=code, ended=code is not None)
        else:
            started, _ = _bounded_child(entry["command"], child_env, deadline)
            if started is None or started != 0:
                row["launcher_exit_code"] = started
                row["ended"] = started is not None
            else:
                code = _wait_exit_code(Path(entry["exit_code_file"]), deadline)
                row.update(exit_code=code, ended=code is not None)
                if code is not None:
                    try:
                        _wait_gone(marker, KILL_GRACE_SECONDS)
                    except OSError:
                        pass  # recover_owned below reports it unresolved
    except KeyboardInterrupt as exc:
        interrupted = exc
    try:
        row["outer_recovery"] = recover_owned(marker)
    except KeyboardInterrupt as exc:
        row["outer_recovery"] = {
            "status": "unresolved",
            "found": None,
            "left": None,
            "error": "interrupted during recovery",
        }
        interrupted = interrupted or exc
    if interrupted is not None:
        raise GateInterrupted(row) from interrupted
    return row


def _raise_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt("signal " + str(signum))


def _status_document(
    checked: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    clean = all(r.get("outer_recovery", {}).get("status") != "unresolved" for r in rows)
    return {
        "preflight": checked["versions"],
        "gates": rows,
        "all_gates_ended": len(rows) == len(GATES)
        and all(r["ended"] and r["exit_code"] is not None for r in rows),
        "owned_processes_resolved": clean,
        "interrupted": None,
        "collect": None,
    }


def run(work: Path) -> dict[str, Any]:
    """Run G1-G5 in plan order as root, then collect.

    Args:
        work: Prepared directory.

    Returns:
        The ``run-status.json`` content: one row per started Gate (see
        ``run_gate``), ``all_gates_ended``, ``owned_processes_resolved``
        (False when a Gate's leftover processes could not all be stopped),
        ``interrupted`` (null here) and ``collect`` (the ``collect`` summary,
        or ``{"status": "failed", "error": ...}``; the originals stay and
        ``collect`` can be repeated). A Gate that does not end within its
        bound, or whose leftover processes stay unresolved, stops the run;
        later Gates are not started. A signal while the status is being
        prepared or written can leave ``run-status.json`` empty.

    Raises:
        PermissionError: Not root.
        CoordinatorError: Not prepared, or already run.
        GateInterrupted: SIGINT or SIGTERM during a Gate or its recovery.
            ``run-status.json`` is written first, with ``interrupted``
            naming the Gate and ``collect`` not run; later Gates are not
            started.
        CoordinatorError: SIGINT or SIGTERM outside a Gate (between two,
            or after the last one before ``collect``), after
            ``run-status.json`` records ``interrupted: between_gates``.
        CoordinatorError: Also for SIGINT or SIGTERM during ``collect``,
            after ``run-status.json`` records ``interrupted: collect``.
        PreflightError: The installed stack changed since ``prepare``; no
            Gate is started and the directory can still be run.
    """
    if os.geteuid() != 0:
        raise PermissionError("run needs root (the Gate drivers mount NFS)")
    state = _state(work)
    contract = _read(work / "family-contract.json")
    checked = check_stack(
        _read(work / "operator.json"), contract["common"]["runtime_packages"]
    )
    status_path = work / "run-status.json"
    try:
        status_path.open("x").close()
    except FileExistsError as exc:
        raise CoordinatorError("this work directory was already run") from exc
    env = child_environment(work / "package")
    rows: list[dict[str, Any]] = []

    def write(result: dict[str, Any]) -> None:
        status_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

    previous = signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        try:
            for entry in state["gates"]:
                rows.append(run_gate(entry, env))
                row = rows[-1]
                if not row["ended"] or row["outer_recovery"]["status"] == "unresolved":
                    break
            result = _status_document(checked, rows)
        except GateInterrupted as exc:
            rows.append(exc.row)
            result = _status_document(checked, rows)
            result["interrupted"] = exc.row["gate"]
            result["collect"] = {"status": "not_run", "error": None}
            write(result)
            raise
        except KeyboardInterrupt as exc:
            # Outside a Gate (between two, or before collect): the last
            # Gate's recovery already finished.
            result = _status_document(checked, rows)
            result["interrupted"] = "between_gates"
            result["collect"] = {"status": "not_run", "error": None}
            write(result)
            raise CoordinatorError("interrupted between Gates") from exc
        try:
            result["collect"] = collect(work)
        except KeyboardInterrupt as exc:
            result["interrupted"] = "collect"
            result["collect"] = {"status": "interrupted", "error": None}
            write(result)
            raise CoordinatorError(
                "interrupted during collect; repeat collect"
            ) from exc
        except Exception as exc:  # any failure is recorded; collect can be repeated
            result["collect"] = {
                "status": "failed",
                "error": type(exc).__name__ + ": " + str(exc),
            }
        write(result)
    finally:
        signal.signal(signal.SIGTERM, previous)
    return result


def extract_campaign(archive: Path, seal: Path, target: Path) -> None:
    """Extract the G4 inner campaign archive, check it and place its seal.

    The seal is written outside the archive. After the extracted files match
    its inventory, it is copied to ``target/seal.json``, where the G4 reader
    looks for it: the serving input records the seal digest, and a campaign
    without its seal is refused.

    Args:
        archive: ``campaign.tar.gz`` written when the campaign was sealed.
        seal: The campaign's ``seal.json`` (``inventory``: name to SHA-256).
        target: New directory.

    Raises:
        CoordinatorError: A member that is not a plain relative file, or
            extracted files that differ from the seal inventory.
        OSError: ``target`` exists.
    """
    inventory = _read(seal)["inventory"]
    target.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            name = PurePosixPath(member.name)
            if not member.isfile() or name.is_absolute() or ".." in name.parts:
                raise CoordinatorError("unsafe member in the G4 campaign archive")
            stream = tar.extractfile(member)
            if stream is None:
                raise CoordinatorError("unreadable member in the G4 campaign archive")
            destination = target / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as out:
                out.write(stream.read())
    actual = {
        p.relative_to(target).as_posix(): _digest(p)
        for p in target.rglob("*")
        if p.is_file()
    }
    if actual != inventory:
        raise CoordinatorError("G4 campaign archive differs from its seal inventory")
    if "seal.json" in actual:
        raise CoordinatorError("G4 campaign archive holds its own seal")
    shutil.copyfile(seal, target / "seal.json")


#: What ``collect`` writes besides ``family-run.json``: derived copies only,
#: never a Gate's originals (those stay in the Gate's ready directory).
COLLECT_OUTPUTS = ("sessions", "G4")


def collect(work: Path) -> dict[str, Any]:
    """Write the Gate session records and ``family-run.json``.

    ``family-run.json`` is written last; until it exists the collection is
    not finished. A collection that stopped before it (an error, an
    interruption) leaves only ``COLLECT_OUTPUTS``, which the next ``collect``
    removes and writes again from the unchanged originals. Collecting again
    never re-runs a Gate.

    Args:
        work: Directory after ``run`` (or after a partial run).

    Returns:
        ``status`` (``collected``), ``session_records`` written, the
        ``gates`` in the manifest, ``left_out`` (Gate -> why its session
        record was not written) and ``replaced_partial`` (outputs of an
        unfinished earlier collection that were removed). A Gate without
        sealed originals is left out of the manifest, so the binding reports
        it as missing; nothing is invented for it. A G4 run that stopped
        before its campaign completion record has no session record, so
        Gate separation is not established for it.

    Raises:
        CoordinatorError: Not prepared, already collected, a G1-G3 record
            whose label or plan digest differs from the execution plan, a G4
            archive that differs from its seal, or a model config that
            differs from the contract.
        ValueError: G4/G5 originals belong to another plan.
        OSError: A required original is unreadable, or an unfinished
            output is a symbolic link.
    """
    _state(work)
    if (work / "family-run.json").exists():
        raise CoordinatorError("already collected")
    plan = _read(work / "execution-plan.json")
    contract = _read(work / "family-contract.json")
    operator = _read(work / "operator.json")
    rows = {row["gate"]: row for row in plan["gates"]}
    replaced = []
    for name in COLLECT_OUTPUTS:
        if (work / name).is_symlink():
            raise OSError("unfinished collect output is a symbolic link: " + name)
        if (work / name).exists():
            shutil.rmtree(work / name)
            replaced.append(name)
    (work / "sessions").mkdir()
    records, gates, left_out = [], {}, {}
    for gate in GATES:
        row = rows[gate]
        label = row["session_label"]
        ready = work / label
        record = None
        if gate in ROLE_GATES:
            if (ready / "gate-session.json").is_file():
                record = _read(ready / "gate-session.json")
                if (record.get("session_label"), record.get("plan_sha256")) != (
                    label,
                    row["plan_sha256"],
                ):
                    raise CoordinatorError(gate + " record differs from the plan")
        elif (ready / "outer/baseline-lifecycle.json").is_file():
            if gate == "G4" and not (ready / "campaign/completion.json").is_file():
                left_out[gate] = "campaign_completion_absent"
            else:
                build = g4_record if gate == "G4" else g5_record
                record = build(ready, row, sweep_plan_sha256)
        if record is not None:
            validate_gate_session_record(record)
            path = "sessions/" + gate + ".json"
            _write(work / path, record)
            records.append(path)
        if gate != "G4" and (ready / "seal-digest.json").is_file():
            gates[gate] = {
                "campaign": label + "/campaign",
                "seal_sha256": _read(ready / "seal-digest.json")["sha256"],
            }
        elif gate == "G4" and (ready / "campaign.tar.gz").is_file():
            extract_campaign(
                ready / "campaign.tar.gz",
                ready / "campaign/seal.json",
                work / "G4/campaign",
            )
            config = Path(operator["model"]) / "config.json"
            expected = contract["common"]["model_files"]["config.json"]["sha256"]
            if _digest(config) != expected:
                raise CoordinatorError("model config differs from the family contract")
            shutil.copyfile(config, work / "G4/model-config.json")
            gates["G4"] = {
                "campaign": "G4/campaign",
                "serving_policy": label + "/serving/policy.json",
                "model_config": "G4/model-config.json",
                "serving_input": label + "/serving/input.json",
            }
    _write(
        work / "family-run.json",
        {
            "nfs_family_run_version": "0.1.0-experimental",
            "family_contract": "family-contract.json",
            "execution_plan": "execution-plan.json",
            "session_records": records,
            "gates": gates,
        },
    )
    return {
        "status": "collected",
        "session_records": records,
        "gates": sorted(gates),
        "left_out": left_out,
        "replaced_partial": replaced,
    }


def pinned_packages() -> dict[str, str]:
    """The versions the family contract pins (``runtime_packages``)."""
    return dict(CONTRACT_TEMPLATE["common"]["runtime_packages"])


def main(argv: list[str] | None = None) -> int:
    """Dispatch one subcommand.

    Returns:
        0 done, 2 refused. For ``run``, 0 when every Gate ended (whatever its
        decision), no Gate left unresolved processes and ``collect``
        finished; 2 otherwise (after a failed collect, repeat ``collect``).
        Decisions come from ``kvprobe report``.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight").add_argument("--operator", type=Path, required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--operator", type=Path, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--source-commit")
    p = sub.add_parser("dry-run")
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    for name in ("run", "collect"):
        sub.add_parser(name).add_argument("--work", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            operator = read_operator(args.operator)
            pins = pinned_packages()
            print(json.dumps(check_stack(operator, pins), indent=2))
        elif args.command == "prepare":
            state = prepare(args.operator, args.work, args.source_commit)
            print(json.dumps({"prepared": True, "run_id": state["run_id"]}))
        elif args.command == "dry-run":
            _write(args.output, dry_run(args.work))
        elif args.command == "run":
            result = run(args.work)
            done = (
                result["all_gates_ended"]
                and result["owned_processes_resolved"]
                and result["collect"]["status"] == "collected"
            )
            print(
                json.dumps(
                    {
                        "all_gates_ended": result["all_gates_ended"],
                        "owned_processes_resolved": result["owned_processes_resolved"],
                        "collect": result["collect"]["status"],
                    }
                )
            )
            return 0 if done else 2
        else:
            print(json.dumps(collect(args.work)))
    except (CoordinatorError, OSError, ValueError) as exc:
        print("refused: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

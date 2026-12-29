# SPDX-License-Identifier: Apache-2.0
"""Family coordinator: operator file, prepare, dry run, run order and collect.

Synthetic only. Operator values are documentation placeholders (a reserved
``.invalid`` host, example paths). ``prepare`` runs every Gate's real prepare
program from a package of this checkout, through an interpreter shim that
fixes the clock domain and skips the GPU check; no engine, mount, NFS or
device is used, and nothing is launched. ``run`` is exercised with stand-in
commands only.
"""

# Standard
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path
from unittest import mock
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts/nfs_family"
sys.path.insert(0, str(SCRIPTS))

# First Party
from kvprobe.nfs_capacity_artifacts import file_digest  # noqa: E402
from kvprobe.nfs_family_contract import validate_family_contract  # noqa: E402
from kvprobe.nfs_family_evidence import (  # noqa: E402
    assess_family_document,
    build_family_document,
)
from kvprobe.nfs_role_plan import (  # noqa: E402
    role_plan_sha256,
    validate_execution_plan,
    validate_gate_session_record,
)

# Third Party
import coordinator  # noqa: E402
import session_records  # noqa: E402

DOMAIN = {
    "boot_id": "00000000-0000-0000-0000-000000000001",
    "time_namespace": "time:[200]",
}
#: Synthetic model configuration with the tiny family shape.
CONFIG = {
    "architectures": ["LlamaForCausalLM"],
    "model_type": "llama",
    "dtype": "bfloat16",
    "head_dim": 64,
    "hidden_size": 256,
    "intermediate_size": 512,
    "max_position_embeddings": 128,
    "num_attention_heads": 4,
    "num_hidden_layers": 1,
    "num_key_value_heads": 1,
    "vocab_size": 128,
    "rms_norm_eps": 1e-6,
    "tie_word_embeddings": False,
}
#: Interpreter shim: fixed clock domain, no GPU check, then the real program.
SHIM = """
import runpy, sys
DOMAIN = {domain!r}
REFUSE = {refuse!r}
args = [a for a in sys.argv[1:] if a != "-B"]
if REFUSE and args[0].endswith(REFUSE):
    raise SystemExit(3)
import run_sweep, sweep_campaign
run_sweep.clock_domain = lambda: dict(DOMAIN)
sweep_campaign.clock_domain = lambda: dict(DOMAIN)
run_sweep.ensure_gpu_idle = lambda *a, **k: None
sys.argv = args
sys.dont_write_bytecode = True
runpy.run_path(args[0], run_name="__main__")
"""
COMMIT = "0123456789abcdef0123456789abcdef01234567"
#: Stand-in preflight record; the preflight itself is tested on its own.
PASSED = {"status": "passed", "versions": {"vllm": "0.33.0"}}


def prepare(operator: Path, work: Path, commit: str = COMMIT) -> dict:
    """``coordinator.prepare`` with the stack preflight passing."""
    with mock.patch.object(coordinator, "check_stack", return_value=PASSED):
        return coordinator.prepare(operator, work, commit)


def make_host(directory: Path, refuse: str = "") -> Path:
    """Write a synthetic model, an interpreter shim and an operator file.

    Args:
        directory: Existing directory.
        refuse: Prepare program name the shim refuses (exit 3); empty for none.

    Returns:
        The operator file.
    """
    model = directory / "model"
    model.mkdir()
    (model / "config.json").write_text(json.dumps(CONFIG))
    (model / "generation_config.json").write_text("{}")
    (model / "model.safetensors").write_bytes(b"synthetic")
    (directory / "shim.py").write_text(SHIM.format(domain=DOMAIN, refuse=refuse))
    python = directory / "python"
    python.write_text(
        "#!/bin/sh\nexec "
        + sys.executable
        + " "
        + str(directory / "shim.py")
        + ' "$@"\n'
    )
    python.chmod(0o755)
    operator = directory / "operator.json"
    operator.write_text(
        json.dumps(
            {
                "nfs_family_operator_version": "0.2.0-experimental",
                "export": "storage.invalid:/export/kv",
                "mount_options": "vers=4.2,proto=rdma,port=20049",
                "model": str(model),
                "python": str(python),
                "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
                "offload_cleanup": "installed",
            }
        )
    )
    return operator


def _json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class OperatorTests(unittest.TestCase):
    """Every host value comes from the operator file and is checked."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.operator = make_host(self.dir)
        self.value = json.loads(self.operator.read_text())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_operator(self) -> None:
        self.assertEqual(coordinator.read_operator(self.operator), self.value)

    def test_cli_preflight_checks_the_family_pins(self) -> None:
        args = ["preflight", "--operator", str(self.operator)]
        with mock.patch.object(
            coordinator, "check_stack", return_value=PASSED
        ) as check, redirect_stdout(io.StringIO()):
            self.assertEqual(coordinator.main(args), 0)
        self.assertEqual(
            check.call_args.args[1],
            {"lmcache": "0.5.7.post1", "torch": "2.14.0", "vllm": "0.33.0"},
        )
        refusal = coordinator.PreflightError("installed stack differs")
        with mock.patch.object(
            coordinator, "check_stack", side_effect=refusal
        ), redirect_stderr(io.StringIO()):
            self.assertEqual(coordinator.main(args), 2)

    def test_refusals(self) -> None:
        v = self.value
        cases = {
            "wakeup_reference": {**v, "offload_cleanup": "wakeup_reference"},
            "no rdma": {**v, "mount_options": "vers=4.2,proto=tcp"},
            "blank option": {**v, "mount_options": "proto=rdma,,port=1"},
            "relative model": {**v, "model": "models/tiny"},
            "dotdot python": {**v, "python": "/opt/../python"},
            "missing": {k: x for k, x in v.items() if k != "export"},
            "extra": {**v, "mount_parent": "/mnt"},
            "bad export": {**v, "export": "server"},
            "gpu": {**v, "gpu_uuid": 0},
            "gpu no hex": {**v, "gpu_uuid": "GPU---------"},
            "gpu short": {**v, "gpu_uuid": "GPU-00000000"},
            "gpu mig": {**v, "gpu_uuid": "MIG-00000000-0000-0000-0000-000000000000"},
            "old version": {**v, "nfs_family_operator_version": "0.1.0-experimental"},
        }
        for name, value in cases.items():
            with self.subTest(case=name):
                self.operator.write_text(json.dumps(value))
                with self.assertRaises(coordinator.CoordinatorError):
                    coordinator.read_operator(self.operator)


class PrepareTests(unittest.TestCase):
    """``prepare`` writes every input and ready directory before any launch."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.operator = make_host(cls.dir)
        cls.work = cls.dir / "work"
        cls.state = prepare(cls.operator, cls.work)
        cls.contract = json.loads((cls.work / "family-contract.json").read_text())
        cls.plan = json.loads((cls.work / "execution-plan.json").read_text())

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_contract_is_the_tiny_family_for_this_model(self) -> None:
        validate_family_contract(self.contract)
        files = self.contract["common"]["model_files"]
        self.assertEqual(
            files["model.safetensors"]["sha256"], sha256(b"synthetic").hexdigest()
        )
        self.assertEqual(self.contract["execution_order"], list(coordinator.GATES))
        self.assertEqual(
            self.contract["common"]["runtime_packages"],
            {"lmcache": "0.5.7.post1", "torch": "2.14.0", "vllm": "0.33.0"},
        )

    def test_execution_plan_binds_every_prepared_gate(self) -> None:
        validate_execution_plan(self.plan, self.contract)
        for row, entry in zip(self.plan["gates"], self.state["gates"], strict=True):
            with self.subTest(gate=row["gate"]):
                ready = self.work / row["session_label"]
                self.assertEqual(entry["ready"], row["session_label"])
                self.assertEqual(row["tier_label"], "tier-" + row["session_label"])
                self.assertEqual(
                    (ready / "operator.json").read_bytes(), self.operator.read_bytes()
                )
                if row["gate"] in coordinator.ROLE_GATES:
                    role = json.loads((ready / "campaign/role-plan.json").read_text())
                    self.assertEqual(
                        row["plan_sha256"], role_plan_sha256(role, self.contract)
                    )
        self.assertEqual(self.state["clock_domain"], DOMAIN)
        self.assertEqual(self.state["source_commit"], COMMIT)

    def test_role_plans_follow_the_reference_workload(self) -> None:
        attempts = {}
        for gate in coordinator.ROLE_GATES:
            role = json.loads((self.work / "role-plans" / (gate + ".json")).read_text())
            attempts[gate] = len(role["attempts"])
            self.assertEqual(role["process_order"], ["recompute", "serving"])
            self.assertEqual(role["provenance"], "controlled_capture")
            self.assertEqual(role["budget"]["max_retries"], 0)
        self.assertEqual(attempts, {"G1": 3, "G2": 9, "G3": 18})

    def test_nothing_is_launched_and_g4_g5_launchers_exist(self) -> None:
        for entry in self.state["gates"]:
            ready = self.work / entry["ready"]
            for name in ("launch.log", "exit-code.txt", "process.pid", "runtime.json"):
                self.assertFalse((ready / name).exists(), entry["gate"] + " " + name)
        g4, g5 = self.state["gates"][3:]
        self.assertEqual(Path(g4["command"][1]).name, "launch_g4q.sh")
        self.assertTrue(Path(g4["command"][1]).is_file())
        self.assertTrue(Path(g5["command"][1]).is_file())
        self.assertFalse((self.work / g5["ready"] / "launch_g5.sh").exists())

    def test_dry_run_lists_the_run_and_executes_nothing(self) -> None:
        with mock.patch.object(
            coordinator.subprocess, "run", side_effect=AssertionError("ran")
        ):
            record = coordinator.dry_run(self.work)
        self.assertFalse(record["executed"])
        self.assertEqual(record["gate_verdicts"], "not_assessed")
        self.assertEqual(len(record["command_lines"]), 5)
        for line in record["command_lines"][:3]:
            self.assertIn("g123_live_wrapper.py run --ready", line)
        limits = " ".join(record["known_limits"])
        for word in ("asyncio_0", "upstream", "wake-up-and-join"):
            self.assertIn(word, limits)

    def test_prepare_refuses_existing_or_relative_work(self) -> None:
        with self.assertRaises(OSError):
            prepare(self.operator, self.work)
        with self.assertRaises(coordinator.CoordinatorError):
            prepare(self.operator, Path("relative"))
        with self.assertRaises(coordinator.CoordinatorError):
            prepare(self.operator, self.dir / "w2", "not-a-commit")

    def test_preflight_record_is_kept_and_a_refusal_writes_nothing(self) -> None:
        self.assertEqual(
            json.loads((self.work / "preflight.json").read_text()), PASSED
        )
        refusal = coordinator.PreflightError("installed stack differs: vllm")
        with mock.patch.object(coordinator, "check_stack", side_effect=refusal):
            with self.assertRaises(coordinator.PreflightError):
                coordinator.prepare(self.operator, self.dir / "w3", COMMIT)
        self.assertFalse((self.dir / "w3").exists())


class PrepareRefusalTests(unittest.TestCase):
    """A Gate whose prepare program refuses, or two clock domains, stop it."""

    def test_refusing_gate_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            operator = make_host(directory, refuse="g4q_prepare.py")
            with self.assertRaises(coordinator.CoordinatorError) as caught:
                prepare(operator, directory / "work")
            self.assertIn("G4 prepare refused", str(caught.exception))
            self.assertFalse((directory / "work/execution-plan.json").exists())

    def test_shared_clock_domain_refuses_two_domains(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            labels = {g: g.lower() for g in coordinator.GATES}
            for gate, label in labels.items():
                campaign = work / label / "campaign"
                domain = dict(DOMAIN, boot_id="other") if gate == "G5" else DOMAIN
                if gate in coordinator.ROLE_GATES:
                    _json(campaign / "sweep-plan.json", {"clock_domain": domain})
                else:
                    _json(campaign / "bundle.json", {"plan": {"clock_domain": domain}})
            with self.assertRaises(coordinator.CoordinatorError):
                coordinator.shared_clock_domain(work, labels)


class UnrunCollectTests(unittest.TestCase):
    """An unrun work directory is collected honestly and is not a PASS."""

    def test_unrun_run_has_every_gate_missing(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            work = directory / "work"
            prepare(make_host(directory), work)
            self.assertEqual(
                coordinator.collect(work),
                {
                    "status": "collected",
                    "session_records": [],
                    "gates": [],
                    "left_out": {},
                    "replaced_partial": [],
                },
            )
            with self.assertRaises(coordinator.CoordinatorError):
                coordinator.collect(work)
            contract = json.loads((work / "family-contract.json").read_text())
            document = build_family_document(work, "synthetic", contract)
            report = assess_family_document(document)
        self.assertNotEqual(report["overall"], "PASS")
        for row in document["binding"]["gates"]:
            self.assertEqual(row["availability"], "missing")


    def test_g4_stopped_after_its_baseline_is_collected_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            work = directory / "work"
            state = prepare(make_host(directory), work)
            ready = work / state["gates"][3]["ready"]
            _json(
                ready / "outer/baseline-lifecycle.json",
                {"pid": 999, "returncode": 1, "timed_out": False,
                 "process_group_empty": True},
            )
            summary = coordinator.collect(work)
            self.assertEqual(summary["left_out"], {"G4": "campaign_completion_absent"})
            self.assertTrue((work / "family-run.json").is_file())
            with self.assertRaises(coordinator.CoordinatorError):
                coordinator.collect(work)
            contract = json.loads((work / "family-contract.json").read_text())
            document = build_family_document(work, "synthetic", contract)
            report = assess_family_document(document)
        self.assertNotEqual(report["overall"], "PASS")
        rows = {row["gate"]: row for row in document["binding"]["gates"]}
        self.assertEqual(rows["G4"]["availability"], "missing")


class RunTests(unittest.TestCase):
    """Gates run one after another; a Gate past its bound stops the run."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        (self.work / "execution-plan.json").write_text("{}")
        _json(self.work / "operator.json", {"python": "/opt/venv/bin/python"})
        _json(
            self.work / "family-contract.json",
            {"common": {"runtime_packages": {"vllm": "0.33.0"}}},
        )
        patcher = mock.patch.object(coordinator, "check_stack", return_value=PASSED)
        self.check_stack = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def foreground(self, gate: str, code: int, seconds: float = 30) -> dict:
        return {
            "gate": gate,
            "ready": gate.lower(),
            "kind": "foreground",
            "command": [sys.executable, "-c", f"raise SystemExit({code})"],
            "timeout_seconds": seconds,
        }

    def launcher(self, gate: str, body: str) -> dict:
        script = self.work / (gate + ".sh")
        script.write_text(textwrap.dedent(body))
        return {
            "gate": gate,
            "ready": gate.lower(),
            "kind": "launcher",
            "command": ["/bin/sh", str(script)],
            "exit_code_file": str(self.work / (gate + "-exit-code.txt")),
            "timeout_seconds": 1,
        }

    def write_state(self, gates: list[dict]) -> None:
        _json(
            self.work / "coordinator.json",
            {
                "nfs_family_coordinator_version": coordinator.STATE_VERSION,
                "gates": gates,
                "known_limits": coordinator.KNOWN_LIMITS,
            },
        )

    def test_run_gate_reports_exit_codes_and_bounds(self) -> None:
        env = dict(os.environ)
        nothing_left = {"status": "nothing_left", "found": 0, "left": 0, "error": None}
        self.assertEqual(
            coordinator.run_gate(self.foreground("G1", 1), env),
            {
                "gate": "G1",
                "exit_code": 1,
                "ended": True,
                "outer_recovery": nothing_left,
            },
        )
        slow = self.foreground("G2", 0, seconds=0.5)
        slow["command"] = [sys.executable, "-c", "import time; time.sleep(5)"]
        self.assertFalse(coordinator.run_gate(slow, env)["ended"])
        with mock.patch.object(coordinator, "POLL_SECONDS", 0.05):
            done = coordinator.run_gate(
                self.launcher("G4", f"echo 0 > {self.work}/G4-exit-code.txt\n"), env
            )
            self.assertEqual(
                done,
                {
                    "gate": "G4",
                    "exit_code": 0,
                    "ended": True,
                    "outer_recovery": nothing_left,
                },
            )
            refused = coordinator.run_gate(self.launcher("G5", "exit 2\n"), env)
            self.assertEqual(refused["launcher_exit_code"], 2)
            silent = coordinator.run_gate(self.launcher("G5", "exit 0\n"), env)
            self.assertFalse(silent["ended"])

    def test_gate_children_write_without_access_for_others(self) -> None:
        env = dict(os.environ)
        target = self.work / "original.json"
        write = f"open({str(target)!r}, 'w').write('{{}}')"
        entry = self.foreground("G1", 0)
        entry["command"] = [sys.executable, "-c", write]
        previous = os.umask(0o022)
        try:
            self.assertTrue(coordinator.run_gate(entry, env)["ended"])
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            launched = self.work / "launched.json"
            with mock.patch.object(coordinator, "POLL_SECONDS", 0.05):
                coordinator.run_gate(
                    self.launcher(
                        "G4",
                        f"echo x > {launched}\necho 0 > {self.work}/G4-exit-code.txt\n",
                    ),
                    env,
                )
            self.assertEqual(launched.stat().st_mode & 0o777, 0o640)
        finally:
            os.umask(previous)

    def test_run_needs_root_and_runs_once(self) -> None:
        self.write_state([self.foreground(g, 0) for g in coordinator.GATES])
        with mock.patch.object(coordinator.os, "geteuid", return_value=1000):
            with self.assertRaises(PermissionError):
                coordinator.run(self.work)
        with (
            mock.patch.object(coordinator.os, "geteuid", return_value=0),
            mock.patch.object(coordinator, "collect", return_value={"gates": []}),
        ):
            result = coordinator.run(self.work)
            self.assertTrue(result["all_gates_ended"])
            with self.assertRaises(coordinator.CoordinatorError):
                coordinator.run(self.work)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual([r["gate"] for r in status["gates"]], list(coordinator.GATES))
        self.assertEqual(status["preflight"], PASSED["versions"])

    def test_changed_stack_refuses_run_before_any_gate(self) -> None:
        self.write_state([self.foreground(g, 0) for g in coordinator.GATES])
        self.check_stack.side_effect = coordinator.PreflightError("vllm differs")
        with mock.patch.object(coordinator.os, "geteuid", return_value=0):
            with self.assertRaises(coordinator.PreflightError):
                coordinator.run(self.work)
        self.assertFalse((self.work / "run-status.json").exists())

    def test_fail_continues_but_a_gate_past_its_bound_stops(self) -> None:
        gates = [self.foreground(g, 1) for g in coordinator.GATES]
        gates[2]["command"] = [sys.executable, "-c", "import time; time.sleep(5)"]
        gates[2]["timeout_seconds"] = 0.5
        self.write_state(gates)
        with (
            mock.patch.object(coordinator.os, "geteuid", return_value=0),
            mock.patch.object(coordinator, "collect", return_value={"gates": []}),
        ):
            result = coordinator.run(self.work)
        self.assertEqual([r["gate"] for r in result["gates"]], ["G1", "G2", "G3"])
        self.assertEqual(result["gates"][0]["exit_code"], 1)
        self.assertFalse(result["all_gates_ended"])

    def test_cli_refuses_an_unprepared_directory(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(coordinator.main(["collect", "--work", str(self.work)]), 2)
            self.assertEqual(
                coordinator.main(
                    ["dry-run", "--work", str(self.work), "--output", str(self.work / "d")]
                ),
                2,
            )


#: A dummy descendant: records its pid, then sleeps. It starts in a new
#: session, as the real Gate drivers start their workloads.
DESCENDANT = (
    "import os, sys, time\n"
    "from pathlib import Path\n"
    "ready = Path(sys.argv[1])\n"
    "partial = ready.with_suffix('.partial')\n"
    "partial.write_text(str(os.getpid()))\n"
    "partial.rename(ready)\n"
    "time.sleep(60)\n"
)
#: A dummy Gate wrapper: starts DESCENDANT, waits until it runs, then sleeps
#: ``argv[2]`` seconds and exits with ``argv[3]``.
WRAPPER = (
    "import subprocess, sys, time\n"
    "from pathlib import Path\n"
    "ready = Path(sys.argv[1])\n"
    "subprocess.Popen([sys.executable, '-c', {descendant!r}, str(ready)],\n"
    "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n"
    "    stderr=subprocess.DEVNULL, start_new_session=True)\n"
    "while not ready.exists():\n"
    "    time.sleep(0.01)\n"
    "time.sleep(float(sys.argv[2]))\n"
    "raise SystemExit(int(sys.argv[3]))\n"
).format(descendant=DESCENDANT)


#: A dummy long-running launcher child (an interpreter, not a system binary:
#: macOS ``ps -E`` does not show a system binary's environment).
SLEEP = shlex.join([sys.executable, "-c", "import time; time.sleep(30)"])


def gone(pid: int, seconds: float = 5) -> bool:
    """True when ``pid`` is no longer a live process within ``seconds``."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        state = subprocess.run(
            ["ps", "-o", "state=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(0.05)
    return False


class PidfdStandIn:
    """Test-only pidfd for systems without one (macOS); Linux uses the real one.

    Each descriptor is an open ``/dev/null`` that remembers its PID, and a
    signal goes to that PID with ``os.kill``. Unlike a real pidfd it does not
    stay bound to the process, so it keeps the PID-reuse window; it exists
    only so the boundary tests can run real dummy processes here. The reuse
    guard itself is tested with mocks in ``PidReuseTests``.
    """

    def __init__(self) -> None:
        self.pids: dict[int, int] = {}

    def open(self, pid: int) -> int:
        os.kill(pid, 0)  # ProcessLookupError for a PID that is gone
        descriptor = os.open(os.devnull, os.O_RDONLY)
        self.pids[descriptor] = pid
        return descriptor

    def send(self, descriptor: int, signum: int) -> None:
        os.kill(self.pids[descriptor], signum)

    def install(self, case: unittest.TestCase) -> None:
        """Patch ``os.pidfd_open`` and ``signal.pidfd_send_signal`` for ``case``."""
        for patcher in (
            mock.patch.object(os, "pidfd_open", self.open, create=True),
            mock.patch.object(signal, "pidfd_send_signal", self.send, create=True),
        ):
            patcher.start()
            case.addCleanup(patcher.stop)


class ProcTableTests(unittest.TestCase):
    """The Linux process-table read, on a fake ``/proc``.

    Processes of the same user that started before the coordinator, such as
    a login session's, can have an unreadable environment; they cannot be a
    Gate's and must not make the table unreadable. A newer unreadable one
    still does.
    """

    OWN_START = 1000
    MARKER = coordinator.OWNER_VARIABLE + "=token"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name)
        self.entry("self", start=self.OWN_START, environ=[])
        patcher = mock.patch.object(coordinator, "PROC", self.proc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry(
        self, name: str, start: int, environ: list[str], state: str = "S"
    ) -> Path:
        """Write ``<proc>/<name>`` with a ``stat`` and an ``environ``."""
        path = self.proc / name
        path.mkdir()
        fields = [state, "1"] + ["0"] * 17 + [str(start), "0", "0"]
        (path / "stat").write_text(name + " (dummy) " + " ".join(fields) + "\n")
        (path / "environ").write_bytes(b"".join(e.encode() + b"\0" for e in environ))
        return path

    def unreadable(self, path: Path) -> None:
        (path / "environ").chmod(0)
        self.addCleanup((path / "environ").chmod, 0o600)

    def test_only_newer_processes_with_the_marker_are_owned(self) -> None:
        self.entry("101", start=self.OWN_START, environ=[self.MARKER])
        self.entry("102", start=self.OWN_START + 5, environ=[self.MARKER])
        self.entry("103", start=self.OWN_START - 1, environ=[self.MARKER])
        self.entry("104", start=self.OWN_START + 5, environ=["OTHER=1"])
        self.entry("105", start=self.OWN_START + 5, environ=[self.MARKER], state="Z")
        self.assertEqual(coordinator.owned_processes(self.MARKER), {101: 1, 102: 1})

    @unittest.skipIf(os.geteuid() == 0, "root reads every environment")
    def test_older_unreadable_process_is_skipped(self) -> None:
        self.unreadable(self.entry("201", start=self.OWN_START - 1, environ=[]))
        self.entry("202", start=self.OWN_START + 1, environ=[self.MARKER])
        self.assertEqual(coordinator.owned_processes(self.MARKER), {202: 1})
        self.assertEqual(
            coordinator.recover_owned(self.MARKER + "-absent")["status"],
            "nothing_left",
        )

    @unittest.skipIf(os.geteuid() == 0, "root reads every environment")
    def test_newer_unreadable_process_is_an_unknown_scope(self) -> None:
        self.unreadable(self.entry("301", start=self.OWN_START, environ=[]))
        with self.assertRaises(PermissionError):
            coordinator.owned_processes(self.MARKER)
        result = coordinator.recover_owned(self.MARKER)
        self.assertEqual((result["status"], result["found"]), ("unresolved", None))


class PidReuseTests(unittest.TestCase):
    """A signal reaches only a process that is still owned when it is sent.

    Every kernel call is mocked: no process is signalled, and the PID is an
    invented one.
    """

    PID = 424242
    HANDLE = 9999

    def setUp(self) -> None:
        self.sent: list[tuple[int, int]] = []
        for name, value in (("RECOVERY_SECONDS", 1), ("KILL_GRACE_SECONDS", 0.2)):
            patcher = mock.patch.object(coordinator, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (
            mock.patch.object(coordinator.time, "sleep"),
            mock.patch.object(coordinator.os, "close"),
            mock.patch.object(
                coordinator.os, "kill", side_effect=AssertionError("bare PID signal")
            ),
            mock.patch.object(
                coordinator.os, "pidfd_open", return_value=self.HANDLE, create=True
            ),
            mock.patch.object(
                coordinator.signal,
                "pidfd_send_signal",
                side_effect=lambda handle, signum: self.sent.append((handle, signum)),
                create=True,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_pid_reused_before_the_signal_is_not_signalled(self) -> None:
        # The first table read sees the owned process; by the time its pidfd
        # is opened the PID belongs to an unmarked process, so the recheck
        # no longer lists it.
        tables = iter([{self.PID: 1}])
        with mock.patch.object(
            coordinator, "owned_processes", side_effect=lambda m: next(tables, {})
        ):
            result = coordinator.recover_owned("x=y")
        self.assertEqual(self.sent, [])
        self.assertEqual(result["status"], "recovered")
        coordinator.os.close.assert_called_with(self.HANDLE)

    def test_pid_gone_before_its_pidfd_is_not_signalled(self) -> None:
        coordinator.os.pidfd_open.side_effect = ProcessLookupError
        tables = iter([{self.PID: 1}])
        with mock.patch.object(
            coordinator, "owned_processes", side_effect=lambda m: next(tables, {})
        ):
            result = coordinator.recover_owned("x=y")
        self.assertEqual(self.sent, [])
        self.assertEqual(result["status"], "recovered")
        coordinator.os.close.assert_not_called()

    def test_still_owned_process_is_signalled_through_its_pidfd(self) -> None:
        with mock.patch.object(
            coordinator,
            "owned_processes",
            side_effect=lambda m: {} if self.sent else {self.PID: 1},
        ):
            result = coordinator.recover_owned("x=y")
        self.assertEqual(self.sent, [(self.HANDLE, signal.SIGTERM)])
        self.assertEqual(result["status"], "recovered")

    def test_without_pidfd_nothing_is_signalled_and_it_is_unresolved(self) -> None:
        class NoPidfd:
            def __getattr__(self, name: str) -> object:
                if name == "pidfd_open":
                    raise AttributeError(name)
                return getattr(os, name)

        with (
            mock.patch.object(coordinator, "os", NoPidfd()),
            mock.patch.object(
                coordinator, "owned_processes", return_value={self.PID: 1}
            ),
        ):
            result = coordinator.recover_owned("x=y")
        self.assertEqual(self.sent, [])
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("pidfd", result["error"])


class OuterBoundaryTests(unittest.TestCase):
    """The outer bound and recovery reach this Gate's processes, and only them.

    Every process here is a local dummy that sleeps; nothing mounts, uses a
    GPU or runs a Gate driver. Without a real pidfd, ``PidfdStandIn`` is used.
    """

    def setUp(self) -> None:
        if not hasattr(os, "pidfd_open"):
            PidfdStandIn().install(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        for name, value in (
            ("RECOVERY_SECONDS", 2),
            ("KILL_GRACE_SECONDS", 0.5),
            ("POLL_SECONDS", 0.05),
        ):
            patcher = mock.patch.object(coordinator, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.env = dict(os.environ)
        self.bystanders = [
            self.sleeper({}),
            self.sleeper({coordinator.OWNER_VARIABLE: "another-gate"}),
        ]

    def sleeper(self, extra: dict) -> subprocess.Popen:
        """An unrelated process that must survive every recovery."""
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env={**os.environ, **extra},
        )
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def assert_bystanders_alive(self) -> None:
        for child in self.bystanders:
            self.assertIsNone(child.poll(), "an unrelated process was signalled")

    def wrapper(self, gate: str, sleep: float, code: int, seconds: float) -> dict:
        ready = self.work / (gate + "-descendant.pid")
        return {
            "gate": gate,
            "ready": gate.lower(),
            "kind": "foreground",
            "command": [sys.executable, "-c", WRAPPER, str(ready), str(sleep), str(code)],
            "timeout_seconds": seconds,
        }

    def descendant(self, gate: str) -> int:
        return int((self.work / (gate + "-descendant.pid")).read_text())

    def launcher(self, gate: str, body: str, seconds: float) -> dict:
        script = self.work / (gate + ".sh")
        script.write_text(textwrap.dedent(body))
        return {
            "gate": gate,
            "ready": gate.lower(),
            "kind": "launcher",
            "command": ["/bin/sh", str(script)],
            "exit_code_file": str(self.work / (gate + "-exit-code.txt")),
            "timeout_seconds": seconds,
        }

    def signal_when_ready(self, gate: str, signum: int) -> threading.Thread:
        """Send ``signum`` to this process once the Gate's descendant runs.

        If the descendant never appears, nothing is sent: the test then fails
        on its own assertions instead of a late signal ending the test run.
        """
        ready = self.work / (gate + "-descendant.pid")

        def send() -> None:
            until = time.monotonic() + 20
            while not ready.exists() and time.monotonic() < until:
                time.sleep(0.01)
            if ready.exists():  # never signal a test that already moved on
                os.kill(os.getpid(), signum)

        thread = threading.Thread(target=send, daemon=True)
        thread.start()
        return thread

    def test_timed_out_wrapper_leaves_no_owned_descendant(self) -> None:
        row = coordinator.run_gate(self.wrapper("G1", 30, 0, seconds=3), self.env)
        self.assertFalse(row["ended"])
        self.assertIsNone(row["exit_code"])
        self.assertEqual(row["outer_recovery"]["status"], "recovered")
        self.assertEqual(row["outer_recovery"]["left"], 0)
        self.assertTrue(gone(self.descendant("G1")))
        self.assert_bystanders_alive()

    def test_wrapper_that_exits_is_followed_by_recovery(self) -> None:
        row = coordinator.run_gate(self.wrapper("G2", 0, 1, seconds=20), self.env)
        self.assertEqual((row["ended"], row["exit_code"]), (True, 1))
        self.assertEqual(row["outer_recovery"]["status"], "recovered")
        self.assertTrue(gone(self.descendant("G2")))
        self.assert_bystanders_alive()

    def test_launcher_is_bounded_too(self) -> None:
        started = time.monotonic()
        row = coordinator.run_gate(self.launcher("G4", SLEEP + "\n", 0.5), self.env)
        self.assertLess(time.monotonic() - started, 6)
        self.assertFalse(row["ended"])
        self.assertIsNone(row["launcher_exit_code"])
        self.assertEqual(row["outer_recovery"]["status"], "recovered")
        self.assert_bystanders_alive()

    def test_detached_campaign_past_the_bound_is_recovered(self) -> None:
        row = coordinator.run_gate(
            self.launcher("G5", SLEEP + " &\nexit 0\n", 0.5), self.env
        )
        self.assertFalse(row["ended"])
        self.assertNotIn("launcher_exit_code", row)
        self.assertEqual(row["outer_recovery"]["status"], "recovered")
        self.assert_bystanders_alive()

    def test_interruption_recovers_and_reports_the_gate(self) -> None:
        self.signal_when_ready("G3", signal.SIGINT)
        with self.assertRaises(coordinator.GateInterrupted) as caught:
            coordinator.run_gate(self.wrapper("G3", 30, 0, seconds=30), self.env)
        self.assertEqual(caught.exception.row["gate"], "G3")
        self.assertEqual(caught.exception.row["outer_recovery"]["status"], "recovered")
        self.assertTrue(gone(self.descendant("G3")))
        self.assert_bystanders_alive()

    def test_unreadable_process_table_is_unresolved(self) -> None:
        with mock.patch.object(
            coordinator, "owned_processes", side_effect=OSError("table unreadable")
        ):
            result = coordinator.recover_owned("x=y")
        self.assertEqual(result["status"], "unresolved")
        self.assertIn("table unreadable", result["error"])

    def write_state(self, gates: list[dict]) -> None:
        _json(self.work / "execution-plan.json", {})
        _json(self.work / "operator.json", {"python": sys.executable})
        _json(
            self.work / "family-contract.json",
            {"common": {"runtime_packages": {"vllm": "0.33.0"}}},
        )
        _json(
            self.work / "coordinator.json",
            {
                "nfs_family_coordinator_version": coordinator.STATE_VERSION,
                "gates": gates,
                "known_limits": coordinator.KNOWN_LIMITS,
            },
        )

    def quick(self, gate: str) -> dict:
        return {
            "gate": gate,
            "ready": gate.lower(),
            "kind": "foreground",
            "command": [sys.executable, "-c", "raise SystemExit(0)"],
            "timeout_seconds": 20,
        }

    def run_as_root(self, **patches: object) -> mock._patch:
        """Patch root, the preflight and ``collect`` for ``run``."""
        stack = mock.patch.multiple(
            coordinator,
            check_stack=mock.DEFAULT,
            collect=mock.DEFAULT,
        )
        mocks = stack.start()
        self.addCleanup(stack.stop)
        mocks["check_stack"].return_value = PASSED
        mocks["collect"].return_value = {"status": "collected", "gates": []}
        for name, value in patches.items():
            setattr(mocks[name], "side_effect", value)
        root = mock.patch.object(coordinator.os, "geteuid", return_value=0)
        root.start()
        self.addCleanup(root.stop)
        return mocks

    def test_unresolved_recovery_stops_later_gates(self) -> None:
        self.write_state([self.quick(g) for g in coordinator.GATES])
        self.run_as_root()
        with mock.patch.object(
            coordinator, "owned_processes", side_effect=OSError("table unreadable")
        ):
            with redirect_stdout(io.StringIO()):
                code = coordinator.main(["run", "--work", str(self.work)])
        self.assertEqual(code, 2)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual([r["gate"] for r in status["gates"]], ["G1"])
        self.assertFalse(status["owned_processes_resolved"])
        self.assertEqual(status["gates"][0]["outer_recovery"]["status"], "unresolved")

    def test_interrupted_run_writes_its_status_and_starts_no_later_gate(self) -> None:
        gates = [self.quick(g) for g in coordinator.GATES]
        gates[1] = self.wrapper("G2", 30, 0, seconds=30)
        self.write_state(gates)
        mocks = self.run_as_root()
        previous = signal.getsignal(signal.SIGTERM)
        self.signal_when_ready("G2", signal.SIGTERM)
        with self.assertRaises(coordinator.GateInterrupted):
            coordinator.run(self.work)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual([r["gate"] for r in status["gates"]], ["G1", "G2"])
        self.assertEqual(status["interrupted"], "G2")
        self.assertEqual(status["collect"]["status"], "not_run")
        self.assertEqual(status["gates"][1]["outer_recovery"]["status"], "recovered")
        self.assertFalse(mocks["collect"].called)
        self.assertTrue(gone(self.descendant("G2")))
        self.assert_bystanders_alive()

    def test_first_interrupt_during_normal_recovery_is_recorded(self) -> None:
        # The Gate's child exited normally; the interrupt lands in the
        # recovery that follows.
        self.write_state([self.quick(g) for g in coordinator.GATES])
        mocks = self.run_as_root()
        with mock.patch.object(
            coordinator, "recover_owned", side_effect=KeyboardInterrupt
        ) as recovery:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = coordinator.main(["run", "--work", str(self.work)])
        self.assertEqual(code, 2)
        self.assertEqual(recovery.call_count, 1)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual([r["gate"] for r in status["gates"]], ["G1"])
        self.assertEqual(status["interrupted"], "G1")
        self.assertEqual(status["collect"]["status"], "not_run")
        self.assertFalse(status["owned_processes_resolved"])
        self.assertEqual(
            status["gates"][0]["outer_recovery"],
            {
                "status": "unresolved",
                "found": None,
                "left": None,
                "error": "interrupted during recovery",
            },
        )
        first = status["gates"][0]
        self.assertEqual((first["ended"], first["exit_code"]), (True, 0))
        self.assertFalse(mocks["collect"].called)

    def test_interrupt_during_interrupted_recovery_stays_unresolved(self) -> None:
        with (
            mock.patch.object(
                coordinator, "_bounded_child", side_effect=KeyboardInterrupt
            ),
            mock.patch.object(
                coordinator, "recover_owned", side_effect=KeyboardInterrupt
            ),
        ):
            with self.assertRaises(coordinator.GateInterrupted) as caught:
                coordinator.run_gate(self.quick("G1"), self.env)
        recovery = caught.exception.row["outer_recovery"]
        self.assertEqual(recovery["status"], "unresolved")
        self.assertEqual(recovery["error"], "interrupted during recovery")
        self.assertFalse(caught.exception.row["ended"])

    def test_interrupt_between_gates_is_recorded(self) -> None:
        self.write_state([self.quick(g) for g in coordinator.GATES])
        mocks = self.run_as_root()
        finished = {
            "gate": "G1",
            "exit_code": 0,
            "ended": True,
            "outer_recovery": {
                "status": "nothing_left",
                "found": 0,
                "left": 0,
                "error": None,
            },
        }
        with mock.patch.object(
            coordinator, "run_gate", side_effect=[finished, KeyboardInterrupt()]
        ):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = coordinator.main(["run", "--work", str(self.work)])
        self.assertEqual(code, 2)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual(status["gates"], [finished])
        self.assertEqual(status["interrupted"], "between_gates")
        self.assertEqual(status["collect"]["status"], "not_run")
        self.assertFalse(mocks["collect"].called)

    def test_failed_collect_is_recorded_and_run_reports_it(self) -> None:
        self.write_state([self.quick(g) for g in coordinator.GATES])
        self.run_as_root(collect=coordinator.CoordinatorError("synthetic failure"))
        with redirect_stdout(io.StringIO()):
            code = coordinator.main(["run", "--work", str(self.work)])
        self.assertEqual(code, 2)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertTrue(status["all_gates_ended"])
        self.assertEqual(status["collect"]["status"], "failed")
        self.assertIn("synthetic failure", status["collect"]["error"])

    def test_unexpected_collect_error_is_recorded_too(self) -> None:
        self.write_state([self.quick(g) for g in coordinator.GATES])
        self.run_as_root(collect=tarfile.ReadError("synthetic archive error"))
        result = coordinator.run(self.work)
        self.assertEqual(result["collect"]["status"], "failed")
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertIn("ReadError", status["collect"]["error"])

    def test_interrupted_collect_is_recorded(self) -> None:
        self.write_state([self.quick(g) for g in coordinator.GATES])
        previous = signal.getsignal(signal.SIGTERM)
        self.run_as_root(collect=KeyboardInterrupt())
        with self.assertRaisesRegex(coordinator.CoordinatorError, "repeat collect"):
            coordinator.run(self.work)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        status = json.loads((self.work / "run-status.json").read_text())
        self.assertEqual(status["interrupted"], "collect")
        self.assertEqual(status["collect"]["status"], "interrupted")
        self.assertEqual(len(status["gates"]), 5)


class CollectTests(unittest.TestCase):
    """Session records and manifest entries come from the Gates' own files."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        labels = {g: g.lower() + "-x" for g in coordinator.GATES}
        self.rows = [
            {
                "gate": g,
                "plan_kind": "role_plan" if g in coordinator.ROLE_GATES else "sweep_plan",
                "plan_sha256": str(i) * 64,
                "session_label": labels[g],
                "tier_label": "tier-" + labels[g],
            }
            for i, g in enumerate(coordinator.GATES, start=1)
        ]
        _json(self.work / "execution-plan.json", {"gates": self.rows})
        _json(
            self.work / "coordinator.json",
            {
                "nfs_family_coordinator_version": coordinator.STATE_VERSION,
                "gates": [{"gate": g} for g in coordinator.GATES],
            },
        )
        model = self.work / "model"
        _json(model / "config.json", CONFIG)
        digest = sha256((model / "config.json").read_bytes()).hexdigest()
        _json(
            self.work / "family-contract.json",
            {"common": {"model_files": {"config.json": {"sha256": digest}}}},
        )
        _json(self.work / "operator.json", {"model": str(model)})
        for label in labels.values():
            (self.work / label).mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def role_record(self, row: dict) -> dict:
        return {
            "nfs_gate_session_version": "0.1.0-experimental",
            "gate": row["gate"],
            "session_label": row["session_label"],
            "tier_label": row["tier_label"],
            "plan_sha256": row["plan_sha256"],
            "serving": None,
            "recompute": None,
            "tier": None,
            "collection_status": "incomplete",
            "api_shutdown_status": None,
        }

    def test_role_records_and_seals_are_collected(self) -> None:
        row = self.rows[0]
        ready = self.work / row["session_label"]
        _json(ready / "gate-session.json", self.role_record(row))
        _json(ready / "seal-digest.json", {"sha256": "a" * 64})
        summary = coordinator.collect(self.work)
        self.assertEqual(summary["status"], "collected")
        self.assertEqual(summary["session_records"], ["sessions/G1.json"])
        self.assertEqual(summary["gates"], ["G1"])
        self.assertEqual(summary["left_out"], {})
        manifest = json.loads((self.work / "family-run.json").read_text())
        self.assertEqual(
            manifest["gates"]["G1"],
            {"campaign": "g1-x/campaign", "seal_sha256": "a" * 64},
        )

    def test_role_record_with_another_label_is_refused(self) -> None:
        row = self.rows[1]
        record = dict(self.role_record(row), session_label="other")
        _json(self.work / row["session_label"] / "gate-session.json", record)
        with self.assertRaises(coordinator.CoordinatorError):
            coordinator.collect(self.work)

    def g4_archive(self, change: bool = False, own_seal: bool = False) -> None:
        ready = self.work / "g4-x"
        files = {"bundle.json": b"{}", "groups/g/lifecycle.json": b"{}"}
        if own_seal:
            files["seal.json"] = b"{}"
        with tarfile.open(ready / "campaign.tar.gz", "w:gz") as tar:
            for name, data in files.items():
                path = self.work / "src" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                tar.add(path, arcname=name)
        inventory = {n: sha256(d).hexdigest() for n, d in files.items()}
        if change:
            inventory["bundle.json"] = "0" * 64
        _json(ready / "campaign/seal.json", {"inventory": inventory})

    def test_g4_campaign_is_extracted_and_checked_against_its_seal(self) -> None:
        self.g4_archive()
        summary = coordinator.collect(self.work)
        self.assertEqual(summary["gates"], ["G4"])
        self.assertTrue((self.work / "G4/campaign/groups/g/lifecycle.json").is_file())
        manifest = json.loads((self.work / "family-run.json").read_text())
        self.assertEqual(
            manifest["gates"]["G4"]["serving_input"], "g4-x/serving/input.json"
        )
        self.assertEqual(
            json.loads((self.work / "G4/model-config.json").read_text()), CONFIG
        )
        # The G4 reader recomputes the seal digest the serving input records.
        for name in ("bundle.json", "seal.json"):
            with self.subTest(file=name):
                self.assertEqual(
                    file_digest(self.work / "G4/campaign" / name),
                    file_digest(self.work / "g4-x/campaign" / name)
                    if name == "seal.json"
                    else sha256(b"{}").hexdigest(),
                )

    def test_g4_archive_that_holds_its_own_seal_is_refused(self) -> None:
        self.g4_archive(own_seal=True)
        with self.assertRaisesRegex(coordinator.CoordinatorError, "own seal"):
            coordinator.collect(self.work)

    def test_g4_campaign_that_differs_from_its_seal_is_refused(self) -> None:
        self.g4_archive(change=True)
        with self.assertRaises(coordinator.CoordinatorError):
            coordinator.collect(self.work)


    def originals(self) -> dict:
        """Digest of every file in the Gates' ready directories."""
        return {
            str(p.relative_to(self.work)): sha256(p.read_bytes()).hexdigest()
            for row in self.rows
            for p in (self.work / row["session_label"]).rglob("*")
            if p.is_file()
        }

    def test_g4_without_completion_is_left_out_not_fatal(self) -> None:
        row = self.rows[0]
        ready = self.work / row["session_label"]
        _json(ready / "gate-session.json", self.role_record(row))
        _json(ready / "seal-digest.json", {"sha256": "a" * 64})
        _json(self.work / "g4-x/campaign/bundle.json", {"plan": {}})
        _json(self.work / "g4-x/outer/baseline-lifecycle.json", {"pid": 9})
        summary = coordinator.collect(self.work)
        self.assertEqual(summary["left_out"], {"G4": "campaign_completion_absent"})
        self.assertEqual(summary["session_records"], ["sessions/G1.json"])
        self.assertEqual(summary["gates"], ["G1"])
        self.assertFalse((self.work / "sessions/G4.json").exists())

    def test_failed_collect_is_repeated_without_touching_originals(self) -> None:
        row = self.rows[0]
        ready = self.work / row["session_label"]
        _json(ready / "gate-session.json", self.role_record(row))
        _json(ready / "seal-digest.json", {"sha256": "a" * 64})
        self.g4_archive()
        config = self.work / "model/config.json"
        saved = config.read_bytes()
        config.write_text("{}")
        before = self.originals()
        with self.assertRaisesRegex(coordinator.CoordinatorError, "model config"):
            coordinator.collect(self.work)
        self.assertTrue((self.work / "sessions/G1.json").is_file())
        self.assertFalse((self.work / "family-run.json").exists())
        config.write_bytes(saved)
        summary = coordinator.collect(self.work)
        self.assertEqual(summary["status"], "collected")
        self.assertEqual(summary["replaced_partial"], ["sessions", "G4"])
        self.assertEqual(summary["gates"], ["G1", "G4"])
        self.assertEqual(self.originals(), before)
        with self.assertRaisesRegex(coordinator.CoordinatorError, "already collected"):
            coordinator.collect(self.work)

    def test_conflicts_are_refused_again_on_retry(self) -> None:
        self.g4_archive(change=True)
        for _ in range(2):
            with self.assertRaisesRegex(coordinator.CoordinatorError, "seal"):
                coordinator.collect(self.work)
        row = self.rows[1]
        record = dict(self.role_record(row), plan_sha256="f" * 64)
        _json(self.work / row["session_label"] / "gate-session.json", record)
        for _ in range(2):
            with self.assertRaisesRegex(coordinator.CoordinatorError, "differs"):
                coordinator.collect(self.work)
        self.assertFalse((self.work / "family-run.json").exists())

    def test_linked_partial_output_is_refused(self) -> None:
        os.symlink(self.work / "g1-x", self.work / "sessions")
        with self.assertRaises(OSError):
            coordinator.collect(self.work)
        self.assertTrue((self.work / "g1-x").is_dir())


class SessionRecordTests(unittest.TestCase):
    """G4/G5 records join observer and lifecycle files; gaps stay null."""

    ROW = {"session_label": "g5-x", "tier_label": "tier-g5-x", "plan_sha256": "d" * 64}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ready = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def digest(plan: dict) -> str:
        return "d" * 64

    def test_g5_record_from_observed_files(self) -> None:
        r = self.ready
        life = {"pid": 10, "returncode": 0, "timed_out": False, "process_group_empty": True}
        obs = {"pid": 10, "start_ticks": 5, "started_ns": 1, "ended_ns": 2}
        _json(r / "campaign/plan.json", {})
        _json(r / "outer/baseline-lifecycle.json", life)
        _json(r / "outer/session/baseline.log.json", obs)
        _json(r / "outer/serving-lifecycle.json", dict(life, pid=11))
        _json(r / "outer/session/serving.log.json", dict(obs, pid=11, started_ns=3))
        _json(
            r / "outer/session/tier.json", {"device": 1, "inode": 2, "entries_at_start": 0}
        )
        _json(r / "campaign/recompute/runtime.json", {"cache_disabled": True})
        _json(r / "campaign/session/workload.json", {"workload_status": "observed"})
        _json(r / "campaign/session-lifecycle.json", {"status": "incomplete"})
        record = session_records.g5_record(r, self.ROW, self.digest)
        validate_gate_session_record(record)
        self.assertEqual(record["serving"]["pid"], 11)
        self.assertTrue(record["recompute"]["cache_disabled"])
        self.assertEqual(record["api_shutdown_status"], "incomplete")

    def test_g5_gaps_stay_null_and_contradictions_are_refused(self) -> None:
        r = self.ready
        _json(r / "campaign/plan.json", {})
        _json(r / "outer/baseline-lifecycle.json", {"pid": 10})
        record = session_records.g5_record(r, self.ROW, self.digest)
        self.assertIsNone(record["serving"]["pid"])
        self.assertIsNone(record["tier"])
        self.assertIsNone(record["collection_status"])
        with self.assertRaises(ValueError):
            session_records.g5_record(r, self.ROW, lambda plan: "e" * 64)
        _json(r / "outer/session/baseline.log.json", {"pid": 99})
        with self.assertRaises(ValueError):
            session_records.g5_record(r, self.ROW, self.digest)

    def test_g4_record_lists_one_serving_process_per_group(self) -> None:
        r = self.ready
        groups = [
            {"group_id": n, "status": "observed", "lifecycle": {"pid": i}}
            for i, n in enumerate(("entries-1", "entries-2"), start=20)
        ]
        _json(r / "campaign/bundle.json", {"plan": {}})
        _json(r / "campaign/completion.json", {"status": "observed", "groups": groups})
        _json(r / "outer/baseline-lifecycle.json", {"pid": 10})
        _json(
            r / "serving/baseline/runtime.json",
            {"runtime": {"prefix_caching": False, "kv_transfer_config": None}},
        )
        for g in groups:
            _json(r / "campaign/groups" / g["group_id"] / "lifecycle.json", {"status": "ok"})
        row = dict(self.ROW, session_label="g4-x", tier_label="tier-g4-x")
        record = session_records.g4_record(r, row, self.digest)
        validate_gate_session_record(record)
        self.assertEqual(
            [p["label"] for p in record["serving_processes"]], ["entries-1", "entries-2"]
        )
        self.assertEqual(record["collection_status"], "observed")
        self.assertEqual(record["api_shutdown_status"], "ok")
        self.assertTrue(record["recompute"]["cache_disabled"])


    def test_g4_record_with_missing_sidecars_keeps_them_null(self) -> None:
        r = self.ready
        groups = [
            {"group_id": "entries-1", "status": "observed", "lifecycle": {"pid": 20}},
            {"group_id": "entries-2", "status": "incomplete"},
        ]
        _json(r / "campaign/bundle.json", {"plan": {}})
        _json(r / "campaign/completion.json", {"status": "observed", "groups": groups})
        _json(r / "outer/baseline-lifecycle.json", {"pid": 10})
        _json(r / "campaign/groups/entries-1/lifecycle.json", {"status": "ok"})
        row = dict(self.ROW, session_label="g4-x", tier_label="tier-g4-x")
        record = session_records.g4_record(r, row, self.digest)
        validate_gate_session_record(record)
        second = record["serving_processes"][1]
        self.assertIsNone(second["pid"])
        self.assertIsNone(second["api_shutdown_status"])
        self.assertIsNone(record["api_shutdown_status"])
        self.assertEqual(record["collection_status"], "incomplete")
        self.assertIsNone(record["recompute"]["cache_disabled"])
        self.assertIsNone(record["tier"])


if __name__ == "__main__":
    unittest.main()

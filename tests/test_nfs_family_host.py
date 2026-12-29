# SPDX-License-Identifier: Apache-2.0
"""Public family host programs: operator mount options, import closure, names.

Synthetic only: no engine, GPU, mount or NFS is used. The host programs under
``scripts/nfs_family/host/`` run with that directory and
``scripts/nfs_family/session/`` on the path, as a producer runs them.
"""

# Standard
from pathlib import Path
import builtins
import json
import os
import subprocess
import symtable
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "scripts/nfs_family/host"
SESSION = ROOT / "scripts/nfs_family/session"
sys.path.insert(0, str(HOST))

# Third Party
from operator_mount import OperatorMountError, mount_options  # noqa: E402

#: Every host program a family run uses.
HOST_MODULES = sorted(p.stem for p in HOST.glob("*.py"))

#: Names a module may read without binding them.
_IMPLICIT = set(dir(builtins)) | {"__file__", "__conditional_annotations__"}


def unbound_names(path: Path) -> set[str]:
    """Names that ``path`` may read as globals without binding them.

    A syntactic heuristic over the symbol table, not name resolution at run
    time. It catches the common case of a missing import. Known false
    positives: names that come from ``from x import *``. Known false
    negatives: a name bound only on some paths (a conditional import, an
    assignment in an unused function) and names served by a module
    ``__getattr__``.

    Args:
        path: A Python source file.

    Returns:
        Names read at module level, or as globals in any nested scope, that
        the module neither assigns nor imports anywhere and that are not
        builtins.
    """
    top = symtable.symtable(path.read_text(), str(path), "exec")
    bound = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported()}
    found: set[str] = set()
    tables = [top]
    while tables:
        table = tables.pop()
        tables.extend(table.get_children())
        for symbol in table.get_symbols():
            name = symbol.get_name()
            if (
                symbol.is_referenced()
                and (table is top or symbol.is_global())
                and not (symbol.is_assigned() or symbol.is_imported())
                and name not in bound
                and name not in _IMPLICIT
            ):
                found.add(name)
    return found


class OperatorMountTests(unittest.TestCase):
    """Mount options come only from the operator file and need proto=rdma."""

    def write(self, value: object) -> Path:
        ready = Path(self.tmp.name)
        (ready / "operator.json").write_text(json.dumps(value))
        return ready

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_returns_the_operator_options_verbatim(self) -> None:
        options = "rw,vers=4.2,proto=rdma,port=20049,fg"
        self.assertEqual(mount_options(self.write({"mount_options": options})), options)

    def test_refuses_missing_file_key_or_bad_options(self) -> None:
        with self.assertRaises(OperatorMountError):
            mount_options(Path(self.tmp.name))
        for value in (
            {},
            {"mount_options": 1},
            {"mount_options": "rw,vers=4.2,proto=tcp"},
            {"mount_options": "rw,,proto=rdma"},
            {"mount_options": "rw, proto=rdma"},
            [],
        ):
            with self.subTest(value=value):
                with self.assertRaises(OperatorMountError):
                    mount_options(self.write(value))


class HostProgramTests(unittest.TestCase):
    """Every host program imports with only public code on the path."""

    def test_every_host_program_imports(self) -> None:
        self.assertGreaterEqual(len(HOST_MODULES), 20)
        code = "import importlib, sys\nfor m in sys.argv[1:]: importlib.import_module(m)\n"
        done = subprocess.run(
            [sys.executable, "-c", code, *HOST_MODULES],
            cwd=ROOT,
            env={
                **os.environ,
                "PYTHONPATH": os.pathsep.join([str(HOST), str(SESSION), str(ROOT)]),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])

    def test_mount_options_and_offload_cleanup_are_not_built_in(self) -> None:
        for path in sorted(HOST.glob("*.py")):
            text = path.read_text()
            with self.subTest(file=path.name):
                self.assertNotIn("proto=rdma,port=", text)
                self.assertNotIn("wakeup_reference", text)
                self.assertNotIn("offload_cleanup_reference", text)
        for name in ("g123_live_wrapper.py", "g4_live_wrapper.py", "g5_live_wrapper.py"):
            with self.subTest(wrapper=name):
                self.assertIn("mount_options(", (HOST / name).read_text())

    def test_no_family_program_reads_an_unbound_name(self) -> None:
        paths = sorted((ROOT / "scripts/nfs_family").rglob("*.py"))
        self.assertGreaterEqual(len(paths), 30)
        for path in paths:
            with self.subTest(file=path.relative_to(ROOT).as_posix()):
                self.assertEqual(unbound_names(path), set())

    def test_unbound_name_check_finds_a_missing_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.py"
            path.write_text(
                "from os import sep\n"
                "def f(x):\n"
                "    y = sep\n"
                "    return mount_options(x), y, len(x)\n"
            )
            self.assertEqual(unbound_names(path), {"mount_options"})

    def test_g4_prepare_requires_installed_offload_cleanup(self) -> None:
        text = (HOST / "g4q_prepare.py").read_text()
        self.assertIn('launch.get("offload_cleanup") != "installed"', text)


if __name__ == "__main__":
    unittest.main()

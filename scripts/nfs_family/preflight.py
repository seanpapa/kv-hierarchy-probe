# SPDX-License-Identifier: Apache-2.0
"""Preflight of the operator's vLLM/LMCache stack before a family run.

The Gate drivers replace LMCache backend class methods (the direct-read
recorder wraps ``LocalDiskBackend.read_file`` and ``write_file``) and drive
the vLLM engine through its class methods. An installed stack whose versions
or API shapes differ would break the run in a way that is hard to see, so the
coordinator refuses it before preparing or running anything:

1. In the operator's interpreter, the installed versions of ``vllm``,
   ``lmcache`` and ``torch`` are read from package metadata and their source
   directories located, without importing them.
2. The versions must equal the family contract's ``runtime_packages``
   (vLLM 0.33.0, LMCache 0.5.7.post1, torch 2.14.0).
3. ``host/inspect_stack.py`` reads the installed sources as text and checks
   every class, method call shape and attribute the drivers use, including
   ``read_file``/``write_file``. Its fixed allocator path is not where the
   pinned LMCache keeps ``MixedMemoryAllocator``; when that file is absent,
   the allocator is found through the CPU backend's import instead. Any
   remaining issue refuses.

A passing preflight does not show that the stack works: imports, decorators,
native code and live behaviour are only exercised by the run itself.
"""

# Standard
from pathlib import Path, PurePosixPath
from typing import Any, Callable
import ast
import importlib.util
import json
import os
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
#: Packages whose versions the family contract pins.
PINNED = ("lmcache", "torch", "vllm")
#: Allocator class whose ``buffer`` the tiny session reads.
ALLOCATOR = "MixedMemoryAllocator"
#: Runs in the operator's interpreter; reads metadata, imports nothing it names.
_PROBE = """
import importlib.metadata, importlib.util, json, pathlib
out = {"versions": {}, "roots": {}}
for name in ("lmcache", "torch", "vllm"):
    try:
        out["versions"][name] = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        out["versions"][name] = None
for name in ("lmcache", "vllm"):
    spec = importlib.util.find_spec(name)
    locations = list(spec.submodule_search_locations or []) if spec else []
    out["roots"][name] = str(pathlib.Path(locations[0])) if len(locations) == 1 else None
print(json.dumps(out))
"""


class PreflightError(ValueError):
    """The installed stack differs from the pinned family stack."""


def installed_stack(python: str) -> dict[str, Any]:
    """Read installed versions and package directories in ``python``.

    Args:
        python: The operator's interpreter.

    Returns:
        ``versions`` (name to version or None) and ``roots`` (``lmcache`` and
        ``vllm`` to their package directory, or None when not found or not a
        single directory).

    Raises:
        PreflightError: The interpreter cannot run or prints no record.
    """
    env = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")
    }
    try:
        done = subprocess.run(
            [python, "-s", "-c", _PROBE],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError("operator interpreter did not run: " + str(exc)) from exc
    lines = done.stdout.strip().splitlines()
    if done.returncode != 0 or not lines:
        raise PreflightError("operator interpreter could not read package metadata")
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise PreflightError("operator interpreter printed no stack record") from exc


def _inspect_stack_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "kvprobe_family_inspect_stack", HERE / "host/inspect_stack.py"
    )
    if spec is None or spec.loader is None:
        raise PreflightError("inspect_stack.py is missing from this checkout")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_sources(roots: dict[str, Any], namespace: str) -> dict[str, Any]:
    """Run ``inspect_stack`` on the installed ``lmcache`` and ``vllm`` sources.

    Args:
        roots: ``lmcache`` and ``vllm`` package directories.
        namespace: LMCache namespace the drivers use (``inprocess.v1``).

    Returns:
        The ``inspect_stack`` record.

    Raises:
        PreflightError: A package directory is unknown.
    """
    if not all(isinstance(roots.get(n), str) for n in ("lmcache", "vllm")):
        raise PreflightError("lmcache or vllm source directory not found")
    module = _inspect_stack_module()
    with tempfile.TemporaryDirectory() as name:
        site = Path(name)
        for package in ("lmcache", "vllm"):
            (site / package).symlink_to(roots[package], target_is_directory=True)
        record = module.inspect_stack(site, namespace)
        checks = [
            allocator_check(site, namespace, row, module.inspect_class)
            if row["class"] == ALLOCATOR
            else row
            for row in record["checks"]
        ]
    record["checks"] = checks
    record["status"] = (
        "source_declarations_match"
        if all(not row["issues"] for row in checks)
        else "source_review_required"
    )
    return record


def _allocator_module(site: Path, backend: Path) -> str | None:
    tree = ast.parse(backend.read_bytes(), filename=backend.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
            alias.name == ALLOCATOR for alias in node.names
        ):
            if node.level:
                package = list(PurePosixPath(backend.relative_to(site)).parent.parts)
                base = package[: len(package) - node.level + 1]
                return ".".join(base + ([node.module] if node.module else []))
            return node.module
    return None


def allocator_check(
    site: Path,
    namespace: str,
    row: dict[str, Any],
    inspect_class: Callable[[Path, str], dict[str, Any]],
) -> dict[str, Any]:
    """Locate ``MixedMemoryAllocator`` through the CPU backend's import.

    ``inspect_stack`` looks for the allocator at one fixed path
    (``<namespace>/memory_management.py``). In the pinned LMCache it lives in
    ``lmcache/v1/memory_allocators/``, which the CPU backend imports. Only
    when the fixed file is absent, this follows that import and checks the
    same class and the ``buffer`` attribute the session reads there.

    Args:
        site: Directory holding the ``lmcache`` package.
        namespace: LMCache namespace (``inprocess.v1``).
        row: The ``inspect_stack`` allocator row.
        inspect_class: ``inspect_stack.inspect_class``.

    Returns:
        ``row`` unchanged when it has no issue or another issue than the
        missing fixed file; otherwise a row for the imported module with
        ``resolved_from: local_cpu_backend_import`` and its own issues.
    """
    if not row["issues"] or not all(
        issue.startswith("FileNotFoundError") for issue in row["issues"]
    ):
        return row
    prefix = "lmcache/" + namespace.replace(".", "/") + "/"
    backend = site / prefix / "storage_backend/local_cpu_backend.py"
    resolved: dict[str, Any] = {
        "class": ALLOCATOR,
        "resolved_from": "local_cpu_backend_import",
        "issues": [],
    }
    try:
        dotted = _allocator_module(site, backend)
        if dotted is None or not dotted.startswith("lmcache."):
            resolved["path"] = None
            resolved["issues"].append("allocator_import_not_observed")
            return resolved
        relative = dotted.replace(".", "/") + ".py"
        resolved["path"] = relative
        observed = inspect_class(site / relative, ALLOCATOR)
    except (OSError, ValueError, SyntaxError) as exc:
        resolved.setdefault("path", None)
        resolved["issues"].append(type(exc).__name__)
        return resolved
    resolved["observation"] = observed
    if observed["status"] != "source_observed":
        resolved["issues"].append("class_not_observed")
    elif "buffer" not in observed["attributes"]:
        resolved["issues"].append("attribute_not_observed:buffer")
    return resolved


def preflight(
    python: str, runtime_packages: dict[str, str], namespace: str
) -> dict[str, Any]:
    """Refuse an installed stack that differs from the family's.

    Args:
        python: The operator's interpreter.
        runtime_packages: The contract's pinned versions (name to version).
        namespace: LMCache namespace the drivers use.

    Returns:
        ``status: "passed"``, the installed ``versions`` and the
        ``inspect_stack`` record (its ``limitations`` stay true).

    Raises:
        PreflightError: A version differs or is missing, or any source check
            has an issue.
    """
    stack = installed_stack(python)
    versions = stack.get("versions") or {}
    wrong = sorted(
        name
        + " "
        + str(versions.get(name))
        + " (family pins "
        + str(runtime_packages.get(name))
        + ")"
        for name in PINNED
        if versions.get(name) != runtime_packages.get(name)
    )
    if wrong:
        raise PreflightError("installed stack differs: " + "; ".join(wrong))
    sources = check_sources(stack.get("roots") or {}, namespace)
    if sources["status"] != "source_declarations_match":
        issues = sorted(
            row["class"] + ": " + issue
            for row in sources["checks"]
            for issue in row["issues"]
        )
        raise PreflightError("installed API shapes differ: " + "; ".join(issues))
    return {
        "nfs_family_preflight_version": "0.1.0-experimental",
        "status": "passed",
        "versions": {name: versions[name] for name in PINNED},
        "namespace": namespace,
        "source_checks": sources,
    }

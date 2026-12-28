# SPDX-License-Identifier: Apache-2.0
"""Read-only AST inspection of the tiny producer's installed API assumptions."""

# Standard
import argparse
import ast
from hashlib import sha256
import inspect
import json
from pathlib import Path
from typing import Any


def inspect_class(path: Path, class_name: str) -> dict[str, Any]:
    """Observe class methods/attributes from text, without importing that file.

    Args:
        path: Installed Python source file.
        class_name: Exact class whose public interfaces the producer uses.

    Returns:
        Source hash and declared methods/attributes, including local-file bases.
        Dynamic/external inheritance stays unresolved rather than assumed absent.

    Raises:
        OSError: Source cannot be read.
        ValueError: Malformed Python source or class graph.
    """
    data = path.read_bytes()
    tree = ast.parse(data, filename=str(path))
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    if class_name not in classes:
        return {
            "status": "class_not_observed",
            "source_sha256": sha256(data).hexdigest(),
        }
    methods: dict[str, Any] = {}
    attributes: set[str] = set()
    unresolved: set[str] = set()

    def visit(name: str, seen: set[str]) -> None:
        if name in seen:
            raise ValueError("cyclic source inheritance")
        node = classes[name]
        for base in reversed(node.bases):
            if isinstance(base, ast.Name) and base.id in classes:
                visit(base.id, seen | {name})
            elif isinstance(base, ast.Name) and base.id == "object":
                continue
            else:
                unresolved.add(ast.unparse(base))
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = item.args
            positional = list(args.posonlyargs) + list(args.args)
            first = positional[0].arg if positional else None
            is_static = any(
                isinstance(d, ast.Name) and d.id == "staticmethod"
                for d in item.decorator_list
            )
            skip = 0 if is_static else 1
            required_count = len(positional) - len(args.defaults)
            parameters = [
                {
                    "name": argument.arg,
                    "kind": "POSITIONAL_ONLY"
                    if index < len(args.posonlyargs)
                    else "POSITIONAL_OR_KEYWORD",
                    "required": index < required_count,
                }
                for index, argument in enumerate(positional)
                if index >= skip
            ]
            if args.vararg is not None:
                parameters.append(
                    {
                        "name": args.vararg.arg,
                        "kind": "VAR_POSITIONAL",
                        "required": False,
                    }
                )
            parameters += [
                {
                    "name": argument.arg,
                    "kind": "KEYWORD_ONLY",
                    "required": default is None,
                }
                for argument, default in zip(
                    args.kwonlyargs, args.kw_defaults, strict=True
                )
            ]
            if args.kwarg is not None:
                parameters.append(
                    {"name": args.kwarg.arg, "kind": "VAR_KEYWORD", "required": False}
                )
            methods[item.name] = {
                "parameters": parameters,
                "decorators": [ast.unparse(item) for item in item.decorator_list],
                "async": isinstance(item, ast.AsyncFunctionDef),
            }
            for assignment in ast.walk(item):
                targets = []
                if isinstance(assignment, ast.Assign):
                    targets = assignment.targets
                elif isinstance(assignment, ast.AnnAssign):
                    targets = [assignment.target]
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == first
                    ):
                        attributes.add(target.attr)

    visit(class_name, set())
    return {
        "status": "source_observed",
        "source_sha256": sha256(data).hexdigest(),
        "methods": methods,
        "attributes": sorted(attributes),
        "unresolved_bases": sorted(unresolved),
    }


def accepts_call(method: dict[str, Any], positional: int, keywords: set[str]) -> bool:
    """Check a declared call shape only; decorators/runtime semantics stay unknown."""
    if method["async"]:
        return False
    parameters = []
    for item in method["parameters"]:
        kind = getattr(inspect.Parameter, item["kind"])
        default = inspect.Parameter.empty if item["required"] else None
        if kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            default = inspect.Parameter.empty
        parameters.append(inspect.Parameter(item["name"], kind=kind, default=default))
    try:
        inspect.Signature(parameters).bind(
            *([None] * positional), **{name: None for name in keywords}
        )
    except TypeError:
        return False
    return True


def inspect_stack(package_root: Path, namespace: str) -> dict[str, Any]:
    """Audit source declarations used by the prototype without touching devices.

    Args:
        package_root: Parent directory containing lmcache/ and vllm/ packages.
        namespace: Explicit installed LMCache namespace: inprocess.v1 or v1.

    Returns:
        Source-only observations and blockers. Even all matches do not establish
        imports, decorators, allocator behavior, live runtime or capture readiness.

    Raises:
        ValueError: Unsupported namespace.
    """
    if namespace not in {"inprocess.v1", "v1"}:
        raise ValueError("unsupported explicit LMCache namespace")
    prefix = "lmcache/" + namespace.replace(".", "/") + "/"
    specifications = [
        (
            prefix + "cache_engine.py",
            "LMCacheEngineBuilder",
            {"get": (1, set())},
            set(),
        ),
        (
            prefix + "storage_backend/local_cpu_backend.py",
            "LocalCPUBackend",
            {
                "get_memory_allocator": (0, set()),
                "get_keys": (0, set()),
                "clear": (0, set()),
            },
            set(),
        ),
        (
            prefix + "storage_backend/storage_manager.py",
            "StorageManager",
            {"get_active_storage_backends": (0, set())},
            set(),
        ),
        (
            prefix + "storage_backend/local_disk_backend.py",
            "LocalDiskBackend",
            {
                "read_file": (3, set()),
                "write_file": (2, set()),
                "submit_put_task": (2, {"on_complete_callback"}),
            },
            set(),
        ),
        (prefix + "memory_management.py", "MixedMemoryAllocator", {}, {"buffer"}),
        (
            "vllm/v1/engine/llm_engine.py",
            "LLMEngine",
            {
                "add_request": (3, set()),
                "step": (0, set()),
                "has_unfinished_requests": (0, set()),
                "abort_request": (1, {"internal"}),
            },
            set(),
        ),
    ]
    for name in ("VLLMPagedMemGPUConnectorV2", "VLLMPagedMemGPUConnectorV3"):
        specifications.append(
            (
                prefix + "gpu_connector/gpu_connectors.py",
                name,
                {"batched_from_gpu": (3, set()), "batched_to_gpu": (3, set())},
                set(),
            )
        )
    checks = []
    for relative, name, calls, attributes in specifications:
        row: dict[str, Any] = {"path": relative, "class": name, "issues": []}
        try:
            observed = inspect_class(package_root / relative, name)
            row["observation"] = observed
            if observed["status"] != "source_observed":
                row["issues"].append("class_not_observed")
            else:
                for method_name, (positional, keywords) in calls.items():
                    method = observed["methods"].get(method_name)
                    if method is None:
                        row["issues"].append("method_not_observed:" + method_name)
                    elif not accepts_call(method, positional, keywords):
                        row["issues"].append("call_shape_mismatch:" + method_name)
                for attribute in attributes - set(observed["attributes"]):
                    row["issues"].append("attribute_not_observed:" + attribute)
        except (OSError, ValueError, SyntaxError) as exc:
            row["issues"].append(type(exc).__name__ + ": " + str(exc))
        checks.append(row)
    return {
        "status": "source_declarations_match"
        if all(not r["issues"] for r in checks)
        else "source_review_required",
        "checks": checks,
        "package_imported": False,
        "workload_started": False,
        "capture_readiness": "not_assessed",
        "serving_verification": "not_assessed",
        "limitations": [
            "AST declarations do not verify decorators, imports or loaded versions.",
            "External/dynamic inheritance and native code require separate review.",
            "Allocator and process recovery acceptance remain untested.",
            "NFS path and GPU-copy acceptance remain untested.",
        ],
    }


def main() -> int:
    """Print source observations to stdout; write or import no inspected package."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", type=Path, required=True)
    parser.add_argument("--namespace", choices=["inprocess.v1", "v1"], required=True)
    args = parser.parse_args()
    result = inspect_stack(args.package_root, args.namespace)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "source_declarations_match" else 1


if __name__ == "__main__":
    raise SystemExit(main())

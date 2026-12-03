# SPDX-License-Identifier: Apache-2.0
"""Explicit retained NFS admission observations; no implicit legacy upgrade."""

# Standard
import ast
import copy
import json
import math
import re
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable

# Local
from .first_output_timing import validate_first_output
from .nfs_admission_plan import validate_admission_plan
from .nfs_bundle import read_artifact
from .nfs_client_process import replay_client_process
from .nfs_observation import BYTE_FIELDS, RPC_FIELDS, parse_mountinfo
from .nfs_qualification import contained, read_json
from .nfs_timing import build_nfs_timing_document, validate_timing_arm
from .nfs_write_observation import WRITE_RPC_FIELDS, parse_write_mountstats


class NfsAdmissionError(ValueError):
    """Malformed, contradictory or unsupported admission input."""


_METHODS = {
    "contains": "454af618f5da92c1a65df5ef0f4bb3f1dbc02d86b0e49a74acd9b3e033eab77e",
    "submit_put_task": (
        "5f0f533008d610ffa5f47eccef1de2c7b850f3360241092f6886994252ae39a6"
    ),
    "batched_submit_put_task": (
        "8ccad4c9c74af35151d6927698fb2594a84b4663eea45cee0e44c9fa45322f46"
    ),
    "async_save_bytes_to_disk": (
        "83a2d61840e58fae454c17dd07374e2c44dfe178218a4e709e6b6ee489035c5a"
    ),
}


# The supported store layout is the tiny reference only
# (docs/NFS-ADMISSION-EXPERIMENTAL.md): one serial TP=1 entry whose single
# 32-token chunk is stored and reused through direct I/O. Widening that scope
# means revisiting every constant below together.

#: Bytes of the reference entry's one KV chunk: remote payload, file, write
#: buffer and both physical store copies.
_REFERENCE_CHUNK_BYTES = 8192

#: Store prompt S: the 32 cacheable reference tokens plus a distinct final token.
_REFERENCE_STORE_INPUT: dict[str, list[int]] = {
    "prompt_token_ids": [*range(10, 42), 51]
}

#: Block size of the cache-off store recompute runtime.
_REFERENCE_BLOCK_SIZE = 16

#: Retained physical store copies (GPU, then CPU) of tokens 0-32, first save.
_REFERENCE_STORE_COPIES: tuple[str, str] = (
    "proof/store_gpu-0-32-call1.bin",
    "proof/store_cpu-0-32-call1.bin",
)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(value: Any) -> str:
    return sha256(_canonical(value)).hexdigest()


def _exact(value: Any, fields: set[str], label: str) -> None:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsAdmissionError("unexpected or missing " + label + " fields")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise NfsAdmissionError("duplicate original JSON key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise NfsAdmissionError("nonfinite original JSON value: " + value)


def _decode(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)
    except (ValueError, UnicodeError) as exc:
        raise NfsAdmissionError("unreadable original JSON") from exc


def _integer(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise NfsAdmissionError(label + " must be a nonnegative integer")
    return value


def _bounds(value: Any) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2:
        raise NfsAdmissionError("invalid interval")
    a, b = (_integer(x, "timestamp") for x in value)
    if a >= b:
        raise NfsAdmissionError("unordered interval")
    return a, b


def _ast_identity(node: Any) -> Any:
    if isinstance(node, ast.AST):
        return [
            type(node).__name__,
            {
                key: _ast_identity(value)
                for key, value in ast.iter_fields(node)
                if key not in {"type_params", "type_comment", "type_ignores", "kind"}
            },
        ]
    if isinstance(node, list):
        return [_ast_identity(value) for value in node]
    return node


def recognized_store_completion(source: str) -> bool:
    """Recognize the reviewed backend's completion sequence without execution.

    Args:
        source: Retained loaded LocalDiskBackend Python source text.

    Returns:
        True only for the reviewed contains/submit/batched-submit/save method
        bodies. Formatting/docstrings/annotations do not affect recognition;
        executable body changes or unknown decorators stay unqualified. The
        exact reviewed NVTX plus zero-argument torch.inference_mode() sequence
        is accepted only on async_save_bytes_to_disk.
    """
    try:
        tree = ast.parse(source)
    except (ValueError, SyntaxError, TypeError):
        return False
    classes = [
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "LocalDiskBackend"
    ]
    if len(classes) != 1:
        return False
    found = {}
    for node in classes[0].body:
        if (
            not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            or node.name not in _METHODS
        ):
            continue
        decorators = [
            ast.dump(d, include_attributes=False) for d in node.decorator_list
        ]
        reviewed_save_decorators = [
            ast.dump(ast.Name(id="_lmcache_nvtx_annotate", ctx=ast.Load())),
            ast.dump(ast.parse("torch.inference_mode()", mode="eval").body),
        ]
        legacy_annotation_shape = all(
            isinstance(d, ast.Name) and d.id == "_lmcache_nvtx_annotate"
            for d in node.decorator_list
        )
        reviewed_inference_shape = (
            node.name == "async_save_bytes_to_disk"
            and decorators == reviewed_save_decorators
        )
        if node.name in found or not (
            legacy_annotation_shape or reviewed_inference_shape
        ):
            return False
        node.decorator_list = []
        if (
            node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        ):
            node.body.pop(0)
        for child in ast.walk(node):
            if isinstance(child, ast.arg):
                child.annotation = None
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                child.returns = None
        found[node.name] = _digest(_ast_identity(node))
    return found == _METHODS


def admission_economics(
    attempts: list[dict[str, Any]], expected_reuses: float
) -> dict[str, Any]:
    """Compute all-attempt arithmetic after the caller qualifies each outcome.

    Args:
        attempts: Every planned attempt, with store_ns, recompute_store_ns,
            reuse_ns, recompute_reuse_ns and outcome. Positive saving is credited
            only to target_tier; qualified non-target outcomes retain slowdown.
            Unattributed or unavailable timings withhold all numerical results.
        expected_reuses: Finite nonnegative ex-ante workload input.

    Returns:
        Arithmetic and ECONOMICAL/NOT_ECONOMICAL/INDETERMINATE finding. This
        function does not qualify evidence or grant a gate/performance claim.
        A zero/nonpositive saving has no finite repayment, serialized as null.

    Raises:
        NfsAdmissionError: Malformed outcomes/times or nonfinite calculation.
    """
    try:
        valid = (
            type(expected_reuses) in {int, float}
            and math.isfinite(expected_reuses)
            and expected_reuses >= 0
        )
    except OverflowError:
        valid = False
    if not valid or not isinstance(attempts, list) or not attempts:
        raise NfsAdmissionError("requires all attempts and finite expected reuses")
    costs, savings, unknown = [], [], False
    for row in attempts:
        _exact(
            row,
            {
                "store_ns",
                "recompute_store_ns",
                "reuse_ns",
                "recompute_reuse_ns",
                "outcome",
            },
            "economic attempt",
        )
        if not isinstance(row["outcome"], str) or row["outcome"] not in {
            "target_tier",
            "fallback",
            "store_unattributed",
            "unattributed",
        }:
            raise NfsAdmissionError("unsupported economic outcome")
        for key in ("store_ns", "recompute_store_ns", "reuse_ns", "recompute_reuse_ns"):
            if row[key] is not None:
                _integer(row[key], key)
        if row["outcome"] == "unattributed" or any(
            row[k] is None for k in row if k != "outcome"
        ):
            unknown = True
            continue
        costs.append(max(0, row["store_ns"] - row["recompute_store_ns"]))
        saving = row["recompute_reuse_ns"] - row["reuse_ns"]
        savings.append(saving if row["outcome"] == "target_tier" else min(0, saving))
    result = {
        "finding": "INDETERMINATE",
        "mean_admission_s": None,
        "mean_saving_s": None,
        "reuses_to_repay": None,
    }
    if unknown:
        return result
    total_cost, total_saving = sum(costs), sum(savings)
    repay = Fraction(total_cost, total_saving) if total_saving > 0 else None
    try:
        result.update(
            {
                "mean_admission_s": float(Fraction(total_cost, len(attempts) * 10**9)),
                "mean_saving_s": float(Fraction(total_saving, len(attempts) * 10**9)),
                "reuses_to_repay": None if repay is None else float(repay),
                "finding": "ECONOMICAL"
                if repay is not None and Fraction(str(expected_reuses)) >= repay
                else "NOT_ECONOMICAL",
            }
        )
    except (OverflowError, ValueError) as exc:
        raise NfsAdmissionError("economic calculation exceeds finite range") from exc
    if any(
        value is not None and not math.isfinite(value)
        for key, value in result.items()
        if key != "finding"
    ):
        raise NfsAdmissionError("economic calculation exceeds finite range")
    return result


def _descriptor(data: bytes, name: str) -> dict[str, Any]:
    text = None
    if name.endswith((".json", ".txt", ".source", ".stat.bin")) or Path(name).name in {
        "input.bin",
        "output.bin",
    }:
        text = data.decode("utf-8")
    return {"sha256": sha256(data).hexdigest(), "bytes": len(data), "text": text}


def _sealed_client(arm: Path) -> dict[str, dict[str, Any]]:
    client = arm / "client"
    manifest_name = (
        "workload-manifest.json"
        if (client / "workload-manifest.json").exists()
        else "client-manifest.json"
    )
    manifest = read_json(client, manifest_name)
    _exact(manifest, {"nfs_client_version", "kind", "artifacts"}, "client seal")
    expected = (
        ("0.2.0-experimental", "tiny_reference_workload")
        if manifest_name.startswith("workload")
        else ("0.1.0-experimental", "tiny_reference_client")
    )
    if (manifest["nfs_client_version"], manifest["kind"]) != expected or not isinstance(
        manifest["artifacts"], list
    ):
        raise NfsAdmissionError("unsupported client seal")
    parent = (
        replay_client_process(arm) if (arm / "process-manifest.json").exists() else None
    )
    if parent is not None and parent["artifact_seal"] != "sealed":
        raise NfsAdmissionError("parent artifact seal unavailable")
    result = {}
    for ref in manifest["artifacts"]:
        _exact(ref, {"path", "sha256"}, "artifact reference")
        name = ref["path"]
        contained(client, name)
        path = client / name
        if any(
            part.is_symlink()
            for part in (path, *path.parents)
            if part.is_relative_to(client)
        ):
            raise NfsAdmissionError("admission artifact aliases are refused")
        if name in result:
            raise NfsAdmissionError("duplicate client artifact")
        data = read_artifact(client, ref)
        if parent is not None and parent["artifacts"].get("client/" + name) != data:
            raise NfsAdmissionError("workload differs from parent seal")
        result[name] = _descriptor(data, name)
    if parent is not None:
        frozen = read_json(client, "frozen.json")
        if frozen["pid"] != parent["child_pid"] or parent["clock_domain"] != {
            k: frozen[k] for k in ("boot_id", "time_namespace")
        }:
            raise NfsAdmissionError("parent PID or clock-domain binding mismatch")
    # Late/new events cannot be omitted merely because the workload seal predates them.
    for pattern in ("io/submission-*.json", "io/completion-*.json", "io/*-call.json"):
        if any(
            p.relative_to(client).as_posix() not in result for p in client.glob(pattern)
        ):
            raise NfsAdmissionError("unsealed admission event")
    return result


def build_nfs_admission_document(
    run_dir: Path, configuration: dict[str, Any], run_id: str
) -> dict[str, Any]:
    """Normalize a retained tiny admission campaign without executing originals.

    Args:
        run_dir: Extracted campaign with plan.json, admission-plan.json and
            pairs/<id>/{store-baseline,baseline,candidate}/client originals.
        configuration: Exact first candidate's captured 0.4.0 G1 configuration.
        run_id: Nonempty output identity.

    Returns:
        Explicit admission envelope with every planned entry retained. Binary
        KV data stays external: normalized descriptors carry byte lengths and
        original digests; selected metadata/source texts remain hash-bound.

    Raises:
        NfsAdmissionError: Contradictory schedule, aliases, unsealed originals
            or input that cannot be reconciled. Malformed inputs are refused.
        OSError: Root/plan or required input is inaccessible.
        ValueError: Existing G1/G2 originals cannot be normalized.
    """
    root = run_dir.resolve(strict=True)
    plan = validate_admission_plan(read_json(root, "admission-plan.json"))
    if read_json(root, "plan.json") != plan["timing_plan"]:
        raise NfsAdmissionError("admission and reuse plans differ")
    reuse = build_nfs_timing_document(root, configuration, run_id + ":reuse")
    attempts = []
    for row in reuse["pairs"]:
        entry_id = row["pair_id"]
        pair = root / "pairs" / entry_id
        try:
            if row["status"] != "complete":
                raise FileNotFoundError("reuse originals incomplete")
            for relative in ("store-baseline", "store-baseline/client"):
                if (pair / relative).is_symlink():
                    raise NfsAdmissionError("admission arm aliases are refused")
            store = _sealed_client(pair / "store-baseline")
            candidate = _sealed_client(pair / "candidate")
            copied = pair / "candidate/client/store-baseline"
            for name, ref in store.items():
                if (
                    sha256(contained(copied, name).read_bytes()).hexdigest()
                    != ref["sha256"]
                ):
                    raise NfsAdmissionError(
                        "store baseline copy differs from separate arm"
                    )
            scope = {
                name: _descriptor(contained(pair, name).read_bytes(), name)
                for name in (
                    "scope-before.json",
                    "scope-after.json",
                    "outer-mount-namespace.txt",
                )
            }
            attempts.append(
                {
                    "entry_id": entry_id,
                    "status": "complete",
                    "originals": {
                        "store_baseline": store,
                        "candidate": candidate,
                        "scope": scope,
                    },
                }
            )
        except FileNotFoundError:
            attempts.append(
                {
                    "entry_id": entry_id,
                    "status": "incomplete",
                    "reason": "required_admission_original_unavailable",
                }
            )
    document = {
        "schema_version": "0.6.0",
        "run_id": run_id,
        "plan": plan,
        "plan_sha256": _digest(plan),
        "reuse_evidence": reuse,
        "attempts": attempts,
    }
    from .report import assess_evidence

    assess_evidence(document)
    return document


def _files(value: Any, hashes: set[str]) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or not value:
        raise NfsAdmissionError("original inventory must be a nonempty object")
    for name, ref in value.items():
        if (
            not isinstance(name, str)
            or not name
            or "\\" in name
            or Path(name).is_absolute()
            or any(p in {"", ".", ".."} for p in name.split("/"))
        ):
            raise NfsAdmissionError("noncanonical original name")
        _exact(ref, {"bytes", "sha256", "text"}, "original descriptor")
        _integer(ref["bytes"], "original bytes")
        if (
            not isinstance(ref["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])
            or ref["sha256"] not in hashes
        ):
            raise NfsAdmissionError("admission original absent from G1 provenance")
        if ref["text"] is not None:
            if not isinstance(ref["text"], str):
                raise NfsAdmissionError("original text must be text or null")
            data = ref["text"].encode()
            if len(data) != ref["bytes"] or sha256(data).hexdigest() != ref["sha256"]:
                raise NfsAdmissionError("original content/hash mismatch")
    return value


def _original(files: dict[str, Any], name: str) -> dict[str, Any]:
    """Return one original descriptor; an absent name is unavailable evidence."""
    if name not in files:
        raise FileNotFoundError(name)
    return files[name]


def _text(files: dict[str, Any], name: str) -> str:
    if name not in files:
        raise FileNotFoundError(name)
    value = files[name]["text"]
    if not isinstance(value, str):
        raise NfsAdmissionError("required text original unavailable: " + name)
    return value


def _json(files: dict[str, Any], name: str) -> dict[str, Any]:
    value = _decode(_text(files, name))
    if not isinstance(value, dict):
        raise NfsAdmissionError("required original must be an object: " + name)
    return value


def _ref(files: dict[str, Any], ref: Any, prefix: str = "") -> dict[str, Any]:
    _exact(ref, {"path", "sha256"}, "original reference")
    name = prefix + ref["path"]
    if name not in files:
        raise FileNotFoundError(name)
    if files[name]["sha256"] != ref["sha256"]:
        raise NfsAdmissionError("nested original reference/hash mismatch")
    return _json(files, name)


def _process(files: dict[str, Any]) -> tuple[int, int]:
    identities = []
    for name in ("before.stat.bin", "after-request.stat.bin"):
        text = _text(files, name)
        try:
            start, end = text.index("("), text.rindex(")")
            identity = int(text[:start]), int(text[end + 1 :].split()[19])
        except (ValueError, IndexError) as exc:
            raise NfsAdmissionError("malformed process identity") from exc
        if any(x <= 0 for x in identity):
            raise NfsAdmissionError("invalid process identity")
        identities.append(identity)
    if identities[0] != identities[1]:
        raise NfsAdmissionError("process lifetime changed")
    return identities[0]


def _baseline(files: dict[str, Any], timing_plan: dict[str, Any]) -> dict[str, Any]:
    frozen = _json(files, "frozen.json")
    profile = {
        k: frozen[k]
        for k in (
            "model_files",
            "requested_engine",
            "runtime",
            "sampling",
            "source_sha256",
            "copy_source_sha256",
        )
    }
    profile.update(stack=_json(files, "stack.json"), device=_json(files, "device.json"))
    return {
        "profile": profile,
        "clock_domain": {k: frozen[k] for k in ("boot_id", "time_namespace")},
        "helper_sha256": _original(files, "first_output_timing.py.source")["sha256"],
        "timing": _json(files, "first-output-timing.json"),
        "warmups": [
            _json(files, f"warmup-{i:04d}.json")
            for i in range(timing_plan["warmup"]["count"])
        ],
        "request": _json(files, "retrieve.json"),
        "original_sha256": {name: ref["sha256"] for name, ref in files.items()},
        "stack_health": {},
        "prime": None,
        "process_binding": {
            "pid": frozen["pid"],
            "before": _json(files, "pre-request.gpu.json"),
            "after": _json(files, "after-request.gpu.json"),
            "runtime": _json(files, "actual-runtime.json"),
        },
    }


def _inventory(
    files: dict[str, Any],
    label: str,
    pid: int,
    profile: dict[str, Any],
    cfg: dict[str, Any],
) -> tuple[int, int]:
    receipt = _json(files, label + ".inventory-window.json")
    if (
        receipt.get("clock") != "CLOCK_MONOTONIC"
        or receipt.get("phase") != label
        or receipt.get("gpu_original_sha256")
        != _original(files, label + ".gpu.json")["sha256"]
    ):
        raise NfsAdmissionError("inventory clock, label or original hash mismatch")
    rows = [
        line.split(",")
        for line in profile["device"]["stdout"].splitlines()
        if line.strip()
    ]
    selected = [
        r
        for r in rows
        if len(r) >= 3
        and r[0].strip() == str(cfg["runtime"]["gpu_index"])
        and r[2].strip() == cfg["runtime"]["device_id"]
    ]
    gpu = _json(files, label + ".gpu.json")
    if (
        len(selected) != 1
        or gpu.get("exit_code") != 0
        or not isinstance(gpu.get("stdout"), str)
    ):
        raise NfsAdmissionError("selected GPU inventory unavailable")
    active = [r.split(",") for r in gpu["stdout"].splitlines() if r.strip()]
    matches = [r for r in active if len(r) == 2 and r[0].strip() == str(pid)]
    if len(matches) != 1 or matches[0][1].strip() != selected[0][1].strip():
        raise NfsAdmissionError("measured process used another GPU")
    return _bounds(receipt.get("interval_ns"))


def _snapshot(files: dict[str, Any], reference: Any, prefix: str) -> dict[str, Any]:
    snap = _ref(files, reference, prefix)
    if "capture_error" in snap or "context_after" in snap:
        raise NfsAdmissionError("failed store snapshot cannot establish admission")
    # Mirror the raw snapshot contract: failure/unknown metadata is not success.
    # read_snapshot requires on-disk originals; this reader uses embedded text.
    _exact(
        snap,
        {
            "nfs_capture_version",
            "kind",
            "clock",
            "clock_domain",
            "mount_namespace",
            "capture_interval_ns",
            "mountpoint",
            "raw",
        },
        "store snapshot",
    )
    if (
        snap.get("nfs_capture_version") != "0.1.0-experimental"
        or snap.get("kind") != "nfs_snapshot"
        or snap.get("clock") != "CLOCK_MONOTONIC"
    ):
        raise NfsAdmissionError("unsupported store snapshot")
    _bounds(snap["capture_interval_ns"])
    raw = snap["raw"]
    _exact(raw, {"mountstats", "mountinfo"}, "store snapshot proc references")
    for name in ("mountstats", "mountinfo"):
        ref = raw[name]
        _exact(ref, {"path", "sha256"}, "store snapshot proc reference")
        target = prefix + ref["path"]
        if target not in files:
            raise FileNotFoundError(target)
        if files[target]["sha256"] != ref["sha256"]:
            raise NfsAdmissionError("proc original hash mismatch")
    counters = parse_write_mountstats(
        _text(files, prefix + raw["mountstats"]["path"]), snap["mountpoint"]
    )
    identity = parse_mountinfo(
        _text(files, prefix + raw["mountinfo"]["path"]), snap["mountpoint"]
    )
    if (
        identity["mount_source"] != counters.mount.export
        or identity["fstype"] != counters.mount.fstype
    ):
        raise NfsAdmissionError("store mountinfo/mountstats disagree")
    counts = dict(
        zip(
            BYTE_FIELDS + RPC_FIELDS + WRITE_RPC_FIELDS,
            counters.mount.byte_counts
            + counters.mount.read_rpc_counts
            + counters.write_rpc_counts,
            strict=True,
        )
    )
    return {
        **snap,
        "counts": counts,
        "identity": identity,
        "options": counters.mount.options,
        "age_s": counters.mount.age_s,
    }


def _window(files: dict[str, Any], reference: Any) -> dict[str, Any]:
    prefix = "admission-write/"
    raw = _ref(files, reference, prefix)
    _exact(
        raw,
        {
            "nfs_write_capture_version",
            "kind",
            "request_id",
            "before",
            "after",
            "operation_interval_ns",
            "callback_error",
            "serving_verification",
            "gate3",
        },
        "write window",
    )
    if (
        raw["nfs_write_capture_version"] != "0.1.0-experimental"
        or raw["kind"] != "nfs_write_window"
        or raw["serving_verification"] != "not_assessed"
        or raw["gate3"] != "not_assessed"
    ):
        raise NfsAdmissionError("unsupported raw WRITE window")
    if raw["callback_error"] is not None and (
        not isinstance(raw["callback_error"], str) or not raw["callback_error"]
    ):
        raise NfsAdmissionError("invalid callback-error original")
    before, after = (_snapshot(files, raw[k], prefix) for k in ("before", "after"))
    start, end = _bounds(raw["operation_interval_ns"])
    if (
        not before["capture_interval_ns"][1]
        <= start
        < end
        <= after["capture_interval_ns"][0]
    ):
        raise NfsAdmissionError("store window is outside its snapshots")
    return {
        "raw": raw,
        "before": before,
        "after": after,
        "bounds": (before["capture_interval_ns"][0], after["capture_interval_ns"][1]),
    }


def _delta(a: dict[str, Any], b: dict[str, Any]) -> dict[str, int] | None:
    if (
        any(
            a[k] != b[k]
            for k in (
                "clock_domain",
                "mount_namespace",
                "mountpoint",
                "identity",
                "options",
            )
        )
        or b["age_s"] < a["age_s"]
    ):
        return None
    result = {k: b["counts"][k] - a["counts"][k] for k in a["counts"]}
    return None if any(x < 0 for x in result.values()) else result


def _store_result(
    files: dict[str, Any],
    scope: dict[str, Any],
    reuse_row: dict[str, Any],
    plan: dict[str, Any],
    store_timing: dict[str, Any],
) -> tuple[str, str]:
    controls = _json(files, "store-controls.json")
    _exact(controls, {"quiet_before", "request", "quiet_after"}, "store controls")
    quiet_before, request, quiet_after = (
        _window(files, controls[k]) for k in ("quiet_before", "request", "quiet_after")
    )
    windows = [quiet_before, request, quiet_after]
    domain = plan["timing_plan"]["clock_domain"]
    manifest = _json(files, "serving/serving-manifest.json")
    g1_snap = _snapshot(files, manifest["phases"]["quiet_before"]["before"], "serving/")
    read_ref = g1_snap["raw"]["mountinfo"]
    read_name = "serving/" + read_ref["path"]
    if _original(files, read_name)["sha256"] != read_ref["sha256"]:
        raise NfsAdmissionError("reuse mountinfo reference mismatch")
    read_identity = parse_mountinfo(_text(files, read_name), g1_snap["mountpoint"])
    for label, window in zip(
        ("store-quiet-before", "store-1", "store-quiet-after"), windows, strict=True
    ):
        if window["raw"]["request_id"] != label:
            raise NfsAdmissionError("store control request ID mismatch")
        for snap in (window["before"], window["after"]):
            if (
                snap["clock_domain"] != domain
                or snap["mount_namespace"] != g1_snap["mount_namespace"]
                or snap["mountpoint"] != g1_snap["mountpoint"]
                or snap["identity"] != read_identity
                or "nosharecache" not in snap["options"]
            ):
                return "INVALID", "store_scope_changed"
        if window["raw"]["callback_error"] is not None:
            return "INVALID", "store_callback_error"
    later = _delta(quiet_after["after"], g1_snap)
    if later is None:
        return "INVALID", "store_to_reuse_counter_reset"
    if any(later[k] for k in WRITE_RPC_FIELDS) or any(
        later[k]
        for k in (
            "normal_write_bytes",
            "direct_write_bytes",
            "server_write_payload_bytes",
            "write_pages",
        )
    ):
        return "UNPROVEN", "late_store_write_activity"
    if (
        not quiet_before["bounds"][1]
        <= request["bounds"][0]
        < request["bounds"][1]
        <= quiet_after["bounds"][0]
    ):
        raise NfsAdmissionError("store controls overlap or are reordered")
    before_scope, after_scope = (
        _json(scope, name) for name in ("scope-before.json", "scope-after.json")
    )
    if (
        not before_scope["interval_ns"][1]
        < quiet_before["bounds"][0]
        < quiet_after["bounds"][1]
        < after_scope["interval_ns"][0]
    ):
        return "UNPROVEN", "store_outside_qualified_scope"
    intervals = [
        (quiet_before["before"], quiet_before["after"]),
        (quiet_before["after"], request["before"]),
        (request["after"], quiet_after["before"]),
        (quiet_after["before"], quiet_after["after"]),
    ]
    for a, b in intervals:
        delta = _delta(a, b)
        if delta is None:
            return "INVALID", "store_counter_or_identity_reset"
        if any(delta.values()):
            return "UNPROVEN", "store_quiet_or_gap_activity"
    delta = _delta(request["before"], request["after"])
    if delta is None:
        return "INVALID", "store_counter_or_identity_reset"
    if (
        delta["write_rpc_errors"]
        or delta["write_rpc_timeouts"]
        or delta["read_rpc_errors"]
        or delta["read_rpc_timeouts"]
        or delta["write_rpc_transmissions"] < delta["write_rpc_operations"]
    ):
        return "INVALID", "store_rpc_error"
    if delta["write_rpc_transmissions"] != delta["write_rpc_operations"]:
        return "UNPROVEN", "store_rpc_retry"
    if any(delta[k] for k in RPC_FIELDS) or any(
        delta[k]
        for k in (
            "normal_read_bytes",
            "direct_read_bytes",
            "server_read_payload_bytes",
            "read_pages",
        )
    ):
        return "UNPROVEN", "store_mixed_read_activity"
    if delta["server_write_payload_bytes"] == 0:
        return "FAIL", "no_remote_store_payload"
    if delta["write_rpc_operations"] == 0:
        return "INVALID", "store_payload_without_write_rpc"
    if delta["server_write_payload_bytes"] != _REFERENCE_CHUNK_BYTES:
        return "FAIL", "store_payload_mismatch"
    raw = request["raw"]
    if (
        not raw["operation_interval_ns"][0]
        <= store_timing["submitted_ns"]
        < store_timing["completed_ns"]
        <= raw["operation_interval_ns"][1]
    ):
        raise NfsAdmissionError("store timing outside WRITE bracket")
    submissions = [
        _json(files, name)
        for name in sorted(files)
        if re.fullmatch(r"io/submission-[0-9]+\.json", name)
    ]
    completions = [
        _json(files, name)
        for name in sorted(files)
        if re.fullmatch(r"io/completion-[0-9]+\.json", name)
    ]
    writes = [
        _json(files, name)
        for name in sorted(files)
        if re.fullmatch(r"io/[0-9]+-call\.json", name)
        and _json(files, name)["operation"] == "write"
    ]
    if len(submissions) != 1 or len(completions) != 1 or len(writes) != 1:
        return "UNPROVEN", "store_event_count_mismatch"
    sub, completion, write = submissions[0], completions[0], writes[0]
    frozen = _json(files, "frozen.json")
    pid = frozen["pid"]
    if (
        not isinstance(sub.get("key"), str)
        or not sub["key"]
        or completion.get("submitted") != sub
        or completion.get("callback_key") != sub["key"]
        or any(x.get("pid") != pid for x in (sub, completion, write))
    ):
        return "INVALID", "store_completion_binding_mismatch"
    if (
        completion.get("contains") is not True
        or write.get("call_outcome") != "returned"
    ):
        return "UNPROVEN", "store_not_ready"
    callback_start, callback_end = _bounds(completion.get("callback_interval_ns"))
    write_start, write_end = _bounds(write.get("interval_ns"))
    _integer(sub.get("submitted_ns"), "submission timestamp")
    if (
        not store_timing["submitted_ns"]
        <= sub["submitted_ns"]
        <= write_start
        < write_end
        <= callback_start
        <= callback_end
        <= raw["operation_interval_ns"][1]
    ):
        raise NfsAdmissionError("store submission/write/callback ordering mismatch")
    if (
        write.get("requested_bytes") != _REFERENCE_CHUNK_BYTES
        or write.get("phase") != "store"
        or write.get("offset") != 0
    ):
        return "UNPROVEN", "unsupported_store_layout"
    g1 = reuse_row["gate1_evidence"]
    cfg = g1["configurations"][0]["parameters"]
    actual = _json(files, "actual-runtime.json").get("lmcache")
    if (
        not isinstance(actual, dict)
        or actual.get("save_decode_cache") is not False
        or actual.get("enable_async_loading") is not False
    ):
        return "UNPROVEN", "store_runtime_not_qualified"
    if (
        cfg["arms"][0]["tier_identity"]["io_mode"] != "direct"
        or write.get("use_odirect") is not True
    ):
        return "UNPROVEN", "unsupported_store_io_mode"
    expected_path = str(
        Path(cfg["arms"][0]["tier_path"]) / (sub["key"].replace("/", "-") + ".pt")
    )
    if write.get("path") != expected_path:
        return "INVALID", "store_key_path_mismatch"
    inventory = _json(files, "io/implementation.json")
    sources = [
        (name, ref)
        for name, ref in inventory.items()
        if name.endswith(".storage_backend.local_disk_backend")
    ]
    if len(sources) != 1:
        return "UNPROVEN", "store_source_unavailable"
    source_ref = sources[0][1]
    source_name = "io/" + source_ref["path"]
    if _original(files, source_name)["sha256"] != source_ref["sha256"] or _digest(
        inventory
    ) != frozen.get("io_implementation_sha256"):
        raise NfsAdmissionError("loaded backend source identity mismatch")
    if not recognized_store_completion(_text(files, source_name)):
        return "UNPROVEN", "store_completion_source_unrecognized"
    snap = _json(files, "io/before-request-files.json")
    if len(snap["files"]) != 1:
        return "UNPROVEN", "store_file_original_unavailable"
    file = snap["files"][0]
    if file["path"] != expected_path or file["bytes"] != _REFERENCE_CHUNK_BYTES:
        return "FAIL", "store_file_mismatch"
    write_names = [
        name
        for name in files
        if re.fullmatch(r"io/[0-9]+-call\.json", name)
        and _json(files, name)["operation"] == "write"
    ]
    originals = [
        _original(files, name)
        for name in (
            "io/" + file["artifact"],
            write_names[0].replace("-call.json", "-write-buffer.bin"),
            *_REFERENCE_STORE_COPIES,
        )
    ]
    if (
        any(
            x["bytes"] != _REFERENCE_CHUNK_BYTES
            or x["sha256"] != originals[0]["sha256"]
            for x in originals
        )
        or file["sha256"] != originals[0]["sha256"]
        or write["buffer_sha256"] != originals[1]["sha256"]
    ):
        return "FAIL", "store_physical_originals_mismatch"
    if (
        not quiet_after["bounds"][1]
        < snap["interval_ns"][0]
        < snap["interval_ns"][1]
        < g1_snap["capture_interval_ns"][0]
    ):
        raise NfsAdmissionError("store file inspection overlaps controls or reuse")
    return "PASS", "store_and_ready_observed"


def assess_nfs_admission(
    payload: dict[str, Any], assess_reuse: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """Judge explicit G1/G2/G3 evidence while retaining every planned entry.

    Args:
        payload: Normalized admission envelope produced from retained originals.
        assess_reuse: Existing independent paired G1/G2 evaluator.

    Returns:
        G1/G2/G3 decisions and an economic finding. G4/5 remain unsupported,
        overall cannot be PASS and numeric performance claims stay suppressed.

    Raises:
        NfsAdmissionError: Malformed/version-mismatched or contradictory input.
        ValueError: Nested reuse evidence is malformed.
    """
    _exact(
        payload,
        {
            "schema_version",
            "run_id",
            "plan",
            "plan_sha256",
            "reuse_evidence",
            "attempts",
        },
        "0.6.0 evidence",
    )
    if (
        payload["schema_version"] != "0.6.0"
        or not isinstance(payload["run_id"], str)
        or not payload["run_id"].strip()
    ):
        raise NfsAdmissionError("unsupported admission evidence identity")
    plan = validate_admission_plan(payload["plan"])
    if payload["plan_sha256"] != _digest(plan):
        raise NfsAdmissionError("admission plan hash mismatch")
    reuse = payload["reuse_evidence"]
    if (
        not isinstance(reuse, dict)
        or reuse.get("schema_version") != "0.5.0"
        or reuse.get("plan") != plan["timing_plan"]
    ):
        raise NfsAdmissionError("admission/reuse plans differ")
    result = copy.deepcopy(assess_reuse(reuse))
    rows = payload["attempts"]
    if (
        not isinstance(rows, list)
        or any(not isinstance(x, dict) for x in rows)
        or [x.get("entry_id") for x in rows] != plan["timing_plan"]["pair_ids"]
    ):
        raise NfsAdmissionError(
            "planned admission attempts omitted, reordered or duplicated"
        )
    outcomes, arithmetic = [], []
    previous_end = plan["created_ns"]
    seen_processes: set[tuple[int, int]] = set()
    for row, paired in zip(rows, reuse["pairs"], strict=True):
        status, reason = "UNPROVEN", "required_admission_original_unavailable"
        values = {
            "store_ns": None,
            "recompute_store_ns": None,
            "reuse_ns": None,
            "recompute_reuse_ns": None,
            "outcome": "unattributed",
        }
        if row.get("status") == "incomplete":
            _exact(row, {"entry_id", "status", "reason"}, "incomplete admission")
            if not isinstance(row["reason"], str) or not row["reason"].strip():
                raise NfsAdmissionError("missing-attempt reason is required")
        else:
            _exact(row, {"entry_id", "status", "originals"}, "complete admission")
            if row["status"] != "complete" or paired["status"] != "complete":
                raise NfsAdmissionError(
                    "complete admission requires a complete reuse pair"
                )
            _exact(
                row["originals"],
                {"store_baseline", "candidate", "scope"},
                "admission originals",
            )
            hashes = {
                x["sha256"] for x in paired["gate1_evidence"]["provenance"]["artifacts"]
            }
            sources = {
                role: _files(files, hashes) for role, files in row["originals"].items()
            }
            named = paired["nfs"]["original_sha256"]
            for role in ("candidate", "store_baseline"):
                prefix = "store-baseline/" if role == "store_baseline" else ""
                for name, ref in sources[role].items():
                    if named.get(prefix + name) != ref["sha256"]:
                        raise NfsAdmissionError(
                            "admission original name/hash differs from reuse inventory"
                        )
            try:
                store_base, files, scope = (
                    sources["store_baseline"],
                    sources["candidate"],
                    sources["scope"],
                )
                base_arm = _baseline(store_base, plan["timing_plan"])
                base = validate_timing_arm(
                    base_arm,
                    plan["timing_plan"],
                    baseline=True,
                    request_id="recompute-store",
                )
                nfs_arm, rbase = paired["nfs"], paired["baseline"]
                if (
                    base_arm["profile"] != rbase["profile"]
                    or base_arm["profile"] != nfs_arm["profile"]
                ):
                    raise NfsAdmissionError("S/R model/runtime/source profiles differ")
                sf, nf = _json(store_base, "frozen.json"), _json(files, "frozen.json")
                if (
                    sf.get("reference_client_version") != "0.1.0-experimental"
                    or nf.get("reference_client_version") != "0.1.0-experimental"
                ):
                    raise NfsAdmissionError("unsupported admission client version")
                reuse_base = {
                    name.removeprefix("baseline/"): ref
                    for name, ref in files.items()
                    if name.startswith("baseline/")
                }
                rf = _json(reuse_base, "frozen.json")
                runtime_s = base_arm["process_binding"]["runtime"]
                if (
                    runtime_s.get("prefix_cache_enabled") is not False
                    or runtime_s.get("kv_connector") is not None
                    or runtime_s.get("lmcache") is not None
                    or runtime_s.get("tensor_parallel_size") != 1
                    or runtime_s.get("block_size") != _REFERENCE_BLOCK_SIZE
                    or runtime_s.get("kv_cache_dtype") != "auto"
                ):
                    raise NfsAdmissionError("store recompute runtime is not cache-off")
                if (
                    sf.get("mode") != "baseline"
                    or sf.get("admission_role") != "recompute_store"
                    or nf.get("mode") != "nfs"
                    or nf.get("admission_role") != "candidate_store_reuse"
                ):
                    raise NfsAdmissionError("store/recompute role mismatch")
                for originals, frozen, role in (
                    (store_base, sf, "recompute_store"),
                    (reuse_base, rf, "recompute_reuse"),
                    (files, nf, "candidate_store_reuse"),
                ):
                    if (
                        _json(originals, "admission-plan.json") != plan
                        or frozen.get("admission_plan_sha256") != _digest(plan)
                        or _json(originals, "admission-role.json")
                        != {"role": role, "entry_id": row["entry_id"]}
                    ):
                        raise NfsAdmissionError("sealed role/plan/entry differs")
                    helper_sources = frozen.get("admission_sources")
                    required_helpers = {
                        "reference_client.py",
                        "reference_copy.py",
                        "io_receipts.py",
                        "admission_ready.py",
                        "first_output_timing.py",
                        "nfs_admission_plan.py",
                        "nfs_write_observation.py",
                    }
                    if not isinstance(
                        helper_sources, dict
                    ) or not required_helpers <= set(helper_sources):
                        raise NfsAdmissionError(
                            "required admission source inventory unavailable"
                        )
                    for name, digest in helper_sources.items():
                        if _original(originals, name + ".source")["sha256"] != digest:
                            raise NfsAdmissionError("admission helper source mismatch")
                if (
                    not nf.get("admission_sources")
                    or nf.get("admission_sources") != sf.get("admission_sources")
                    or nf.get("admission_sources") != rf.get("admission_sources")
                ):
                    raise NfsAdmissionError("store/recompute helper sources differ")
                for name, ref in store_base.items():
                    if _original(files, "store-baseline/" + name) != ref:
                        raise NfsAdmissionError(
                            "separate/copied store baseline differs"
                        )
                expected_input = copy.deepcopy(_REFERENCE_STORE_INPUT)
                if (
                    base_arm["request"]["input"] != expected_input
                    or _decode(_text(store_base, "input.bin")) != expected_input
                    or sf.get("input_sha256") != _digest(expected_input)
                ):
                    raise NfsAdmissionError("store recompute input mismatch")
                sreq = _json(files, "store.json")
                observed = validate_first_output(
                    _json(files, "store-first-output-timing.json")
                )
                if observed["status"] != "observed":
                    raise FileNotFoundError("store first output unavailable")
                if (
                    sreq.get("input") != expected_input
                    or sreq.get("input_sha256") != _digest(expected_input)
                    or observed["max_tokens"] != base["max_tokens"]
                    or observed["request_id"] != "store-1"
                    or observed["producer_sha256"] != nfs_arm["helper_sha256"]
                    or observed["input_sha256"] != _digest(expected_input)
                    or observed["events"][-1]["token_ids"]
                    != sreq.get("output_token_ids")
                    or [observed["submitted_ns"], observed["completed_ns"]]
                    != sreq.get("interval_ns")
                ):
                    raise NfsAdmissionError(
                        "store timing/input/output binding mismatch"
                    )
                identities = [
                    _process(store_base),
                    _process(files),
                    _process(reuse_base),
                ]
                if (
                    len(set(identities)) != 3
                    or identities[0][0] != sf["pid"]
                    or identities[1][0] != nf["pid"]
                    or identities[2][0] != rf["pid"]
                    or any(x in seen_processes for x in identities)
                ):
                    raise NfsAdmissionError(
                        "admission roles require distinct process lifetimes"
                    )
                seen_processes.update(identities)
                if (
                    not previous_end
                    < base_arm["warmups"][0]["submitted_ns"]
                    < base["completed_ns"]
                    < rbase["warmups"][0]["submitted_ns"]
                ):
                    raise NfsAdmissionError("admission baseline order mismatch")
                previous_end = nfs_arm["timing"]["completed_ns"]
                cfg = paired["gate1_evidence"]["configurations"][0]["parameters"]
                for originals, profile, pid, before, after, start, end in (
                    (
                        store_base,
                        base_arm["profile"],
                        sf["pid"],
                        "pre-request",
                        "after-request",
                        base["submitted_ns"],
                        base["completed_ns"],
                    ),
                    (
                        files,
                        nfs_arm["profile"],
                        nf["pid"],
                        "pre-store",
                        "after-store",
                        observed["submitted_ns"],
                        observed["completed_ns"],
                    ),
                ):
                    if (
                        not _inventory(originals, before, pid, profile, cfg)[1]
                        <= start
                        < end
                        <= _inventory(originals, after, pid, profile, cfg)[0]
                    ):
                        raise NfsAdmissionError(
                            "inventory does not bracket measured request"
                        )
                if (
                    _decode(_text(store_base, "output.bin"))
                    != base_arm["request"]["output_token_ids"]
                ):
                    raise NfsAdmissionError("store baseline output original mismatch")
                if (
                    observed["events"][-1]["token_ids"]
                    != base["events"][-1]["token_ids"]
                ):
                    status, reason = "FAIL", "incorrect_store_output"
                elif result["nfs_pairs"][len(outcomes)]["status"] != "PASS":
                    status, reason = "UNPROVEN", "reuse_route_not_verified"
                else:
                    status, reason = _store_result(files, scope, paired, plan, observed)
                if status == "PASS":
                    values = {
                        "store_ns": observed["ttft_ns"],
                        "recompute_store_ns": base["ttft_ns"],
                        "reuse_ns": validate_first_output(nfs_arm["timing"])["ttft_ns"],
                        "recompute_reuse_ns": validate_first_output(rbase["timing"])[
                            "ttft_ns"
                        ],
                        "outcome": "target_tier",
                    }
            except FileNotFoundError:
                status, reason = "UNPROVEN", "required_admission_original_unavailable"
            except KeyError as exc:
                raise NfsAdmissionError(
                    "malformed admission original: missing field " + str(exc)
                ) from exc
        outcomes.append(
            {"entry_id": row["entry_id"], "status": status, "reason_code": reason}
        )
        arithmetic.append(values)
    rank = {"INVALID": 0, "FAIL": 1, "UNPROVEN": 2, "PASS": 3}
    status = min((x["status"] for x in outcomes), key=lambda x: rank[x])
    calculation = admission_economics(arithmetic, plan["expected_reuses"])
    if result["gates"][1]["status"] != "PASS" and status == "PASS":
        status = "UNPROVEN"
    finding = calculation["finding"] if status == "PASS" else "INDETERMINATE"
    result["gates"][2] = {
        "id": 3,
        "name": "Admission cost",
        "status": status,
        "reason": "all planned admission and reuse observations valid"
        if status == "PASS"
        else "admission originals missing, adverse or unqualified",
        "result": finding,
    }
    for gate in result["gates"][3:]:
        gate["reason"] = "not measured by the NFS admission checkpoint"
    statuses = [g["status"] for g in result["gates"][:3]]
    result.update(
        {
            "assessment_version": "0.11.0",
            "run_id": payload["run_id"],
            "overall": "PARTIAL"
            if all(x == "PASS" for x in statuses)
            else min(statuses, key=lambda x: rank.get(x, 2)),
            "performance_claims": "suppressed",
            "nfs_admissions": outcomes,
            "admission": {
                "finding": finding,
                "planned_attempts": len(rows),
                "verified_attempts": sum(x["status"] == "PASS" for x in outcomes),
                "numeric_metrics": "withheld_until_all_gates_pass",
                "limitation": (
                    "instrumented tiny reference; unsupported non-target routes remain "
                    "unproven; first-output cost excludes later system work"
                ),
            },
        }
    )
    return result

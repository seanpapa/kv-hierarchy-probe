# SPDX-License-Identifier: Apache-2.0
"""Experimental NFS five-gate family and role contract.

A family contract fixes, before any integrated run, what all five Gates share
(model, packages, serving runtime, tier sizes, entry geometry, sampling,
warmup, transport, measurement and correctness rules), which roles exist and
how each role prepares the cache, and which axes each Gate may vary.

This module only declares and compares. It never runs a workload, never reads
or changes evidence 0.4.0/0.5.0/0.6.0, and never produces a Gate verdict.
Earlier Gate results are not inherited by a family.
"""

# Standard
import copy
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time
from typing import Any

GATES = ("G1", "G2", "G3", "G4", "G5")
ROLES = (
    "recompute",
    "store",
    "nfs_hit_prepared",
    "capacity_retrieve",
    "envelope_batch",
)
PREPARATIONS = ("explicit_upper_tier_clear", "capacity_displacement_no_clear")
#: Every ``status`` ``compare_reference_facts`` can return.
COMPARISON_STATUSES = ("consistent", "differs", "incomplete")
# Values that the new CPU-cache-on condition requires of the serving runtime.
REQUIRED_SERVING = {
    "local_cpu": True,
    "use_odirect": True,
    "tp": 1,
    "prefix_caching": False,
}
SERVING_FIELDS = {
    "active_backends",
    "allocator_buffer_bytes",
    "block_size",
    "chunk_size",
    "enable_async_loading",
    "engine_core_client",
    "kv_cache_dtype",
    "local_cpu",
    "model_dtype",
    "prefix_caching",
    "retrieve_locations",
    "save_decode_cache",
    "save_unfull_chunk",
    "store_location",
    "tp",
    "use_layerwise",
    "use_odirect",
}


class NfsFamilyContractError(ValueError):
    """A family contract or observed-facts record is malformed or contradictory."""


def _keys(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise NfsFamilyContractError("unexpected or missing " + label + " fields")
    return value


def _positive(value: Any, label: str) -> int:
    if type(value) is not int or not 1 <= value <= 2**63 - 1:
        raise NfsFamilyContractError(label + " must be a positive integer")
    return value


def _digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise NfsFamilyContractError(label + " must be a lowercase SHA-256 digest")
    return value


def _encoded(value: Any) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise NfsFamilyContractError("non-JSON family contract value") from exc


def _validate_common(common: Any, pending: list[str]) -> dict[str, Any]:
    _keys(
        common,
        {
            "model_files",
            "runtime_packages",
            "serving_runtime",
            "upper_tier_bytes",
            "entry",
            "sampling",
            "warmup",
            "transport",
            "measurement",
            "correctness",
        },
        "common",
    )
    files = common["model_files"]
    if not isinstance(files, dict) or "config.json" not in files:
        raise NfsFamilyContractError("model files must include config.json")
    for name, row in files.items():
        if not isinstance(name, str) or "/" in name or not name:
            raise NfsFamilyContractError("model file names must be plain names")
        _keys(row, {"bytes", "sha256"}, "model file")
        _positive(row["bytes"], "model file bytes")
        _digest(row["sha256"], "model file digest")
    packages = _keys(
        common["runtime_packages"], {"vllm", "lmcache", "torch"}, "runtime packages"
    )
    if any(not isinstance(v, str) or not v for v in packages.values()):
        raise NfsFamilyContractError("package versions must be nonempty strings")
    serving = _keys(common["serving_runtime"], SERVING_FIELDS, "serving runtime")
    for key, value in REQUIRED_SERVING.items():
        if type(serving[key]) is not type(value) or serving[key] != value:
            raise NfsFamilyContractError(
                "serving runtime must keep " + key + "=" + json.dumps(value)
            )
    upper = _positive(common["upper_tier_bytes"], "upper-tier bytes")
    if serving["allocator_buffer_bytes"] != upper:
        raise NfsFamilyContractError("allocator bytes differ from the upper tier")
    entry = _keys(common["entry"], {"context_tokens", "expected_kv_bytes"}, "entry")
    _positive(entry["context_tokens"], "context tokens")
    _positive(entry["expected_kv_bytes"], "entry bytes")
    sampling = _keys(
        common["sampling"], {"max_tokens", "n", "ignore_eos", "output_kind"}, "sampling"
    )
    if (
        type(sampling["max_tokens"]) is not int
        or not 2 <= sampling["max_tokens"] <= 64
        or sampling["n"] != 1
        or sampling["ignore_eos"] is not True
        or sampling["output_kind"] != "CUMULATIVE"
    ):
        raise NfsFamilyContractError("unsupported sampling settings")
    warmup = _keys(common["warmup"], {"count", "prompt_token_ids_sha256"}, "warmup")
    _positive(warmup["count"], "warmup count")
    _digest(warmup["prompt_token_ids_sha256"], "warmup prompt digest")
    transport = _keys(common["transport"], {"mount_proto", "io_mode"}, "transport")
    if transport != {"mount_proto": "rdma", "io_mode": "direct"}:
        raise NfsFamilyContractError("transport must be RDMA with direct I/O")
    measurement = _keys(
        common["measurement"],
        {
            "quiet_min_ns",
            "allowed_shortfall_bytes",
            "allowed_excess_bytes",
            "rpc_error_or_timeout",
            "retransmission",
        },
        "measurement",
    )
    if measurement["quiet_min_ns"] is None:
        pending.append("common.measurement.quiet_min_ns")
    else:
        _positive(measurement["quiet_min_ns"], "quiet duration")
    if (
        measurement["allowed_shortfall_bytes"] != 0
        or measurement["allowed_excess_bytes"] != 0
    ):
        raise NfsFamilyContractError("byte allowances must start at 0")
    if (
        measurement["rpc_error_or_timeout"] != "unproven"
        or measurement["retransmission"] != "unproven"
    ):
        raise NfsFamilyContractError("RPC errors and retransmissions are UNPROVEN")
    if common["correctness"] != "final_token_ids_equal_cache_disabled_recompute":
        raise NfsFamilyContractError("unsupported correctness rule")
    return common


def _validate_roles(roles: Any, pending: list[str]) -> dict[str, Any]:
    _keys(roles, set(ROLES), "roles")
    _keys(roles["recompute"], {"cache", "process"}, "recompute role")
    if roles["recompute"] != {"cache": "disabled", "process": "separate"}:
        raise NfsFamilyContractError("recompute must be cache-disabled and separate")
    _keys(roles["store"], {"cache", "writes_to"}, "store role")
    if roles["store"] != {"cache": "enabled", "writes_to": "nfs"}:
        raise NfsFamilyContractError("store must write through the enabled cache")
    for name in ("nfs_hit_prepared", "capacity_retrieve", "envelope_batch"):
        _keys(roles[name], {"cache", "preparation"}, name + " role")
        if roles[name]["cache"] != "enabled":
            raise NfsFamilyContractError(name + " runs with the cache enabled")
    if roles["capacity_retrieve"]["preparation"] != "capacity_displacement_no_clear":
        raise NfsFamilyContractError(
            "capacity retrieval needs real displacement and no clear"
        )
    if roles["envelope_batch"]["preparation"] != "explicit_upper_tier_clear":
        raise NfsFamilyContractError("envelope batches use an explicit clear")
    hit = roles["nfs_hit_prepared"]["preparation"]
    if hit is None:
        pending.append("roles.nfs_hit_prepared.preparation")
    elif hit not in PREPARATIONS:
        raise NfsFamilyContractError("unsupported NFS-hit preparation")
    return roles


def _validate_gates(
    gates: Any, common: dict[str, Any], pending: list[str]
) -> dict[str, Any]:
    _keys(gates, set(GATES), "gates")
    expected_roles = {
        "G1": ["store", "nfs_hit_prepared", "recompute"],
        "G2": ["store", "nfs_hit_prepared", "recompute"],
        "G3": ["recompute", "store", "nfs_hit_prepared"],
        "G4": ["store", "capacity_retrieve", "recompute"],
        "G5": ["store", "envelope_batch", "recompute"],
    }
    for gate in GATES:
        row = _keys(gates[gate], {"roles", "axes"}, gate)
        if row["roles"] != expected_roles[gate]:
            raise NfsFamilyContractError(gate + " role list differs from the contract")
        if not isinstance(row["axes"], dict):
            raise NfsFamilyContractError(gate + " axes must be an object")
    _keys(gates["G1"]["axes"], {"entries"}, "G1 axes")
    _positive(gates["G1"]["axes"]["entries"], "G1 entries")
    _keys(gates["G2"]["axes"], {"context_tokens"}, "G2 axes")
    context = gates["G2"]["axes"]["context_tokens"]
    if context is None:
        pending.append("gates.G2.axes.context_tokens")
    elif (
        not isinstance(context, list)
        or not context
        or any(type(v) is not int or v < 1 for v in context)
        or context != sorted(set(context))
    ):
        raise NfsFamilyContractError("G2 context tokens must increase")
    _keys(gates["G3"]["axes"], {"expected_reuses"}, "G3 axes")
    reuses = gates["G3"]["axes"]["expected_reuses"]
    if reuses is None:
        pending.append("gates.G3.axes.expected_reuses")
    elif (
        type(reuses) not in (int, float)
        or not math.isfinite(reuses)
        or not 0 < reuses <= 1_000_000
    ):
        raise NfsFamilyContractError("G3 expected reuses must be a positive estimate")
    _keys(gates["G4"]["axes"], {"working_set_entries"}, "G4 axes")
    sets = gates["G4"]["axes"]["working_set_entries"]
    if (
        not isinstance(sets, list)
        or not sets
        or any(type(v) is not int or v < 1 for v in sets)
        or sets != sorted(set(sets))
    ):
        raise NfsFamilyContractError("G4 working sets must strictly increase")
    sizes = [n * common["entry"]["expected_kv_bytes"] for n in sets]
    upper = common["upper_tier_bytes"]
    if not (
        any(s < upper for s in sizes)
        and upper in sizes
        and any(s > upper for s in sizes)
    ):
        raise NfsFamilyContractError(
            "G4 working sets must bracket the upper tier below, at and above"
        )
    _keys(gates["G5"]["axes"], {"levels"}, "G5 axes")
    if gates["G5"]["axes"]["levels"] != [1, 2]:
        raise NfsFamilyContractError("G5 levels stay [1, 2] until widened")
    return gates


def validate_family_contract(value: Any, *, draft: bool = False) -> list[str]:
    """Validate a family contract or a draft specification.

    Args:
        value: Parsed contract (as written by ``write_family_contract``) or,
            with ``draft=True``, a specification without version/clock/time.
        draft: Accept a specification whose decision fields may be null.

    Returns:
        Dotted paths of decision fields that are still null. Always empty for
        a written contract.

    Raises:
        NfsFamilyContractError: Unknown or missing fields, a CPU-cache-off or
            buffered runtime, nonzero byte allowances, RPC errors not UNPROVEN,
            a recompute role that is not cache-disabled and separate, a G4
            role that clears instead of displacing, a G5 role without the
            explicit clear, G4 working sets that do not bracket the upper tier,
            G5 levels other than [1, 2], inherited prior results, or a written
            contract with pending decisions.
    """
    base = {"family_id", "common", "roles", "gates", "execution_order", "prior_results"}
    if draft:
        _keys(value, base, "family specification")
    else:
        _keys(
            value,
            base | {"nfs_family_contract_version", "created_ns", "clock"},
            "family contract",
        )
        if (
            value["nfs_family_contract_version"] != "0.1.0-experimental"
            or value["clock"] != "CLOCK_MONOTONIC"
            or type(value["created_ns"]) is not int
            or value["created_ns"] < 0
        ):
            raise NfsFamilyContractError("unsupported family contract version or clock")
    if not isinstance(value["family_id"], str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value["family_id"]
    ):
        raise NfsFamilyContractError("family ID must be a bounded identifier")
    if value["prior_results"] != "not_inherited":
        raise NfsFamilyContractError("earlier Gate results are never inherited")
    pending: list[str] = []
    common = _validate_common(value["common"], pending)
    _validate_roles(value["roles"], pending)
    _validate_gates(value["gates"], common, pending)
    order = value["execution_order"]
    if order is None:
        pending.append("execution_order")
    elif (
        not isinstance(order, list)
        or sorted(order) != sorted(GATES)
        or len(order) != len(GATES)
    ):
        raise NfsFamilyContractError("execution order must list each Gate once")
    if pending and not draft:
        raise NfsFamilyContractError("pending decisions: " + ", ".join(pending))
    return pending


def family_contract_sha256(contract: dict[str, Any]) -> str:
    """Fingerprint a written contract with canonical JSON.

    Args:
        contract: Contract accepted by ``validate_family_contract``.

    Returns:
        SHA-256 of sorted-key compact UTF-8 JSON. Identifies bytes only.

    Raises:
        NfsFamilyContractError: The contract is invalid.
    """
    validate_family_contract(contract)
    return sha256(_encoded(contract)).hexdigest()


def write_family_contract(
    output: Path, specification: dict[str, Any]
) -> dict[str, Any]:
    """Freeze a family contract once every decision field is set.

    Args:
        output: New JSON path; refuses to overwrite.
        specification: Draft accepted by ``validate_family_contract(draft=True)``
            with no pending decisions.

    Returns:
        The written contract (version, clock and creation time assigned here).

    Raises:
        NfsFamilyContractError: Invalid draft or pending decisions.
        OSError: Output exists or cannot be written.
    """
    validate_family_contract(specification, draft=True)
    contract = {
        **copy.deepcopy(specification),
        "nfs_family_contract_version": "0.1.0-experimental",
        "created_ns": time.monotonic_ns(),
        "clock": "CLOCK_MONOTONIC",
    }
    validate_family_contract(contract)
    with Path(output).open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(contract, indent=2, allow_nan=False) + "\n")
    return contract


def compare_reference_facts(
    contract: dict[str, Any], facts: dict[str, Any], *, draft: bool = False
) -> dict[str, Any]:
    """Compare facts observed in one retained run with the common contract.

    Args:
        contract: Written contract, or a draft with ``draft=True``.
        facts: ``source`` label plus any of ``model_files``,
            ``runtime_packages``, ``serving_runtime``, ``upper_tier_bytes``,
            ``entries`` (list of ``{context_tokens, expected_kv_bytes}``),
            ``sampling``, ``warmup``, ``quiet_min_ns``,
            ``allowed_shortfall_bytes``, ``allowed_excess_bytes``,
            ``preparation``. A key that is absent or null is reported as
            missing, never as a match.

    Returns:
        ``status`` ``consistent`` (every compared field equal, none missing),
        ``differs`` or ``incomplete``, with ``matches``, ``differences``,
        ``missing`` and ``pending_decisions``. ``gate_verdicts`` is always
        ``not_assessed``: consistency with a family is not a Gate result.

    Raises:
        NfsFamilyContractError: Invalid contract or facts that are not an object.
    """
    pending = validate_family_contract(contract, draft=draft)
    if not isinstance(facts, dict) or not isinstance(facts.get("source"), str):
        raise NfsFamilyContractError("facts must be an object with a source label")
    common = contract["common"]
    expected: dict[str, Any] = {
        "model_files": common["model_files"],
        "runtime_packages": common["runtime_packages"],
        "serving_runtime": common["serving_runtime"],
        "upper_tier_bytes": common["upper_tier_bytes"],
        "entries": common["entry"],
        "sampling": common["sampling"],
        "warmup": common["warmup"],
        "quiet_min_ns": common["measurement"]["quiet_min_ns"],
        "allowed_shortfall_bytes": common["measurement"]["allowed_shortfall_bytes"],
        "allowed_excess_bytes": common["measurement"]["allowed_excess_bytes"],
    }
    matches, differences, missing = [], [], []
    for field, want in expected.items():
        got = facts.get(field)
        if got is None:
            missing.append(field)
            continue
        if field == "entries":
            if not isinstance(got, list) or not got:
                missing.append(field)
                continue
            same = all(row == want for row in got)
        elif want is None:
            differences.append(
                {"field": field, "contract": "pending_decision", "observed": got}
            )
            continue
        else:
            same = got == want
        if same:
            matches.append(field)
        else:
            differences.append({"field": field, "contract": want, "observed": got})
    status = "differs" if differences else "incomplete" if missing else "consistent"
    return {
        "source": facts["source"],
        "status": status,
        "matches": matches,
        "differences": differences,
        "missing": missing,
        "pending_decisions": pending,
        "observed_preparation": facts.get("preparation"),
        "gate_verdicts": "not_assessed",
        "prior_results": "not_inherited",
    }


def reference_facts(
    source: str,
    bundle: dict[str, Any],
    actual_runtime: dict[str, Any],
    runtime_packages: dict[str, Any],
    capture_settings: dict[str, Any],
    *,
    quiet_min_ns: int | None,
    allowed_shortfall_bytes: int | None,
    allowed_excess_bytes: int | None,
    preparation: str | None,
) -> dict[str, Any]:
    """Build a facts record for ``compare_reference_facts`` from run records.

    Args:
        source: Label of the retained run (no host or path information).
        bundle: The run's ``bundle.json`` (``family``, ``plan``, ``launch``).
        actual_runtime: The session's ``actual-runtime.json``.
        runtime_packages: The session's ``runtime-packages.json``.
        capture_settings: ``settings`` of one raw operation manifest.
        quiet_min_ns: Quiet duration from that run's policy, or None.
        allowed_shortfall_bytes: From that run's byte policy, or None.
        allowed_excess_bytes: From that run's byte policy, or None.
        preparation: How that run prepared NFS service, or None.

    Returns:
        Facts with only the compared fields. Paths such as the tier directory
        are dropped. Values missing from the records stay None.

    Raises:
        NfsFamilyContractError: A record is not an object.
    """
    for label, value in (
        ("bundle", bundle),
        ("actual runtime", actual_runtime),
        ("runtime packages", runtime_packages),
        ("capture settings", capture_settings),
    ):
        if not isinstance(value, dict):
            raise NfsFamilyContractError(label + " must be an object")
    family = bundle.get("family") or {}
    plan = bundle.get("plan") or {}
    launch = bundle.get("launch") or {}
    warmup_tokens = launch.get("warmup_token_ids")
    serving = {k: actual_runtime[k] for k in SERVING_FIELDS if k in actual_runtime}
    return {
        "source": source,
        "model_files": family.get("model_files"),
        "runtime_packages": {
            k: runtime_packages[k]
            for k in ("vllm", "lmcache", "torch")
            if k in runtime_packages
        }
        or None,
        "serving_runtime": serving if set(serving) == SERVING_FIELDS else None,
        "upper_tier_bytes": plan.get("upper_tier_capacity_bytes"),
        "entries": [
            {
                "context_tokens": e["context_tokens"],
                "expected_kv_bytes": e["expected_kv_bytes"],
            }
            for e in plan.get("entries", [])
        ]
        or None,
        "sampling": {
            k: capture_settings[k]
            for k in ("max_tokens", "n", "ignore_eos", "output_kind")
            if k in capture_settings
        }
        or None,
        "warmup": None
        if warmup_tokens is None or "warmup_count" not in launch
        else {
            "count": launch["warmup_count"],
            "prompt_token_ids_sha256": sha256(
                _encoded({"prompt_token_ids": warmup_tokens})
            ).hexdigest(),
        },
        "quiet_min_ns": quiet_min_ns,
        "allowed_shortfall_bytes": allowed_shortfall_bytes,
        "allowed_excess_bytes": allowed_excess_bytes,
        "preparation": preparation,
    }

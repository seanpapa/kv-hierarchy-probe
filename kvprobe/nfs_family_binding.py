# SPDX-License-Identifier: Apache-2.0
"""Experimental five-gate family binding of re-verified Gate runs (integration step 3).

Each Gate's retained originals are re-read by that Gate's own assessor; a
saved verdict string is never imported. The digests that tie a run to the
frozen family contract and to the execution plan are computed again from the
originals: the contract and role plan inside a G1-G3 campaign, the sweep plan
in a G4 ``bundle.json`` or a G5 ``plan.json``. G4/G5 sweep plans do not carry
the contract, so their family consistency comes only from
``compare_reference_facts`` on facts supplied by the caller.

Every reason a run cannot count toward a five-gate PASS is listed with its
kind: ``gap`` (missing originals, refused re-read, UNPROVEN, incomplete
facts), ``conflict`` (a digest that does not match), ``family`` (facts that
differ from the contract), ``provenance`` (not ``controlled_capture``) and
``fail`` (a complete run whose decision is FAIL). Gate separation is copied
from ``verify_gate_separation`` when supplied.

The five-gate ``overall`` and every ``gateN`` stay ``not_assessed`` here;
``kvprobe.nfs_family_report.assess_family`` decides them from this record.
Numeric performance claims stay suppressed and no prior result is inherited.
"""

# Standard
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from typing import Any, Callable

# Local
from .nfs_capacity_reader import read_g4
from .nfs_envelope import read_envelope
from .nfs_envelope_producer import assess_sealed_campaign
from .nfs_family_contract import (
    compare_reference_facts,
    family_contract_sha256,
    validate_family_contract,
)
from .nfs_role_plan import role_plan_sha256, validate_execution_plan
from .nfs_role_qualification import assess_role_campaign
from .nfs_sweep_plan import sweep_plan_sha256

ROLE_GATES = ("G1", "G2", "G3")
SWEEP_GATES = ("G4", "G5")
BLOCK_KINDS = ("gap", "conflict", "family", "provenance", "fail")
SEPARATION_STATUSES = ("enforced", "violated", "not_established")
#: Errors raised by the assessors on unreadable, malformed or conflicting
#: originals. Each one makes the row ``refused``; anything else propagates.
REFUSALS = (ValueError, OSError, KeyError, TypeError)

Reverifier = Callable[[dict[str, Any]], dict[str, Any]]


class NfsFamilyBindingError(ValueError):
    """The contract, execution plan or a caller input is malformed."""


def _read(path: Path) -> Any:
    return json.loads(Path(path).read_bytes())


def _canonical_sha256(value: Any) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def _role_reverifier(run: dict[str, Any]) -> dict[str, Any]:
    return assess_role_campaign(Path(run["originals"]), run["seal_sha256"])


def _envelope_reverifier(run: dict[str, Any]) -> dict[str, Any]:
    """Sealed live campaign: seal check and review copy; else a review layout."""
    if run.get("seal_sha256") is None:
        return read_envelope(Path(run["originals"]))
    with tempfile.TemporaryDirectory() as work:
        return assess_sealed_campaign(
            Path(run["originals"]), run["seal_sha256"], Path(work) / "review"
        )


def _capacity_reverifier(run: dict[str, Any]) -> dict[str, Any]:
    """G4: the SDK port of the reviewed reader (F5; identity per F5-1 (b))."""
    config, packet = run.get("model_config"), run.get("serving_input")
    return read_g4(
        Path(run["originals"]),
        None if config is None else Path(config),
        None if packet is None else Path(packet),
    )


DEFAULT_REVERIFIERS: dict[str, Reverifier] = {
    "G1": _role_reverifier,
    "G2": _role_reverifier,
    "G3": _role_reverifier,
    "G4": _capacity_reverifier,
    "G5": _envelope_reverifier,
}


def _separation(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("status") not in SEPARATION_STATUSES:
        raise NfsFamilyBindingError(
            "separation must be a verify_gate_separation result"
        )
    return json.loads(json.dumps(value))


def _bind_gate(
    gate: str,
    run: dict[str, Any] | None,
    reverifier: Reverifier | None,
    facts: list[dict[str, Any]] | None,
    contract: dict[str, Any],
    contract_sha256: str,
    planned: dict[str, Any],
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "gate": gate,
        "availability": None,
        "refusal": None,
        "reverified_decision": None,
        "evidence_provenance": None,
        "binding": None,
        "family_comparison": None,
        "measured_result": None,
        "report_sha256": None,
        "blocks": [],
    }
    blocks: list[dict[str, str]] = row["blocks"]
    if facts is not None:
        row["family_comparison"] = [
            compare_reference_facts(contract, record) for record in facts
        ]
    _family_blocks(gate, row["family_comparison"], blocks)
    if run is None:
        row["availability"] = "missing"
        blocks.append({"kind": "gap", "reason": "originals_missing"})
        return row
    if not isinstance(run, dict) or not isinstance(run.get("originals"), (str, Path)):
        raise NfsFamilyBindingError(gate + " run needs originals")
    if gate in ROLE_GATES and not isinstance(run.get("seal_sha256"), str):
        raise NfsFamilyBindingError(gate + " run needs seal_sha256")
    if reverifier is None:
        row["availability"] = "reverifier_unavailable"
        blocks.append({"kind": "gap", "reason": "reverifier_unavailable"})
        return row
    try:
        binding = _originals_binding(gate, Path(run["originals"]), contract)
        report = reverifier(run)
        if not isinstance(report, dict):
            raise TypeError("reverifier returned no report")
    except REFUSALS as exc:
        row["availability"] = "refused"
        row["refusal"] = type(exc).__name__ + ": " + str(exc)
        blocks.append({"kind": "gap", "reason": "reverification_refused"})
        return row
    row["availability"] = "reverified"
    row["report_sha256"] = _canonical_sha256(report)
    decision, provenance, result, conflicts = _report_facts(gate, report, binding)
    expected = {"plan_sha256": planned["plan_sha256"]}
    if gate in ROLE_GATES:
        expected["family_contract_sha256"] = contract_sha256
    for key, want in expected.items():
        if binding.get(key) != want:
            conflicts.append(key + "_differs_from_" + _owner(key))
    row["reverified_decision"] = decision
    row["evidence_provenance"] = provenance
    row["measured_result"] = result
    row["binding"] = {**binding, "conflicts": sorted(set(conflicts))}
    for conflict in row["binding"]["conflicts"]:
        blocks.append({"kind": "conflict", "reason": conflict})
    if provenance != "controlled_capture":
        blocks.append({"kind": "provenance", "reason": "provenance_" + str(provenance)})
    if decision == "FAIL":
        blocks.append({"kind": "fail", "reason": "decision_fail"})
    elif decision != "PASS":
        blocks.append({"kind": "gap", "reason": "decision_" + str(decision).lower()})
    return row


def _owner(key: str) -> str:
    return "contract" if key == "family_contract_sha256" else "execution_plan"


def _family_blocks(
    gate: str,
    comparisons: list[dict[str, Any]] | None,
    blocks: list[dict[str, str]],
) -> None:
    if not comparisons:
        if gate in SWEEP_GATES:
            blocks.append({"kind": "gap", "reason": "family_consistency_not_compared"})
        return
    statuses = {c["status"] for c in comparisons}
    if "differs" in statuses:
        blocks.append({"kind": "family", "reason": "family_facts_differ"})
    if "incomplete" in statuses:
        blocks.append({"kind": "gap", "reason": "family_facts_incomplete"})


def _originals_binding(
    gate: str, root: Path, contract: dict[str, Any]
) -> dict[str, Any]:
    """Digests and the sweep-plan clock domain recomputed from originals.

    The clock domain is null when a G1-G3 campaign has no ``sweep-plan.json``.
    """
    if gate in ROLE_GATES:
        stored = _read(root / "family-contract.json")
        plan = _read(root / "role-plan.json")
        sweep = root / "sweep-plan.json"
        return {
            "family_contract_sha256": family_contract_sha256(stored),
            "plan_sha256": role_plan_sha256(plan, stored),
            "clock_domain": _read(sweep)["clock_domain"] if sweep.is_file() else None,
        }
    if gate == "G4":
        data = (root / "bundle.json").read_bytes()
        plan = json.loads(data)["plan"]
        return {
            "bundle_sha256": sha256(data).hexdigest(),
            "plan_sha256": sweep_plan_sha256(plan),
            "clock_domain": plan["clock_domain"],
        }
    plan = _read(root / "plan.json")
    return {
        "plan_sha256": sweep_plan_sha256(plan),
        "clock_domain": plan["clock_domain"],
    }


def _report_facts(
    gate: str, report: dict[str, Any], binding: dict[str, Any]
) -> tuple[Any, Any, Any, list[str]]:
    """Decision, provenance, measured result and report/originals conflicts."""
    conflicts: list[str] = []
    if gate in ROLE_GATES:
        if report.get("gate") != gate:
            conflicts.append("report_gate_differs")
        if report.get("role_plan_sha256") != binding["plan_sha256"]:
            conflicts.append("report_plan_sha256_differs_from_originals")
        if report.get("family_contract_sha256") != binding["family_contract_sha256"]:
            conflicts.append("report_contract_sha256_differs_from_originals")
        return (
            report.get("decision"),
            report.get("evidence_provenance"),
            report.get("result"),
            conflicts,
        )
    if gate == "G4":
        if report.get("campaign_bundle_sha256") != binding["bundle_sha256"]:
            conflicts.append("report_bundle_sha256_differs_from_originals")
        return (
            report.get("gate4"),
            report.get("measurement_provenance"),
            {"capacity_basis": report.get("capacity_basis")},
            conflicts,
        )
    if report.get("plan_sha256") != binding["plan_sha256"]:
        conflicts.append("report_plan_sha256_differs_from_originals")
    return (
        report.get("decision"),
        report.get("evidence_provenance"),
        {
            "required_levels": report.get("required_levels"),
            "qualified_envelope": report.get("qualified_envelope"),
        },
        conflicts,
    )


def _clock_domains(rows: list[dict[str, Any]]) -> bool | None:
    """True when every Gate's plan has one clock domain; False when two differ."""
    domains = [
        None if row["binding"] is None else row["binding"].get("clock_domain")
        for row in rows
    ]
    known = [json.dumps(d, sort_keys=True) for d in domains if d is not None]
    if len(set(known)) > 1:
        return False
    return True if len(known) == len(domains) else None


def bind_family_runs(
    contract: dict[str, Any],
    execution_plan: dict[str, Any],
    runs: dict[str, dict[str, Any] | None],
    *,
    reverifiers: dict[str, Reverifier] | None = None,
    reference_facts: dict[str, dict[str, Any] | list[dict[str, Any]]] | None = None,
    separation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Re-verify each Gate's originals and bind them to one family.

    Args:
        contract: Frozen family contract.
        execution_plan: Written execution plan for that contract
            (``validate_execution_plan`` without draft).
        runs: Gate -> ``{"originals": <directory>, ...}`` or None/absent when
            the Gate has no retained run. G1-G3 also need ``seal_sha256`` (the
            seal digest recorded outside the campaign); a G5 run with
            ``seal_sha256`` is a sealed live campaign, without it a review
            layout. Other keys are passed to the Gate's reverifier unchanged.
        reverifiers: Gate -> callable taking the run and returning that Gate's
            report from its originals. Overrides the defaults
            (``assess_role_campaign`` for G1-G3; ``read_g4`` of the SDK port
            for G4, with the run's optional ``model_config`` and
            ``serving_input``; for G5 ``assess_sealed_campaign`` in a
            temporary review directory when ``seal_sha256`` is given, else
            ``read_envelope``).
        reference_facts: Gate -> one facts record, or a list (for example one
            per G4 capacity group), for ``compare_reference_facts``. Every
            record must be consistent. Required for G4/G5 family consistency;
            optional for G1-G3, whose campaigns carry the contract.
        separation: ``verify_gate_separation`` result to copy, or None.

    Returns:
        ``gates``: one row per contract Gate with ``availability``
        (``reverified``/``missing``/``reverifier_unavailable``/``refused``),
        the re-derived ``reverified_decision`` and ``evidence_provenance``,
        recomputed ``binding`` digests and sweep-plan clock domain, the
        family comparisons, the
        measured result copied from the report, ``report_sha256`` and
        ``blocks`` (each ``{"kind", "reason"}``). ``blocking`` lists every
        block as ``<gate>:<reason>`` and ``overall_pass_blocked`` is True when
        any exists. ``clock_domains_consistent`` is True when every Gate's
        plan names the same clock domain, False when two differ and None
        when one is unknown; separation times are only comparable when it is
        True. ``separation`` is copied. ``overall`` and ``gate1``-
        ``gate5`` are ``not_assessed`` and ``overall_rule`` names
        ``nfs_family_report``, which decides them.

    Raises:
        NfsFamilyBindingError: Invalid contract or execution plan, a run for a
            Gate outside the contract, a run without ``originals`` (or without
            ``seal_sha256`` for G1-G3), or a malformed separation result.
    """
    try:
        validate_family_contract(contract)
        validate_execution_plan(execution_plan, contract)
    except ValueError as exc:
        raise NfsFamilyBindingError(str(exc)) from exc
    order = list(contract["execution_order"])
    if not isinstance(runs, dict) or not set(runs) <= set(order):
        raise NfsFamilyBindingError("runs must be keyed by contract Gates")
    chosen = {**DEFAULT_REVERIFIERS, **(reverifiers or {})}
    facts = {
        gate: value if isinstance(value, list) else [value]
        for gate, value in (reference_facts or {}).items()
    }
    if not set(facts) <= set(order):
        raise NfsFamilyBindingError("reference facts must be keyed by contract Gates")
    digest = family_contract_sha256(contract)
    planned = {row["gate"]: row for row in execution_plan["gates"]}
    rows = [
        _bind_gate(
            gate,
            runs.get(gate),
            chosen.get(gate),
            facts.get(gate),
            contract,
            digest,
            planned[gate],
        )
        for gate in order
    ]
    copied = _separation(separation)
    blocking = [
        row["gate"] + ":" + block["reason"] for row in rows for block in row["blocks"]
    ]
    return {
        "nfs_family_binding_version": "0.1.0-experimental",
        "family_contract_sha256": digest,
        "execution_plan_sha256": _canonical_sha256(execution_plan),
        "gates": rows,
        "blocking": blocking,
        "overall_pass_blocked": bool(blocking),
        "clock_domains_consistent": _clock_domains(rows),
        "separation": copied,
        "separation_status": None if copied is None else copied["status"],
        "overall_rule": "nfs_family_report",
        "gate1": "not_assessed",
        "gate2": "not_assessed",
        "gate3": "not_assessed",
        "gate4": "not_assessed",
        "gate5": "not_assessed",
        "overall": "not_assessed",
        "numeric_performance_claims": "suppressed",
        "prior_results": "not_inherited",
    }

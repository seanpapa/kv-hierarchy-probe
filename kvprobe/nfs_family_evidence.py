# SPDX-License-Identifier: Apache-2.0
"""Experimental NFS five-gate family evidence 0.7.0: ingest and assessment.

``build_family_document`` is the ``ingest --adapter nfs-family`` step. It reads
one family run directory (layout below), re-reads every Gate's retained
originals with that Gate's reader through ``bind_family_runs``, derives the
G4/G5 family facts and the Gate separation from the run's own records, and
writes one evidence 0.7.0 document: the binding record, the contract, the
execution plan and a digest inventory of every original. It stores no
verdict.

``assess_family_document`` is the ``report`` step. It checks the document's
internal consistency, then decides G1-G5 and ``overall`` with the
``nfs_family_report`` rules. A run whose Gates are not all
``controlled_capture`` is never PASS (``non_controlled_provenance``) and its
report carries a banner saying it is not a measurement.

Family run layout (every path relative to the run directory, inside it, and
not a symbolic link)::

    family-run.json             # manifest, nfs_family_run_version 0.1.0-experimental
    family-contract.json        # frozen family contract
    execution-plan.json         # written execution plan
    sessions/<gate>.json        # observed Gate session records (optional)
    G1/ G2/ G3/                 # role campaigns (with their seal digests)
    G4/campaign/ G4/serving/    # capacity campaign, serving policy and input
    G5/campaign/                # envelope campaign

Evidence 0.4.0, 0.5.0 and 0.6.0 and their assessments are not read or
changed here.
"""

# Standard
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any, Callable
import copy
import json
import re

# Local
from .nfs_family_binding import (
    NfsFamilyBindingError,
    bind_family_runs,
)
from .nfs_family_contract import (
    COMPARISON_STATUSES,
    NfsFamilyContractError,
    family_contract_sha256,
    reference_facts,
)
from .nfs_family_report import FAMILY_GATES, NfsFamilyReportError, assess_family
from .nfs_role_plan import validate_execution_plan, verify_gate_separation

#: Evidence schema version written by ``build_family_document``.
SCHEMA_VERSION = "0.7.0"
#: Report assessment version for evidence 0.7.0.
ASSESSMENT_VERSION = "0.12.0"
#: Family run manifest version read by ``build_family_document``.
RUN_VERSION = "0.1.0-experimental"
#: Report names of Gates 1-5, as in ``kvprobe.report``.
GATE_NAMES = (
    "Serving Tier Verification",
    "Single-hit retrieval break-even",
    "Admission cost",
    "Capacity justification",
    "Operating envelope",
)
#: Provenance values a document can carry.
PROVENANCES = ("controlled_capture", "synthetic", "retained_replay", "mixed")
#: Banner of every report whose run is not a controlled capture.
SYNTHETIC_BANNER = (
    "NOT A MEASUREMENT: this family run is not a controlled capture "
    "(provenance {provenance}); the family cannot pass and no number may be "
    "read. A Gate passes only if its own originals were re-verified as a "
    "controlled capture."
)
#: Byte policies whose definition is an exact payload match.
EXACT_BYTE_POLICIES = ("exact_full_chunk_payload_v1",)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_GATE_KEYS = {
    "G1": {"campaign", "seal_sha256"},
    "G2": {"campaign", "seal_sha256"},
    "G3": {"campaign", "seal_sha256"},
    "G4": {"campaign", "serving_policy", "model_config", "serving_input"},
    "G5": {"campaign", "seal_sha256"},
}
_MANIFEST_KEYS = {
    "nfs_family_run_version",
    "family_contract",
    "execution_plan",
    "session_records",
    "gates",
}
_DOCUMENT_KEYS = {
    "schema_version",
    "kind",
    "run_id",
    "provenance",
    "family_contract",
    "execution_plan",
    "binding",
    "originals",
    "producer_sources",
    "prior_results",
}
#: Keys of one binding row, as ``bind_family_runs`` writes it.
_ROW_KEYS = {
    "gate",
    "availability",
    "refusal",
    "reverified_decision",
    "evidence_provenance",
    "binding",
    "family_comparison",
    "measured_result",
    "report_sha256",
    "blocks",
}
#: Row facts that exist only when the Gate was re-verified.
_REVERIFIED_FACTS = (
    "reverified_decision",
    "evidence_provenance",
    "binding",
    "measured_result",
    "report_sha256",
)
#: Availability other than ``reverified`` -> the gap block it implies.
_UNAVAILABLE_BLOCKS = {
    "missing": "originals_missing",
    "reverifier_unavailable": "reverifier_unavailable",
    "refused": "reverification_refused",
}
#: Keys of a re-verified row's ``binding`` per Gate kind.
_ROW_BINDING_KEYS = {
    "role": {"family_contract_sha256", "plan_sha256", "clock_domain", "conflicts"},
    "G4": {"bundle_sha256", "plan_sha256", "clock_domain", "conflicts"},
    "G5": {"plan_sha256", "clock_domain", "conflicts"},
}
_SEPARATION_STATUSES = ("enforced", "violated", "not_established")
Reverifier = Callable[[dict[str, Any]], dict[str, Any]]


class NfsFamilyEvidenceError(ValueError):
    """The family run or the 0.7.0 document cannot be read without guessing."""


def _canonical_sha256(value: Any) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_bytes())
    except json.JSONDecodeError as exc:
        raise NfsFamilyEvidenceError("not JSON: " + path.name) from exc


def _inside(root: Path, value: Any, label: str, *, directory: bool) -> Path:
    """Resolve a manifest path inside ``root``; refuse escapes and links."""
    if not isinstance(value, str) or not value:
        raise NfsFamilyEvidenceError(label + " must be a relative path")
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise NfsFamilyEvidenceError(label + " must stay inside the run")
    path = root / Path(*relative.parts)
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise NfsFamilyEvidenceError(label + " is a symbolic link")
    if directory and not path.is_dir():
        raise NfsFamilyEvidenceError(label + " is not a directory")
    if not directory and not path.is_file():
        raise NfsFamilyEvidenceError(label + " is not a file")
    return path


def _settings(manifests: list[Path]) -> dict[str, Any]:
    """Capture settings when every raw operation used the same ones, else {}."""
    values = {
        json.dumps(_read_json(m).get("settings"), sort_keys=True) for m in manifests
    }
    if len(values) != 1:
        return {}
    settings = json.loads(values.pop())
    return settings if isinstance(settings, dict) else {}


def envelope_facts(campaign: Path) -> dict[str, Any]:
    """Reduce a G5 envelope campaign to the family's compared fields.

    Args:
        campaign: The G5 campaign directory (``policy.json``, ``bundle.json``,
            ``session/``, ``batches/``).

    Returns:
        A ``reference_facts`` record labelled ``g5-<plan digest prefix>``;
        ``preparation`` is ``explicit_upper_tier_clear`` only when the bundle
        records the prime-then-clear preparation.

    Raises:
        OSError: A required record is missing.
        NfsFamilyEvidenceError: A record is not JSON.
    """
    policy = _read_json(campaign / "policy.json")
    bundle = _read_json(campaign / "bundle.json")
    plan_digest = sha256((campaign / "plan.json").read_bytes()).hexdigest()
    launch = bundle.get("launch") if isinstance(bundle, dict) else None
    clear = (
        isinstance(launch, dict)
        and launch.get("envelope_preparation") == "prime_then_public_cpu_clear"
    )
    byte_policy = policy.get("byte_policy") or {}
    return reference_facts(
        "g5-" + plan_digest[:12],
        bundle,
        _read_json(campaign / "session/actual-runtime.json"),
        _read_json(campaign / "session/runtime-packages.json"),
        _settings(sorted(campaign.glob("batches/*/operation/manifest.json"))),
        quiet_min_ns=policy.get("quiet_min_ns"),
        allowed_shortfall_bytes=byte_policy.get("allowed_shortfall_bytes"),
        allowed_excess_bytes=byte_policy.get("allowed_excess_bytes"),
        preparation="explicit_upper_tier_clear" if clear else None,
    )


def capacity_facts(campaign: Path, serving_policy: Path) -> list[dict[str, Any]]:
    """Reduce each G4 capacity group to the family's compared fields.

    Args:
        campaign: The G4 campaign directory (``bundle.json``, ``groups/``).
        serving_policy: The campaign's serving ``policy.json``.

    Returns:
        One ``reference_facts`` record per capacity group, labelled
        ``g4-<bundle digest prefix>/<group>``. Shortfall and excess are 0
        only for an exact byte policy, else None. A campaign without
        ``groups/`` (a G4 that stopped before its first group), or with a
        group that lacks ``actual-runtime.json`` or ``runtime-packages.json``
        (a G4 that stopped inside a group), gives no records: the family
        comparison is then not made, so G4 cannot pass, and the G4 reader
        still decides that Gate's own row.

    Raises:
        OSError: ``bundle.json`` or the serving policy is missing.
        NfsFamilyEvidenceError: A record is not JSON.
    """
    policy = _read_json(serving_policy)
    exact = policy.get("byte_policy") in EXACT_BYTE_POLICIES
    data = (campaign / "bundle.json").read_bytes()
    bundle = json.loads(data)
    label = "g4-" + sha256(data).hexdigest()[:12]
    rows: list[dict[str, Any]] = []
    groups = campaign / "groups"
    if not groups.is_dir():
        return rows
    for group in sorted(p for p in groups.iterdir() if p.is_dir()):
        runtime = group / "actual-runtime.json"
        packages = group / "runtime-packages.json"
        if not (runtime.is_file() and packages.is_file()):
            return []
        rows.append(
            reference_facts(
                label + "/" + group.name,
                bundle,
                _read_json(runtime),
                _read_json(packages),
                _settings(sorted(group.glob("op-*/manifest.json"))),
                quiet_min_ns=policy.get("quiet_min_ns"),
                allowed_shortfall_bytes=0 if exact else None,
                allowed_excess_bytes=0 if exact else None,
                preparation="capacity_displacement_no_clear",
            )
        )
    return rows


def originals_inventory(root: Path) -> dict[str, Any]:
    """Digest of every regular file under ``root``.

    Args:
        root: Family run directory.

    Returns:
        ``files`` (sorted ``{"path", "sha256", "bytes"}`` with POSIX paths
        relative to ``root``) and ``tree_sha256`` over that list.

    Raises:
        NfsFamilyEvidenceError: The tree holds a symbolic link.
    """
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise NfsFamilyEvidenceError("symbolic link in the run: " + path.name)
        if path.is_file():
            data = path.read_bytes()
            files.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": sha256(data).hexdigest(),
                    "bytes": len(data),
                }
            )
    return {"files": files, "tree_sha256": _canonical_sha256(files)}


def document_provenance(binding: dict[str, Any]) -> str:
    """One provenance for the whole run, derived from the binding rows.

    Args:
        binding: Family binding record.

    Returns:
        ``controlled_capture`` only when every Gate was re-verified with that
        provenance; ``synthetic`` when any row is synthetic; the common value
        when all rows share one other than ``controlled_capture``; otherwise
        ``mixed``. A missing, refused or unavailable Gate therefore never
        yields ``controlled_capture``, whatever its row carries.
    """
    values = [row.get("evidence_provenance") for row in binding["gates"]]
    if all(v == "controlled_capture" for v in values) and all(
        row.get("availability") == "reverified" for row in binding["gates"]
    ):
        return "controlled_capture"
    if "synthetic" in values:
        return "synthetic"
    known = {v for v in values if v is not None}
    if len(known) == 1 and None not in values:
        value = known.pop()
        if value in PROVENANCES and value != "controlled_capture":
            return value
    return "mixed"


def _family_row_blocks(gate: str, comparisons: Any) -> list[dict[str, str]]:
    """Blocks a row's family comparisons imply, in binding order.

    A status ``compare_reference_facts`` cannot return is refused, so an
    unknown or uncompared status never counts as consistent.
    """
    if comparisons is None or comparisons == []:
        if gate in ("G4", "G5"):
            return [{"kind": "gap", "reason": "family_consistency_not_compared"}]
        return []
    if not isinstance(comparisons, list) or not all(
        isinstance(c, dict) and c.get("status") in COMPARISON_STATUSES
        for c in comparisons
    ):
        raise NfsFamilyEvidenceError(gate + " family comparison is malformed")
    statuses = {c["status"] for c in comparisons}
    blocks = []
    if "differs" in statuses:
        blocks.append({"kind": "family", "reason": "family_facts_differ"})
    if "incomplete" in statuses:
        blocks.append({"kind": "gap", "reason": "family_facts_incomplete"})
    return blocks


def _reverified_row_blocks(
    row: dict[str, Any], planned_sha256: Any, contract_sha256: str
) -> list[dict[str, str]]:
    """Blocks a re-verified row implies; refuse digests that contradict it.

    The plan digest (and, for G1-G3, the contract digest) recomputed from the
    originals is compared with the document's execution plan and contract.
    A difference must be listed as a conflict and a listed one must exist.
    Report conflicts cannot be recomputed without the report and are taken
    as written; each still has to appear as a block.
    """
    gate = row["gate"]
    if row["refusal"] is not None:
        raise NfsFamilyEvidenceError(gate + " is re-verified but carries a refusal")
    if not isinstance(row["report_sha256"], str) or not _HEX64.match(
        row["report_sha256"]
    ):
        raise NfsFamilyEvidenceError(gate + " report_sha256 is malformed")
    kind = "role" if gate in ("G1", "G2", "G3") else gate
    binding = row["binding"]
    if not isinstance(binding, dict) or set(binding) != _ROW_BINDING_KEYS[kind]:
        raise NfsFamilyEvidenceError(gate + " row binding is malformed")
    conflicts = binding["conflicts"]
    if (
        not isinstance(conflicts, list)
        or not all(isinstance(c, str) for c in conflicts)
        or conflicts != sorted(set(conflicts))
    ):
        raise NfsFamilyEvidenceError(gate + " row conflicts are malformed")
    expected = {"plan_sha256": (planned_sha256, "execution_plan")}
    if kind == "role":
        expected["family_contract_sha256"] = (contract_sha256, "contract")
    for key, (want, owner) in expected.items():
        differs = binding[key] != want
        if differs != (key + "_differs_from_" + owner in conflicts):
            raise NfsFamilyEvidenceError(
                gate + " " + key + " does not follow from the document " + owner
            )
    blocks = [{"kind": "conflict", "reason": c} for c in conflicts]
    provenance = row["evidence_provenance"]
    if provenance != "controlled_capture":
        blocks.append({"kind": "provenance", "reason": "provenance_" + str(provenance)})
    decision = row["reverified_decision"]
    if decision == "FAIL":
        blocks.append({"kind": "fail", "reason": "decision_fail"})
    elif decision != "PASS":
        blocks.append({"kind": "gap", "reason": "decision_" + str(decision).lower()})
    return blocks


def _check_row(
    row: dict[str, Any], planned_sha256: Any, contract_sha256: str
) -> None:
    """Refuse a binding row whose facts contradict each other or its blocks.

    A row that is not ``reverified`` carries no re-verified fact, carries a
    refusal text exactly when ``refused`` and blocks with its gap reason; a
    re-verified row blocks for every conflict, a non-controlled provenance
    and a decision other than PASS. The row's ``blocks`` must equal the
    blocks these facts imply, in the order ``bind_family_runs`` writes them.
    """
    if set(row) != _ROW_KEYS:
        raise NfsFamilyEvidenceError("binding row has unexpected keys")
    gate = row["gate"]
    blocks = _family_row_blocks(gate, row["family_comparison"])
    availability = row["availability"]
    if availability in _UNAVAILABLE_BLOCKS:
        if any(row[key] is not None for key in _REVERIFIED_FACTS):
            raise NfsFamilyEvidenceError(
                gate + " is " + availability + " but carries re-verified facts"
            )
        refusal = row["refusal"]
        refused = availability == "refused"
        if refused != (isinstance(refusal, str) and bool(refusal)) or (
            not refused and refusal is not None
        ):
            raise NfsFamilyEvidenceError(gate + " refusal does not follow availability")
        blocks.append({"kind": "gap", "reason": _UNAVAILABLE_BLOCKS[availability]})
    elif availability == "reverified":
        blocks.extend(_reverified_row_blocks(row, planned_sha256, contract_sha256))
    else:
        raise NfsFamilyEvidenceError(gate + " availability is unknown")
    if row["blocks"] != blocks:
        raise NfsFamilyEvidenceError(gate + " blocks do not follow from its row")


def _clock_domains_consistent(rows: list[dict[str, Any]]) -> bool | None:
    """True when every row names one clock domain, False when two differ."""
    domains = [
        None if row["binding"] is None else row["binding"].get("clock_domain")
        for row in rows
    ]
    known = [json.dumps(d, sort_keys=True) for d in domains if d is not None]
    if len(set(known)) > 1:
        return False
    return True if len(known) == len(domains) else None


def _redact(value: Any, root: Path) -> Any:
    """Replace the run directory's absolute path in strings with ``<run>``."""
    prefixes = sorted({str(root), str(root.resolve())}, key=len, reverse=True)
    if isinstance(value, str):
        for prefix in prefixes:
            value = re.sub(re.escape(prefix) + r"(?=/|$|\W)", "<run>", value)
        return value
    if isinstance(value, list):
        return [_redact(v, root) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v, root) for k, v in value.items()}
    return value


def read_family_run(root: Path) -> dict[str, Any]:
    """Validate a family run manifest and resolve its paths.

    Args:
        root: Family run directory holding ``family-run.json``.

    Returns:
        ``contract``, ``execution_plan``, ``session_records`` (parsed), and
        ``runs``/``facts`` ready for ``bind_family_runs`` (Gates absent from
        the manifest are missing).

    Raises:
        NfsFamilyEvidenceError: Unknown version or keys, a path outside the
            run, a symbolic link, a missing file or a malformed digest.
        OSError: A file cannot be read.
    """
    root = root.resolve(strict=True)
    manifest = _read_json(_inside(root, "family-run.json", "manifest", directory=False))
    if not isinstance(manifest, dict) or set(manifest) != _MANIFEST_KEYS:
        raise NfsFamilyEvidenceError("family-run.json has unexpected keys")
    if manifest["nfs_family_run_version"] != "0.1.0-experimental":
        raise NfsFamilyEvidenceError("unsupported family run version")
    contract = _read_json(
        _inside(root, manifest["family_contract"], "family_contract", directory=False)
    )
    plan = _read_json(
        _inside(root, manifest["execution_plan"], "execution_plan", directory=False)
    )
    records_value = manifest["session_records"]
    if not isinstance(records_value, list):
        raise NfsFamilyEvidenceError("session_records must be a list")
    records = [
        _read_json(_inside(root, p, "session record", directory=False))
        for p in records_value
    ]
    gates = manifest["gates"]
    if not isinstance(gates, dict) or not set(gates) <= set(_GATE_KEYS):
        raise NfsFamilyEvidenceError("gates must be keyed by G1-G5")
    runs: dict[str, dict[str, Any]] = {}
    facts: dict[str, Any] = {}
    for gate, entry in gates.items():
        if not isinstance(entry, dict) or not set(entry) <= _GATE_KEYS[gate]:
            raise NfsFamilyEvidenceError(gate + " has unexpected keys")
        if "campaign" not in entry:
            raise NfsFamilyEvidenceError(gate + " needs a campaign")
        campaign = _inside(root, entry["campaign"], gate, directory=True)
        run: dict[str, Any] = {"originals": campaign}
        seal = entry.get("seal_sha256")
        if seal is not None:
            if not isinstance(seal, str) or not _HEX64.match(seal):
                raise NfsFamilyEvidenceError(gate + " seal_sha256 is malformed")
            run["seal_sha256"] = seal
        elif gate in ("G1", "G2", "G3"):
            raise NfsFamilyEvidenceError(gate + " needs seal_sha256")
        if gate == "G4":
            for key in ("model_config", "serving_input"):
                if entry.get(key) is not None:
                    run[key] = _inside(root, entry[key], key, directory=False)
            if entry.get("serving_policy") is not None:
                policy = _inside(
                    root, entry["serving_policy"], "serving_policy", directory=False
                )
                facts["G4"] = capacity_facts(campaign, policy)
        if gate == "G5":
            facts["G5"] = envelope_facts(campaign)
        runs[gate] = run
    return {
        "contract": contract,
        "execution_plan": plan,
        "session_records": records,
        "runs": runs,
        "facts": facts,
    }


def build_family_document(
    root: Path,
    run_id: str,
    expected_contract: dict[str, Any] | None = None,
    *,
    reverifiers: dict[str, Reverifier] | None = None,
) -> dict[str, Any]:
    """Re-read one family run and write its evidence 0.7.0 document.

    Args:
        root: Family run directory (see the module docstring).
        run_id: Identifier for the document.
        expected_contract: The frozen family contract the caller expects
            (``ingest --configuration``); the run's contract must equal it.
            None skips that check.
        reverifiers: Gate -> reverifier overrides, for tests; the defaults
            are this package's readers.

    Returns:
        The 0.7.0 document. It stores no Gate verdict: ``binding`` keeps
        ``gateN``/``overall`` at ``not_assessed`` and ``report`` decides them.

    Raises:
        NfsFamilyEvidenceError: Unreadable run, contract mismatch, or a run
            the family binding refuses.
        OSError: A file cannot be read.
    """
    if not isinstance(run_id, str) or not run_id:
        raise NfsFamilyEvidenceError("run_id must be a non-empty string")
    root = Path(root)
    loaded = read_family_run(root)
    contract = loaded["contract"]
    if expected_contract is not None:
        try:
            expected = family_contract_sha256(expected_contract)
        except (NfsFamilyContractError, ValueError, KeyError, TypeError) as exc:
            raise NfsFamilyEvidenceError(
                "--configuration is not a valid family contract"
            ) from exc
        try:
            actual = family_contract_sha256(contract)
        except (NfsFamilyContractError, ValueError, KeyError, TypeError) as exc:
            raise NfsFamilyEvidenceError("run contract is not valid") from exc
        if expected != actual:
            raise NfsFamilyEvidenceError("run contract differs from --configuration")
    try:
        separation = (
            verify_gate_separation(
                loaded["execution_plan"], contract, loaded["session_records"]
            )
            if loaded["session_records"]
            else None
        )
        binding = bind_family_runs(
            contract,
            loaded["execution_plan"],
            loaded["runs"],
            reverifiers=reverifiers,
            reference_facts=loaded["facts"],
            separation=separation,
        )
    except (NfsFamilyBindingError, NfsFamilyContractError, ValueError) as exc:
        raise NfsFamilyEvidenceError("family binding refused: " + str(exc)) from exc
    binding = _redact(json.loads(json.dumps(binding, default=str)), root)
    return {
        "schema_version": "0.7.0",
        "kind": "nfs_family",
        "run_id": run_id,
        "provenance": document_provenance(binding),
        "family_contract": contract,
        "execution_plan": loaded["execution_plan"],
        "binding": binding,
        "originals": originals_inventory(root.resolve()),
        "producer_sources": {"release_anchor": {"status": "not_checked"}},
        "prior_results": "not_inherited",
    }


def validate_family_document(document: Any) -> None:
    """Refuse a 0.7.0 document that is malformed or not self-consistent.

    Checks: exact top-level keys and constants; the contract and execution
    plan digests equal the binding's and the plan is valid for the contract;
    one row per contract Gate, in execution order; each row's availability,
    refusal, re-verified facts, plan and contract digest conflicts and family
    comparisons agree with its ``blocks``; ``blocking`` and
    ``overall_pass_blocked`` follow from the rows; ``clock_domains_consistent``
    and ``separation_status`` follow from the rows and the separation record;
    the binding stores no verdict; ``provenance`` equals the one derived from
    the rows; the originals inventory digest matches its file list. Nothing is
    re-read from originals: a document whose rows were rewritten consistently
    still reports what its rows say, and blocked rows are never PASS.

    Args:
        document: Parsed JSON.

    Raises:
        NfsFamilyEvidenceError: Any check fails.
    """
    if not isinstance(document, dict) or set(document) != _DOCUMENT_KEYS:
        raise NfsFamilyEvidenceError("0.7.0 document has unexpected keys")
    if document["schema_version"] != SCHEMA_VERSION or document["kind"] != "nfs_family":
        raise NfsFamilyEvidenceError("not an nfs_family 0.7.0 document")
    if not isinstance(document["run_id"], str) or not document["run_id"]:
        raise NfsFamilyEvidenceError("run_id must be a non-empty string")
    if document["prior_results"] != "not_inherited":
        raise NfsFamilyEvidenceError("prior results are never inherited")
    binding = document["binding"]
    if not isinstance(binding, dict) or not isinstance(binding.get("gates"), list):
        raise NfsFamilyEvidenceError("binding must be a family binding record")
    try:
        contract_digest = family_contract_sha256(document["family_contract"])
    except (NfsFamilyContractError, ValueError, TypeError) as exc:
        raise NfsFamilyEvidenceError("invalid family contract") from exc
    if binding.get("family_contract_sha256") != contract_digest:
        raise NfsFamilyEvidenceError("binding contract digest differs")
    if binding.get("execution_plan_sha256") != _canonical_sha256(
        document["execution_plan"]
    ):
        raise NfsFamilyEvidenceError("binding execution plan digest differs")
    try:
        validate_execution_plan(document["execution_plan"], document["family_contract"])
    except (ValueError, KeyError, TypeError) as exc:
        raise NfsFamilyEvidenceError("execution plan is not valid for the contract") from exc
    rows = binding["gates"]
    if not all(isinstance(r, dict) and isinstance(r.get("blocks"), list) for r in rows):
        raise NfsFamilyEvidenceError("binding rows are malformed")
    order = list(document["family_contract"]["execution_order"])
    if [r.get("gate") for r in rows] != order:
        raise NfsFamilyEvidenceError("binding rows must follow the contract order")
    planned = {g["gate"]: g["plan_sha256"] for g in document["execution_plan"]["gates"]}
    for row in rows:
        _check_row(row, planned.get(row["gate"]), contract_digest)
    blocking = [r["gate"] + ":" + b["reason"] for r in rows for b in r["blocks"]]
    if binding.get("blocking") != blocking or binding.get(
        "overall_pass_blocked"
    ) != bool(blocking):
        raise NfsFamilyEvidenceError("binding blocks do not follow from its rows")
    if binding.get("clock_domains_consistent") != _clock_domains_consistent(rows):
        raise NfsFamilyEvidenceError("clock domain consistency does not follow")
    separation = binding.get("separation")
    if separation is None:
        status = None
    elif (
        isinstance(separation, dict)
        and separation.get("status") in _SEPARATION_STATUSES
    ):
        status = separation["status"]
    else:
        raise NfsFamilyEvidenceError("separation is malformed")
    if binding.get("separation_status") != status:
        raise NfsFamilyEvidenceError("separation_status does not follow separation")
    if any(binding.get("gate" + g[1]) != "not_assessed" for g in FAMILY_GATES) or (
        binding.get("overall") != "not_assessed"
    ):
        raise NfsFamilyEvidenceError("a 0.7.0 document stores no verdict")
    if document["provenance"] != document_provenance(binding):
        raise NfsFamilyEvidenceError("provenance differs from the binding rows")
    originals = document["originals"]
    if (
        not isinstance(originals, dict)
        or set(originals) != {"files", "tree_sha256"}
        or not isinstance(originals["files"], list)
        or originals["tree_sha256"] != _canonical_sha256(originals["files"])
    ):
        raise NfsFamilyEvidenceError("originals inventory is inconsistent")
    for item in originals["files"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "sha256", "bytes"}
            or not isinstance(item["sha256"], str)
            or not _HEX64.match(item["sha256"])
        ):
            raise NfsFamilyEvidenceError("originals inventory entry is malformed")
    anchor = document["producer_sources"]
    if not isinstance(anchor, dict) or set(anchor) != {"release_anchor"}:
        raise NfsFamilyEvidenceError("producer_sources is malformed")


def _gate_result(gate: str, row: dict[str, Any], status: str) -> str:
    """Qualitative result text; no numbers, so suppressed claims stay so."""
    result = row.get("measured_result") or {}
    if gate == "G3" and isinstance(result, dict) and result.get("outcome"):
        return "admission economics: " + str(result["outcome"])
    if gate == "G5" and status == "PASS" and isinstance(result, dict):
        envelope = result.get("qualified_envelope") or {}
        low = envelope.get("min_concurrency")
        high = envelope.get("max_concurrency")
        if low is not None and high is not None:
            return "qualified levels c%s-c%s" % (low, high)
    return ""


def assess_family_document(document: Any) -> dict[str, Any]:
    """Decide G1-G5 and ``overall`` for one 0.7.0 document.

    Args:
        document: Parsed evidence 0.7.0 JSON.

    Returns:
        A report assessment (``assessment_version`` 0.12.0) with the usual
        ``run_id``, ``overall``, ``performance_claims``, ``gates`` and
        ``validated_envelope`` keys, plus ``provenance``, ``banner`` (None for
        a controlled capture) and ``family`` (the ``nfs_family_report``
        result). A non-controlled run adds ``non_controlled_provenance`` to
        the overall reasons and is never PASS. The validated envelope is set
        only for an overall PASS.

    Raises:
        NfsFamilyEvidenceError: The document fails ``validate_family_document``
            or the family report refuses its binding.
    """
    validate_family_document(document)
    try:
        family = assess_family(copy.deepcopy(document["binding"]))
    except (NfsFamilyReportError, KeyError, TypeError) as exc:
        raise NfsFamilyEvidenceError("family report refused: " + str(exc)) from exc
    provenance = document["provenance"]
    overall = family["overall"]
    reasons = list(family["overall_reasons"])
    banner = None
    if provenance != "controlled_capture":
        reasons.append("non_controlled_provenance")
        banner = SYNTHETIC_BANNER.format(provenance=provenance)
        if overall == "PASS":
            overall = "UNPROVEN"
    family["overall"] = overall
    family["overall_reasons"] = reasons
    rows = {row["gate"]: row for row in document["binding"]["gates"]}
    gates = []
    for index, gate in enumerate(FAMILY_GATES, start=1):
        status = family["gate" + str(index)]
        reason = "; ".join(family["gate_reasons"][gate]) or (
            "re-verified from originals"
        )
        gates.append(
            {
                "id": index,
                "name": GATE_NAMES[index - 1],
                "status": status,
                "reason": reason,
                "result": _gate_result(gate, rows[gate], status),
            }
        )
    envelope = None
    if overall == "PASS":
        qualified = (rows["G5"].get("measured_result") or {}).get(
            "qualified_envelope"
        ) or {}
        envelope = qualified.get("max_concurrency")
    claims = (
        "allowed"
        if overall == "PASS" and family["numeric_performance_claims"] == "allowed"
        else "suppressed"
    )
    family["numeric_performance_claims"] = claims
    return {
        "assessment_version": "0.12.0",
        "run_id": document["run_id"],
        "overall": overall,
        "performance_claims": claims,
        "gates": gates,
        "validated_envelope": {"max_concurrency": envelope},
        "provenance": provenance,
        "banner": banner,
        "family": family,
        "prior_results": "not_inherited",
    }

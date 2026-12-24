# SPDX-License-Identifier: Apache-2.0
"""Experimental five-gate family report (integration step 3, decisions F1-F3).

Reads one ``bind_family_runs`` record and decides each Gate and ``overall``
from it. Nothing is read from originals here: every fact comes from the
binding record, which re-read the originals.

Rules (F2, F3):

* A Gate is PASS only when its row has no block and its re-derived decision
  is PASS; FAIL when the re-derived decision is FAIL and nothing else blocks
  the row; otherwise UNPROVEN.
* ``overall`` is PASS only when all five Gates are PASS, Gate separation is
  ``enforced`` and every Gate's plan names one clock domain. Any Gate FAIL
  makes it FAIL. Anything else is UNPROVEN, including separation
  ``not_established`` or ``violated``.
* ``overall`` reports validity only. Economic and comparison results sit in
  ``economics`` and never change a verdict. Numeric performance claims are
  ``allowed`` only when ``overall`` is PASS and the G3 outcome is
  ``economical``; otherwise ``suppressed``. Allowed claims are the measured
  numbers in this report, not an automatic statement that NFS is faster.
* Gate decision, collection status and API shutdown status are kept apart:
  the latter two are copied from the separation result per Gate and do not
  change any verdict.

This is not a normalized evidence version: ``kvprobe report`` does not read
it (F1).
"""

# Standard
from typing import Any
import json

FAMILY_GATES = ("G1", "G2", "G3", "G4", "G5")
BINDING_VERSION = "0.1.0-experimental"


class NfsFamilyReportError(ValueError):
    """The binding record is not one this report reads."""


def _gate_verdict(row: dict[str, Any]) -> tuple[str, list[str]]:
    """Return a Gate's verdict and the reasons it is not PASS.

    A FAIL counts only for a run with no other block: a FAIL from a missing,
    unbound, foreign-family or non-controlled run is UNPROVEN.
    """
    reasons = [block["kind"] + ":" + block["reason"] for block in row["blocks"]]
    if reasons == ["fail:decision_fail"]:
        return "FAIL", reasons
    if reasons or row["reverified_decision"] != "PASS":
        return "UNPROVEN", reasons or ["decision_" + str(row["reverified_decision"])]
    return "PASS", []


def _economics(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Copy the G2 comparison and the G3 cost result; derive nothing."""
    g2, g3 = rows["G2"]["measured_result"], rows["G3"]["measured_result"]
    return {
        "g2_comparison": g2,
        "g3_cost": g3,
        "g3_outcome": g3.get("outcome") if isinstance(g3, dict) else None,
    }


def assess_family(binding: dict[str, Any]) -> dict[str, Any]:
    """Decide G1-G5 and ``overall`` from one family binding record.

    Args:
        binding: Output of ``kvprobe.nfs_family_binding.bind_family_runs``
            for a contract whose execution order is G1-G5.

    Returns:
        ``nfs_family_report_version``, ``gate1``-``gate5`` and ``overall``
        (PASS/FAIL/UNPROVEN, see the module rules), ``gate_reasons`` per
        Gate, ``overall_reasons``, ``separation_status``,
        ``clock_domains_consistent``, ``economics``,
        ``numeric_performance_claims``, ``execution_status`` (per Gate
        collection and API shutdown status, as recorded), the binding's
        contract and execution-plan digests and ``prior_results:
        not_inherited``.

    Raises:
        NfsFamilyReportError: Unsupported binding version, Gates other than
            G1-G5, or a separation status outside the verifier's values.
    """
    if (
        not isinstance(binding, dict)
        or binding.get("nfs_family_binding_version") != BINDING_VERSION
    ):
        raise NfsFamilyReportError("unsupported family binding record")
    rows = {row["gate"]: row for row in binding["gates"]}
    if [row["gate"] for row in binding["gates"]] != list(FAMILY_GATES):
        raise NfsFamilyReportError("family report needs rows for G1-G5 in order")
    separation = binding["separation_status"]
    if separation not in (None, "enforced", "violated", "not_established"):
        raise NfsFamilyReportError("unknown separation status")
    verdicts, gate_reasons = {}, {}
    for gate in FAMILY_GATES:
        verdicts[gate], gate_reasons[gate] = _gate_verdict(rows[gate])
    overall_reasons = [
        gate + ":" + verdicts[gate] for gate in FAMILY_GATES if verdicts[gate] != "PASS"
    ]
    if separation != "enforced":
        overall_reasons.append("separation_" + str(separation))
    if binding["clock_domains_consistent"] is not True:
        overall_reasons.append(
            "clock_domains_"
            + {False: "differ", None: "unknown"}[binding["clock_domains_consistent"]]
        )
    if "FAIL" in verdicts.values():
        overall = "FAIL"
    elif overall_reasons:
        overall = "UNPROVEN"
    else:
        overall = "PASS"
    economics = _economics(rows)
    claims = (
        "allowed"
        if overall == "PASS" and economics["g3_outcome"] == "economical"
        else "suppressed"
    )
    copied = (binding["separation"] or {}).get("gates") or []
    execution = {
        row["gate"]: {
            "collection_status": row.get("collection_status"),
            "api_shutdown_status": row.get("api_shutdown_status"),
        }
        for row in copied
    }
    return {
        "nfs_family_report_version": "0.1.0-experimental",
        "family_contract_sha256": binding["family_contract_sha256"],
        "execution_plan_sha256": binding["execution_plan_sha256"],
        **{"gate" + gate[1]: verdicts[gate] for gate in FAMILY_GATES},
        "overall": overall,
        "gate_reasons": gate_reasons,
        "overall_reasons": overall_reasons,
        "separation_status": separation,
        "clock_domains_consistent": binding["clock_domains_consistent"],
        "economics": json.loads(json.dumps(economics)),
        "numeric_performance_claims": claims,
        "execution_status": execution,
        "prior_results": "not_inherited",
    }

# SPDX-License-Identifier: Apache-2.0
"""Normalize five-gate evidence into a claim-safe report."""

# Standard
from dataclasses import dataclass
import math
from statistics import median
from typing import Any

# Local
from .configuration import ConfigurationError, validate_registry
from .tier_scope import ScopeError, reject_legacy_scope
from .scope_contract import validate_scope_bindings
from .nfs_policy import NfsPolicyError, judge_request


class EvidenceError(ValueError):
    """Raised when normalized evidence is malformed or incomplete."""


def _object(parent: dict[str, Any], name: str) -> dict[str, Any]:
    """Return a required child object.

    Args:
        parent: Parent mapping.
        name: Required child field.

    Returns:
        Child mapping.

    Raises:
        EvidenceError: If the child is missing or is not an object.
    """
    value = parent.get(name)
    if not isinstance(value, dict):
        raise EvidenceError(f"{name} must be an object")
    return value


def _numbers(parent: dict[str, Any], name: str) -> list[float]:
    """Return a required non-empty list of finite numbers.

    Args:
        parent: Parent mapping.
        name: Required list field.

    Returns:
        Values converted to floats.

    Raises:
        EvidenceError: If the field is malformed.
    """
    value = parent.get(name)
    if not isinstance(value, list) or not value:
        raise EvidenceError(f"{name} must be a non-empty list")
    if not all(
        isinstance(item, (int, float))
        and not isinstance(item, bool)
        and math.isfinite(float(item))
        and float(item) >= 0
        for item in value
    ):
        raise EvidenceError(f"{name} must contain finite non-negative numbers")
    return [float(item) for item in value]


_GATE_NAMES = (
    "Serving Tier Verification",
    "Single-hit retrieval break-even",
    "Admission cost",
    "Capacity justification",
    "Operating envelope",
)
#: Optional Gate 4 split of ``fallback`` by whether the entry's store write was
#: observed earlier in the sweep; both keys or neither.
_FALLBACK_SPLIT = (
    "fallback_store_write_observed",
    "fallback_store_write_not_observed",
)
#: Evidence versions whose contract includes ``_FALLBACK_SPLIT``.
_FALLBACK_SPLIT_VERSIONS = frozenset({"0.3.2"})
#: Evidence versions whose contract includes ``envelope.request_cacheable_tokens``.
_REQUEST_TOKENS_VERSIONS = frozenset({"0.3.1", "0.3.2"})
_SOURCES = {"target_tier", "upper_tier", "recompute"}
_GRANULARITIES = {"per_request", "per_batch", "per_run"}
_CONFIDENCE_LEVELS = {"direct", "corroborating", "heuristic"}
#: Confidence that can support a Gate 1 PASS when the counter is filtered to the
#: target device. A heuristic attribution never can.
_PASSING_CONFIDENCE = {"direct", "corroborating"}
#: Output contract of the assessment. 0.5.0: a gate passes when its measurement
#: is valid; what the measurement found (break-even, economics, necessity,
#: envelope) is a separate ``result`` that never changes the verdict. 0.5.1
#: added Gate 3/4 count context. 0.6.0 includes every classified reuse attempt
#: in Gate 3 repayment; Gate 4 keeps its overflow-count result. 0.6.1 states
#: the Gate 5 result at batch level (the counters cover a batch, not a request)
#: and names the per-request input size when the evidence records it. 0.6.2
#: no longer says the producer's records show whether a Gate 4 store or load
#: failed: they can separate no observed write from write activity without an
#: established retrieval, which does not place the entry on the target device.
#: 0.6.3 reads that split when the evidence carries it: a Gate 4 result or
#: FAIL reason with fallbacks beyond capacity states how many followed an
#: observed store write of the same entry and where to look first. Verdicts
#: are unchanged. 0.6.4 refuses ``envelope.request_cacheable_tokens`` in a
#: document that declares a version without it, as that version's schema does.
#: 0.7.0 changes two verdicts from PASS to UNPROVEN: a Gate 3 block that keeps
#: successful samples only, and a Gate 4 sweep that overflowed without its
#: classification counts. Documents with every attempt and the counts are
#: judged as before. 0.7.1 adds the staging-pool cause to the Gate 4 text that
#: describes fallbacks beyond capacity, unless every fallback points to the
#: store path. Verdicts are unchanged.
#: Next incompatible boundary: new NFS scope declarations under legacy versions
#: are refused instead of being silently assessed as block-device evidence.
ASSESSMENT_VERSION = "0.8.0"
_GATE_STATUSES = {"PASS", "FAIL", "UNPROVEN", "SKIP_UNSUPPORTED", "INVALID"}
_FATAL_SCOPES = {"measurement"}


def _non_empty_text(parent: dict[str, Any], name: str) -> str:
    """Return a required non-empty string."""
    value = parent.get(name)
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"{name} must be a non-empty string")
    return value


def _non_negative_number(parent: dict[str, Any], name: str) -> float:
    """Return a required finite non-negative number."""
    value = parent.get(name)
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
        or float(value) < 0
    ):
        raise EvidenceError(f"{name} must be a finite non-negative number")
    return float(value)


def _finite_number(parent: dict[str, Any], name: str) -> float:
    """Return a required finite number, including a negative observation."""
    value = parent.get(name)
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(float(value))
    ):
        raise EvidenceError(f"{name} must be a finite number")
    return float(value)


def _gate_v0_2(
    gate_id: int, status: str, reason: str
) -> dict[str, int | str]:
    """Build one gate verdict.

    Args:
        gate_id: Gate number, 1 to 5.
        status: One of the gate statuses.
        reason: Why the measurement is or is not valid.

    Returns:
        The verdict. ``result`` starts empty; a valid measurement of gates 2 to
        5 later states what it found there.

    Raises:
        EvidenceError: If the status is unknown.
    """
    if status not in _GATE_STATUSES:
        raise EvidenceError(f"unknown gate status: {status}")
    return {
        "id": gate_id,
        "name": _GATE_NAMES[gate_id - 1],
        "status": status,
        "reason": reason,
        "result": "",
    }


def _availability(section: dict[str, Any], name: str) -> tuple[bool, str]:
    """Validate one section's support declaration."""
    availability = _object(section, "availability")
    status = availability.get("status")
    if status == "supported":
        return True, ""
    if status != "unsupported":
        raise EvidenceError(
            f"{name}.availability.status must be 'supported' or 'unsupported'"
        )
    reason_code = _non_empty_text(availability, "reason_code")
    detail = _non_empty_text(availability, "detail")
    return False, f"{reason_code}: {detail}"


def _artifact_ids(payload: dict[str, Any]) -> set[str]:
    """Validate provenance and return declared artifact identifiers."""
    provenance = _object(payload, "provenance")
    normalized_by = _object(provenance, "normalized_by")
    _non_empty_text(normalized_by, "adapter")
    _non_empty_text(normalized_by, "version")
    artifacts = provenance.get("artifacts")
    if not isinstance(artifacts, list):
        raise EvidenceError("provenance.artifacts must be a list")
    identifiers: set[str] = set()
    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            raise EvidenceError(f"provenance artifact {index} must be an object")
        artifact_id = _non_empty_text(artifact, "id")
        _non_empty_text(artifact, "kind")
        digest = _non_empty_text(artifact, "sha256")
        invalid_character = any(
            character not in "0123456789abcdef" for character in digest
        )
        if len(digest) != 64 or invalid_character:
            raise EvidenceError(
                f"provenance artifact {artifact_id} sha256 must be 64 "
                "lowercase hex characters"
            )
        if artifact_id in identifiers:
            raise EvidenceError(f"duplicate provenance artifact id: {artifact_id}")
        identifiers.add(artifact_id)
    return identifiers


def _artifact_refs(
    parent: dict[str, Any], artifact_ids: set[str], context: str
) -> list[str]:
    """Validate artifact references against provenance."""
    references = parent.get("artifact_refs")
    if (
        not isinstance(references, list)
        or not references
        or not all(isinstance(reference, str) and reference for reference in references)
    ):
        raise EvidenceError(f"{context}.artifact_refs must be a non-empty string list")
    unknown = sorted(set(references) - artifact_ids)
    if unknown:
        raise EvidenceError(
            f"{context} references unknown artifacts: {', '.join(unknown)}"
        )
    return references


def _fatal_observations(
    payload: dict[str, Any], artifact_ids: set[str]
) -> list[dict[str, Any]]:
    """Validate and return fatal observations."""
    validity = _object(payload, "validity")
    observations = validity.get("fatal_observations")
    if not isinstance(observations, list):
        raise EvidenceError("validity.fatal_observations must be a list")
    for index, observation in enumerate(observations):
        if not isinstance(observation, dict):
            raise EvidenceError(f"fatal observation {index} must be an object")
        _non_empty_text(observation, "code")
        scope = _non_empty_text(observation, "scope")
        if scope not in _FATAL_SCOPES:
            raise EvidenceError(f"fatal observation {index} has unknown scope: {scope}")
        _artifact_refs(observation, artifact_ids, f"fatal observation {index}")
    return observations


def _invalid_assessment(
    run_id: str,
    observations: list[dict[str, Any]],
    assessment_version: str = ASSESSMENT_VERSION,
) -> dict[str, Any]:
    """Return a claim-suppressed assessment for a fatally invalid run."""
    codes = ", ".join(str(observation["code"]) for observation in observations)
    reason = f"fatal measurement observation: {codes}"
    return {
        "assessment_version": assessment_version,
        "run_id": run_id,
        "overall": "INVALID",
        "performance_claims": "suppressed",
        "gates": [
            _gate_v0_2(index, "INVALID", reason) for index in range(1, 6)
        ],
        "validated_envelope": {"max_concurrency": None},
    }


def _warmup_note(section: dict[str, Any], artifact_ids: set[str]) -> str:
    """Return the Gate 1 reason suffix for warm-ups that moved no tier bytes.

    Warm-ups never change the verdict. When some moved no bytes, the suffix
    says so, because the measured rows alone would hide that the tier missed
    the first reuse.

    Args:
        section: The attribution section.
        artifact_ids: Artifact identifiers declared in provenance.

    Returns:
        An empty string, or a ``; ...`` suffix for the reason.

    Raises:
        EvidenceError: If ``warmup_observations`` is malformed.
    """
    if "warmup_observations" not in section:
        return ""
    warmups = _object(section, "warmup_observations")
    counts: dict[str, int] = {}
    for name in ("requests", "moved_no_bytes"):
        value = warmups.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise EvidenceError(
                f"attribution.warmup_observations.{name} must be a non-negative integer"
            )
        counts[name] = value
    if counts["moved_no_bytes"] > counts["requests"]:
        raise EvidenceError(
            "attribution.warmup_observations.moved_no_bytes exceeds requests"
        )
    _artifact_refs(warmups, artifact_ids, "attribution.warmup_observations")
    if counts["moved_no_bytes"] == 0:
        return ""
    return (
        f"; note: {counts['moved_no_bytes']}/{counts['requests']} warm-up requests "
        "moved no bytes from the tier (excluded from the verdict) — the tier did "
        "not serve every first reuse, as an admission policy that stores a block "
        "only on its second use would produce"
    )


def _capacity_classification_counts(
    section: dict[str, Any],
    overflow: bool,
    tier_reached: bool,
    schema_version: str,
) -> tuple[dict[str, int], dict[str, int]] | None:
    """Validate optional Gate 4 classification totals.

    Evidence written before the current ingest correction carries only the two
    Gate 4 booleans. New evidence also retains enough counts to prove that every
    retrieval was classified and that the booleans describe the rows beyond the
    declared upper-tier capacity. When the producer kept per-request records,
    both blocks also split ``fallback`` into ``fallback_store_write_observed``
    and ``fallback_store_write_not_observed``.

    Args:
        section: Normalized capacity evidence.
        overflow: Recorded upper-tier overflow flag.
        tier_reached: Recorded target-tier service flag.
        schema_version: The document's declared evidence version; only
            versions in ``_FALLBACK_SPLIT_VERSIONS`` may carry the split.

    Returns:
        Overall and beyond-capacity counts, or ``None`` for legacy evidence.
        The split keys appear in both only when the evidence carries them.

    Raises:
        EvidenceError: If counts are incomplete, inconsistent, or malformed,
            or the fallback split is partial, does not add up to
            ``fallback``, or appears in a version that does not define it.
    """
    names = ("classification_counts", "overflow_classification_counts")
    present = [name in section for name in names]
    if not any(present):
        return None
    if not all(present):
        raise EvidenceError(
            "capacity classification_counts and overflow_classification_counts "
            "must appear together"
        )

    fields = (
        "retrievals_expected",
        "upper_tier_served",
        "target_tier_served",
        "fallback",
        "miss",
    )
    split_fields = _FALLBACK_SPLIT
    first = section.get(names[0])
    has_split = isinstance(first, dict) and any(
        field in first for field in split_fields
    )
    if has_split and schema_version not in _FALLBACK_SPLIT_VERSIONS:
        raise EvidenceError(
            f"capacity fallback split is not part of evidence {schema_version}; "
            f"it requires schema_version {', '.join(sorted(_FALLBACK_SPLIT_VERSIONS))}"
        )
    expected_fields = fields + split_fields if has_split else fields
    normalized: list[dict[str, int]] = []
    for name in names:
        value = section.get(name)
        if not isinstance(value, dict) or set(value) != set(expected_fields):
            detail = ", ".join(expected_fields)
            raise EvidenceError(
                f"capacity.{name} must contain exactly {detail}"
            )
        counts: dict[str, int] = {}
        for field in expected_fields:
            count = value.get(field)
            if (
                not isinstance(count, int)
                or isinstance(count, bool)
                or count < 0
            ):
                raise EvidenceError(
                    f"capacity.{name}.{field} must be a non-negative integer"
                )
            counts[field] = count
        classified = sum(counts[field] for field in fields[1:])
        if classified != counts["retrievals_expected"]:
            raise EvidenceError(
                f"capacity.{name} classified {classified} retrievals but expected "
                f"{counts['retrievals_expected']}"
            )
        if has_split and sum(counts[field] for field in split_fields) != (
            counts["fallback"]
        ):
            raise EvidenceError(
                f"capacity.{name} fallback split does not add up to fallback"
            )
        normalized.append(counts)

    totals, beyond = normalized
    for field in expected_fields:
        if beyond[field] > totals[field]:
            raise EvidenceError(
                f"capacity overflow count {field} exceeds the sweep total"
            )
    if overflow != (beyond["retrievals_expected"] > 0):
        raise EvidenceError(
            "capacity upper_tier_overflow_observed contradicts overflow counts"
        )
    if tier_reached != (beyond["target_tier_served"] > 0):
        raise EvidenceError(
            "capacity target_tier_served contradicts overflow target-tier counts"
        )
    return totals, beyond


@dataclass(frozen=True)
class _Gate1Request:
    """How one validated attribution request bears on Gate 1.

    Attributes:
        target: The request is attributed to the target tier.
        correct: The request's answer was correct.
        per_request: The request was observed in its own interval.
        passing_confidence: The observation is ``direct`` or ``corroborating``.
        filtered: The counter is filtered to the target device.
        expected_known: The expected byte count is above zero.
        byte_match: Observed bytes are within the tolerance of expected bytes.
        moved_nothing: Expected bytes are known and none were observed.
        below_expected: Observed bytes are below the tolerance band.
        above_expected: Observed bytes are above the tolerance band.
    """

    target: bool
    correct: bool
    per_request: bool
    passing_confidence: bool
    filtered: bool
    expected_known: bool
    byte_match: bool
    moved_nothing: bool
    below_expected: bool
    above_expected: bool

    @property
    def attributable(self) -> bool:
        """Correct, observed in its own interval, at a confidence that can pass."""
        return self.correct and self.per_request and self.passing_confidence

    @property
    def proven(self) -> bool:
        """An attributable target-tier request with matching filtered bytes."""
        return self.target and self.attributable and self.filtered and self.byte_match

    @property
    def violation(self) -> bool:
        """Evidence that contradicts tier service for this request.

        A wrong answer always counts. For a target-tier request, so do no bytes
        at all; fewer bytes than expected in the request's own interval, which
        holds for any counter, because an unfiltered counter only adds other
        devices' bytes; and more bytes than expected on a counter filtered to
        the target device. More bytes on an unfiltered counter prove nothing
        either way.
        """
        if not self.correct:
            return True
        if not self.target:
            return False
        return (
            self.moved_nothing
            or (self.per_request and self.below_expected)
            or (self.per_request and self.filtered and self.above_expected)
        )


def _gate1_request(request: dict[str, Any], tolerance: float) -> _Gate1Request:
    """Classify one attribution request that has already been validated.

    Args:
        request: One entry of ``attribution.requests``.
        tolerance: Allowed fraction between expected and observed bytes.

    Returns:
        The request's Gate 1 classification.
    """
    attribution = request["attribution"]
    expected = float(request["expected_bytes"])
    observed = float(request["observed_bytes"])
    lower = expected * (1 - tolerance)
    upper = expected * (1 + tolerance)
    return _Gate1Request(
        target=request["source"] == "target_tier",
        correct=request["correct"] is True,
        per_request=attribution["granularity"] == "per_request",
        passing_confidence=attribution["confidence"] in _PASSING_CONFIDENCE,
        filtered=attribution["target_device_filtered"] is True,
        expected_known=expected > 0,
        byte_match=expected > 0 and lower <= observed <= upper,
        moved_nothing=expected > 0 and observed == 0,
        below_expected=observed < lower,
        above_expected=observed > upper,
    )


def _assess_attribution_v0_2(
    section: dict[str, Any], artifact_ids: set[str]
) -> dict[str, Any]:
    """Assess v0.2 request attribution evidence."""
    corroborating = section.get("corroborating_observations", [])
    if not isinstance(corroborating, list):
        raise EvidenceError("attribution.corroborating_observations must be a list")
    for index, observation in enumerate(corroborating):
        if not isinstance(observation, dict):
            raise EvidenceError(
                f"corroborating attribution observation {index} must be an object"
            )
        _non_empty_text(observation, "provider")
        if observation.get("granularity") not in {"per_batch", "per_run"}:
            raise EvidenceError(
                f"corroborating attribution observation {index} must be "
                "per_batch or per_run"
            )
        _non_negative_number(observation, "observed_bytes")
        _artifact_refs(
            observation,
            artifact_ids,
            f"corroborating attribution observation {index}",
        )
    supported, reason = _availability(section, "attribution")
    if not supported:
        return _gate_v0_2(1, "SKIP_UNSUPPORTED", reason)
    tolerance = section.get("tolerance_fraction", 0.10)
    if (
        not isinstance(tolerance, (int, float))
        or isinstance(tolerance, bool)
        or not 0 <= float(tolerance) <= 1
    ):
        raise EvidenceError("attribution.tolerance_fraction must be between 0 and 1")
    requests = section.get("requests")
    if not isinstance(requests, list) or not requests:
        raise EvidenceError("attribution.requests must be a non-empty list")

    target_count = 0
    proven_count = 0
    attributable_count = 0
    violated_count = 0
    direct_count = 0
    # Byte agreement is reported apart from attribution strength; these counts say
    # whether the tier moved the expected bytes or nothing at all (a phantom tier).
    byte_match_count = 0
    no_bytes_count = 0
    for index, request in enumerate(requests):
        if not isinstance(request, dict):
            raise EvidenceError(f"attribution request {index} must be an object")
        _non_empty_text(request, "id")
        source = request.get("source")
        if source not in _SOURCES:
            raise EvidenceError(f"attribution request {index} has an invalid source")
        if not isinstance(request.get("correct"), bool):
            raise EvidenceError(f"attribution request {index}.correct must be boolean")
        attribution = _object(request, "attribution")
        _non_empty_text(attribution, "provider")
        granularity = attribution.get("granularity")
        confidence = attribution.get("confidence")
        if granularity not in _GRANULARITIES:
            raise EvidenceError(
                f"attribution request {index} has an invalid granularity"
            )
        if confidence not in _CONFIDENCE_LEVELS:
            raise EvidenceError(f"attribution request {index} has invalid confidence")
        if not isinstance(attribution.get("target_device_filtered"), bool):
            raise EvidenceError(
                f"attribution request {index}.target_device_filtered must be boolean"
            )
        _artifact_refs(attribution, artifact_ids, f"attribution request {index}")
        _non_negative_number(request, "expected_bytes")
        _non_negative_number(request, "observed_bytes")
        classified = _gate1_request(request, float(tolerance))
        attributable_count += int(classified.attributable)
        violated_count += int(classified.violation)
        if not classified.target:
            continue
        target_count += 1
        byte_match_count += int(classified.byte_match)
        no_bytes_count += int(classified.moved_nothing)
        proven_count += int(classified.proven)
        direct_count += int(classified.proven and confidence == "direct")

    if target_count == 0 or violated_count > 0:
        status = "FAIL"
    elif attributable_count == len(requests) and proven_count == target_count:
        status = "PASS"
    else:
        status = "UNPROVEN"
    grade = ""
    if proven_count:
        grade = " (direct)" if direct_count == proven_count else " (corroborated)"
    reason = (
        f"{proven_count}/{target_count} target-tier requests have per-request, "
        f"target-device-filtered byte evidence{grade}; "
        f"{attributable_count}/{len(requests)} request intervals have qualifying "
        "per-request observations; "
        f"{byte_match_count}/{target_count} target-tier requests match expected "
        f"bytes; {no_bytes_count}/{target_count} moved no bytes from the tier"
    )
    if status == "UNPROVEN":
        reason += (
            "; evidence is insufficient, not a measured failure — record a "
            "counter filtered to the tier's device for each request"
        )
    reason += _warmup_note(section, artifact_ids)
    return _gate_v0_2(1, status, reason)


@dataclass(frozen=True)
class Gate1NextStep:
    """One reason a Gate 1 result is not ``PASS``, and what to do about it.

    Attributes:
        title: Short name of the finding; ``docs/GATE1.md`` lists every title.
        kind: ``Observed`` for a measured violation, ``Missing`` for absent evidence.
        finding: What the evidence shows or lacks, with counts.
        why: Why the finding keeps Gate 1 from passing.
        action_kind: ``Check`` after a violation, ``Next`` for missing evidence.
        action: What to check or collect next.
        limit: What the finding does not show.
        see: Repository documents, as ``path`` or ``path#anchor``.
    """

    title: str
    kind: str
    finding: str
    why: str
    action_kind: str
    action: str
    limit: str
    see: tuple[str, ...]


def _gate1_section(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], float]:
    """Return the validated attribution requests and their byte tolerance."""
    section = payload["evidence"]["attribution"]
    return section["requests"], float(section.get("tolerance_fraction", 0.10))


def gate1_next_steps(
    payload: dict[str, Any], assessment: dict[str, Any]
) -> tuple[Gate1NextStep, ...]:
    """Explain a Gate 1 ``FAIL`` or ``UNPROVEN`` as findings and next steps.

    The steps restate what the evidence shows; they never change a verdict,
    the claim state or an exit code, and they do not name a cause the evidence
    cannot show. Measured violations come first, then missing evidence. Every
    applicable finding is listed, so one problem does not hide another.

    Args:
        payload: Evidence that :func:`assess_evidence` accepted.
        assessment: The result of :func:`assess_evidence` for ``payload``.

    Returns:
        The steps, or an empty tuple when Gate 1 is ``PASS``,
        ``SKIP_UNSUPPORTED`` or ``INVALID``.
    """
    gate1 = assessment["gates"][0]
    if gate1["status"] not in {"FAIL", "UNPROVEN"}:
        return ()
    if payload.get("schema_version") == "0.7.0":
        # The family report lists every Gate's reasons itself.
        return ()
    if payload.get("schema_version") in {"0.4.0", "0.5.0", "0.6.0"}:
        return (Gate1NextStep(
            title="NFS service evidence", kind="Observed or unavailable",
            finding=gate1["reason"],
            why=("NFS payload needs request, file-layout and "
                 "counter-scope evidence together."),
            action_kind="Check",
            action=("the request reason codes and retained source, file, "
                    "namespace and counter originals."),
            limit=("Mount counters do not prove server SSD reads "
                   "or GPU-direct transport."),
            see=("docs/NFS-RDMA-EXPERIMENTAL.md",),
        ),)
    requests, tolerance = _gate1_section(payload)
    classified = [_gate1_request(request, tolerance) for request in requests]
    targets = [item for item in classified if item.target]
    total, target_total = len(classified), len(targets)
    band = f"{tolerance * 100:g}%"
    steps: list[Gate1NextStep] = []

    wrong = sum(not item.correct for item in classified)
    if wrong:
        steps.append(
            Gate1NextStep(
                title="Wrong output",
                kind="Observed",
                finding=f"{wrong}/{total} requests returned a wrong answer.",
                why="every recorded request must return a correct answer, "
                "regardless of its source.",
                action_kind="Check",
                action="the failing requests' outputs against their expected answers. "
                "If only cache hits differ and their bytes matched, read the "
                "cold-hit note before blaming the tier.",
                limit="a wrong answer does not show which component changed it.",
                see=("docs/FAILURE-CATALOG.md#cold-hit-completions",),
            )
        )
    nothing = sum(item.moved_nothing for item in targets)
    if nothing:
        steps.append(
            Gate1NextStep(
                title="Tier device read nothing",
                kind="Observed",
                finding=f"{nothing}/{target_total} target-tier requests moved no "
                "bytes from the tier's device.",
                why="they are attributed to the tier, but its device read nothing "
                "in their intervals.",
                action_kind="Check",
                action="whether the entries were written to the device, and whether "
                "a GPU-resident staging buffer or an upper tier answered instead.",
                limit="zero bytes alone does not show which of these happened.",
                see=(
                    "docs/FAILURE-CATALOG.md#2-the-phantom-tier--a-run-that-never-"
                    "touched-the-device-principle",
                    "docs/FAILURE-CATALOG.md#staging-buffer-full",
                ),
            )
        )
    short = sum(
        item.per_request and item.below_expected and not item.moved_nothing
        for item in targets
    )
    if short:
        steps.append(
            Gate1NextStep(
                title="Fewer bytes than expected",
                kind="Observed",
                finding=f"{short}/{target_total} target-tier requests read fewer "
                f"bytes than expected in their own intervals, beyond the {band} "
                "tolerance.",
                why="the device delivered at most part of the KV, so the rest came "
                "from elsewhere, or the expected bytes are wrong.",
                action_kind="Check",
                action="the expected bytes against the live serving settings (model "
                "revision, dtype, chunk size, parallelism), and whether these "
                "were partial hits.",
                limit="fewer bytes do not show where the rest of the KV came from.",
                see=("docs/GEOMETRY.md",),
            )
        )
    excess = sum(
        item.per_request and item.filtered and item.above_expected for item in targets
    )
    if excess:
        steps.append(
            Gate1NextStep(
                title="More bytes than expected on the tier's device",
                kind="Observed",
                finding=f"{excess}/{target_total} target-tier requests read more "
                f"bytes than expected, beyond the {band} tolerance, on a counter "
                "filtered to the tier's device.",
                why="other I/O on the same device was counted with them, or the "
                "expected bytes are too small.",
                action_kind="Check",
                action="that nothing else used the device during the intervals "
                "(a dedicated disk; tier-check T2), and the expected bytes.",
                limit="more bytes do not show which of the two it was.",
                see=("docs/TIER-CHECK.md", "docs/GEOMETRY.md"),
            )
        )
    if not targets:
        steps.append(
            Gate1NextStep(
                title="No target-tier request",
                kind="Missing",
                finding="a request attributed to the target tier; the run has none.",
                why="Gate 1 judges the requests the run says the tier served; "
                "with none there is nothing to verify.",
                action_kind="Check",
                action="that the run read back entries the tier stores after the "
                "upper tiers were cleared, and that the producer labels those "
                "requests target_tier.",
                limit="a run without tier reads says nothing about the tier.",
                see=("docs/CHECKLIST.md", "docs/EVIDENCE.md#serving-tier-verification"),
            )
        )
    unfiltered = sum(not item.filtered for item in targets)
    if unfiltered:
        steps.append(
            Gate1NextStep(
                title="Counter not filtered to the tier's device",
                kind="Missing",
                finding=f"byte evidence filtered to the tier's device for "
                f"{unfiltered}/{target_total} target-tier requests.",
                why="a counter that is not filtered to the device can include other "
                "devices' I/O, so matching bytes do not show that this device "
                "served the request.",
                action_kind="Next",
                action="record a counter filtered to the tier's device for each "
                "request's interval, and keep the device mapping and how the "
                "counter was read.",
                limit="a device filter alone does not separate a request's I/O from "
                "other I/O on the same device.",
                see=("docs/EXTERNAL-RUNS.md#reaching-gate-1-pass",),
            )
        )
    batched = sum(not item.per_request for item in classified)
    if batched:
        steps.append(
            Gate1NextStep(
                title="Not observed per request",
                kind="Missing",
                finding=f"an observation of each request's own interval for "
                f"{batched}/{total} requests, which are observed per batch or "
                "per run.",
                why="a batch or run total cannot show which request read the bytes.",
                action_kind="Next",
                action="read the counter at the start and end of each request.",
                limit="per-request intervals still need a quiet device to exclude "
                "other I/O.",
                see=("docs/GATE1.md#3-collect-evidence",),
            )
        )
    heuristic = sum(
        item.per_request and not item.passing_confidence for item in classified
    )
    if heuristic:
        steps.append(
            Gate1NextStep(
                title="Heuristic attribution",
                kind="Missing",
                finding=f"a direct or corroborating observation for "
                f"{heuristic}/{total} requests, which rest on a heuristic.",
                why="a heuristic infers where the KV came from; Gate 1 needs bytes "
                "observed outside the serving framework.",
                action_kind="Next",
                action="observe those requests with a device counter or a trace "
                "instead of inferring their source.",
                limit="a corroborating counter can still include other traffic.",
                see=("docs/EVIDENCE.md#serving-tier-verification",),
            )
        )
    unknown = sum(not item.expected_known for item in targets)
    if unknown:
        steps.append(
            Gate1NextStep(
                title="No expected bytes",
                kind="Missing",
                finding=f"expected bytes for {unknown}/{target_total} target-tier "
                "requests.",
                why="without an expected payload the observed bytes cannot be "
                "compared.",
                action_kind="Next",
                action="derive the expected bytes per request from the model and "
                "the serving settings with kvprobe geometry.",
                limit="expected bytes are arithmetic and hold only for the live "
                "serving settings.",
                see=("docs/GEOMETRY.md",),
            )
        )
    return tuple(steps)


def _next_step_lines(step: Gate1NextStep) -> list[str]:
    """Return the labelled lines of one step, without numbering or indentation."""
    return [
        f"{step.kind}: {step.finding}",
        f"Why it matters: {step.why}",
        f"{step.action_kind}: {step.action}",
        f"Limit: {step.limit}",
        "See: " + ", ".join(step.see),
    ]


def _assess_v0_2(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply the capability-aware v0.2 evidence contract."""
    run_id = _non_empty_text(payload, "run_id")
    artifact_ids = _artifact_ids(payload)
    fatal = _fatal_observations(payload, artifact_ids)
    if fatal:
        return _invalid_assessment(run_id, fatal)

    evidence = _object(payload, "evidence")
    gate1 = _assess_attribution_v0_2(_object(evidence, "attribution"), artifact_ids)

    gate1_status = str(gate1["status"])
    break_even = _object(evidence, "break_even")
    break_even_supported, reason = _availability(break_even, "break_even")
    retrieval_p50: float | None = None
    recompute_p50: float | None = None
    if break_even_supported:
        retrieval_p50 = median(_numbers(break_even, "retrieval_ttft_s"))
        recompute_p50 = median(_numbers(break_even, "recompute_ttft_s"))
    if not break_even_supported:
        gate2 = _gate_v0_2(2, "SKIP_UNSUPPORTED", reason)
    elif gate1_status == "SKIP_UNSUPPORTED":
        gate2 = _gate_v0_2(
            2,
            "SKIP_UNSUPPORTED",
            "Gate 1 is unsupported here, so the retrieval timings cannot be "
            "tier-verified",
        )
    elif gate1_status != "PASS":
        gate2 = _gate_v0_2(
            2,
            "UNPROVEN",
            f"the retrieval timings are not tier-verified (Gate 1 {gate1_status}); "
            "the break-even cannot be established",
        )
    else:
        gate2 = _gate_v0_2(
            2,
            "PASS",
            "retrieval and recompute were measured on tier-verified requests",
        )

    admission = _object(evidence, "admission")
    admission_supported, reason = _availability(admission, "admission")
    store_cost: float | None = None
    expected_reuses: float | None = None
    reuses_to_repay: float | None = None
    attempt_counts: dict[str, int] | None = None
    realized_saving: float | None = None
    if not admission_supported:
        gate3 = _gate_v0_2(3, "SKIP_UNSUPPORTED", reason)
    elif gate2["status"] == "SKIP_UNSUPPORTED":
        gate3 = _gate_v0_2(
            3, "SKIP_UNSUPPORTED", "break-even evidence is unavailable"
        )
    else:
        store_cost = _non_negative_number(admission, "store_cost_s")
        expected_reuses = _non_negative_number(admission, "expected_reuses")
        all_attempts = admission.get("calculation_basis") == "all_attempts"
        if all_attempts:
            attempt_counts = _admission_attempt_counts(admission)
            realized_saving = _finite_number(
                admission, "realized_reuse_saving_s"
            )
        elif any(
            field in admission
            for field in (
                "calculation_basis",
                "attempt_counts",
                "realized_reuse_saving_s",
            )
        ):
            raise EvidenceError(
                "all-attempt admission evidence must use calculation_basis "
                "all_attempts and include its saving and counts"
            )
        if (
            gate2["status"] != "PASS"
            or retrieval_p50 is None
            or recompute_p50 is None
        ):
            gate3 = _gate_v0_2(
                3,
                "UNPROVEN",
                f"the saving per reuse is not established (Gate 2 {gate2['status']})",
            )
        elif attempt_counts is not None and attempt_counts["unattributed"] > 0:
            gate3 = _gate_v0_2(
                3,
                "UNPROVEN",
                f"{attempt_counts['unattributed']} of "
                f"{attempt_counts['attempted']} reuse attempts could not be "
                "classified; every attempt must remain attributable",
            )
        elif realized_saving is not None:
            reuses_to_repay = (
                store_cost / realized_saving if realized_saving > 0 else math.inf
            )
            gate3 = _gate_v0_2(
                3,
                "PASS",
                "every admission/reuse attempt was classified and retained; "
                "target-tier hits, fallbacks, and store-unattributed attempts all "
                "contribute to realized reuse saving; host-wide nvidia-fs activity "
                "shows presence, not target-device exclusivity",
            )
        else:
            gate3 = _gate_v0_2(
                3,
                "UNPROVEN",
                "admission economics rest on successful samples only: attempts "
                "without an observed write or read were left out, so the realized "
                "decision is not shown; Gate 3 needs every attempt "
                "(calculation_basis all_attempts)"
                + _admission_samples_note(admission),
            )

    capacity = _object(evidence, "capacity")
    capacity_supported, reason = _availability(capacity, "capacity")
    overflow = False
    tier_reached = False
    capacity_counts: tuple[dict[str, int], dict[str, int]] | None = None
    if capacity_supported:
        overflow = capacity.get("upper_tier_overflow_observed") is True
        tier_reached = capacity.get("target_tier_served") is True
        capacity_counts = _capacity_classification_counts(
            capacity, overflow, tier_reached, str(payload.get("schema_version"))
        )
        if overflow and not tier_reached:
            direction = ""
            note = ""
            if capacity_counts is not None:
                direction = _fallback_direction(capacity_counts[1])
                note = _staging_pool_note(capacity_counts[1], linked=bool(direction))
            gate4 = _gate_v0_2(
                4,
                "FAIL",
                "the upper tier overflowed but no retrieval was served by the "
                "target tier" + (f" — {direction}" if direction else "") + note,
            )
        elif overflow and capacity_counts is None:
            gate4 = _gate_v0_2(
                4,
                "UNPROVEN",
                "the upper tier overflowed and at least one retrieval was served "
                "by the target tier, but the classification counts were not "
                "recorded, so how much of the overflow the tier served is not "
                "shown; Gate 4 needs classification_counts and "
                "overflow_classification_counts",
            )
        else:
            gate4 = _gate_v0_2(
                4,
                "PASS",
                "every retrieval in the working-set sweep was classified",
            )
    else:
        gate4 = _gate_v0_2(4, "SKIP_UNSUPPORTED", reason)

    envelope = _object(evidence, "envelope")
    envelope_supported, reason = _availability(envelope, "envelope")
    validated_concurrency: int | None = None
    normalized_levels: list[dict[str, int]] = []
    request_tokens: int | None = None
    if envelope_supported:
        normalized_levels = _envelope_levels(envelope)
        request_tokens = _envelope_request_tokens(
            envelope, str(payload.get("schema_version"))
        )
        for level in normalized_levels:
            if level["requests"] > 0 and level["target_tier_served"] == level["requests"]:
                validated_concurrency = level["concurrency"]
            else:
                break
        empty = [level["concurrency"] for level in normalized_levels if level["requests"] == 0]
        if empty:
            gate5 = _gate_v0_2(
                5,
                "UNPROVEN",
                "no requests were measured at concurrency "
                + ", ".join(str(value) for value in empty),
            )
        elif validated_concurrency is None:
            gate5 = _gate_v0_2(
                5,
                "FAIL",
                "the target tier was not fully served even at the lowest "
                f"concurrency ({normalized_levels[0]['concurrency']})",
            )
        else:
            gate5 = _gate_v0_2(
                5,
                "PASS",
                "every declared concurrency level was measured with per-level "
                "tier evidence",
            )
    else:
        gate5 = _gate_v0_2(5, "SKIP_UNSUPPORTED", reason)

    gates = [gate1, gate2, gate3, gate4, gate5]
    statuses = {str(gate["status"]) for gate in gates}
    if "INVALID" in statuses:
        overall = "INVALID"
    elif "FAIL" in statuses:
        overall = "FAIL"
    elif "UNPROVEN" in statuses:
        overall = "UNPROVEN"
    elif "SKIP_UNSUPPORTED" in statuses:
        overall = "PARTIAL"
    else:
        overall = "PASS"

    # Results describe what a valid measurement found. They never change a
    # verdict, and their numbers are shown only when every gate passed.
    if gate2["status"] == "PASS" and retrieval_p50 is not None and recompute_p50 is not None:
        text, detail = _break_even_result(retrieval_p50, recompute_p50)
        gate2["result"] = f"{text} ({detail})" if overall == "PASS" else text
    if (
        gate3["status"] == "PASS"
        and expected_reuses is not None
        and reuses_to_repay is not None
    ):
        text, detail = _admission_result(expected_reuses, reuses_to_repay)
        gate3["result"] = (
            f"{text} ({detail})" if overall == "PASS" and detail else text
        ) + _admission_attempts_note(admission)
    if gate4["status"] == "PASS":
        gate4["result"] = _capacity_result(overflow, capacity_counts)
    if gate5["status"] == "PASS":
        gate5["result"] = _envelope_result(
            normalized_levels, validated_concurrency, request_tokens
        )

    assessment: dict[str, Any] = {
        "assessment_version": ASSESSMENT_VERSION,
        "run_id": run_id,
        "overall": overall,
        "performance_claims": "allowed" if overall == "PASS" else "suppressed",
        "gates": gates,
        "validated_envelope": {"max_concurrency": validated_concurrency},
    }
    if overall == "PASS":
        assessment["performance"] = {
            "retrieval_ttft_p50_s": retrieval_p50,
            "recompute_ttft_p50_s": recompute_p50,
            "reuses_to_repay": reuses_to_repay,
        }
    return assessment


def _envelope_levels(envelope: dict[str, Any]) -> list[dict[str, int]]:
    """Validate and sort the envelope levels.

    Args:
        envelope: The ``envelope`` evidence block.

    Returns:
        Levels with integer ``concurrency``, ``requests`` and
        ``target_tier_served``, in ascending concurrency.

    Raises:
        EvidenceError: If the levels are missing or malformed.
    """
    levels = envelope.get("levels")
    if not isinstance(levels, list) or not levels:
        raise EvidenceError("envelope.levels must be a non-empty list")
    normalized: list[dict[str, int]] = []
    for index, level in enumerate(levels):
        if not isinstance(level, dict):
            raise EvidenceError(f"envelope level {index} must be an object")
        values = (
            level.get("concurrency"),
            level.get("requests"),
            level.get("target_tier_served"),
        )
        if not all(
            isinstance(value, int) and not isinstance(value, bool) and value >= 0
            for value in values
        ):
            raise EvidenceError(
                f"envelope level {index} requires non-negative integer "
                "concurrency, requests, and target_tier_served"
            )
        normalized.append(
            {
                "concurrency": int(level["concurrency"]),
                "requests": int(level["requests"]),
                "target_tier_served": int(level["target_tier_served"]),
            }
        )
    return sorted(normalized, key=lambda level: level["concurrency"])


def _envelope_request_tokens(
    envelope: dict[str, Any], schema_version: str
) -> int | None:
    """Return the per-request input size an envelope was measured at.

    Args:
        envelope: The ``envelope`` evidence block.
        schema_version: The document's declared evidence version; only
            versions in ``_REQUEST_TOKENS_VERSIONS`` may carry the field.

    Returns:
        ``request_cacheable_tokens`` when recorded, else None (a version
        without the field, or a run whose rows did not record it).

    Raises:
        EvidenceError: If the field is present but not a positive integer,
            or appears in a version that does not define it.
    """
    if "request_cacheable_tokens" not in envelope:
        return None
    if schema_version not in _REQUEST_TOKENS_VERSIONS:
        raise EvidenceError(
            "envelope.request_cacheable_tokens is not part of evidence "
            f"{schema_version}; it requires schema_version "
            f"{' or '.join(sorted(_REQUEST_TOKENS_VERSIONS))}"
        )
    value = envelope["request_cacheable_tokens"]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise EvidenceError(
            "envelope.request_cacheable_tokens must be a positive integer"
        )
    return value


def _break_even_result(retrieval_p50: float, recompute_p50: float) -> tuple[str, str]:
    """Describe what a valid break-even measurement found.

    Args:
        retrieval_p50: Median guaranteed-hit retrieval TTFT, seconds.
        recompute_p50: Median recompute TTFT, seconds.

    Returns:
        ``(finding, numbers)``. The caller shows the numbers only when every
        gate passed.
    """
    numbers = f"retrieval {retrieval_p50:.4f} s vs recompute {recompute_p50:.4f} s"
    if retrieval_p50 < recompute_p50:
        return (
            "retrieval beats recompute on a single hit: offloading pays at this context",
            numbers,
        )
    return (
        "retrieval does not beat recompute: offloading efficiency is low at this context",
        numbers,
    )


def _admission_attempt_counts(admission: dict[str, Any]) -> dict[str, int]:
    """Validate and return Gate 3 all-attempt outcome counts."""
    counts = admission.get("attempt_counts")
    fields = (
        "attempted",
        "target_tier",
        "fallback",
        "store_unattributed",
        "unattributed",
    )
    if not isinstance(counts, dict) or not all(
        isinstance(counts.get(field), int)
        and not isinstance(counts.get(field), bool)
        and counts[field] >= (1 if field == "attempted" else 0)
        for field in fields
    ):
        raise EvidenceError(
            "admission attempt_counts must hold non-negative integers and at "
            "least one attempted reuse"
        )
    classified = sum(counts[field] for field in fields if field != "attempted")
    if classified != counts["attempted"]:
        raise EvidenceError("admission attempt_counts do not add up")
    return {field: counts[field] for field in fields}


def _admission_attempts_note(admission: dict[str, Any]) -> str:
    """Return the Gate 3 result suffix that states what the decision rests on.

    Args:
        admission: The all-attempt ``admission`` evidence block.

    Returns:
        The outcome counts of every attempt.

    Raises:
        EvidenceError: If the counts are malformed or do not add up.
    """
    counts = _admission_attempt_counts(admission)
    return (
        f"; all {counts['attempted']} attempts included: "
        f"{counts['target_tier']} target-tier, {counts['fallback']} fallback, "
        f"{counts['store_unattributed']} store-unattributed"
    )


def _admission_samples_note(admission: dict[str, Any]) -> str:
    """Return the Gate 3 reason suffix that states how many stores the cost rests on.

    Sample counts are integrity facts, not performance numbers, so the reason for
    a successful-sample block names them whatever the overall verdict.

    Args:
        admission: The ``admission`` evidence block.

    Returns:
        ``""`` for evidence without ``sample_counts``, otherwise a clause such as
        ``"; store cost from 3 of 10 samples, 7 dropped ..."``.

    Raises:
        EvidenceError: If the counts are malformed or do not add up.
    """
    counts = admission.get("sample_counts")
    if counts is None:
        return ""
    if not isinstance(counts, dict) or not all(
        isinstance(counts.get(field), int)
        and not isinstance(counts.get(field), bool)
        and counts[field] >= 0
        for field in ("requested", "valid", "dropped")
    ):
        raise EvidenceError("admission sample_counts must hold non-negative integers")
    if counts["valid"] + counts["dropped"] != counts["requested"]:
        raise EvidenceError("admission sample_counts do not add up")
    if counts["dropped"] == 0:
        return f"; store cost from all {counts['valid']} samples"
    note = (
        f"; store cost from {counts['valid']} of {counts['requested']} samples, "
        f"{counts['dropped']} dropped for want of an observed device write"
    )
    if counts["dropped"] > counts["valid"]:
        note += " — most stores showed no write, so read the cost as low-confidence"
    return note


def _fallback_direction(beyond: dict[str, int]) -> str:
    """Say where to look first for the fallbacks beyond the upper tier's capacity.

    Args:
        beyond: Beyond-capacity classification counts.

    Returns:
        A clause naming how many fallbacks followed an observed store write of
        the same entry and which path to check first, or an empty string when
        the counts carry no fallback split or no fallback beyond capacity.
    """
    if _FALLBACK_SPLIT[0] not in beyond or beyond["fallback"] == 0:
        return ""
    fallbacks = beyond["fallback"]
    observed = beyond["fallback_store_write_observed"]
    missing = beyond["fallback_store_write_not_observed"]
    load_path = (
        "the load path and the staging pool "
        "(docs/FAILURE-CATALOG.md#staging-buffer-full)"
    )
    if missing == 0:
        subject = (
            "the fallback" if observed == 1 else f"all {observed} fallbacks"
        )
        found = (
            f"{subject} followed an observed store write of the same entry "
            f"earlier in the sweep, so look first at {load_path}"
        )
    elif observed == 0:
        subject = (
            "the fallback did not" if missing == 1
            else f"none of the {missing} fallbacks"
        )
        found = (
            f"{subject} follow{'' if missing == 1 else 'ed'} an observed store "
            "write of the same entry, so look first at the store path"
        )
    else:
        found = (
            f"{observed} of the {fallbacks} fallbacks followed an observed store "
            f"write of the same entry earlier in the sweep and {missing} did not, "
            f"so check both {load_path} and the store path"
        )
    misses = beyond["miss"]
    note = ""
    if misses:
        note = (
            "; the miss is not split this way" if misses == 1
            else f"; the {misses} misses are not split this way"
        )
    return (
        f"{found}{note}; the write counter is host-wide, so an observed write "
        "does not show that an entry reached the target device"
    )


def _staging_pool_note(beyond: dict[str, int], linked: bool) -> str:
    """Name the staging-pool cause where it can explain the fallbacks beyond capacity.

    A staging pool still held by the serving stack makes a load fail without a
    device fault (docs/FAILURE-CATALOG.md#staging-buffer-full). The note is left
    out when there is no fallback beyond capacity, and when the fallback split
    shows that none followed an observed store write: that direction already
    points to the store path.

    Args:
        beyond: Beyond-capacity classification counts.
        linked: Whether the text it follows already links the catalog entry.

    Returns:
        A clause starting with ``"; "``, or an empty string.
    """
    if beyond["fallback"] == 0:
        return ""
    if _FALLBACK_SPLIT[0] in beyond and beyond["fallback_store_write_observed"] == 0:
        return ""
    link = "" if linked else " (docs/FAILURE-CATALOG.md#staging-buffer-full)"
    return (
        "; a staging pool still held by the serving stack can cause such "
        f"fallbacks{link}, so these counts alone do not show a device fault"
    )


def _capacity_result(
    overflow: bool, counts: tuple[dict[str, int], dict[str, int]] | None
) -> str:
    """Describe what a valid capacity sweep found, with the counts behind it.

    Args:
        overflow: Whether the upper tier overflowed in the sweep.
        counts: Overall and beyond-capacity classification counts. ``None``
            only for a sweep that never overflowed, in evidence written before
            the counts were recorded.

    Returns:
        The Gate 4 result sentence.

    Raises:
        EvidenceError: If the sweep overflowed and carries no counts; such a
            sweep is not a valid measurement and has no result.
    """
    if not overflow:
        return (
            "the upper tier never overflowed in the swept range: the tier's "
            "necessity is not shown for this workload"
        )
    if counts is None:
        raise EvidenceError(
            "a capacity sweep that overflowed has no result without its "
            "classification counts"
        )
    beyond = counts[1]
    lost = beyond["fallback"] + beyond["miss"]
    served = beyond["target_tier_served"]
    total = beyond["retrievals_expected"]
    if lost == 0:
        return (
            f"the upper tier overflowed and the target tier served the overflow "
            f"({served} of {total} retrievals beyond its capacity; the rest stayed in "
            "the upper tier): the tier is needed beyond the upper tier's capacity"
        )
    direction = _fallback_direction(beyond)
    if direction:
        return (
            f"the upper tier overflowed, but beyond its capacity the target tier "
            f"served only {served} of {total} retrievals and {lost} fell back to "
            "recompute or missed: the tier is needed there but did not serve what "
            f"overflowed — {direction}"
            + _staging_pool_note(beyond, linked=True)
        )
    return (
        f"the upper tier overflowed, but beyond its capacity the target tier served "
        f"only {served} of {total} retrievals and {lost} fell back to recompute or "
        "missed: the tier is needed there but did not serve what overflowed — "
        "before relying on it, read the producer's per-request store and "
        "retrieval records where it keeps them: they can separate a store with "
        "no observed write from one with write activity observed but retrieval "
        "not established, and observed write activity alone does not show that "
        "an entry reached the target device"
        + _staging_pool_note(beyond, linked=False)
    )


def _admission_result(
    expected_reuses: float, reuses_to_repay: float
) -> tuple[str, str]:
    """Describe what a valid all-attempt admission-cost measurement found.

    Args:
        expected_reuses: Reuses the workload expects per admitted entry.
        reuses_to_repay: Reuses needed to repay one admission; infinite when
            reuse saves nothing.

    Returns:
        ``(finding, numbers)``; ``numbers`` is empty when there is no finite
        repayment to state. The caller shows the numbers only when every gate
        passed.
    """
    if not math.isfinite(reuses_to_repay):
        return (
            "decision: NOT_ECONOMICAL — reuse saves nothing, so admission is "
            "never repaid",
            "",
        )
    numbers = f"expected reuses {expected_reuses:.2f}; reuses to repay {reuses_to_repay:.2f}"
    if expected_reuses >= reuses_to_repay:
        return (
            "decision: ECONOMICAL — admission is repaid within the expected reuses",
            numbers,
        )
    return (
        "decision: NOT_ECONOMICAL — admission needs more reuses than the "
        "workload expects",
        numbers,
    )


def _envelope_result(
    levels: list[dict[str, int]],
    validated_concurrency: int | None,
    request_tokens: int | None,
) -> str:
    """Describe the operating envelope a valid concurrency sweep found.

    The tier counters are read around a whole batch, so the sentence speaks of
    batches: a request is credited as target-tier served only when its batch
    met the tier byte check and every response in it was correct. Requests in
    a batch that did not are *not credited*; the evidence cannot say where
    each of them was served from, so the sentence does not claim they left
    the tier.

    Args:
        levels: Validated levels in ascending concurrency.
        validated_concurrency: The highest level at and below which every
            request was credited as target-tier served.
        request_tokens: Cacheable tokens per request, when the evidence
            records it. The envelope holds only for that input size.

    Returns:
        The Gate 5 result sentence.
    """
    size = f" at {request_tokens:,} tokens/request" if request_tokens else ""
    beyond = [level for level in levels if level["concurrency"] > (validated_concurrency or 0)]
    if not beyond:
        return (
            "every measured batch met its tier-byte and correctness checks "
            f"through concurrency {validated_concurrency}{size}; the envelope's "
            "upper bound was not reached"
        )
    total = sum(level["requests"] for level in beyond)
    uncredited = sum(level["requests"] - level["target_tier_served"] for level in beyond)
    return (
        "every measured batch met its tier-byte and correctness checks through "
        f"concurrency {validated_concurrency}{size}; above it, {uncredited} of "
        f"{total} requests were in batches that did not, so they are not "
        "credited to the target tier: validated envelope is concurrency "
        f"{validated_concurrency}"
    )


def _bound_configuration_id(
    value: Any,
    registry: dict[str, str],
    context: str,
) -> str:
    """Validate and return one configuration binding."""
    if not isinstance(value, str) or not value.strip():
        raise EvidenceError(f"{context} must name a configuration ID")
    if value not in registry:
        raise EvidenceError(f"{context} names unknown configuration: {value}")
    return value


def _section_binding(
    section: dict[str, Any],
    value: Any,
    registry: dict[str, str],
    context: str,
) -> str | None:
    """Validate a section binding, including unsupported sections."""
    supported, _ = _availability(section, context)
    if supported:
        return _bound_configuration_id(value, registry, context)
    if value is not None:
        raise EvidenceError(f"unsupported {context} binding must be null")
    return None


def _validate_bindings_v0_3(
    evidence: dict[str, Any],
    bindings: Any,
    registry: dict[str, str],
) -> set[str]:
    """Validate complete measurement-to-configuration bindings."""
    if not isinstance(bindings, dict):
        raise EvidenceError("bindings must be an object")
    expected_binding_keys = {
        "attribution_requests",
        "break_even",
        "admission",
        "capacity",
        "envelope_levels",
    }
    if set(bindings) != expected_binding_keys:
        raise EvidenceError(
            "bindings must contain exactly attribution_requests, break_even, "
            "admission, capacity, and envelope_levels"
        )
    used: set[str] = set()

    attribution = _object(evidence, "attribution")
    attribution_supported, _ = _availability(attribution, "attribution")
    request_bindings = bindings.get("attribution_requests")
    if not isinstance(request_bindings, list):
        raise EvidenceError("bindings.attribution_requests must be a list")
    if attribution_supported:
        requests = attribution.get("requests")
        if not isinstance(requests, list) or not requests:
            raise EvidenceError("attribution.requests must be a non-empty list")
        request_ids: list[str] = []
        for index, request in enumerate(requests):
            if not isinstance(request, dict):
                raise EvidenceError(f"attribution request {index} must be an object")
            request_ids.append(_non_empty_text(request, "id"))
        if len(set(request_ids)) != len(request_ids):
            raise EvidenceError("attribution request IDs must be unique")
        bound_requests: dict[str, str] = {}
        for index, binding in enumerate(request_bindings):
            if not isinstance(binding, dict):
                raise EvidenceError(
                    f"attribution request binding {index} must be an object"
                )
            if set(binding) != {"request_id", "configuration_id"}:
                raise EvidenceError(
                    f"attribution request binding {index} has unexpected keys"
                )
            request_id = _non_empty_text(binding, "request_id")
            if request_id in bound_requests:
                raise EvidenceError(
                    f"duplicate attribution request binding: {request_id}"
                )
            bound_requests[request_id] = _bound_configuration_id(
                binding.get("configuration_id"),
                registry,
                f"attribution request {request_id} binding",
            )
        if set(bound_requests) != set(request_ids):
            raise EvidenceError(
                "attribution request bindings must exactly cover request IDs"
            )
        used.update(bound_requests.values())
    elif request_bindings:
        raise EvidenceError(
            "unsupported attribution must have no request bindings"
        )

    for name in ("break_even", "admission", "capacity"):
        configuration_id = _section_binding(
            _object(evidence, name), bindings.get(name), registry, name
        )
        if configuration_id is not None:
            used.add(configuration_id)

    envelope = _object(evidence, "envelope")
    envelope_supported, _ = _availability(envelope, "envelope")
    level_bindings = bindings.get("envelope_levels")
    if not isinstance(level_bindings, list):
        raise EvidenceError("bindings.envelope_levels must be a list")
    if envelope_supported:
        levels = envelope.get("levels")
        if not isinstance(levels, list) or not levels:
            raise EvidenceError("envelope.levels must be a non-empty list")
        by_index: dict[int, str] = {}
        for position, binding in enumerate(level_bindings):
            if not isinstance(binding, dict):
                raise EvidenceError(
                    f"envelope level binding {position} must be an object"
                )
            if set(binding) != {"level_index", "configuration_id"}:
                raise EvidenceError(
                    f"envelope level binding {position} has unexpected keys"
                )
            index = binding.get("level_index")
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or index < 0
                or index in by_index
            ):
                raise EvidenceError(
                    f"envelope level binding {position} has an invalid index"
                )
            by_index[index] = _bound_configuration_id(
                binding.get("configuration_id"),
                registry,
                f"envelope level {index} binding",
            )
        if set(by_index) != set(range(len(levels))):
            raise EvidenceError(
                "envelope level bindings must exactly cover level indexes"
            )
        used.update(by_index.values())
    elif level_bindings:
        raise EvidenceError("unsupported envelope must have no level bindings")
    return used


def _assess_v0_3(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply v0.2 gates after enforcing a single experiment configuration."""
    run_id = _non_empty_text(payload, "run_id")
    artifact_ids = _artifact_ids(payload)
    try:
        registry = validate_registry(payload.get("configurations"))
    except ConfigurationError as exc:
        raise EvidenceError(str(exc)) from exc
    fatal = _fatal_observations(payload, artifact_ids)
    if fatal:
        bindings = payload.get("bindings")
        if bindings != {
            "attribution_requests": [],
            "break_even": None,
            "admission": None,
            "capacity": None,
            "envelope_levels": [],
        }:
            raise EvidenceError(
                "fatal v0.3 evidence requires empty measurement bindings"
            )
        assessment = _invalid_assessment(run_id, fatal)
        assessment["configurations"] = registry
        return assessment

    evidence = _object(payload, "evidence")
    used = _validate_bindings_v0_3(
        evidence, payload.get("bindings"), registry
    )
    if len(used) != 1:
        configurations = ", ".join(sorted(used)) or "none"
        assessment = _invalid_assessment(
            run_id,
            [
                {
                    "code": "configuration_mismatch",
                    "scope": "measurement",
                }
            ],
        )
        assessment["configurations"] = registry
        assessment["configuration_mismatch"] = {
            "bound_configuration_ids": sorted(used),
            "reason": (
                "measured evidence must bind exactly one configuration; "
                f"found {configurations}"
            ),
        }
        return assessment

    assessment = _assess_v0_2(payload)
    configuration_id = next(iter(used))
    assessment["configuration"] = {
        "id": configuration_id,
        "fingerprint": registry[configuration_id],
    }
    return assessment


def _assess_v0_4(payload: dict[str, Any]) -> dict[str, Any]:
    """Assess the first NFS-service contract; Gates 2–5 remain unmeasured."""
    required = {
        "schema_version",
        "run_id",
        "provenance",
        "validity",
        "configurations",
        "bindings",
    }
    if not required <= set(payload) or set(payload) - required - {
        "evidence",
        "description",
    }:
        raise EvidenceError("unexpected or missing evidence 0.4.0 fields")
    run_id = _non_empty_text(payload, "run_id")
    artifact_ids = _artifact_ids(payload)
    try:
        registry = validate_registry(
            payload.get("configurations"), evidence_version="0.4.0"
        )
    except ConfigurationError as exc:
        raise EvidenceError(str(exc)) from exc
    fatal = _fatal_observations(payload, artifact_ids)
    empty = {
        "attribution_requests": [],
        "break_even": None,
        "admission": None,
        "capacity": None,
        "envelope_levels": [],
    }
    if fatal:
        if payload["bindings"] != empty:
            raise EvidenceError(
                "fatal 0.4.0 evidence requires empty measurement bindings"
            )
        result = _invalid_assessment(run_id, fatal)
        result["configurations"] = registry
        return result
    evidence = _object(payload, "evidence")
    names = {"attribution", "break_even", "admission", "capacity", "envelope"}
    if set(evidence) != names:
        raise EvidenceError("evidence 0.4.0 must declare all five sections")
    for name in names - {"attribution"}:
        section = _object(evidence, name)
        supported, _ = _availability(section, name)
        if supported or set(section) != {"availability"}:
            raise EvidenceError("evidence 0.4.0 checkpoint supports Gate 1 only")
        availability = section["availability"]
        if set(availability) != {"status", "reason_code", "detail"}:
            raise EvidenceError("unexpected unmeasured section fields")
    used = _validate_bindings_v0_3(evidence, payload["bindings"], registry)
    try:
        validate_scope_bindings(payload)
    except ScopeError as exc:
        raise EvidenceError(str(exc)) from exc
    section = evidence["attribution"]
    if set(section) - {"availability", "requests", "tolerance_fraction"}:
        raise EvidenceError("unexpected NFS attribution section fields")
    tolerance = section.get("tolerance_fraction", 0)
    if type(tolerance) not in (int, float) or tolerance != 0:
        raise EvidenceError("NFS identity mapping uses zero byte tolerance")
    supported, detail = _availability(section, "attribution")
    kinds = {entry["id"]: entry["kind"] for entry in payload["provenance"]["artifacts"]}
    bindings = {
        x["request_id"]: x["configuration_id"]
        for x in payload["bindings"]["attribution_requests"]
    }
    configurations = {x["id"]: x["parameters"] for x in payload["configurations"]}
    outcomes = []
    for request in section.get("requests", []):
        configuration_id = bindings[request["id"]]
        configuration = configurations[configuration_id]
        try:
            outcome = judge_request(request, kinds, registry[configuration_id])
        except NfsPolicyError as exc:
            raise EvidenceError(str(exc)) from exc
        expected = request["expected_bytes"]
        if (
            expected is not None
            and expected != configuration["kv_geometry"]["bytes_per_chunk"]
        ):
            raise EvidenceError("NFS reference request must bind one configured chunk")
        if (
            configuration["measurement"]["concurrency"] != [1]
            and outcome["status"] != "INVALID"
        ):
            outcome = {
                "status": "UNPROVEN",
                "reason_code": "nonserial_configuration",
                "reason": "NFS checkpoint covers serial requests only",
            }
        outcomes.append({"request_id": request["id"], **outcome})
    if len(used) > 1:
        result = _invalid_assessment(
            run_id, [{"code": "configuration_mismatch", "scope": "measurement"}]
        )
        result["configurations"] = registry
        return result
    if not supported:
        gate1 = _gate_v0_2(1, "SKIP_UNSUPPORTED", detail)
    else:
        order = {"INVALID": 0, "FAIL": 1, "UNPROVEN": 2, "PASS": 3}
        worst = min(outcomes, key=lambda row: order[row["status"]])
        count = sum(row["status"] == "PASS" for row in outcomes)
        gate1 = _gate_v0_2(
            1,
            worst["status"],
            f"{count}/{len(outcomes)} NFS requests verified; " + worst["reason"],
        )
    gates = [gate1] + [
        _gate_v0_2(
            index, "SKIP_UNSUPPORTED", "not measured by the NFS Gate 1 checkpoint"
        )
        for index in range(2, 6)
    ]
    overall = (
        gate1["status"]
        if gate1["status"] in {"INVALID", "FAIL", "UNPROVEN"}
        else "PARTIAL"
    )
    result = {
        "assessment_version": ASSESSMENT_VERSION,
        "run_id": run_id,
        "overall": overall,
        "performance_claims": "suppressed",
        "gates": gates,
        "validated_envelope": {"max_concurrency": None},
        "nfs_requests": outcomes,
    }
    if len(used) == 1:
        configuration_id = next(iter(used))
        result["configuration"] = {
            "id": configuration_id,
            "fingerprint": registry[configuration_id],
        }
    return result


def assess_evidence(payload: Any) -> dict[str, Any]:
    """Apply the versioned five-gate contract to normalized evidence.

    Args:
        payload: Parsed normalized evidence JSON.

    Returns:
        Assessment with gate verdicts and claim-suppression state.

    Raises:
        EvidenceError: If the schema version is unsupported or evidence is malformed.
    """
    if not isinstance(payload, dict):
        raise EvidenceError("top-level evidence must be an object")
    schema_version = payload.get("schema_version")
    if schema_version in {"0.1.0", "0.2.0"}:
        raise EvidenceError(
            f"unsupported evidence schema_version {schema_version}; re-normalize the "
            "measurement run with 'kvprobe ingest' to produce 0.3.2 "
            "(see docs/EVIDENCE.md)"
        )
    if schema_version in {"0.3.0", "0.3.1", "0.3.2"}:
        try:
            reject_legacy_scope(payload)
        except ScopeError as exc:
            raise EvidenceError(str(exc)) from exc
        return _assess_v0_3(payload)
    if schema_version == "0.4.0":
        return _assess_v0_4(payload)
    if schema_version == "0.5.0":
        # Local: preserve the independent 0.4.0 evaluator unchanged.
        from .nfs_timing import assess_nfs_timing

        try:
            return assess_nfs_timing(payload, _assess_v0_4)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise EvidenceError(str(exc)) from exc
    if schema_version == "0.6.0":
        from .nfs_admission import assess_nfs_admission

        try:
            return assess_nfs_admission(payload, assess_evidence)
        except (ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
            raise EvidenceError(str(exc)) from exc
    if schema_version == "0.7.0":
        from .nfs_family_evidence import (
            NfsFamilyEvidenceError,
            assess_family_document,
        )
        try:
            return assess_family_document(payload)
        except (NfsFamilyEvidenceError, KeyError, TypeError) as exc:
            raise EvidenceError(str(exc)) from exc
    raise EvidenceError(
        "schema_version must be '0.3.0', '0.3.1', '0.3.2', '0.4.0', "
        "'0.5.0', '0.6.0' or '0.7.0'; "
        "normalize runs with 'kvprobe ingest'"
    )


def render_text(
    assessment: dict[str, Any],
    readings: dict[str, Any] | None = None,
    next_steps: tuple[Gate1NextStep, ...] = (),
) -> str:
    """Render an assessment for a terminal.

    Args:
        assessment: Result returned by :func:`assess_evidence`.
        readings: Optional compute_readings result; omitted by default.
        next_steps: Result of :func:`gate1_next_steps`; nothing is added when empty.

    Returns:
        Plain-text report.
    """
    lines = [
        *([str(assessment["banner"])] if assessment.get("banner") else []),
        f"Run: {assessment['run_id']}",
        f"Overall: {str(assessment['overall']).upper()}",
        f"Performance claims: {str(assessment['performance_claims']).upper()}",
    ]
    configuration = assessment.get("configuration")
    if isinstance(configuration, dict):
        lines.append(
            f"Configuration: {configuration['id']} ({configuration['fingerprint']})"
        )
    mismatch = assessment.get("configuration_mismatch")
    if isinstance(mismatch, dict):
        lines.append(
            "Configuration mismatch: "
            + ", ".join(str(item) for item in mismatch["bound_configuration_ids"])
        )
    for gate in assessment["gates"]:
        lines.append(
            f"Gate {gate['id']} {gate['name']}: "
            f"{str(gate['status']).upper()} — {gate['reason']}"
        )
        if gate.get("result"):
            lines.append(f"  Result: {gate['result']}")
    concurrency = assessment["validated_envelope"]["max_concurrency"]
    envelope = (
        f"concurrency <= {concurrency}"
        if concurrency is not None
        else "not established"
    )
    lines.append(f"Validated envelope: {envelope}")
    if assessment["performance_claims"] == "suppressed" and readings is None:
        lines.append("Performance numbers omitted because not all gates passed.")
    if readings is not None:
        # Local
        from .readings import render_readings

        lines.extend(["", render_readings(readings, assessment["overall"] == "PASS")])
    if next_steps:
        lines.extend(["", f"Next steps — Gate 1 {assessment['gates'][0]['status']}"])
        for number, step in enumerate(next_steps, start=1):
            lines.append(f"{number}. {step.title}")
            lines.extend(f"   {line}" for line in _next_step_lines(step))
    return "\n".join(lines)


def render_markdown(
    assessment: dict[str, Any],
    readings: dict[str, Any] | None = None,
    next_steps: tuple[Gate1NextStep, ...] = (),
) -> str:
    """Render an assessment as portable Markdown.

    Args:
        assessment: Result returned by :func:`assess_evidence`.
        readings: Optional compute_readings result; omitted by default.
        next_steps: Result of :func:`gate1_next_steps`; nothing is added when empty.

    Returns:
        Markdown report.
    """
    lines = [
        f"# kvprobe report — `{assessment['run_id']}`",
        "",
        *([f"> **{assessment['banner']}**", ""] if assessment.get("banner") else []),
        f"- **Overall:** {str(assessment['overall']).upper()}",
        f"- **Performance claims:** {str(assessment['performance_claims']).upper()}",
        "- **Validated envelope:** "
        + (
            f"concurrency ≤ {assessment['validated_envelope']['max_concurrency']}"
            if assessment["validated_envelope"]["max_concurrency"] is not None
            else "not established"
        ),
    ]
    configuration = assessment.get("configuration")
    if isinstance(configuration, dict):
        lines.append(
            f"- **Configuration:** `{configuration['id']}` "
            f"(`{configuration['fingerprint']}`)"
        )
    mismatch = assessment.get("configuration_mismatch")
    if isinstance(mismatch, dict):
        identifiers = ", ".join(
            f"`{item}`" for item in mismatch["bound_configuration_ids"]
        )
        lines.append(f"- **Configuration mismatch:** {identifiers}")
    lines.extend(["", "| Gate | Status | Reason | Result |", "|---|---|---|---|"])
    for gate in assessment["gates"]:
        lines.append(
            f"| {gate['id']} — {gate['name']} | "
            f"{str(gate['status']).upper()} | {gate['reason']} | "
            f"{gate.get('result') or '—'} |"
        )
    if assessment["performance_claims"] == "suppressed" and readings is None:
        lines.extend(
            [
                "",
                "> Performance numbers are omitted because not all gates passed.",
            ]
        )
    if readings is not None:
        # Local
        from .readings import render_readings

        lines.extend(
            [
                "",
                "```text",
                render_readings(readings, assessment["overall"] == "PASS"),
                "```",
            ]
        )
    if next_steps:
        lines.extend(
            ["", f"## Next steps — Gate 1 {assessment['gates'][0]['status']}", ""]
        )
        for number, step in enumerate(next_steps, start=1):
            details = _next_step_lines(step)
            lines.append(f"{number}. **{step.title}**")
            lines.extend(f"   - {line}" for line in details[:-1])
            lines.append(
                "   - See: " + ", ".join(f"`{target}`" for target in step.see)
            )
    return "\n".join(lines)

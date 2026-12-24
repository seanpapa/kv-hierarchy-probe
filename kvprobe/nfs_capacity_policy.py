# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

from __future__ import annotations

# Standard
import re
from dataclasses import dataclass
from enum import Enum
from typing import Protocol


def _integer(value: object, label: str, minimum: int = 0) -> int:
    """Require a nonboolean integer within the signed 64-bit range."""
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise CapacityError("invalid " + label)
    return value


def _identifier(value: object) -> str:
    """Require a bounded identifier without paths, controls or empty names."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise CapacityError("invalid identifier")
    return value


def _validate_plan(plan: Plan) -> dict[str, int]:
    """Validate bounded identities, unique populations and increasing worksets."""
    if (
        not isinstance(plan, Plan)
        or not isinstance(plan.bundle_sha256, str)
        or not re.fullmatch(r"[a-f0-9]{64}", plan.bundle_sha256)
    ):
        raise CapacityError("invalid plan identity")
    if plan.seal_sha256 is not None and (
        not isinstance(plan.seal_sha256, str)
        or not re.fullmatch(r"[a-f0-9]{64}", plan.seal_sha256)
    ):
        raise CapacityError("invalid campaign seal identity")
    _integer(plan.declared_pool_bytes, "declared pool", 1)
    if not isinstance(plan.entries, tuple) or not 1 <= len(plan.entries) <= 256:
        raise CapacityError("unsupported entry population")
    entries = {}
    for entry in plan.entries:
        if not isinstance(entry, Entry) or _identifier(entry.entry_id) in entries:
            raise CapacityError("duplicate or invalid entry")
        entries[entry.entry_id] = _integer(entry.expected_bytes, "entry bytes", 1)
    if not isinstance(plan.points, tuple) or not 1 <= len(plan.points) <= 64:
        raise CapacityError("unsupported point population")
    ids, previous = set(), 0
    for point in plan.points:
        if not isinstance(point, Point) or _identifier(point.point_id) in ids:
            raise CapacityError("duplicate or invalid point")
        ids.add(point.point_id)
        if (
            not isinstance(point.entry_ids, tuple)
            or not point.entry_ids
            or len(set(point.entry_ids)) != len(point.entry_ids)
            or any(entry not in entries for entry in point.entry_ids)
        ):
            raise CapacityError("invalid point entry population")
        size = sum(entries[entry] for entry in point.entry_ids)
        _integer(size, "working set", 1)
        if size <= previous:
            raise CapacityError("working sets must be strictly increasing")
        previous = size
    return entries


def _validate_observation(point: Point, observation: Observation) -> dict[str, str]:
    """Refuse missing/reordered requests, duplicate keys and conflicting sources."""
    if (
        not isinstance(observation, Observation)
        or observation.point_id != point.point_id
    ):
        raise CapacityError("point observation differs from plan")
    if observation.allocator_bytes is not None:
        _integer(observation.allocator_bytes, "allocator bytes", 1)
    keys = {}
    for entry, key in observation.stored_keys:
        if entry not in point.entry_ids or entry in keys:
            raise CapacityError("extra or duplicate store entry")
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 4096
            or key in keys.values()
        ):
            raise CapacityError("invalid or shared store key")
        keys[entry] = key
    retained = observation.retained_keys_before_first_retrieve
    if retained is not None and (
        not isinstance(retained, tuple)
        or any(not isinstance(key, str) or not key for key in retained)
        or len(set(retained)) != len(retained)
    ):
        raise CapacityError("invalid retained key population")
    if (
        not isinstance(observation.requests, tuple)
        or tuple(request.entry_id for request in observation.requests)
        != point.entry_ids
    ):
        raise CapacityError("planned retrieval population omitted or reordered")
    for offset, request in enumerate(observation.requests, len(point.entry_ids)):
        if (
            not isinstance(request, Request)
            or request.operation_id != f"op-{offset:04d}"
        ):
            raise CapacityError("unexpected retrieve operation")
        if not isinstance(request.collection, Collection):
            raise CapacityError("invalid collection status")
        for value in (
            request.read_bytes,
            request.write_bytes,
            request.quiet_bytes,
            request.rpc_errors_timeouts,
        ):
            if value is not None:
                _integer(value, "raw counter")
    return keys


class CapacityError(ValueError):
    """Malformed, contradictory or incomplete planned populations were supplied."""


class Collection(str, Enum):
    """Availability of a planned request, independently of serving validity."""

    OBSERVED = "observed"
    INCOMPLETE = "incomplete"
    MISSING = "missing"


class Service(str, Enum):
    """Results of the trusted in-process serving verifier, never JSON assertions."""

    TARGET = "verified_nfs_service"
    NO_TARGET = "verified_no_nfs_service"
    WRONG_OUTPUT = "verified_wrong_output"
    UNPROVEN = "unproven"


@dataclass(frozen=True)
class Entry:
    """A planned unique entry and its independently derived full-chunk bytes."""

    entry_id: str
    expected_bytes: int


@dataclass(frozen=True)
class Point:
    """An ex-ante working set; entry order is part of the measurement contract."""

    point_id: str
    entry_ids: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    """A sealed capacity-only plan; declared pool bytes are not usable capacity."""

    bundle_sha256: str
    declared_pool_bytes: int
    entries: tuple[Entry, ...]
    points: tuple[Point, ...]
    seal_sha256: str | None = None


@dataclass(frozen=True)
class Request:
    """Raw-replayed retrieval facts; absent counters are None, never zero-filled."""

    entry_id: str
    operation_id: str
    collection: Collection
    read_bytes: int | None
    write_bytes: int | None
    quiet_bytes: int | None
    rpc_errors_timeouts: int | None


@dataclass(frozen=True)
class Observation:
    """One point's replayed allocation, completed store keys and full request list."""

    point_id: str
    allocator_bytes: int | None
    stored_keys: tuple[tuple[str, str], ...]
    retained_keys_before_first_retrieve: tuple[str, ...] | None
    requests: tuple[Request, ...]


@dataclass(frozen=True)
class Selection:
    """Exact request identity/bytes to which a serving verification must bind."""

    bundle_sha256: str
    seal_sha256: str
    point_id: str
    entry_id: str
    operation_id: str
    expected_bytes: int
    observed_read_bytes: int


@dataclass(frozen=True)
class ServingResult:
    """An in-process verifier decision; source/scope/correctness are its contract.

    TARGET requires independently checked correctness, physical KV/source binding,
    complete I/O, controlled scope/quiet/error and exact NFS bytes. NO_TARGET
    requires valid correctness/scope and zero target bytes; it does not identify
    DRAM service or recompute. A saved MATCHED/PASS object is not this verifier.
    """

    selection: Selection
    service: Service
    reasons: tuple[str, ...]


class ServingVerifier(Protocol):
    """Reviewed in-process dependency; no serialized success override is accepted."""

    def verify(self, selection: Selection) -> ServingResult:
        """Verify source/scope/correctness originals for exactly this selection.

        Args:
            selection: Immutable request identity and independently checked bytes.
        Returns:
            Bound decision; UNPROVEN when the verifier lacks required evidence.
        Raises:
            CapacityError: Originals or selection are contradictory.
            OSError: A required existing original cannot be read.
        """
        ...


def assess_g4(
    plan: Plan, observations: tuple[Observation, ...], verifier: ServingVerifier
) -> dict[str, object]:
    """Assess every planned point, requiring displacement and qualified service.

    Args:
        plan: Validated sealed plan with independent geometry-derived entry bytes.
        observations: Replayed points in exact plan order, including missing rows.
        verifier: Reviewed in-process source/scope/correctness verifier. Implementing
            this Protocol does not authenticate a producer; integration must use a
            reviewed implementation, never a caller-supplied JSON success flag.
    Returns:
        G4 result with all rows and count partitions. PASS requires all
        observations valid, planned below/boundary/above nominal pool brackets,
        actual key displacement above the pool, and verified NFS service in every
        above-pool point. Missing evidence/collection stays UNPROVEN. Fully checked
        wrong output or no target service after displacement yields FAIL. No
        overall/G1-3/G5 verdict or performance claim is produced.
    Raises:
        CapacityError: Plan, identity, population, counters or verifier contradict.
        OSError: A verifier cannot read an existing required original.
    """
    entries = _validate_plan(plan)
    if not isinstance(observations, tuple) or len(observations) != len(plan.points):
        raise CapacityError("planned points omitted or added")
    gaps: list[str] = []
    if plan.seal_sha256 is None:
        gaps.append("campaign_seal_missing")
    failures: list[str] = []
    points: list[dict[str, object]] = []
    sizes = [sum(entries[e] for e in point.entry_ids) for point in plan.points]
    for label, present in (
        ("below", any(size < plan.declared_pool_bytes for size in sizes)),
        ("boundary", plan.declared_pool_bytes in sizes),
        ("above", any(size > plan.declared_pool_bytes for size in sizes)),
    ):
        if not present:
            gaps.append("nominal_" + label + "_point_missing")
    for point, observation, working_set in zip(
        plan.points, observations, sizes, strict=True
    ):
        keys = _validate_observation(point, observation)
        point_gaps: list[str] = []
        if observation.allocator_bytes is None:
            point_gaps.append("actual_allocator_missing")
        elif observation.allocator_bytes != plan.declared_pool_bytes:
            raise CapacityError("actual allocator differs from fixed pool")
        if set(keys) != set(point.entry_ids):
            point_gaps.append("planned_store_completion_missing")
        retained = observation.retained_keys_before_first_retrieve
        displaced = (
            None if retained is None else len(set(keys.values()) - set(retained))
        )
        if retained is None:
            point_gaps.append("retained_membership_missing")
        above = working_set > plan.declared_pool_bytes
        if above and not displaced:
            point_gaps.append("actual_displacement_not_established")
        counts = {service.value: 0 for service in Service}
        rows: list[dict[str, object]] = []
        for request in observation.requests:
            reasons = []
            if plan.seal_sha256 is None:
                reasons.append("campaign_seal_missing")
            payload = request.read_bytes
            if request.collection != Collection.OBSERVED:
                reasons.append("collection_" + request.collection.value)
            if any(
                value is None
                for value in (
                    payload,
                    request.write_bytes,
                    request.quiet_bytes,
                    request.rpc_errors_timeouts,
                )
            ):
                reasons.append("raw_counters_missing")
            if payload is not None and payload not in (0, entries[request.entry_id]):
                reasons.append("partial_or_excess_read_payload")
            if request.write_bytes:
                reasons.append("write_during_retrieval")
            if request.quiet_bytes:
                reasons.append("quiet_payload_nonzero")
            if request.rpc_errors_timeouts:
                reasons.append("rpc_error_or_timeout")
            service = Service.UNPROVEN
            if not reasons:
                selection = Selection(
                    plan.bundle_sha256,
                    str(plan.seal_sha256),
                    point.point_id,
                    request.entry_id,
                    request.operation_id,
                    entries[request.entry_id],
                    int(payload),
                )
                checked = verifier.verify(selection)
                if (
                    not isinstance(checked, ServingResult)
                    or checked.selection != selection
                ):
                    raise CapacityError("serving verifier returned a foreign selection")
                if (
                    not isinstance(checked.service, Service)
                    or not isinstance(checked.reasons, tuple)
                    or any(not isinstance(r, str) or not r for r in checked.reasons)
                ):
                    raise CapacityError("invalid serving verifier result")
                service = checked.service
                reasons.extend(checked.reasons)
                if service == Service.TARGET and payload != entries[request.entry_id]:
                    raise CapacityError("target verification contradicts read payload")
                if service == Service.NO_TARGET and payload != 0:
                    raise CapacityError(
                        "no-target verification contradicts read payload"
                    )
                if service != Service.UNPROVEN and reasons:
                    raise CapacityError(
                        "positive verifier result carries unresolved reasons"
                    )
                if service == Service.UNPROVEN and not reasons:
                    reasons.append("serving_qualification_unavailable")
            counts[service.value] += 1
            if service == Service.UNPROVEN:
                point_gaps.extend(
                    request.operation_id + ":" + reason for reason in reasons
                )
            elif service == Service.WRONG_OUTPUT:
                failures.append(point.point_id + ":wrong_output:" + request.entry_id)
            rows.append(
                {
                    "entry_id": request.entry_id,
                    "operation_id": request.operation_id,
                    "collection": request.collection.value,
                    "read_payload_bytes": payload,
                    "service": service.value,
                    "reasons": reasons,
                }
            )
        if above and displaced and not point_gaps and counts[Service.TARGET.value] == 0:
            failures.append(
                point.point_id + ":no_verified_nfs_service_after_displacement"
            )
        gaps.extend(point.point_id + ":" + reason for reason in point_gaps)
        points.append(
            {
                "point_id": point.point_id,
                "planned_requests": len(point.entry_ids),
                "working_set_bytes": working_set,
                "above_declared_pool": above,
                "allocator_bytes": observation.allocator_bytes,
                "displaced_stored_keys_before_first_retrieve": displaced,
                "classification_counts": counts,
                "requests": rows,
                "gaps": point_gaps,
            }
        )
    return {
        "nfs_g4_assessment_version": "0.1.0-experimental",
        "campaign_bundle_sha256": plan.bundle_sha256,
        "campaign_seal_sha256": plan.seal_sha256,
        "gate4": "UNPROVEN" if gaps else "FAIL" if failures else "PASS",
        "gaps": sorted(set(gaps)),
        "failures": failures,
        "points": points,
        "capacity_basis": (
            "nominal_allocator_brackets_and_observed_key_displacement_"
            "not_usable_capacity"
        ),
        "gate1": "not_assessed",
        "gate2": "not_assessed",
        "gate3": "not_assessed",
        "gate5": "not_assessed",
        "overall": "not_assessed",
        "numeric_performance_claims": "suppressed",
    }

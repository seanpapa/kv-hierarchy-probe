# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
from pathlib import Path
from typing import cast

# Local
from .geometry import derive_geometry
from .nfs_capacity_artifacts import (
    check_integrity,
    file_digest,
    object_value,
    read_object,
)
from .nfs_capacity_policy import (
    CapacityError,
    Collection,
    Entry,
    Observation,
    Plan,
    Point,
    Request,
    Selection,
    Service,
    ServingResult,
    assess_g4,
)
from .nfs_capacity_replay import replay_campaign, validate_bundle
from .nfs_capacity_serving import RetainedServingVerifier
from .nfs_sweep_capture import replay_sweep_operation


def _request(group: Path, entry_id: str, index: int, replay_status: str) -> Request:
    """Replay one complete planned operation, preserving absent and failed rows."""
    label = f"op-{index:04d}"
    directory = group / label
    if not (directory / "manifest.json").exists():
        return Request(entry_id, label, Collection.MISSING, None, None, None, None)
    raw = replay_sweep_operation(directory)
    windows = cast(list[dict[str, object]], raw["windows"])
    if len(windows) != 3:
        return Request(entry_id, label, Collection.INCOMPLETE, None, None, None, None)
    deltas = [
        object_value(window["counter_delta"], "counter delta") for window in windows
    ]
    active = deltas[1]
    quiet = sum(
        cast(int, deltas[i]["server_read_payload_bytes"])
        + cast(int, deltas[i]["server_write_payload_bytes"])
        for i in (0, 2)
    )
    errors = sum(
        cast(int, delta[key])
        for delta in deltas
        for key in (
            "read_rpc_errors",
            "read_rpc_timeouts",
            "write_rpc_errors",
            "write_rpc_timeouts",
        )
    )
    return Request(
        entry_id,
        label,
        Collection.OBSERVED
        if raw["status"] == replay_status == "observed"
        else Collection.INCOMPLETE,
        cast(int, active["server_read_payload_bytes"]),
        cast(int, active["server_write_payload_bytes"]),
        quiet,
        errors,
    )


def _retained_keys(group: Path, count: int) -> tuple[str, ...] | None:
    """Read first-retrieval CPU membership; absence is unknown, not an empty cache."""
    label = f"op-{count:04d}"
    path = group / (label + "-cpu-before.json")
    if not path.exists():
        return None
    value = read_object(path)
    keys = value.get("keys")
    if (
        value.get("phase") != label
        or value.get("position") != "before"
        or value.get("basis") != "public_cpu_backend_get_keys_not_dram_service_proof"
        or not isinstance(keys, list)
        or any(not isinstance(key, str) or not key for key in keys)
        or len(set(keys)) != len(keys)
    ):
        raise CapacityError("invalid first-retrieval membership original")
    return tuple(cast(list[str], keys))


def _observations(
    root: Path, plan: Plan, replay: dict[str, object]
) -> tuple[Observation, ...]:
    """Expand all planned rows; never read a stored diagnosis as authority."""
    points = cast(list[dict[str, object]], replay["groups"])
    observations = []
    for index, (point, diagnostic) in enumerate(zip(plan.points, points, strict=True)):
        group = root / "groups" / f"capacity-{index:03d}"
        count = len(point.entry_ids)
        operation_rows = cast(list[dict[str, object]], diagnostic["operations"])
        store_rows = operation_rows[:count]
        keys = []
        for offset, entry in enumerate(point.entry_ids):
            if store_rows[offset]["status"] != "observed":
                continue
            ready = read_object(group / f"op-{offset:04d}-ready.json")
            submissions = ready.get("submissions")
            if not isinstance(submissions, list) or len(submissions) != 1:
                raise CapacityError("one ready key per planned store is required")
            key = object_value(submissions[0], "store submission").get("key")
            if not isinstance(key, str):
                raise CapacityError("store key original missing")
            keys.append((entry, key))
        actual_path = group / "actual-runtime.json"
        actual = read_object(actual_path) if actual_path.exists() else {}
        observations.append(
            Observation(
                point.point_id,
                cast(int | None, actual.get("allocator_buffer_bytes")),
                tuple(keys),
                _retained_keys(group, count),
                tuple(
                    _request(
                        group,
                        entry,
                        count + offset,
                        str(operation_rows[count + offset]["status"]),
                    )
                    for offset, entry in enumerate(point.entry_ids)
                ),
            )
        )
    return tuple(observations)


class PendingServingVerifier:
    """Historical no-credit stub retained for policy-boundary regression coverage.

    read_g4 and its CLI use RetainedServingVerifier, not this stub. Raw component
    MATCHED/CONSISTENT results alone are deliberately not qualifications.
    """

    def verify(self, selection: Selection) -> ServingResult:
        """Keep an observed request unproven when full qualification is absent.

        Args:
            selection: Exact planned request and replayed payload facts.
        Returns:
            Bound UNPROVEN with the outstanding qualification requirements.
        """
        return ServingResult(
            selection,
            Service.UNPROVEN,
            (
                "trusted_scope_verifier_unavailable",
                "independent_correctness_verifier_unavailable",
                "io_completion_qualification_unavailable",
            ),
        )


def read_g4(
    campaign: Path, model_config: Path | None = None, serving_input: Path | None = None
) -> dict[str, object]:
    """Recompute a capacity-only campaign offline and assess its G4 readiness.

    Args:
        campaign: Immutable extracted capacity campaign.
            Its external seal must be copied beside bundle.json. Outputs belong
            outside this directory. No retained code or remote path is executed.
        serving_input: Optional strict sidecar referring to raw scope/recompute/IO
            originals. Missing input is a gap, never an implicit positive result.
        model_config: Optional retained config.json original. When provided, its
            SHA must match the bundle and standard tiny geometry must agree with
            every planned entry. Absence leaves an explicit geometry gap.
    Returns:
        All planned G4 requests, allocation/displacement, raw counter partitions
        and a G4 verdict derived by the connected retained-originals verifier.
        Full raw scope, recompute and completed-IO witnesses are required; absent
        witnesses remain UNPROVEN. Synthetic provenance remains explicitly labelled.
        Neither complete collection nor saved component verdicts grant credit.
    Raises:
        CapacityError: Unsupported campaign, geometry or contradictory originals.
        ValueError: Existing raw replay/source/inventory validation refuses input.
        OSError: Existing required originals cannot be read. Missing seal alone
            gives UNPROVEN with unknown observations for all planned rows.
    """
    if campaign.is_symlink():
        raise CapacityError("aliased campaign root")
    root = campaign.resolve(strict=True)
    bundle = read_object(root / "bundle.json")
    validate_bundle(bundle)
    specification = object_value(bundle["plan"], "plan")
    if specification["envelope_batches"] or not specification["capacity_points"]:
        raise CapacityError("first G4 reader supports capacity-only campaigns")
    entry_rows = cast(list[dict[str, object]], specification["entries"])
    points = tuple(
        Point(str(point["point_id"]), tuple(cast(list[str], point["entry_ids"])))
        for point in cast(list[dict[str, object]], specification["capacity_points"])
    )
    plan = Plan(
        file_digest(root / "bundle.json"),
        cast(int, specification["upper_tier_capacity_bytes"]),
        tuple(
            Entry(str(entry["entry_id"]), cast(int, entry["expected_kv_bytes"]))
            for entry in entry_rows
        ),
        points,
        file_digest(root / "seal.json") if (root / "seal.json").exists() else None,
    )
    gaps = []
    if model_config is None:
        gaps.append("bound_model_config_missing")
    else:
        family = object_value(bundle["family"], "family")
        files = object_value(family["model_files"], "model files")
        reference = object_value(files.get("config.json"), "model config reference")
        if file_digest(model_config) != reference.get("sha256"):
            raise CapacityError("model config differs from campaign family")
        config = read_object(model_config)
        if [
            config.get(name)
            for name in ("num_hidden_layers", "num_key_value_heads", "head_dim")
        ] != [1, 1, 64]:
            raise CapacityError("unsupported model shape for the tiny producer")
        geometry = derive_geometry(config, chunk_tokens=32, dtype="bfloat16")
        expected = geometry["geometry"]["per_tp_rank"]["bytes_per_chunk"]
        if any(entry.expected_bytes != expected for entry in plan.entries):
            raise CapacityError("planned payload contradicts independent geometry")
    seal = root / "seal.json"
    if seal.is_symlink():
        raise CapacityError("aliased campaign seal")
    if not seal.exists():
        gaps.append("campaign_seal_missing")
        observations = tuple(
            Observation(
                point.point_id,
                None,
                (),
                None,
                tuple(
                    Request(
                        entry,
                        f"op-{offset:04d}",
                        Collection.MISSING,
                        None,
                        None,
                        None,
                        None,
                    )
                    for offset, entry in enumerate(
                        point.entry_ids, len(point.entry_ids)
                    )
                ),
            )
            for point in points
        )
    else:
        # Reuse existing complete-inventory and raw replay, never saved diagnoses.
        check_integrity(root, file_digest(seal))
        replay = replay_campaign(root)
        observations = _observations(root, plan, replay)
    verifier = RetainedServingVerifier(root, serving_input, model_config)
    result = assess_g4(plan, observations, verifier)
    result["gaps"] = sorted(set(cast(list[str], result["gaps"]) + gaps))
    if gaps:
        result["gate4"] = "UNPROVEN"
    result.update(
        serving_verifier="retained_originals_v1",
        serving_verification="checked" if not result["gaps"] else "incomplete",
        measurement_provenance=verifier.policy["provenance"]
        if verifier.policy
        else "unavailable",
        serving_checks=verifier.findings,
        model_geometry_basis="bound_model_config"
        if model_config
        else "plan_declaration_only",
        campaign_seal_sha256=file_digest(seal) if seal.exists() else None,
    )
    return result

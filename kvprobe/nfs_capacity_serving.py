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
from .nfs_capacity_artifacts import file_digest, object_value, read_object
from .nfs_capacity_collector import source_identity
from .nfs_capacity_policy import CapacityError, Selection, Service, ServingResult
from .nfs_capacity_read_association import prepare_read_packet, verify_read_associations
from .nfs_capacity_replay import validate_bundle
from .nfs_capacity_serving_checks import (
    Operation,
    ServingGap,
    required,
    verify_baseline,
    verify_io,
    verify_scope,
)
from .nfs_capacity_serving_contract import (
    exact,
    integer,
    policy_identity,
    prepare_serving_input,
    process_identity,
    read_serving_input,
)
from .nfs_capacity_store_binding import prepare_store_packet, verify_store_binding
from .nfs_sweep_capture import replay_sweep_operation


ROLE_FIELDS = {
    "baseline": {
        "g4_recompute_entry_version",
        "entry_id",
        "campaign_bundle_sha256",
        "configuration_family_sha256",
        "input_sha256",
        "runtime",
        "timing",
        "warmups",
    },
    "scope": {
        "g4_scope_capture_version",
        "binding",
        "recipe",
        "declared_ns",
        "source_sha256",
        "before",
        "after",
    },
    "io": {
        "g4_io_capture_version",
        "source_sha256",
        "phase",
        "context",
        "interval_ns",
        "calls",
    },
}


def _policy(
    campaign: Path, path: Path, reference: object
) -> tuple[dict[str, object] | None, str]:
    """Read actual ex-ante policy; unknown capture profiles withhold qualification."""
    if reference is None:
        return None, "serving_policy_missing"
    try:
        _, policy = required(reference, path.parent, "serving_policy")
    except ServingGap as exc:
        return None, str(exc)
    bundle = read_object(campaign / "bundle.json")
    expected = policy_identity(bundle, file_digest(campaign / "bundle.json"))
    exact(
        policy,
        set(expected) | {"declared_ns", "quiet_min_ns", "provenance", "m1_sources"},
        "serving policy",
    )
    for key, value in expected.items():
        if key == "capture_sources":
            continue
        if policy[key] != value:
            raise CapacityError("serving policy differs from campaign/profile")
    if policy["capture_sources"] != expected["capture_sources"] or policy[
        "m1_sources"
    ] != source_identity(bundle):
        return None, "unsupported_serving_capture_source_profile"
    if policy["provenance"] not in ("synthetic", "controlled_capture"):
        raise CapacityError("unsupported serving provenance")
    declared = integer(policy["declared_ns"], "policy declaration", 1)
    if declared < bundle["plan"]["created_ns"]:
        raise CapacityError("policy predates its bound plan")
    if not 1 <= integer(policy["quiet_min_ns"], "quiet duration", 1) <= 10_000_000_000:
        raise CapacityError("quiet duration outside controlled profile")
    return policy, ""


def _no_target_loads(context: Operation, association: dict[str, object]) -> None:
    """Check a serial no-disk-read load against its own completed prior store."""
    phase = context.selection.operation_id
    calls = [read_object(p) for p in sorted((context.group / "io").glob("call-*.json"))]
    if any(c["phase"] == phase and c["operation"] == "read" for c in calls):
        raise ServingGap("backend_read_has_no_nfs_counter_credit")
    samples = []
    for path in sorted((context.group / "proof").glob("*.json")):
        meta = read_object(path)
        if meta["phase"] != phase:
            continue
        exact(
            meta,
            {
                "stage",
                "object_index",
                "start",
                "end",
                "shape",
                "path",
                "sha256",
                "reference_copy_control",
                "phase",
                "pid",
                "capture_interval_ns",
            },
            "load copy",
        )
        if (
            type(meta["pid"]) is not int
            or meta["pid"] != context.actor["pid"]
            or type(meta["object_index"]) is not int
            or meta["object_index"] != 0
            or meta["reference_copy_control"] is not True
            or not isinstance(meta["shape"], list)
            or any(type(dimension) is not int for dimension in meta["shape"])
            or meta["shape"] != [2, 1, 32, 64]
            or type(meta["start"]) is not int
            or meta["start"] != 0
            or type(meta["end"]) is not int
            or meta["end"] != 32
        ):
            raise CapacityError("no-target copy actor/range differs")
        name = meta["path"]
        if (
            not isinstance(name, str)
            or Path(name).name != name
            or not name.endswith(".bin")
        ):
            raise CapacityError("copy blob path is not canonical")
        blob = context.group / "proof" / name
        if (
            blob.stat().st_size != context.selection.expected_bytes
            or file_digest(blob) != meta["sha256"]
            or meta["sha256"] != association["buffer_sha256"]
        ):
            raise CapacityError("no-target load differs from its completed store")
        samples.append(meta)
    if len(samples) != 2 or {m["stage"] for m in samples} != {"load-cpu", "load-gpu"}:
        raise ServingGap("no_target_load_copy_pair_missing")
    samples.sort(key=lambda m: 0 if m["stage"] == "load-cpu" else 1)
    request = context.replay["timing"]["requests"][0]
    previous = request["submitted_ns"]
    from .nfs_capacity_serving_contract import interval

    for meta in samples:
        start, end = interval(meta["capture_interval_ns"])
        if not previous <= start < end <= request["completed_ns"]:
            raise CapacityError("no-target copy order/epoch differs")
        previous = end


class RetainedServingVerifier:
    """Verify source, root scope, independent recompute and completed IO originals.

    The controlled producer assumption is explicit in the pre-capture policy.
    Raw process/kernel records are not cryptographically authenticated. Complete
    synthetic input may exercise PASS branches but is labelled synthetic in the
    resulting report; it is never described as a measured hardware acceptance.
    """

    def __init__(
        self, campaign: Path, packet: Path | None, model_config: Path | None
    ) -> None:
        """Bind a complete input population without manufacturing missing witnesses.

        Args:
            campaign: Immutable raw campaign already replayed by read_g4.
            packet: Optional strict sidecar input with raw role references.
            model_config: Actual family-bound config checked by read_g4, or None.
        Raises:
            ValueError: Packet/hash/profile/population contradicts campaign.
            OSError: Existing declared originals unreadable.
        """
        self.root = campaign
        self.bundle = read_object(campaign / "bundle.json")
        validate_bundle(self.bundle)
        self.packet = (
            read_serving_input(campaign, packet)
            if packet
            else prepare_serving_input(campaign)
        )
        self.directory = packet.parent if packet else campaign.parent
        self.policy, self.policy_gap = (
            _policy(campaign, packet, self.packet["policy"])
            if packet
            else (None, "serving_policy_missing")
        )
        self.geometry_missing = model_config is None
        self.expected_bytes = None
        if model_config is not None:
            model_ref = self.bundle["family"]["model_files"]["config.json"]
            if file_digest(model_config) != model_ref["sha256"]:
                raise CapacityError("serving model config differs from family")
            geometry = derive_geometry(
                read_object(model_config), chunk_tokens=32, dtype="bfloat16"
            )
            self.expected_bytes = geometry["geometry"]["per_tp_rank"]["bytes_per_chunk"]
        self.rows = {
            (row["point_id"], row["operation_id"], row["entry_id"]): row
            for row in self.packet["requests"]
        }
        self.originals: dict[
            tuple[str, str, str], dict[str, tuple[Path, dict[str, object]] | None]
        ] = {}
        self.findings: list[dict[str, object]] = []
        for selection, row in self.rows.items():
            originals = {}
            for role in ROLE_FIELDS:
                try:
                    found = required(row[role], self.directory, role)
                except ServingGap:
                    found = None
                if found:
                    exact(found[1], ROLE_FIELDS[role], role + " witness")
                originals[role] = found
            self.originals[cast(tuple[str, str, str], selection)] = originals

    def verify(self, selection: Selection) -> ServingResult:
        """Recompute actual qualification for exactly one planned serial retrieval.

        Args:
            selection: Policy-bound bundle/seal, point/op/entry and observed bytes.
        Returns:
            TARGET, NO_TARGET, WRONG_OUTPUT, or UNPROVEN with precise missing/
            incomplete evidence. Source/component summary flags are not consumed.
        Raises:
            CapacityError: Explicit original/identity/content/counter contradiction.
            ValueError: Existing raw component rejects malformed input.
            OSError: Existing required original is unreadable.
        """
        if (
            selection.bundle_sha256 != self.packet["campaign_bundle_sha256"]
            or selection.seal_sha256 != self.packet["campaign_seal_sha256"]
        ):
            raise CapacityError("serving selection campaign/seal differs")
        if (
            self.expected_bytes is not None
            and selection.expected_bytes != self.expected_bytes
        ):
            raise CapacityError(
                "serving expected bytes differ from independent geometry"
            )
        key = (selection.point_id, selection.operation_id, selection.entry_id)
        if key not in self.rows:
            raise CapacityError("unplanned serving selection")
        originals = self.originals[key]
        gaps = [
            role + "_missing"
            for role, original in originals.items()
            if original is None
        ]
        if self.policy_gap:
            gaps.append(self.policy_gap)
        if self.geometry_missing:
            gaps.append("bound_model_config_missing")
        if gaps:
            return self.record(selection, Service.UNPROVEN, tuple(sorted(gaps)))
        try:
            row = self.rows[key]
            group_id = cast(str, row["group_id"])
            group = self.root / "groups" / group_id
            actor = process_identity((group / "session-ready-stat.bin").read_text())
            actor["uid"] = integer(
                read_object(self.root / (group_id + ".log.process.json"))["owner_uid"],
                "actor UID",
            )
            replay = replay_sweep_operation(group / selection.operation_id)
            if replay["status"] != "observed":
                raise ServingGap("raw_request_incomplete")
            active = next(
                w for w in replay["windows"] if w["request_id"] == "operation"
            )
            if (
                active["counter_delta"]["server_read_payload_bytes"]
                != selection.observed_read_bytes
            ):
                raise CapacityError("serving bytes differ from raw replay")
            context = Operation(
                self.root, group, group_id, self.bundle, selection, replay, actor
            )
            policy = cast(dict[str, object], self.policy)
            scope_path, scope = cast(tuple[Path, dict[str, object]], originals["scope"])
            verify_scope(scope_path, scope, policy, context)
            point = next(
                p
                for p in self.bundle["plan"]["capacity_points"]
                if p["point_id"] == selection.point_id
            )
            store_op = "op-" + str(point["entry_ids"].index(selection.entry_id)).zfill(
                4
            )
            if selection.observed_read_bytes:
                reads = verify_read_associations(
                    self.root,
                    prepare_read_packet(self.root, group_id, selection.operation_id),
                )
                if reads["component_status"] != "MATCHED" or len(reads["rows"]) != 1:
                    raise ServingGap(
                        "read_binding_unproven:" + ",".join(reads["reasons"])
                    )
                if reads["rows"][0]["entry_id"] != selection.entry_id:
                    raise CapacityError("read association entry differs")
                association = reads["rows"][0]
            else:
                stored = verify_store_binding(
                    self.root, prepare_store_packet(self.root, group_id, store_op)
                )
                if stored["component_status"] != "MATCHED":
                    raise ServingGap(
                        "store_binding_unproven:" + ",".join(stored["reasons"])
                    )
                association = object_value(stored["association"], "store association")
                _no_target_loads(context, association)
            io_path, io = cast(tuple[Path, dict[str, object]], originals["io"])
            verify_io(io_path, io, policy, context, association)
            baseline_path, baseline = cast(
                tuple[Path, dict[str, object]], originals["baseline"]
            )
            correct = verify_baseline(baseline_path, baseline, policy, context)
            service = (
                Service.WRONG_OUTPUT
                if not correct
                else Service.TARGET
                if selection.observed_read_bytes
                else Service.NO_TARGET
            )
            return self.record(selection, service, ())
        except ServingGap as exc:
            return self.record(selection, Service.UNPROVEN, (str(exc),))

    def record(
        self, selection: Selection, service: Service, reasons: tuple[str, ...]
    ) -> ServingResult:
        """Retain per-request verification diagnostics without changing policy counts.

        Args:
            selection: Exact request identity.
            service: Recomputed semantic decision.
            reasons: Missing/incomplete-original reasons, never positive assertions.
        Returns:
            Typed decision consumed by assess_g4.
        """
        self.findings.append(
            {
                "point_id": selection.point_id,
                "operation_id": selection.operation_id,
                "entry_id": selection.entry_id,
                "service": service.value,
                "reasons": list(reasons),
            }
        )
        return ServingResult(selection, service, reasons)

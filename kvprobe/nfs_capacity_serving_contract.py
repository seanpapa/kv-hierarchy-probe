# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import json
from hashlib import sha256
from pathlib import Path
from typing import cast

# Local
from .nfs_capacity_artifacts import (
    digest_value,
    file_digest,
    object_value,
    parse_reference,
    read_object,
)
from .nfs_capacity_capture_profile import snapshot_profile_digests
from .nfs_capacity_policy import CapacityError
from .nfs_capacity_replay import validate_bundle
from .nfs_sweep_plan import sweep_plan_sha256


VERSION = "0.1.0-experimental"


PROFILE = "controlled_tiny_g4_serving_v1"


def exact(value: object, fields: set[str], label: str) -> dict[str, object]:
    """Require the exact object fields; refuse assertions and ignored failures.

    Args:
        value: Decoded original.
        fields: Complete supported field population.
        label: Diagnostic context.
    Returns:
        String-keyed original object.
    Raises:
        CapacityError: Unsupported/missing fields or a nonobject input.
    """
    row = object_value(value, label)
    if set(row) != fields:
        raise CapacityError("unexpected " + label + " fields")
    return row


def integer(value: object, label: str, minimum: int = 0) -> int:
    """Read a bounded nonboolean integer or raise CapacityError.

    Args:
        value: Original number.
        label: Diagnostic label.
        minimum: Inclusive lower bound.
    Returns:
        Unchanged integer.
    Raises:
        CapacityError: Type or bounds are invalid.
    """
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise CapacityError("invalid " + label)
    return value


def interval(value: object) -> tuple[int, int]:
    """Read a nonempty monotonic interval, refusing malformed/backward values.

    Args:
        value: Two-element original timestamp list.
    Returns:
        Checked start/end.
    Raises:
        CapacityError: Invalid integer, interval shape or ordering.
    """
    if not isinstance(value, list) or len(value) != 2:
        raise CapacityError("invalid capture interval")
    start, end = (integer(v, "timestamp", 1) for v in value)
    if start >= end:
        raise CapacityError("empty or backwards interval")
    return start, end


def load_reference(
    value: object, directory: Path
) -> tuple[Path, dict[str, object]] | None:
    """Resolve a bounded hash-bound JSON original; a null/absent original is unknown.

    Args:
        value: Null or canonical path/SHA reference.
        directory: Owning record's sidecar directory.
    Returns:
        Path/object, or None for an explicitly unavailable original.
    Raises:
        CapacityError: Existing reference hash differs.
        ValueError: Path/JSON/reference syntax is invalid.
        OSError: An existing original is unreadable.
    """
    if value is None:
        return None
    ref = parse_reference(value)
    path = ref.locate(directory)
    if not path.exists():
        return None
    if file_digest(path) != ref.sha256:
        raise CapacityError("serving original hash mismatch")
    return path, read_object(path)


def capture_sources(bundle: dict[str, object]) -> dict[str, str | None]:
    """Capture-helper digests from the campaign's source snapshot.

    Args:
        bundle: The campaign's ``bundle.json``.

    Returns:
        Capture role name to the snapshot digest of the file that fills the
        role in the snapshot's capture profile (None when absent). Hashes
        identify code, not authenticated execution.
    """
    return snapshot_profile_digests(bundle, "capture")


def snapshot_digest(bundle: dict[str, object], name: str) -> str | None:
    """Digest of one file in the campaign's own source snapshot.

    Args:
        bundle: The campaign's ``bundle.json``; ``verify_source`` has bound
            ``family.producer_sources`` to ``source/`` and
            ``source-inventory.json``.
        name: Snapshot path such as ``g4_capture/scope_capture.py``.

    Returns:
        The recorded digest, or None when the snapshot lacks the file. None
        never equals a recorded digest.
    """
    family = bundle.get("family")
    sources = family.get("producer_sources") if isinstance(family, dict) else None
    value = sources.get(name) if isinstance(sources, dict) else None
    return value if isinstance(value, str) else None


def planned_rows(bundle: dict[str, object]) -> list[dict[str, object]]:
    """Expand every capacity retrieval, without caller selection or row filters.

    Args:
        bundle: Validated capacity-only bundle.
    Returns:
        Exact ordered point/group/operation/entry rows with null witness references.
    Raises:
        CapacityError: No capacity points or mixed envelope operations.
    """
    plan = object_value(bundle["plan"], "plan")
    if plan["envelope_batches"] or not plan["capacity_points"]:
        raise CapacityError("serving profile requires a capacity-only campaign")
    rows = []
    for index, point in enumerate(
        cast(list[dict[str, object]], plan["capacity_points"])
    ):
        entries = cast(list[str], point["entry_ids"])
        for offset, entry in enumerate(entries, len(entries)):
            rows.append(
                {
                    "point_id": point["point_id"],
                    "group_id": f"capacity-{index:03d}",
                    "operation_id": f"op-{offset:04d}",
                    "entry_id": entry,
                    "baseline": None,
                    "scope": None,
                    "io": None,
                }
            )
    return rows


def prepare_serving_input(campaign: Path) -> dict[str, object]:
    """Prepare an assertion-free input with all planned witnesses explicitly missing.

    Args:
        campaign: Immutable retained capacity campaign, optionally sealed.
    Returns:
        Serving input record. No policy, timestamps, original hashes or data are
        fabricated; only existing bundle/seal bytes are identified.
    Raises:
        ValueError: Bundle or plan is invalid/unsupported.
        OSError: Required originals are unavailable.
    """
    if campaign.is_symlink():
        raise CapacityError("aliased campaign root")
    bundle = read_object(campaign / "bundle.json")
    validate_bundle(bundle)
    seal = campaign / "seal.json"
    if seal.is_symlink():
        raise CapacityError("aliased campaign seal")
    return {
        "g4_serving_input_version": VERSION,
        "profile": PROFILE,
        "campaign_bundle_sha256": file_digest(campaign / "bundle.json"),
        "campaign_seal_sha256": file_digest(seal) if seal.exists() else None,
        "policy": None,
        "requests": planned_rows(bundle),
    }


def read_serving_input(campaign: Path, packet: Path) -> dict[str, object]:
    """Check the full packet and current sealed campaign identities before callbacks.

    Args:
        campaign: Immutable retained capacity campaign.
        packet: Sidecar JSON. References stay beneath this file's own directory.
    Returns:
        Strict packet with every planned row, even rows not yet observed.
    Raises:
        ValueError: Identity, row population, contract or reference syntax differs.
        OSError: An existing required original is unreadable.
    """
    value = read_object(packet)
    expected = prepare_serving_input(campaign)
    if set(value) != set(expected):
        raise CapacityError("unexpected serving input fields")
    for key in expected:
        if key not in ("requests", "policy") and value[key] != expected[key]:
            raise CapacityError("serving input campaign/profile differs")
    if value["policy"] is not None:
        parse_reference(value["policy"])
    rows = value["requests"]
    originals = cast(list[dict[str, object]], expected["requests"])
    if not isinstance(rows, list) or len(rows) != len(originals):
        raise CapacityError("serving request population omitted or added")
    for row, original in zip(rows, originals, strict=True):
        row = exact(row, set(original), "serving request")
        for key in original:
            if key not in ("baseline", "scope", "io") and row[key] != original[key]:
                raise CapacityError("serving request order/identity differs")
        for role in ("baseline", "scope", "io"):
            if row[role] is not None:
                parse_reference(row[role])
    return value


def policy_identity(bundle: dict[str, object], bundle_sha: str) -> dict[str, object]:
    """Derive fixed policy identity without creating a pre-capture declaration.

    Args:
        bundle: Validated campaign bundle.
        bundle_sha: Actual bundle digest.
    Returns:
        Exact supported byte/scope/source policy fields; no time or success flag.
    Raises:
        ValueError: Bundle, source files or digest are invalid/unavailable.
    """
    digest_value(bundle_sha)
    plan = object_value(bundle["plan"], "plan")
    return {
        "g4_serving_policy_version": VERSION,
        "profile": PROFILE,
        "campaign_bundle_sha256": bundle_sha,
        "plan_sha256": sweep_plan_sha256(plan),
        "configuration_family_sha256": plan["configuration_family_sha256"],
        "clock_domain": plan["clock_domain"],
        "byte_policy": "exact_full_chunk_payload_v1",
        "assumptions": (
            "controlled_root_producer_no_unrecorded_privileged_namespace_changes"
        ),
        "capture_sources": capture_sources(bundle),
    }


def canonical_sha(value: object) -> str:
    """Hash finite canonical metadata, never invent a measurement identity.

    Args:
        value: JSON-serializable metadata.
    Returns:
        Digest of its canonical representation.
    Raises:
        ValueError: Value contains nonfinite numbers or unsupported data.
    """
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def process_identity(stat: object) -> dict[str, int]:
    """Reparse stable PID/parent/start ticks from an untrusted Linux stat original.

    Args:
        stat: Retained /proc/PID/stat text.
    Returns:
        Stable identity fields; changing CPU time/state fields are not identities.
    Raises:
        CapacityError: The raw stat shape or identity is invalid.
    """
    if not isinstance(stat, str):
        raise CapacityError("raw process stat missing")
    try:
        pid = int(stat[: stat.index("(")])
        fields = stat[stat.rindex(")") + 1 :].split()
        parent, ticks = int(fields[1]), int(fields[19])
    except (ValueError, IndexError) as exc:
        raise CapacityError("malformed process stat") from exc
    if parent == pid:
        raise CapacityError("self-parent process identity")
    return {
        "pid": integer(pid, "PID", 1),
        "parent_pid": integer(parent, "parent PID"),
        "start_ticks": integer(ticks, "start ticks", 1),
    }

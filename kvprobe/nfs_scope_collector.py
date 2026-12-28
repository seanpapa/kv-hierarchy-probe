# SPDX-License-Identifier: Apache-2.0
"""M1 bounded metadata primitive and replay; no live acceptance or Gate credit.

Copied whole from the maintainer's reviewed capture code; imports point at the
SDK. Records name their role (for example ``scope_capture.py``); the file that
fills each role is listed in ``kvprobe.nfs_capacity_capture_profile``. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Callable, Iterator, Protocol

# Local
from .nfs_capacity_capture_profile import local_sources
from .nfs_proc_source import (
    CaptureRole,
    HostContext,
    Namespace,
    Observation,
    ProcHandle,
    observe_process,
)


VERSION = "0.1.0-experimental"
NO_CREDIT = {
    "collector_trust": "not_established",
    "scope_qualification": "unavailable",
    "serving_verification": "not_assessed",
    "numeric_claims": "suppressed",
}


class MetadataError(ValueError):
    """Invalid binding/receipt, rather than an accepted acquisition finding."""


def source_identity() -> dict[str, str]:
    """Hash this collector's two source files; this is not execution authentication.

    Returns:
        Collector role name (``metadata_collector.py``, ``proc_source.py``) to
        the SHA-256 of the installed SDK file that fills the role.
    Raises:
        OSError: The installed source bytes are unavailable.
    """
    return local_sources("collector")


def encoded(value: object) -> bytes:
    """Encode finite canonical metadata for hashes and exclusive local artifacts.

    Args:
        value: JSON-serializable collector metadata.
    Returns:
        Canonical UTF-8 bytes; no producer authentication is implied.
    Raises:
        ValueError: Nonfinite or non-JSON input.
    """
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _integer(value: object, minimum: int = 0) -> int:
    """Refuse booleans and negative original identity/clock values."""
    if type(value) is not int or value < minimum:
        raise MetadataError("invalid original integer")
    return value


def _object(value: object, keys: set[str]) -> dict[str, object]:
    """Require exact raw contract fields, never optional success assertions."""
    if not isinstance(value, dict) or set(value) != keys:
        raise MetadataError("unexpected metadata fields")
    return value


def _namespace(value: object) -> dict[str, object]:
    """Validate FD device/inode plus the observed mount-namespace label."""
    row = _object(value, {"device", "inode", "label"})
    _integer(row["device"])
    inode = _integer(row["inode"], 1)
    if row["label"] != f"mnt:[{inode}]":
        raise MetadataError("namespace FD/label mismatch")
    return row


def _identity(value: object) -> dict[str, object]:
    """Validate a pre-registered static process identity."""
    row = _object(value, {"pid", "uid", "start_ticks"})
    _integer(row["pid"], 1)
    _integer(row["uid"])
    _integer(row["start_ticks"], 1)
    return row


def _stat(text: object) -> tuple[int, int, int]:
    """Reparse raw Linux stat PID, parent and start ticks."""
    if not isinstance(text, str):
        raise MetadataError("stat text missing")
    try:
        pid = int(text[: text.index("(")])
        fields = text[text.rindex(")") + 1 :].split()
        parent, start = int(fields[1]), int(fields[19])
    except (ValueError, IndexError) as exc:
        raise MetadataError("malformed stat") from exc
    _integer(pid, 1)
    _integer(parent)
    _integer(start, 1)
    if parent == pid:
        raise MetadataError("self-parent process")
    return pid, parent, start


def _uid(status: object, pid: int, parent: int) -> int:
    """Reparse exact PID/PPID/UID quartet from raw inside-process status."""
    if not isinstance(status, str):
        raise MetadataError("inside status missing")
    fields = {}
    for line in status.splitlines():
        key, sep, value = line.partition(":")
        if sep and key in ("Pid", "PPid", "Uid"):
            if key in fields:
                raise MetadataError("duplicate status identity")
            try:
                fields[key] = [int(x) for x in value.split()]
            except ValueError as exc:
                raise MetadataError("malformed status") from exc
    if (
        fields.get("Pid") != [pid]
        or fields.get("PPid") != [parent]
        or len(fields.get("Uid", [])) != 4
        or len(set(fields["Uid"])) != 1
    ):
        raise MetadataError("stat/status identity mismatch")
    return _integer(fields["Uid"][0])


@dataclass(frozen=True)
class Recipe:
    """Resource guards; synthetic overrides change recipe hashes, not thresholds."""

    deadline_ns: int = 10_000_000_000
    passes: int = 2
    max_pids: int = 4096
    max_json_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        """Refuse unsupported guards; these are not measured performance limits."""
        if (
            not 1 <= _integer(self.deadline_ns) <= 10_000_000_000
            or type(self.passes) is not int
            or self.passes != 2
            or not 1 <= _integer(self.max_pids) <= 4096
            or not 4096 <= _integer(self.max_json_bytes) <= 8 * 1024 * 1024
        ):
            raise MetadataError("unsupported bounded recipe")

    def digest(self) -> str:
        """Return the exact guard recipe digest for a pre-capture binding."""
        return sha256(encoded(asdict(self))).hexdigest()


@dataclass(frozen=True)
class Binding:
    """Explicit runtime input; caller registration is not authenticated by M1."""

    bundle_sha256: str
    group_id: str
    operation_id: str
    transaction_id: str
    boot_id: str
    time_namespace: str
    target: Namespace
    outer: Namespace
    owner: dict[str, object]
    actor: dict[str, object]
    collector: dict[str, object]
    allowed: tuple[dict[str, object], ...]

    def __post_init__(self) -> None:
        """Validate identifiers and a finite static process registration."""
        if not re.fullmatch(r"[a-f0-9]{64}", self.bundle_sha256):
            raise MetadataError("invalid bundle hash")
        for label in (self.group_id, self.transaction_id):
            if not isinstance(label, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,128}", label
            ):
                raise MetadataError("invalid binding identifier")
        if not re.fullmatch(r"op-[0-9]{4}", self.operation_id):
            raise MetadataError("invalid operation")
        if not re.fullmatch(
            r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", self.boot_id
        ) or not re.fullmatch(r"time:\[[0-9]+\]", self.time_namespace):
            raise MetadataError("invalid clock domain")
        _namespace(asdict(self.target))
        _namespace(asdict(self.outer))
        for value in (self.owner, self.actor, self.collector, *self.allowed):
            _identity(value)
        if not 1 <= len(self.allowed) <= 256 or len(
            {r["pid"] for r in self.allowed}
        ) != len(self.allowed):
            raise MetadataError("invalid allowlist")
        if self.owner not in self.allowed or self.actor not in self.allowed:
            raise MetadataError("missing registered owner/actor")

    def digest(self, recipe: Recipe) -> str:
        """Bind every supplied runtime identity and the exact recipe guard values."""
        return sha256(
            encoded({"binding": asdict(self), "recipe_sha256": recipe.digest()})
        ).hexdigest()


class ProcSource(Protocol):
    """Read-only acquisition interface; M1 always tests a synthetic implementation."""

    def pids(self) -> Iterator[int]:
        """Enumerate every visible numeric PID with no credential filter."""
        ...

    def pin(self, pid: int) -> ProcHandle:
        """Pin an actual or synthetic process identity."""
        ...

    def context(self) -> HostContext:
        """Read collector identity and boot/time namespace provenance."""
        ...


def _observation(
    value: object, target: Namespace
) -> tuple[str, dict[str, object] | None]:
    """Recompute inside/outside/vanished/unresolved from original brackets."""
    row = _object(value, set(Observation.__dataclass_fields__))
    pid = _integer(row["pid"], 1)
    alive = row["alive_after"]
    if alive is not None and type(alive) is not bool:
        raise MetadataError("invalid pinned liveness")
    if row["liveness_error"] is not None:
        secondary = _object(row["liveness_error"], {"stage", "errno", "message"})
        if (
            secondary["stage"] != "pidfd_poll"
            or alive is not None
            or not isinstance(secondary["message"], str)
        ):
            raise MetadataError("inconsistent secondary liveness error")
        if secondary["errno"] is not None:
            _integer(secondary["errno"], 1)
        return "unresolved", None
    error = row["error"]
    if error is not None:
        e = _object(error, {"stage", "errno", "message"})
        if not isinstance(e["stage"], str) or not isinstance(e["message"], str):
            raise MetadataError("malformed acquisition error")
        if e["errno"] is not None:
            _integer(e["errno"], 1)
        if (e["stage"] == "pidfd_open" and e["errno"] == 3 and alive is None) or (
            e["errno"] in (2, 3) and alive is False
        ):
            return "vanished", None
        return "unresolved", None
    if alive is not True:
        return "vanished" if alive is False else "unresolved", None
    first = _stat(row["stat_before"])
    last = _stat(row["stat_after"])
    before = _namespace(row["namespace_before"])
    after = _namespace(row["namespace_after"])
    if first[0] != pid or first != last or before != after:
        return "identity_race", None
    if before != asdict(target):
        if row["status"] is not None or row["mountinfo"] is not None:
            raise MetadataError("outside credentials must not be collected")
        return "outside", None
    identity = {
        "pid": pid,
        "uid": _uid(row["status"], pid, first[1]),
        "start_ticks": first[2],
    }
    return "inside", identity


def assess_collection(
    receipt: object, binding: Binding, recipe: Recipe
) -> dict[str, object]:
    """Replay raw populations and identities; never trust saved success flags.

    Args:
        receipt: Raw M1 receipt from collect_metadata; no other schema is accepted.
        binding: Same static runtime binding, not a collector-authentication token.
        recipe: Same bounded recipe, including its digest.
    Returns:
        complete/incomplete plus findings and explicit no-credit fields. Complete
        means collection prerequisites only, not scope/serving verification.
    Raises:
        MetadataError: Receipt/binding/schema/population or raw identities conflict.
    """
    row = _object(
        receipt,
        {
            "scope_collection_record_version",
            "binding_sha256",
            "recipe_sha256",
            "phase",
            "provenance",
            "interval_ns",
            "context_before",
            "context_after",
            "passes",
            "acquisition_error",
            "source_sha256",
        },
    )
    if (
        row["scope_collection_record_version"] != VERSION
        or row["binding_sha256"] != binding.digest(recipe)
        or row["recipe_sha256"] != recipe.digest()
        or row["phase"] not in ("before", "after")
        or row["provenance"] not in ("synthetic", "linux_proc")
        or row["source_sha256"] != source_identity()
    ):
        raise MetadataError("receipt identity mismatch")
    interval = row["interval_ns"]
    if not isinstance(interval, list) or len(interval) != 2:
        raise MetadataError("invalid receipt interval")
    start, end = map(_integer, interval)
    if end < start:
        raise MetadataError("backwards collection clock")
    reasons = []
    if end - start > recipe.deadline_ns:
        reasons.append("deadline_exceeded")
    if row["acquisition_error"] is not None:
        reasons.append("acquisition_incomplete")
    if asdict(binding.target) == asdict(binding.outer):
        reasons.append("shared_outer_namespace")
    for key in ("context_before", "context_after"):
        ctx = row[key]
        if ctx is None:
            reasons.append("collector_context_missing")
            continue
        context = _object(ctx, {"collector", "boot_id", "time_namespace"})
        if (
            context["boot_id"] != binding.boot_id
            or context["time_namespace"] != binding.time_namespace
        ):
            raise MetadataError("collector clock domain drift")
        kind, identity = _observation(context["collector"], binding.outer)
        if kind != "inside" or identity != binding.collector:
            reasons.append("collector_identity_unresolved")
        elif identity["uid"] != 0:
            reasons.append("collector_not_root")
    scans = row["passes"]
    if not isinstance(scans, list) or len(scans) != 2:
        reasons.append("passes_incomplete")
        scans = scans if isinstance(scans, list) else []
    union = set()
    sets = []
    mounts = []
    allowed = {r["pid"]: r for r in binding.allowed}
    for number, scan in enumerate(scans):
        scan = _object(
            scan,
            {"index", "listed_pids", "enumeration_complete", "observations", "error"},
        )
        if type(scan["index"]) is not int or scan["index"] != number:
            raise MetadataError("scan order mismatch")
        listed = scan["listed_pids"]
        if not isinstance(listed, list) or len(set(listed)) != len(listed):
            raise MetadataError("duplicate scan PID")
        for pid in listed:
            _integer(pid, 1)
        union.update(listed)
        if type(scan["enumeration_complete"]) is not bool:
            raise MetadataError("invalid enumeration flag")
        if not scan["enumeration_complete"] or scan["error"] is not None:
            reasons.append("scan_incomplete")
        observations = scan["observations"]
        if not isinstance(observations, list):
            raise MetadataError("observations missing")
        pids = [r["pid"] for r in observations]
        if len(set(pids)) != len(pids) or any(pid not in listed for pid in pids):
            raise MetadataError("extra/duplicate observed PID")
        if set(pids) != set(listed):
            reasons.append("listed_process_unobserved")
        members = {}
        parents = {}
        for raw in observations:
            kind, identity = _observation(raw, binding.target)
            if kind in ("unresolved", "identity_race"):
                reasons.append(kind)
            if kind == "inside":
                pid = identity["pid"]
                members[pid] = identity
                parents[pid] = _stat(raw["stat_after"])[1]
                if pid == binding.owner["pid"]:
                    mount = raw["mountinfo"]
                    if not isinstance(mount, str) or not mount.strip():
                        reasons.append("owner_mountinfo_missing")
                    else:
                        mounts.append(mount)
                if pid not in allowed:
                    reasons.append("foreign_member")
                elif identity != allowed[pid]:
                    raise MetadataError("registered PID/UID/start drift")
        if binding.owner["pid"] not in members or binding.actor["pid"] not in members:
            reasons.append("owner_or_actor_missing")
        for pid in parents:
            seen = set()
            while pid != binding.owner["pid"]:
                if pid not in parents:
                    reasons.append("ancestry_unresolved")
                    break
                if pid in seen:
                    raise MetadataError("cyclic ancestry")
                seen.add(pid)
                pid = parents[pid]
        sets.append(members)
    if len(union) > recipe.max_pids:
        reasons.append("pid_budget_exceeded")
    if len(sets) == 2 and sets[0] != sets[1]:
        reasons.append("membership_changed")
    if len(mounts) == 2 and mounts[0] != mounts[1]:
        reasons.append("owner_mountinfo_changed")
    return {
        "collection_status": "incomplete" if reasons else "complete",
        "findings": sorted(set(reasons)),
        **NO_CREDIT,
    }


def collect_metadata(
    binding: Binding,
    recipe: Recipe,
    source: ProcSource,
    now_ns: Callable[[], int],
    provenance: str,
    phase: str,
) -> dict[str, object]:
    """Collect two bounded, credential-unfiltered metadata passes without signals.

    Args:
        binding: Explicit pre-registered owner/actor/collector and namespace facts.
        recipe: Fixed resource guards. Actual policy/launch authentication is M3.
        source: Read-only Linux backend or injected synthetic proc/FD implementation.
        now_ns: Explicit monotonic clock, synthetic in M1 tests.
        provenance: synthetic or linux_proc label; it grants no trust.
        phase: Explicit before or after acquisition, bound before scanning begins.
    Returns:
        Raw M1 receipt. Acquisition failures/limits retain partial populations,
        actual errno and stage; no partial result can yield a successful ACK.
        Oversized JSON is replaced by an explicit incomplete diagnostic/hash.
    Raises:
        MetadataError: Invalid provenance/clock or impossible raw input contract.
        OSError: A backend resource-close failure may propagate to the controller.
    """
    if provenance not in ("synthetic", "linux_proc") or phase not in (
        "before",
        "after",
    ):
        raise MetadataError("invalid provenance")
    start = _integer(now_ns())
    previous = start

    def clock() -> int:
        nonlocal previous
        current = _integer(now_ns())
        if current < previous:
            raise MetadataError("clock moved backwards")
        previous = current
        return current

    receipt = {
        "scope_collection_record_version": VERSION,
        "binding_sha256": binding.digest(recipe),
        "recipe_sha256": recipe.digest(),
        "phase": phase,
        "provenance": provenance,
        "interval_ns": [start, start],
        "context_before": None,
        "context_after": None,
        "passes": [],
        "acquisition_error": None,
        "source_sha256": source_identity(),
    }
    seen = set()
    stopped = False
    try:
        receipt["context_before"] = asdict(source.context())
        for index in range(2):
            scan = {
                "index": index,
                "listed_pids": [],
                "enumeration_complete": False,
                "observations": [],
                "error": None,
            }
            receipt["passes"].append(scan)
            if stopped:
                scan["error"] = {"stage": "not_started"}
                continue
            try:
                for pid in source.pids():
                    _integer(pid, 1)
                    if pid in scan["listed_pids"]:
                        raise MetadataError("duplicate proc enumeration")
                    scan["listed_pids"].append(pid)
                    seen.add(pid)
                    if len(seen) > recipe.max_pids:
                        scan["error"] = {"stage": "pid_budget_exceeded"}
                        stopped = True
                        break
                    if clock() - start > recipe.deadline_ns:
                        scan["error"] = {"stage": "deadline_exceeded"}
                        stopped = True
                        break
                    observation = observe_process(
                        source,
                        pid,
                        binding.target,
                        CaptureRole.OWNER
                        if pid == binding.owner["pid"]
                        else CaptureRole.MEMBER,
                    )
                    scan["observations"].append(asdict(observation))
                    if len(encoded(receipt)) > recipe.max_json_bytes - 1024:
                        scan["error"] = {"stage": "json_budget_exceeded"}
                        stopped = True
                        break
                else:
                    scan["enumeration_complete"] = True
            except OSError as exc:
                scan["error"] = {
                    "stage": "enumeration",
                    "errno": exc.errno,
                    "message": str(exc),
                }
                stopped = True
        receipt["context_after"] = asdict(source.context())
    except OSError as exc:
        receipt["acquisition_error"] = {
            "stage": "context",
            "errno": exc.errno,
            "message": str(exc),
        }
    receipt["interval_ns"][1] = clock()
    data = encoded(receipt)
    if len(data) > recipe.max_json_bytes:
        receipt.update(
            context_before=None,
            context_after=None,
            passes=[],
            acquisition_error={
                "stage": "json_budget_exceeded",
                "omitted_bytes": len(data),
                "omitted_sha256": sha256(data).hexdigest(),
            },
        )
    return receipt


class FrameSequence:
    """Exclusive receipt writer and ACK gate; no IPC transport or workload launcher."""

    def __init__(self, binding: Binding, recipe: Recipe, output: Path) -> None:
        """Create a fresh caller-preflighted local artifact directory.

        Args:
            binding: Exact static collection identity.
            recipe: Same resource guards as receipt acquisition.
            output: New exclusive local root; filesystem suitability is M2/M3.
        Raises:
            OSError: Directory exists or cannot be created.
        """
        output.mkdir(mode=0o700)
        self.output = output.resolve(strict=True)
        self.binding = binding
        self.recipe = recipe
        self.initial_binding_sha256 = binding.digest(recipe)
        self.state = "WAIT_BEFORE"
        self.before_end = None

    def accept(
        self, phase: str, transaction_id: str, receipt: object
    ) -> dict[str, object]:
        """Recheck originals and persist before issuing a simulated control ACK.

        Args:
            phase: before followed by after exactly once.
            transaction_id: Same bound token; no cross-operation ACK borrowing.
            receipt: Raw M1 receipt. Saved verdict/extra fields are rejected.
        Returns:
            BEFORE_ACK/AFTER_ACK only for complete replay and exclusive write;
            otherwise STOP with no ACK and preserved failure receipt.
        Raises:
            MetadataError: Wrong token/order/identity or contradictory raw content.
            OSError: Exclusive write fails; sequence stops and no ACK is issued.
        """
        try:
            if self.binding.digest(self.recipe) != self.initial_binding_sha256:
                raise MetadataError("registration changed during frame sequence")
            if transaction_id != self.binding.transaction_id or (
                phase,
                self.state,
            ) not in (("before", "WAIT_BEFORE"), ("after", "WAIT_AFTER")):
                raise MetadataError("wrong transaction or phase order")
            if not isinstance(receipt, dict) or receipt.get("phase") != phase:
                raise MetadataError("receipt phase mismatch")
            data = encoded(receipt)
            if len(data) > self.recipe.max_json_bytes:
                raise MetadataError("receipt exceeds JSON guard")
            with (self.output / (phase + ".receipt.json")).open("xb") as stream:
                stream.write(data)
            assessment = assess_collection(receipt, self.binding, self.recipe)
            if phase == "after" and receipt["interval_ns"][0] <= self.before_end:
                raise MetadataError("after frame overlaps before frame")
            if assessment["collection_status"] != "complete":
                self.state = "STOPPED"
                return {"ack": None, "action": "STOP", "assessment": assessment}
            self.before_end = receipt["interval_ns"][1]
            self.state = "WAIT_AFTER" if phase == "before" else "DONE"
            return {
                "ack": phase.upper() + "_ACK",
                "receipt_sha256": sha256(data).hexdigest(),
                "binding_sha256": self.binding.digest(self.recipe),
                **NO_CREDIT,
            }
        except (ValueError, OSError):
            self.state = "STOPPED"
            raise

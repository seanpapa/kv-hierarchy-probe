# SPDX-License-Identifier: Apache-2.0
"""Root-side synchronous M1 acquisition for one controlled G4 operation.

Copied whole from the maintainer's reviewed capture code; imports point at the
SDK. Records name their role (for example ``scope_capture.py``); the file that
fills each role is listed in ``kvprobe.nfs_capacity_capture_profile``. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Iterator, cast

# Local
from .nfs_capacity_artifacts import file_digest, read_object
from .nfs_capacity_replay import validate_bundle, write_json
from .nfs_capacity_serving_contract import VERSION, exact, integer, policy_identity
from .nfs_proc_source import (
    CaptureRole,
    HostContext,
    LinuxProcIO,
    Namespace,
    ProcHandle,
    observe_process,
)
from .nfs_scope_collector import Binding, Recipe, collect_metadata, source_identity


def binding_from_original(value: object) -> Binding:
    """Reconstruct the strict M1 binding; do not consume an acceptance flag.

    Args:
        value: Raw asdict(Binding) record.
    Returns:
        Validated Binding with target/outer namespace FD identities.
    Raises:
        ValueError: Shape, identity or static registration is invalid.
    """
    row = exact(
        value,
        {
            "bundle_sha256",
            "group_id",
            "operation_id",
            "transaction_id",
            "boot_id",
            "time_namespace",
            "target",
            "outer",
            "owner",
            "actor",
            "collector",
            "allowed",
        },
        "scope binding",
    )
    spaces = []
    for name in ("target", "outer"):
        namespace = exact(row[name], {"device", "inode", "label"}, "namespace")
        spaces.append(
            Namespace(
                integer(namespace["device"], "namespace device"),
                integer(namespace["inode"], "namespace inode", 1),
                cast(str, namespace["label"]),
            )
        )
    if not isinstance(row["allowed"], list):
        raise ValueError("scope allowlist must be a list")
    return Binding(
        cast(str, row["bundle_sha256"]),
        cast(str, row["group_id"]),
        cast(str, row["operation_id"]),
        cast(str, row["transaction_id"]),
        cast(str, row["boot_id"]),
        cast(str, row["time_namespace"]),
        spaces[0],
        spaces[1],
        cast(dict[str, object], row["owner"]),
        cast(dict[str, object], row["actor"]),
        cast(dict[str, object], row["collector"]),
        tuple(cast(list[dict[str, object]], row["allowed"])),
    )


def recipe_from_original(value: object) -> Recipe:
    """Reconstruct exact finite M1 resource bounds.

    Args:
        value: Raw asdict(Recipe) record.
    Returns:
        Validated Recipe; no implicit broadening of thresholds.
    Raises:
        ValueError: Unknown fields or invalid bounds.
    """
    row = exact(
        value, {"deadline_ns", "passes", "max_pids", "max_json_bytes"}, "scope recipe"
    )
    return Recipe(**cast(dict[str, int], row))


def write_policy(campaign: Path, output: Path, quiet_min_ns: int) -> None:
    """Freeze a controlled-root policy before any included operation capture.

    Args:
        campaign: Prepared campaign whose immutable bundle already exists.
        output: Fresh JSON outside the measured NFS tier/campaign.
        quiet_min_ns: Explicit positive minimum per quiet window, up to ten seconds.
    Raises:
        PermissionError: Caller is not root.
        ValueError: Unsupported identity, duration or output location.
        OSError: Required source/proc originals or exclusive output fail.
    """
    if os.geteuid() != 0:
        raise PermissionError("scope policy requires the trusted root coordinator")
    integer(quiet_min_ns, "quiet duration", 1)
    if quiet_min_ns > 10_000_000_000:
        raise ValueError("quiet duration outside bounded profile")
    bundle = read_object(campaign / "bundle.json")
    validate_bundle(bundle)
    if output.resolve().is_relative_to(campaign.resolve()):
        raise ValueError("policy output must be outside the campaign")
    policy = policy_identity(bundle, file_digest(campaign / "bundle.json"))
    policy.update(
        declared_ns=time.monotonic_ns(),
        quiet_min_ns=quiet_min_ns,
        provenance="controlled_capture",
        m1_sources=source_identity(),
    )
    write_json(output, policy)


def begin_scope(binding: Binding, recipe: Recipe, directory: Path) -> None:
    """Acquire a root before receipt synchronously before quiet-before begins.

    Args:
        binding: Actual root/actor/owner namespace registration for this operation.
        recipe: Explicit bounded M1 scan recipe.
        directory: Fresh local sidecar directory outside measured storage.
    Raises:
        PermissionError: Caller is not root.
        ValueError: Clock/registration/acquisition contract is invalid.
        OSError: Actual Linux acquisition or exclusive output fails.
    Notes:
        Controller must inspect the receipt before allowing the workload and must
        bound this child externally; M1 cooperative deadlines do not interrupt a
        blocked kernel syscall. No daemon or asynchronous ACK transport is used.
    """
    if os.geteuid() != 0 or os.getpid() != binding.collector["pid"]:
        raise PermissionError("actual root collector differs from registration")
    directory.mkdir(exist_ok=False)
    write_json(
        directory / "registration.json",
        {
            "g4_scope_capture_version": VERSION,
            "binding": asdict(binding),
            "recipe": asdict(recipe),
            "declared_ns": time.monotonic_ns(),
            "source_sha256": file_digest(Path(__file__)),
        },
    )
    source = RootSource(binding)
    before = collect_metadata(
        binding, recipe, source, time.monotonic_ns, "linux_proc", "before"
    )
    write_json(directory / "before.json", before)


def finish_scope(directory: Path) -> Path:
    """Acquire the after receipt and create a new immutable scope witness.

    Args:
        directory: Existing begin_scope output owned by the same root coordinator.
    Returns:
        New scope.json reference record; before originals are never overwritten.
    Raises:
        PermissionError: Actual collector identity differs.
        ValueError: Registration or before receipt is invalid.
        OSError: Acquisition or exclusive writing fails.
    """
    registration = read_object(directory / "registration.json")
    binding = binding_from_original(registration["binding"])
    recipe = recipe_from_original(registration["recipe"])
    if os.geteuid() != 0 or os.getpid() != binding.collector["pid"]:
        raise PermissionError("actual root collector differs from registration")
    after = collect_metadata(
        binding, recipe, RootSource(binding), time.monotonic_ns, "linux_proc", "after"
    )
    write_json(directory / "after.json", after)
    result = {
        **registration,
        "before": {
            "path": "before.json",
            "sha256": file_digest(directory / "before.json"),
        },
        "after": {
            "path": "after.json",
            "sha256": file_digest(directory / "after.json"),
        },
    }
    output = directory / "scope.json"
    write_json(output, result)
    return output


class RootSource:
    """Concrete LinuxProcIO plus collector context for the unchanged M1 API."""

    def __init__(self, binding: Binding) -> None:
        """Bind the known outer namespace for actual collector context.

        Args:
            binding: Immutable runtime registration.
        """
        self.binding = binding
        self.io = LinuxProcIO()

    def pids(self) -> Iterator[int]:
        """Enumerate the full visible proc population; propagate acquisition errors."""
        return self.io.pids()

    def pin(self, pid: int) -> ProcHandle:
        """Pin one PID with the existing pidfd/proc FD implementation."""
        return self.io.pin(pid)

    def context(self) -> HostContext:
        """Acquire the actual collector identity and boot/time namespace."""
        return HostContext(
            observe_process(
                self.io, os.getpid(), self.binding.outer, CaptureRole.MEMBER
            ),
            Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            os.readlink("/proc/self/ns/time"),
        )

# SPDX-License-Identifier: Apache-2.0
"""Experimental G4 capacity reader port (reader-side code only).

Ported from the maintainer's reviewed G4 reader. Only definitions the reader
uses are copied. Source identity: recorded producer digests are compared with
the campaign's own source snapshot. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
from typing import cast

# Local
from .nfs_capacity_collector import Binding, Namespace, Recipe
from .nfs_capacity_serving_contract import exact, integer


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

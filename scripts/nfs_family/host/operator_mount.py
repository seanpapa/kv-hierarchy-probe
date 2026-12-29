# SPDX-License-Identifier: Apache-2.0
"""NFS/RDMA mount options for one prepared Gate, from the operator file.

The host programs mount the operator's export with the options in
``<ready>/operator.json`` (key ``mount_options``), which the coordinator
copies into every prepared Gate directory. Nothing host-specific is kept in
code. The options must name ``proto=rdma``; anything else is refused rather
than guessed.
"""

# Standard
from pathlib import Path
import json


class OperatorMountError(ValueError):
    """The operator file is missing or its mount options cannot be used."""


def mount_options(ready: Path) -> str:
    """Return the operator's mount options for the Gate prepared in ``ready``.

    Args:
        ready: Prepared Gate directory holding ``operator.json``.

    Returns:
        The comma-separated mount options, verbatim.

    Raises:
        OperatorMountError: ``operator.json`` is missing or unreadable, or
            ``mount_options`` is not a string of non-empty options without
            spaces that includes ``proto=rdma``.
    """
    try:
        value = json.loads((Path(ready) / "operator.json").read_bytes())
    except (OSError, json.JSONDecodeError) as exc:
        raise OperatorMountError("cannot read operator.json") from exc
    options = value.get("mount_options") if isinstance(value, dict) else None
    if not isinstance(options, str):
        raise OperatorMountError("operator.json has no mount_options")
    parts = options.split(",")
    if any(not p or any(c.isspace() for c in p) for p in parts):
        raise OperatorMountError("mount_options are malformed")
    if "proto=rdma" not in parts:
        raise OperatorMountError("mount_options must include proto=rdma")
    return options

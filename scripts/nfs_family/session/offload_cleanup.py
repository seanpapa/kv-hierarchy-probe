# SPDX-License-Identifier: Apache-2.0
"""LMCache offload cleanup selection for the public tiny session: installed only.

The public session runs LMCache's installed offload server and its installed
shutdown. ``offload_cleanup: wakeup_reference`` (a wake-up-and-join offload
server used in the maintainer's own measured runs) is not part of this
package and is refused here, never emulated.

Known limit of the installed shutdown, recorded rather than hidden: after the
public shutdown API returns and about five seconds of drain, a non-daemon
``asyncio_0`` thread remains, so API shutdown is recorded as incomplete; the
installed ``ZMQOffloadServer.close()`` can also abort when it closes a socket
while its receiver thread is blocked in ``recv``. Both need an LMCache
upstream fix. Gate judgement does not read shutdown results; Gate separation
needs an integer exit code and an empty process group.
"""

# Standard
from enum import Enum
from pathlib import Path

# Local
from sweep_common import write_json


class CleanupMode(str, Enum):
    """Offload cleanup modes a launch may name; only ``installed`` runs here."""

    INSTALLED = "installed"
    WAKEUP_REFERENCE = "wakeup_reference"


class CleanupSelection:
    """Record the installed selection for one child; refuse any other mode."""

    def __init__(self, root: Path, mode: CleanupMode, namespace: str) -> None:
        """Write ``offload-cleanup-selected.json`` for the installed mode.

        Args:
            root: Fresh group-local artifact directory.
            mode: Mode named by the launch.
            namespace: Installed LMCache namespace.

        Raises:
            ValueError: ``mode`` is not ``installed``.
            OSError: The selection record cannot be written exclusively.
        """
        if mode is not CleanupMode.INSTALLED:
            raise ValueError(
                "offload_cleanup " + mode.value + " is not available in the public "
                "session; use installed"
            )
        self.root = root
        self.mode = mode
        self.boundary = None
        write_json(
            root / "offload-cleanup-selected.json",
            {
                "mode": mode.value,
                "namespace": namespace,
                "scope": "private_child_process_only",
                "serving_verification": "not_assessed",
            },
        )

    def observe_ready(self) -> None:
        """Nothing to observe for the installed server."""

    def observe_closed(self) -> dict[str, object]:
        """Never called for the installed mode.

        Raises:
            ValueError: Always; there is no reference server to observe.
        """
        raise ValueError("no reference offload server in the installed mode")

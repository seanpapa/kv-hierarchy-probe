# SPDX-License-Identifier: Apache-2.0
"""Connect the existing capacity session to completion and root-scope capture."""

# Standard
from pathlib import Path
from typing import cast
import json
import os
import socket

# Local
from kvprobe.nfs_capacity_capture_io import IOCompletionCapture
from g4_session import CapacitySession
from sweep_common import write_json
from sweep_io import SweepIO
import tiny_session


def scope_request(endpoint: Path, group: str, phase: str, action: str) -> None:
    """Wait for the root coordinator's before/after acquisition acknowledgment.

    Args:
        endpoint: Local Unix socket, outside measured storage.
        group: Exact planned group name.
        phase: Exact planned retrieval operation.
        action: before or after; no caller success declaration.
    Raises:
        OSError: Connect/read deadline or acquisition failed.
        ValueError: Root response is incomplete or refuses acquisition.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(30)
        peer.connect(str(endpoint))
        peer.sendall(
            json.dumps({"group": group, "phase": phase, "action": action}).encode()
            + b"\n"
        )
        with peer.makefile("rb") as reader:
            response = reader.readline(8193)
        if len(response) > 8192 or not response.endswith(b"\n"):
            raise ValueError("scope acknowledgment missing or oversized")
        result = json.loads(response)
        if set(result) != {"acquired", "error"} or result["acquired"] is not True:
            raise ValueError(
                "root scope acquisition refused: " + str(result.get("error"))
            )


class CompletionSweepIO(SweepIO):
    """Keep existing invocation/buffer records around the strict completion read."""

    def __init__(self, root: Path, tier: Path) -> None:
        """Initialize both ledgers outside the measured filesystem.

        Args:
            root: Existing fresh invocation-original directory.
            tier: Fresh measured tier directory.
        Raises:
            OSError: Directory identity is unavailable.
            ValueError: Originals and tier are on the same filesystem.
        """
        super().__init__(root, tier)
        self.completion = IOCompletionCapture(tier)

    def install(self, backend: type[object]) -> None:
        """Install completion first, then preserve the existing invocation wrapper.

        Args:
            backend: Reviewed LocalDiskBackend class with public read_file.
        Raises:
            AttributeError: The expected public backend API is unavailable.
        """
        original = backend.read_file
        backend.read_file = self.completion.hook(original)
        super().install(backend)


class ServingSession(CapacitySession):
    """Existing capacity session plus synchronous per-retrieval witnesses."""

    def __init__(self, bundle: dict[str, object], root: Path, tier: Path) -> None:
        """Wire the completion adapter before TinySession constructs SweepIO.

        Args:
            bundle: Source-bound capacity-only bundle.
            root: Fresh planned group directory.
            tier: Fresh NFS tier for this group.
        Raises:
            ValueError: Group, snapshot or reference stack differs.
            OSError: Setup or original acquisition fails.
        Notes:
            A fresh bounded process owns each session. Restore the module factory
            even if setup fails; the installed backend hooks die with that process.
        """
        original = tiny_session.SweepIO
        tiny_session.SweepIO = CompletionSweepIO
        try:
            super().__init__(bundle, root, tier)
        finally:
            tiny_session.SweepIO = original
        self.completion = cast(CompletionSweepIO, self.io).completion
        self.endpoint = Path(os.environ["KVPROBE_G4_SCOPE_SOCKET"])
        self.side = Path(os.environ["KVPROBE_G4_SERVING_DIR"])
        self.point = bundle["plan"]["capacity_points"][
            int(root.name.removeprefix("capacity-"))
        ]
        self.store_count = len(self.point["entry_ids"])
        self.pending = ""

    def begin(self, label: str) -> None:
        """Capture scope before the complete quiet/request/quiet epoch.

        Args:
            label: Planned operation; stores keep unchanged behavior.
        Raises:
            OSError: Before capture or local acquisition fails.
            ValueError: Root acquisition is incomplete.
        """
        super().begin(label)
        if int(label[3:]) >= self.store_count:
            scope_request(self.endpoint, self.root.name, label, "before")
            self.pending = label
            self.completion.begin(label)

    def after(self, label: str) -> None:
        """Finish IO and root scope after the final quiet window.

        Args:
            label: Same planned operation.
        Raises:
            OSError: Immutable originals cannot be written.
            ValueError: Root acquisition or actor identity differs.
        """
        if self.pending:
            self.finish_witnesses()
        super().after(label)

    def finish_witnesses(self) -> None:
        """Retain IO and scope independently, including failed operation attempts.

        Raises:
            OSError: An original or coordinator response is unavailable.
            ValueError: Either capture failed; no later request may proceed.
        """
        label = self.pending
        errors = []
        if self.completion.active:
            try:
                self.completion.finish(
                    self.side / (self.root.name + "-" + label) / "io.json"
                )
            except Exception as exc:
                errors.append(str(exc))
        try:
            scope_request(self.endpoint, self.root.name, label, "after")
        except Exception as exc:
            errors.append(str(exc))
        self.pending = ""
        if errors:
            raise ValueError("witness acquisition failed: " + "; ".join(errors))

    def shutdown(self) -> dict[str, object]:
        """Retain unfinished witnesses before the unchanged stack cleanup.

        Returns:
            Existing independent stack lifecycle result.
        Raises:
            OSError: Cleanup originals cannot be written.
        """
        if self.pending:
            try:
                self.finish_witnesses()
            except Exception as exc:
                write_json(
                    self.root / "witness-finalization-error.json", {"error": str(exc)}
                )
        return super().shutdown()

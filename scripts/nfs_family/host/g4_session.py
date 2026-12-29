# SPDX-License-Identifier: Apache-2.0
"""Reuse the proven serving session and add CPU membership originals for G4."""

# Local
from capacity import snapshot_keys
from sweep_common import write_json
from tiny_session import TinySession


class CapacitySession(TinySession):
    """Same tiny reference-copy profile, with public CPU key snapshots per op."""

    def begin(self, label: str) -> None:
        """Collect keys before capture, after existing process/GPU diagnostics.

        Args:
            label: Exact planned operation ID.
        Raises:
            OSError: Local original cannot be written.
            ValueError: Public key identities are inconsistent.
        """
        super().begin(label)
        write_json(
            self.root / (label + "-cpu-before.json"),
            snapshot_keys(self.cpu.get_keys, label, "before"),
        )

    def after(self, label: str) -> None:
        """Collect keys after all raw quiet windows, preserving cleanup separation.

        Args:
            label: Same planned operation ID.
        Raises:
            OSError: Local original cannot be written.
            ValueError: Public key identities are inconsistent.
        """
        write_json(
            self.root / (label + "-cpu-after.json"),
            snapshot_keys(self.cpu.get_keys, label, "after"),
        )
        super().after(label)

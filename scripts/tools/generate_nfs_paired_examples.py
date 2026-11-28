# SPDX-License-Identifier: Apache-2.0
"""Maintainer-only generator of synthetic examples, without device workloads.

The checked-in report examples do not depend on this generator or test modules.
This helper uses the existing synthetic raw-fixture builders to keep its mock
originals internally consistent before offline normalization.
"""

# Standard
import argparse
import itertools
import json
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

# First Party
from kvprobe.nfs_timing import build_nfs_timing_document  # noqa: E402
from kvprobe.report import assess_evidence  # noqa: E402

# Local: maintainers regenerate from mock fixtures, never retained measurements.
from test_nfs_client import seal  # noqa: E402
from test_nfs_timing import campaign  # noqa: E402


def generate_example(root: Path, *, missing_attempt: bool) -> dict[str, Any]:
    """Construct consistent fabricated receipts, then use the real offline adapter.

    Args:
        root: Empty temporary directory outside the public source tree.
        missing_attempt: Include one planned but absent second pair.

    Returns:
        Synthetic 0.5.0 normalized evidence. No real model or counter is used.

    Raises:
        ValueError: The fabricated input violates the expected example contract.
        OSError: Temporary originals cannot be created.
    """
    with patch(
        "time.monotonic_ns", side_effect=itertools.count(1_000_000_000, 1_000_000)
    ):
        cfg = campaign(root)
        plan = json.loads((root / "plan.json").read_text())
        if missing_attempt:
            plan["pair_ids"].append("pair-2")
        (root / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
        pair = root / "pairs/pair-1"
        clients = [pair / role / "client" for role in ("baseline", "candidate")]
        receipts = [
            json.loads((c / "first-output-timing.json").read_text()) for c in clients
        ]
        unit = min(r["completed_ns"] - r["submitted_ns"] for r in receipts) // 4
        for index, (client, receipt) in enumerate(zip(clients, receipts, strict=True)):
            receipt["events"][0]["observed_ns"] = receipt["submitted_ns"] + unit * (
                index + 1
            )
            (client / "first-output-timing.json").write_text(
                json.dumps(receipt, indent=2) + "\n"
            )
            (client / "g2-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            seal(client)
        copied = clients[1] / "baseline"
        shutil.rmtree(copied)
        shutil.copytree(clients[0], copied)
        seal(clients[1])
        label = "missing-attempt" if missing_attempt else "valid-slower"
        result = build_nfs_timing_document(root, cfg, "SYNTHETIC-nfs-paired-" + label)
    report = assess_evidence(result)
    expected = "UNPROVEN" if missing_attempt else "PARTIAL"
    if report["overall"] != expected:
        raise ValueError("synthetic example verdict drift")
    return result


def main() -> int:
    """Write both examples into a new directory; existing data is never replaced."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=False)
    for name, missing in (("valid-slower", False), ("missing-attempt", True)):
        with tempfile.TemporaryDirectory(prefix="kvprobe-synthetic-") as tmp:
            document = generate_example(Path(tmp), missing_attempt=missing)
        with (args.output_dir / (name + ".json")).open("x") as stream:
            json.dump(document, stream, indent=2, allow_nan=False)
            stream.write("\n")
    print("Created synthetic normalized examples; no host or tier was measured.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

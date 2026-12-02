# SPDX-License-Identifier: Apache-2.0
"""Generate synthetic admission reports without running a model or device workload.

This maintainer-only helper uses mock raw fixtures, never retained measurements.
Checked-in normalized examples run without this script or the test dependencies.
"""

# Standard
from pathlib import Path
from unittest.mock import patch
import argparse
import itertools
import json
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

# First Party
from kvprobe.nfs_admission import build_nfs_admission_document  # noqa: E402
from kvprobe.report import assess_evidence  # noqa: E402

# Local: fabricated raw originals, never hardware evidence.
from nfs_admission_fixtures import campaign  # noqa: E402

VARIANTS = (
    "valid-economical",
    "valid-not-economical",
    "missing-attempt",
    "unknown-completion-source",
)


def generate_example(root: Path, variant: str) -> dict[str, object]:
    """Construct fake originals and normalize them through the actual adapter.

    Args:
        root: Empty temporary directory outside the source tree.
        variant: One of the four documented report scenarios.

    Returns:
        Explicit synthetic 0.6.0 evidence. No real model, counter or timing is used.

    Raises:
        ValueError: Unknown scenario or the documented verdict no longer holds.
        OSError: Temporary fixture files cannot be created/read.
    """
    if variant not in VARIANTS:
        raise ValueError("unknown synthetic admission scenario")
    source = None
    if variant == "unknown-completion-source":
        source = (ROOT / "tests/fixtures/nfs/admission-layout-source.txt").read_bytes()
        source = source.replace(
            b"on_complete_callback(key)",
            b'on_complete_callback(key); logger.info("changed execution")',
        )
    ids = ["pair-1", "pair-2"] if variant == "missing-attempt" else ["pair-1"]
    with patch(
        "time.monotonic_ns", side_effect=itertools.count(1_000_000_000, 1_000_000)
    ):
        cfg = campaign(
            root,
            expected_reuses=2,
            reuse_duration=500 if variant == "valid-not-economical" else 6000,
            pair_ids=ids,
            source_override=source,
        )
        value = build_nfs_admission_document(
            root, cfg, "SYNTHETIC-nfs-admission-" + variant
        )
    report = assess_evidence(value)
    expected = {
        "valid-economical": ("PARTIAL", "PASS", "ECONOMICAL"),
        "valid-not-economical": ("PARTIAL", "PASS", "NOT_ECONOMICAL"),
        "missing-attempt": ("UNPROVEN", "UNPROVEN", "INDETERMINATE"),
        "unknown-completion-source": ("UNPROVEN", "UNPROVEN", "INDETERMINATE"),
    }[variant]
    observed = (
        report["overall"],
        report["gates"][2]["status"],
        report["admission"]["finding"],
    )
    if observed != expected or report["performance_claims"] != "suppressed":
        raise ValueError("synthetic admission verdict drift")
    return value


def main() -> int:
    """Write four examples to a new directory; never overwrite existing data.

    Returns:
        Zero after all synthetic examples are written. Creation errors propagate.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=False)
    for variant in VARIANTS:
        with tempfile.TemporaryDirectory(prefix="kvprobe-synthetic-admission-") as temp:
            value = generate_example(Path(temp), variant)
        with (args.output_dir / (variant + ".json")).open("x") as stream:
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write("\n")
    print("Created synthetic admission examples; no host, model or tier was measured.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

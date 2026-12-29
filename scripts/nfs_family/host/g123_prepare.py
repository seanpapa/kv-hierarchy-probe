# SPDX-License-Identifier: Apache-2.0
"""Prepare one CPU-on G1/G2/G3 run directory from operator inputs (no workload).

Operator values (model path, interpreter, GPU, mountpoint, NFS export) come
from files given on the command line; none are stored in this repository.
The prepared directory is what ``g123_live_wrapper.py run`` consumes.
"""

# Standard
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import json
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# Third Party
from kvprobe.nfs_family_contract import validate_family_contract  # noqa: E402
from kvprobe.nfs_role_plan import validate_role_plan  # noqa: E402
from kvprobe.nfs_role_producer import prepare_campaign  # noqa: E402

LAUNCH_FIELDS = {
    "python",
    "model",
    "gpu_uuid",
    "mountpoint",
    "gpu_memory_utilization",
    "disk_budget_bytes",
    "lmcache_namespace",
    "offload_cleanup",
    "kill_grace_seconds",
    "observation_seconds",
    "max_steps",
    "ready_seconds",
    "warmup_count",
    "warmup_token_ids",
}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def prepare(
    ready: Path,
    contract: dict[str, Any],
    plan: dict[str, Any],
    launch: dict[str, Any],
    inputs: dict[str, Any],
    server: str,
    model_files: dict[str, Any],
    clock_domain: dict[str, str],
) -> dict[str, Any]:
    """Write ``ready/`` with campaign, bundle, inputs and settings.

    Args:
        ready: New directory outside the measured filesystem.
        contract: Frozen family contract.
        plan: Written role plan (``controlled_capture`` for a live run).
        launch: Operator launch values (exactly ``LAUNCH_FIELDS``).
        inputs: Entry ID to ``{"prompt_token_ids": [...]}``.
        server: NFS export supplied by the operator; stored only in
            ``ready/settings.json``.
        model_files: Inventory of the operator's model directory.
        clock_domain: Host ``boot_id`` and ``time_namespace``.

    Returns:
        Summary with the campaign directory and the digests it is bound to.

    Raises:
        ValueError: Launch fields, warmup, model files, inputs or provenance
            differ from the contract or plan.
        OSError: ``ready`` exists.
    """
    validate_family_contract(contract)
    validate_role_plan(plan, contract)
    if plan["provenance"] != "controlled_capture":
        raise ValueError("live preparation needs a controlled_capture role plan")
    if set(launch) != LAUNCH_FIELDS:
        raise ValueError(
            "launch must have exactly: " + ", ".join(sorted(LAUNCH_FIELDS))
        )
    warmup = contract["common"]["warmup"]
    if (
        launch["warmup_count"] != warmup["count"]
        or sha256(
            _canonical({"prompt_token_ids": launch["warmup_token_ids"]})
        ).hexdigest()
        != warmup["prompt_token_ids_sha256"]
    ):
        raise ValueError("launch warmup differs from the family contract")
    if model_files != contract["common"]["model_files"]:
        raise ValueError("model files differ from the family contract")
    prompts = {e["entry_id"]: e["prompt_sha256"] for e in plan["entries"]}
    if set(inputs) != set(prompts) or any(
        sha256(_canonical(inputs[e])).hexdigest() != prompts[e] for e in prompts
    ):
        raise ValueError("inputs differ from the planned prompts")
    if not isinstance(server, str) or not server:
        raise ValueError("NFS export must be supplied by the operator")
    family = {
        "gate": plan["gate"],
        "launch": launch,
        "model_files": model_files,
        "upper_tier_capacity_bytes": contract["common"]["upper_tier_bytes"],
    }
    ready.mkdir()
    (ready / "outer").mkdir()
    campaign = ready / "campaign"
    sweep = prepare_campaign(campaign, contract, plan, clock_domain, family)
    (campaign / "bundle.json").write_text(
        json.dumps(
            {"family": family, "plan": sweep, "launch": launch, "inputs": inputs},
            indent=2,
        )
        + "\n"
    )
    (campaign / "inputs.json").write_text(json.dumps(inputs, indent=2) + "\n")
    (ready / "settings.json").write_text(
        json.dumps(
            {
                "server": server,
                "quiet_min_ns": contract["common"]["measurement"]["quiet_min_ns"],
                "gate": plan["gate"],
            },
            indent=2,
        )
        + "\n"
    )
    return {
        "campaign": str(campaign),
        "gate": plan["gate"],
        "attempts": len(plan["attempts"]),
        "new_device_io": False,
    }


def main() -> int:
    """Prepare from files; prints a summary without the export or paths."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("contract", "role-plan", "launch", "inputs", "server-file", "ready"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    # Third Party
    from sweep_campaign import clock_domain
    from sweep_common import model_inventory

    launch = json.loads(args.launch.read_bytes())
    try:
        summary = prepare(
            args.ready,
            json.loads(args.contract.read_bytes()),
            json.loads(args.role_plan.read_bytes()),
            launch,
            json.loads(args.inputs.read_bytes()),
            args.server_file.read_text().strip(),
            model_inventory(Path(launch["model"])),
            clock_domain(),
        )
    except (ValueError, OSError) as exc:
        print("refused: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({k: v for k, v in summary.items() if k != "campaign"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

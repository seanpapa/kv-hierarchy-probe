# SPDX-License-Identifier: Apache-2.0
"""Prepare a G5 family run and generate its launcher; no workload.

Follows the reviewed G5 preparation (fresh ready directory, c1 -> c2 plan for
``entry-a``/``entry-b``, source snapshot, policy check) with three changes:

* the NFS export and quiet duration come from an operator settings file, and
  the quiet duration must equal the frozen family contract's value; nothing
  host-specific is written by this file;
* the plan geometry and the launch warmup must equal the contract;
* the launcher ``launch_g5f.sh`` runs ``campaign/source/g5_family.py run``,
  never the reviewed ``g5_live_wrapper.py`` directly, and no
  ``launch_g5.sh`` is written.

The contract is copied to ``<ready>/family-contract.json`` for the adapter.
Preparation checks the selected GPU is idle; it starts no model and mounts
nothing.
"""

# Standard
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import importlib
import json
import shlex
import sys


def _sha256(value: Any) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def launcher_script(ready: Path, python: str) -> str:
    """Return the nohup launcher text; every path is shell-quoted.

    Args:
        ready: Prepared run directory.
        python: Interpreter from the launch template.

    Returns:
        Bash script that refuses non-root, a second launch or a present
        ``launch_g5.sh``, then runs ``g5_family.py run`` under nohup and
        writes its exit code to ``exit-code.txt``.
    """
    q = shlex.quote
    command = [
        python,
        "-B",
        str(ready / "campaign/source/g5_family.py"),
        "run",
        "--ready",
        str(ready),
    ]
    child = (
        shlex.join(command)
        + '; code=$?; printf "%s\\n" "$code" > '
        + q(str(ready / "exit-code.txt"))
        + '; exit "$code"'
    )
    script = "#!/usr/bin/bash\nset -Eeuo pipefail\nset -C\numask 027\nulimit -c 0\n"
    script += "[[ $EUID -eq 0 ]] || exit 2\n"
    script += (
        "[[ ! -e " + q(str(ready / "launch_g5.sh")) + " ]] || "
        '{ echo "Reviewed G5 launcher present; refusing" >&2; exit 2; }\n'
    )
    script += (
        "[[ ! -e "
        + q(str(ready / "launch.log"))
        + ' ]] || { echo "Already launched" >&2; exit 2; }\n'
    )
    script += (
        "nohup /usr/bin/bash -c "
        + q(child)
        + " > "
        + q(str(ready / "launch.log"))
        + " 2>&1 < /dev/null &\n"
    )
    script += 'printf "%s\\n" "$!" > ' + q(str(ready / "process.pid")) + "\n"
    return script


def check_contract(
    contract: dict[str, Any], spec: dict[str, Any], launch: dict[str, Any]
) -> None:
    """Refuse a plan geometry or launch warmup that differs from the contract.

    Args:
        contract: Frozen family contract.
        spec: G5 sweep-plan specification.
        launch: Launch template.

    Raises:
        ValueError: Upper tier, entry bytes/context or warmup differ.
    """
    common = contract["common"]
    if spec["upper_tier_capacity_bytes"] != common["upper_tier_bytes"]:
        raise ValueError("G5 upper tier differs from the family contract")
    for entry in spec["entries"]:
        if {
            "context_tokens": entry["context_tokens"],
            "expected_kv_bytes": entry["expected_kv_bytes"],
        } != common["entry"]:
            raise ValueError("G5 entry differs from the family contract")
    warmup = {
        "count": launch.get("warmup_count"),
        "prompt_token_ids_sha256": _sha256(
            {"prompt_token_ids": launch.get("warmup_token_ids")}
        ),
    }
    if warmup != common["warmup"]:
        raise ValueError("launch warmup differs from the family contract")


def prepare_g5f(
    source: Path,
    ready: Path,
    contract_path: Path,
    settings_path: Path,
    record: dict[str, str],
) -> dict[str, Any]:
    """Prepare ``ready`` from an extracted G5 family package.

    Args:
        source: Extracted package root (``tools``, ``sdk``,
            ``launch.template.json``) containing ``g5_family.py``.
        ready: New absolute local directory.
        contract_path: Frozen family contract.
        settings_path: Operator file with exactly ``server`` and
            ``quiet_min_ns``.
        record: ``sdk_commit`` and ``analysis_commit`` as given, recorded in
            ``preparation.json``.

    Returns:
        ``preparation.json`` content.

    Raises:
        ValueError: Package, contract, quiet, geometry or warmup checks.
        OSError: ``ready`` exists or an original is unreadable.
    """
    source = source.resolve(strict=True)
    if not (source / "tools/g5_family.py").is_file():
        raise ValueError("package lacks g5_family.py")
    contract = json.loads(contract_path.read_bytes())
    settings = json.loads(settings_path.read_bytes())
    sys.path[:0] = [str(source / "tools"), str(source / "sdk")]
    family = importlib.import_module("g5_family")
    family.check_settings(settings, contract)
    run_sweep = importlib.import_module("run_sweep")
    distinct_prompts = importlib.import_module("capacity").distinct_prompts
    clock_domain = importlib.import_module("sweep_campaign").clock_domain
    common = importlib.import_module("sweep_common")
    write_sweep_plan = importlib.import_module(
        "kvprobe.nfs_sweep_plan"
    ).write_sweep_plan
    plan_spec = importlib.import_module("g5_live_prepare").first_run_plan_specification
    policy_spec = importlib.import_module(
        "kvprobe.nfs_envelope_producer"
    ).first_run_policy_specification
    launch = common.read_json(source / "launch.template.json")
    launch["mountpoint"] = str(ready / "nfsmount")
    run_sweep.ensure_gpu_idle(launch["gpu_uuid"])
    config = common.read_json(Path(launch["model"]) / "config.json")
    values = list(distinct_prompts(2, config["vocab_size"]).values())
    inputs = dict(zip(["entry-a", "entry-b"], values, strict=True))
    spec = plan_spec(clock_domain(), "0" * 64, inputs)
    check_contract(contract, spec, launch)
    schedule = {
        "entry_ids": list(inputs),
        "upper_tier_capacity_bytes": spec["upper_tier_capacity_bytes"],
        "capacity_points": [],
        "envelope_batches": spec["envelope_batches"],
    }
    ready.mkdir(mode=0o750)
    ready.chmod(0o2750)
    (ready / "outer").mkdir(mode=0o750)
    (ready / "outer").chmod(0o2750)
    run_sweep.write_sweep_plan = write_sweep_plan
    bundle = run_sweep.prepare(
        ready / "campaign", launch, schedule, inputs, source / "sdk"
    )
    (ready / "campaign").chmod(0o2750)
    (ready / "campaign/sources").mkdir(mode=0o2750)
    quiet = settings["quiet_min_ns"]
    policy_spec(bundle["plan"], quiet, "controlled_capture")
    run_sweep.verify_source(ready / "campaign", bundle)
    common.write_json(ready / "settings.json", settings)
    common.write_json(ready / "family-contract.json", contract)
    preparation = {
        "path": "g5_family",
        "quiet_min_ns": quiet,
        "sdk_commit": record["sdk_commit"],
        "analysis_commit": record["analysis_commit"],
        "no_workload_started": True,
        "launcher": "launch_g5f.sh",
        "reviewed_launcher_written": False,
        "model_config_sha256": sha256(
            (Path(launch["model"]) / "config.json").read_bytes()
        ).hexdigest(),
        "source_inventory": bundle["family"]["producer_sources"],
    }
    common.write_json(ready / "preparation.json", preparation)
    launcher = ready / "launch_g5f.sh"
    launcher.write_text(launcher_script(ready, launch["python"]))
    launcher.chmod(0o750)
    return preparation


def main() -> int:
    """Prepare from the command line; exit 0 prepared, 2 refused."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--ready", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--sdk-commit", required=True)
    parser.add_argument("--analysis-commit", required=True)
    args = parser.parse_args()
    if not args.ready.is_absolute():
        print("refused: --ready must be absolute", file=sys.stderr)
        return 2
    try:
        prepare_g5f(
            args.source,
            args.ready,
            args.contract,
            args.settings,
            {"sdk_commit": args.sdk_commit, "analysis_commit": args.analysis_commit},
        )
    except (ValueError, OSError, KeyError) as exc:
        print("refused: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps({"launcher": "launch_g5f.sh", "no_workload_started": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

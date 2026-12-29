# SPDX-License-Identifier: Apache-2.0
"""Prepare a G4 common-quiet run and generate its launcher; no workload.

Runs from an extracted ``g4q-source.tar.gz`` (``python -B tools/g4q_prepare.py``).
It reuses the package's unchanged G4 geometry and ``run_sweep.prepare``
(16,384 B pool, 1/2/4 entries, real displacement, no clear in retrieval), then:

* writes ``live-settings.json`` with ``quiet_min_ns=1000000000``;
* copies the operator's family contract next to the run after checking
  its 1 s quiet, and records its canonical digest;
* generates ``launch_g4q.sh``, which runs ``source/g4_common_quiet.py run``.

It never writes ``launch_g4.sh``; the old launcher calls the earlier wrapper
with the 1 ns policy and must not be used for this path. Operator values
(interpreter, model, GPU, NFS export) come from the input files.
"""

# Standard
from hashlib import sha256
from pathlib import Path
from typing import Any
import argparse
import importlib
import json
import re
import shlex
import sys

QUIET_NS = 1_000_000_000
WORKER_NEW = 'str(run / "source/g4_common_quiet.py"),'


def canonical_sha256(value: Any) -> str:
    """Canonical JSON digest used for family contracts."""
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def check_package(root: Path, package_json: Path) -> dict[str, Any]:
    """Verify the extracted package against its ``package.json`` inventory.

    Args:
        root: Extracted package root (``tools/``, ``sdk/``).
        package_json: ``package.json`` written next to the archive by
            ``g4q_build_package.py``.

    Returns:
        The package record.

    Raises:
        ValueError: Missing, extra or changed files, or a runner that does not
            start the common-quiet worker.
    """
    record = json.loads(package_json.read_bytes())
    actual = {
        p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }
    if actual != record["source_sha256"]:
        raise ValueError("extracted package differs from its inventory")
    if (root / "tools/run_sweep.py").read_text().count(WORKER_NEW) != 1:
        raise ValueError("package runner does not start the common-quiet worker")
    return record


def launcher_script(ready: Path, run: Path, python: str) -> str:
    """Return the nohup launcher text; every path is shell-quoted.

    Args:
        ready: Prepared directory.
        run: Campaign directory inside ``ready``.
        python: Operator interpreter.

    Returns:
        Bash script that refuses non-root, a second launch, or a present
        ``launch_g4.sh``, then starts ``g4_common_quiet.py run`` under nohup
        and records PID and exit code.
    """
    command = [
        python,
        "-B",
        str(run / "source/g4_common_quiet.py"),
        "run",
        "--run",
        str(run),
    ]
    q = shlex.quote
    script = "#!/usr/bin/bash\nset -Eeuo pipefail\nset -C\numask 027\nulimit -c 0\n"
    script += '[[ $EUID -eq 0 ]] || { echo "Run with sudo" >&2; exit 2; }\n'
    script += (
        "[[ ! -e " + q(str(ready / "launch_g4.sh")) + " ]] || "
        '{ echo "Old G4 launcher present; refusing" >&2; exit 2; }\n'
    )
    script += "chmod g+s -- " + q(str(ready)) + " " + q(str(run)) + "\n"
    script += "log=" + q(str(ready / "launch.log")) + "\n"
    script += '[[ ! -e "$log" ]] || { echo "Already launched" >&2; exit 2; }\n'
    script += "nohup /usr/bin/bash -c " + q(
        "set +e; "
        + shlex.join(command)
        + '; status=$?; printf "%s\\n" "$status" > '
        + q(str(ready / "exit-code.txt"))
        + '; exit "$status"'
    )
    script += ' > "$log" 2>&1 < /dev/null &\n'
    script += 'printf "%s\\n" "$!" > ' + q(str(ready / "process.pid")) + "\n"
    script += (
        'printf "RUN=%s\\nPID=%s\\nNOHUP_STARTED; inspect g4-report.json.\\n" '
        + q(str(run))
        + ' "$!"\n'
    )
    return script


def prepare_g4q(
    ready: Path,
    launch_path: Path,
    server_file: Path,
    contract_path: Path,
    package_json: Path,
    package_root: Path | None = None,
) -> dict[str, Any]:
    """Prepare the run directory and write ``launch_g4q.sh``.

    Args:
        ready: New absolute directory outside the measured filesystem.
        launch_path: Operator launch JSON (same fields as the G4 live path).
        server_file: File holding the operator's ``host:/export``.
        contract_path: Frozen family contract file.
        package_json: The package's ``package.json``.
        package_root: Extracted package root; defaults to this file's parent.

    Returns:
        Summary without the export or paths.

    Raises:
        ValueError: Package, contract, quiet, export, geometry or launch checks.
        OSError: ``ready`` exists or files cannot be written.
    """
    root = package_root or Path(__file__).resolve().parents[1]
    package = check_package(root, package_json)
    contract_bytes = contract_path.read_bytes()
    contract = json.loads(contract_bytes)
    family_contract_sha256 = canonical_sha256(contract)
    if contract["common"]["measurement"]["quiet_min_ns"] != QUIET_NS:
        raise ValueError("family quiet duration is not 1 s")
    server = server_file.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]*:/[A-Za-z0-9_./\-]+", server):
        raise ValueError("server file must hold exactly host:/export")
    if not ready.is_absolute():
        raise ValueError("ready directory must be absolute")
    tools = root / "tools"
    sys.path[:0] = [str(tools), str(root / "sdk")]
    capacity = importlib.import_module("capacity")
    sweep = importlib.import_module("run_sweep")
    for module in (capacity, sweep):
        if Path(module.__file__).resolve().parent != tools.resolve():
            raise ValueError(module.__name__ + " is not loaded from the package")
    launch = json.loads(launch_path.read_bytes())
    if launch.get("offload_cleanup") != "installed":
        raise ValueError("offload_cleanup must be installed")
    if launch.get("warmup_count") != contract["common"]["warmup"]["count"] or (
        sha256(
            json.dumps(
                {"prompt_token_ids": launch.get("warmup_token_ids")},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        != contract["common"]["warmup"]["prompt_token_ids_sha256"]
    ):
        raise ValueError("launch warmup differs from the family contract")
    ready.mkdir(mode=0o700, exist_ok=False)
    launch["mountpoint"] = str(ready.absolute() / "nfsmount")
    config = json.loads((Path(launch["model"]) / "config.json").read_bytes())
    budget = capacity.CapacityBudget(16384, 4, 14, 114688)
    workload = capacity.capacity_workload(config, 32, budget)
    if workload["entry_counts"] != [1, 2, 4] or workload["bytes_per_entry"] != 8192:
        raise ValueError("tiny G4 geometry or nominal brackets differ")
    inputs = capacity.distinct_prompts(4, config["vocab_size"])
    keys = list(inputs)
    schedule = {
        "entry_ids": keys,
        "upper_tier_capacity_bytes": 16384,
        "capacity_points": [
            {"point_id": "entries-" + str(n), "entry_ids": keys[:n]} for n in (1, 2, 4)
        ],
        "envelope_batches": [],
    }
    run = ready / "campaign"
    sweep.prepare(run, launch, schedule, inputs, root / "sdk")
    if not (run / "source/g4_common_quiet.py").is_file():
        raise ValueError("source snapshot lacks g4_common_quiet.py")
    (ready / "family-contract.json").write_bytes(contract_bytes)
    sweep.write_json(
        ready / "live-settings.json", {"server": server, "quiet_min_ns": QUIET_NS}
    )
    launcher = ready / "launch_g4q.sh"
    launcher.write_text(launcher_script(ready, run, launch["python"]))
    launcher.chmod(0o700)
    result = {
        "path": "g4_common_quiet",
        "pool_bytes": 16384,
        "entry_counts": [1, 2, 4],
        "planned_operations": 14,
        "quiet_min_ns": QUIET_NS,
        "family_contract_sha256": family_contract_sha256,
        "package_archive_sha256": package.get("archive_sha256"),
        "launcher": "launch_g4q.sh",
        "old_launcher_written": False,
        "no_workload_started": True,
    }
    sweep.write_json(ready / "preparation.json", result)
    return result


def main() -> int:
    """Prepare; prints the summary. Exit 0 prepared, 2 refused."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready", type=Path, required=True)
    parser.add_argument("--launch", type=Path, required=True)
    parser.add_argument("--server-file", type=Path, required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--package-json", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                prepare_g4q(
                    args.ready,
                    args.launch,
                    args.server_file,
                    args.contract,
                    args.package_json,
                ),
                indent=2,
            )
        )
        return 0
    except (OSError, ValueError) as exc:
        print("refused: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

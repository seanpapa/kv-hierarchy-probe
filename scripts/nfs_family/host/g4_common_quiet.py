# SPDX-License-Identifier: Apache-2.0
"""New G4 collection path that enforces the common 1 s quiet policy.

Wraps the existing G4 live wrapper without changing it. The 1/2/4-entry
geometry, real displacement and serving checks stay as they are; there is no
explicit clear in G4 retrieval. What changes:

* ``live-settings.json`` must carry the family contract's ``quiet_min_ns``
  (1 s); any other value is refused before launch. The existing G4 wrapper
  then writes it into the G4 serving policy, whose reader checks every quiet
  window against it.
* Each group process wraps quiet windows with a real sleep of that duration,
  as the G5 wrapper does, so the windows actually last that long.
* Group and mount-worker commands point at this file. The group command
  comes from ``run_sweep.execute_campaign`` (see ``retarget``).
* For the Gate session record 0.2.0, every ``run_sweep.bounded`` call
  is observed by ``session_observer`` (pid, start ticks, monotonic outer
  bounds), and the tier is stat-ed before the first group starts. The
  records go to ``<ready>/outer/session/``, which the unchanged G4 packing
  includes. No command, timeout or cleanup changes.

The earlier G4 run, its 1 ns policy, originals and reader meaning are
unchanged; this path writes a new campaign.
"""

# Standard
from collections.abc import Callable
from pathlib import Path
from typing import Any
import json
import sys
import time

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

FAMILY_QUIET_NS = 1_000_000_000


def quiet_delay(capture: Callable[..., Any], seconds: float) -> Callable[..., Any]:
    """Wrap only quiet-window actions with a real sleep of ``seconds``.

    Args:
        capture: Raw counter-window collector.
        seconds: Positive quiet duration.

    Returns:
        Collector with the same arguments; other windows are unchanged.

    Raises:
        ValueError: Non-positive duration.
    """
    if seconds <= 0:
        raise ValueError("quiet duration must be positive")

    def wrapped(root: Path, mount: str, label: str, action: Callable[[], None]) -> Any:
        def delayed() -> None:
            action()
            time.sleep(seconds)

        chosen = delayed if label in {"quiet-before", "quiet-after"} else action
        return capture(root, mount, label, chosen)

    return wrapped


def check_settings(settings: Any, contract: dict[str, Any] | None = None) -> int:
    """Return the quiet duration after checking it equals the family value.

    Args:
        settings: Parsed ``live-settings.json`` (``server``, ``quiet_min_ns``).
        contract: Frozen family contract, when available.

    Returns:
        ``quiet_min_ns``.

    Raises:
        ValueError: Fields differ or the duration is not the family's 1 s.
    """
    if not isinstance(settings, dict) or set(settings) != {"server", "quiet_min_ns"}:
        raise ValueError("live settings must have exactly: server, quiet_min_ns")
    want = (
        contract["common"]["measurement"]["quiet_min_ns"]
        if contract is not None
        else FAMILY_QUIET_NS
    )
    if settings["quiet_min_ns"] != want or want != FAMILY_QUIET_NS:
        raise ValueError("G4 common-quiet path requires quiet_min_ns=1000000000")
    return settings["quiet_min_ns"]


def retarget(argv: list[str]) -> list[str]:
    """Point the supervisor's group command at this file.

    The caller is the unchanged ``run_sweep.execute_campaign``. For each
    planned group it passes ``[python, <run>/source/run_sweep.py, "group",
    "--run", <run>, "--index", <i>, "--tier", <tier>]`` to the runner. The
    reviewed G4 ``group_runner`` receives that same command and replaces
    ``argv[1]`` with ``g4_live_wrapper.py`` in the same directory. This adapter
    accepts exactly that command and replaces ``argv[1]`` with
    ``g4_common_quiet.py`` instead, so the group child installs the 1 s quiet
    delay before delegating to the unchanged G4 wrapper.

    Args:
        argv: Group command from ``run_sweep.execute_campaign``.

    Returns:
        The same command with ``g4_common_quiet.py`` as the script.

    Raises:
        ValueError: The command is not a ``run_sweep.py group`` command.
    """
    command = list(argv)
    if (
        len(command) < 3
        or Path(command[1]).name != "run_sweep.py"
        or Path(command[1]).parent.name != "source"
        or command[2] != "group"
    ):
        raise ValueError("unexpected G4 group command")
    command[1] = str(Path(command[1]).with_name("g4_common_quiet.py"))
    return command


def install(
    wrapper: Any, capture_module: Any, quiet_ns: int, record_dir: Path | None = None
) -> None:
    """Patch the in-process wrapper and capture module for this path.

    Args:
        wrapper: Imported ``g4_live_wrapper`` module.
        capture_module: Imported ``kvprobe.nfs_sweep_capture`` module.
        quiet_ns: Checked quiet duration.
        record_dir: ``<ready>/outer/session`` for session observations, or
            None to observe nothing.

    Notes:
        With ``record_dir``, ``wrapper.run_sweep.bounded`` is replaced by the
        observing runner, so the baseline (coordinator) and every group
        (mount worker) are recorded. Before the group with index 0 starts,
        the ``--tier`` directory is stat-ed into ``tier.json``.
    """
    capture_module.capture_write_window = quiet_delay(
        capture_module.capture_write_window, quiet_ns / 1e9
    )
    if record_dir is not None:
        # Third Party
        from session_observer import observe_tier, observed_bounded

        wrapper.run_sweep.bounded = observed_bounded(
            wrapper.run_sweep.bounded, record_dir
        )
    original = wrapper.run_sweep.bounded

    def group_runner(
        argv: list[str], log: Path, seconds: float, grace: int
    ) -> dict[str, object]:
        command = retarget(argv)
        if record_dir is not None and command[command.index("--index") + 1] == "0":
            observe_tier(
                Path(command[command.index("--tier") + 1]), record_dir / "tier.json"
            )
        return original(command, log, seconds, grace)

    wrapper.group_runner = group_runner


def main() -> int:
    """Check settings, patch, then delegate to the unchanged G4 wrapper."""
    # Third Party
    from kvprobe import nfs_sweep_capture
    import g4_live_wrapper

    run = None
    if "--run" in sys.argv:
        run = Path(sys.argv[sys.argv.index("--run") + 1]).resolve()
    if run is None:
        print(
            json.dumps({"error": "--run required", "gate4": "not_assessed"}),
            file=sys.stderr,
        )
        return 2
    try:
        contract_path = run.parent / "family-contract.json"
        contract = (
            json.loads(contract_path.read_bytes()) if contract_path.is_file() else None
        )
        quiet = check_settings(
            json.loads((run.parent / "live-settings.json").read_bytes()), contract
        )
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc), "gate4": "not_assessed"}), file=sys.stderr)
        return 2
    install(g4_live_wrapper, nfs_sweep_capture, quiet, run.parent / "outer/session")
    return g4_live_wrapper.main()


if __name__ == "__main__":
    raise SystemExit(main())

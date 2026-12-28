# SPDX-License-Identifier: Apache-2.0
"""G5 run for the five-gate family series: observe the session.

Wraps the reviewed G5 live wrapper without changing it. The c1 -> c2 plan,
the explicit upper-tier clear before NFS service, the separate cache-disabled
recompute (M3), quiet windows, bounded children and packing stay as they are.
What this adds:

* ``settings.json`` must carry the frozen family contract's ``quiet_min_ns``
  (``family-contract.json`` beside it); anything else is refused.
* Every ``run_sweep.bounded`` call is observed by ``session_observer`` (pid,
  start ticks, monotonic outer bounds) into ``<ready>/outer/session/``, which
  the reviewed packing includes. Child commands for ``baseline``,
  ``mount-worker`` and ``serving`` point at this file so each child installs
  the same observation.
* In the serving process, the fresh tier is stat-ed into ``tier.json`` after
  the wrapper creates it and before the producer starts.

No Gate is decided here; the reviewed wrapper's G5 report is unchanged.
"""

# Standard
from collections.abc import Callable
from pathlib import Path
from typing import Any
import json
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
WRAPPER = "g5_live_wrapper.py"


def check_settings(settings: Any, contract: dict[str, Any]) -> int:
    """Return the quiet duration after checking it equals the contract value.

    Args:
        settings: Parsed ``settings.json`` (``server``, ``quiet_min_ns``).
        contract: Frozen family contract.

    Returns:
        ``quiet_min_ns``.

    Raises:
        ValueError: Fields differ or the duration is not the contract's.
    """
    if not isinstance(settings, dict) or set(settings) != {"server", "quiet_min_ns"}:
        raise ValueError("settings must have exactly: server, quiet_min_ns")
    want = contract["common"]["measurement"]["quiet_min_ns"]
    if type(settings["quiet_min_ns"]) is not int or settings["quiet_min_ns"] != want:
        raise ValueError("G5 family run requires the contract quiet_min_ns")
    return settings["quiet_min_ns"]


def retarget(argv: list[str]) -> list[str]:
    """Point a child command at this file instead of the reviewed wrapper.

    Args:
        argv: A ``baseline``, ``mount-worker`` or ``serving`` command built by
            the reviewed wrapper; it names ``g5_live_wrapper.py`` exactly once.

    Returns:
        The same command with ``g5_family.py`` in that place.

    Raises:
        ValueError: The command does not name the reviewed wrapper once.
    """
    places = [i for i, a in enumerate(argv) if Path(a).name == WRAPPER]
    if len(places) != 1:
        raise ValueError("unexpected G5 child command")
    command = list(argv)
    command[places[0]] = str(Path(argv[places[0]]).with_name("g5_family.py"))
    return command


def install(wrapper: Any, live_run: Any, record_dir: Path) -> None:
    """Patch the reviewed wrapper's runner and producer entry for observation.

    Args:
        wrapper: Imported ``g5_live_wrapper`` module.
        live_run: Imported ``g5_live_run`` module.
        record_dir: ``<ready>/outer/session``.
    """
    # Third Party
    from session_observer import observe_tier, observed_bounded

    observed = observed_bounded(wrapper.run_sweep.bounded, record_dir)

    def runner(
        argv: list[str], log: Path, seconds: float, grace: int
    ) -> dict[str, Any]:
        return observed(retarget(argv), log, seconds, grace)

    wrapper.run_sweep.bounded = runner
    first: Callable[..., Any] = live_run.run_first_controlled

    def run_first_controlled(
        bundle: dict[str, Any], campaign: Path, tier: Path, *args: Any, **kw: Any
    ) -> Any:
        observe_tier(tier, record_dir / "tier.json")
        return first(bundle, campaign, tier, *args, **kw)

    live_run.run_first_controlled = run_first_controlled


def main() -> int:
    """Check settings, install observation, then run the reviewed wrapper."""
    if "--ready" not in sys.argv:
        print(json.dumps({"error": "--ready required", "gate5": "not_assessed"}))
        return 2
    ready = Path(sys.argv[sys.argv.index("--ready") + 1]).resolve()
    try:
        contract = json.loads((ready / "family-contract.json").read_bytes())
        check_settings(json.loads((ready / "settings.json").read_bytes()), contract)
    except (ValueError, OSError, KeyError) as exc:
        print(json.dumps({"error": str(exc), "gate5": "not_assessed"}), file=sys.stderr)
        return 2
    # Third Party
    import g5_live_run
    import g5_live_wrapper

    install(g5_live_wrapper, g5_live_run, ready / "outer/session")
    return g5_live_wrapper.main()


if __name__ == "__main__":
    raise SystemExit(main())

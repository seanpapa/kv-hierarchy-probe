# SPDX-License-Identifier: Apache-2.0
"""In-session runner for the first controlled G5 c1->c2 campaign.

Order on the host: freeze the policy, start one tiny session with the direct
read recorder installed before ``SweepIO``, run c1 then c2 through
``run_envelope_campaign``, shut the session down. M3 comes afterwards from
``g5_baseline.record_baselines`` in a separate process, then ``seal_campaign``.
Offline after retrieval: ``assess_sealed_campaign``. See ``PREFLIGHT.md``.
"""

# Standard
from collections.abc import Callable
import json
import os
from pathlib import Path
from typing import Any

# First Party
from kvprobe.nfs_envelope import write_envelope_policy
from kvprobe.nfs_envelope_producer import (
    first_run_policy_specification,
    run_envelope_campaign,
)

# Local
from g5_hooks import DirectReadRecorder, TinySessionHooks, scan_mount_processes


def recorded_sweep_io(base: type, recorder: DirectReadRecorder) -> type:
    """Return a SweepIO subclass that installs the recorder first.

    Args:
        base: The reviewed ``sweep_io.SweepIO`` class.
        recorder: Recorder for the session's measured tier.

    Returns:
        Subclass whose ``install`` wraps the backend with the recorder, then
        keeps the existing invocation/buffer wrapper.
    """

    class RecordedSweepIO(base):  # type: ignore[misc, valid-type]
        def install(self, backend: type) -> None:
            recorder.install(backend)
            super().install(backend)

    return RecordedSweepIO


def run_first_controlled(
    bundle: dict[str, Any],
    campaign: Path,
    tier: Path,
    quiet_min_ns: int,
    owner: Callable[[], dict[str, int] | None],
    *,
    session_factory: Callable[..., Any],
    sweep_io_module: Any,
    provenance: str = "controlled_capture",
    proc: Path = Path("/proc"),
    scan_proc: Path = Path("/proc"),
) -> dict[str, Any]:
    """Freeze the policy and run c1 then c2 in one session.

    Args:
        bundle: Prepared bundle (plan with the reviewed geometry, family, inputs,
            launch). ``campaign/plan.json`` must already hold its plan.
        campaign: Campaign directory outside the mount. The session writes
            its own originals to ``campaign/session`` so the seal covers them.
        tier: Fresh measured directory below the mount.
        quiet_min_ns: Decided before the run; no default.
        owner: Returns the controlling owner identity.
        session_factory: ``TinySession`` on the host; a fake in dry runs.
        sweep_io_module: Module holding ``SweepIO`` that the session
            factory reads (``tiny_session`` on the host).
        provenance: ``controlled_capture`` on the host, ``synthetic`` in dry
            runs.
        proc: Proc root for this process's identity (tests replace it).
        scan_proc: Proc root scanned for scope frames (tests replace it).

    Returns:
        The producer run log plus the session lifecycle.

    Raises:
        kvprobe.nfs_envelope.NfsEnvelopeError: Plan outside the first profile.
        OSError: Files cannot be written.
    """
    plan = bundle["plan"]
    policy = write_envelope_policy(
        campaign / "policy.json",
        plan,
        first_run_policy_specification(plan, quiet_min_ns, provenance),
    )
    recorder = DirectReadRecorder(tier, proc)
    original = sweep_io_module.SweepIO
    sweep_io_module.SweepIO = recorded_sweep_io(original, recorder)
    try:
        session_root = campaign / "session"
        session_root.mkdir()
        session = session_factory(bundle, session_root, tier)
    finally:
        sweep_io_module.SweepIO = original
    device = os.stat(tier).st_dev
    hooks = TinySessionHooks(
        session,
        recorder,
        bundle["inputs"],
        lambda batch_id: scan_mount_processes(device, scan_proc),
        owner,
        ready_seconds=bundle["launch"]["ready_seconds"],
        proc=proc,
    )
    try:
        log = run_envelope_campaign(
            campaign,
            bundle["launch"]["mountpoint"],
            plan,
            policy,
            bundle["family"],
            bundle["inputs"],
            session.engine,
            session.params,
            hooks,
            timeout_seconds=bundle["launch"]["observation_seconds"],
            max_steps=bundle["launch"]["max_steps"],
        )
    finally:
        lifecycle = session.shutdown()
    (campaign / "session-lifecycle.json").write_text(
        json.dumps(lifecycle, indent=2, sort_keys=True, default=str) + "\n"
    )
    return {"log": log, "lifecycle": lifecycle}

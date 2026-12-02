# SPDX-License-Identifier: Apache-2.0
"""Fabricated admission originals; never a device workload or retained measurement."""

# Standard
import json
import shutil
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import test_nfs_write_observation as write_fixture

# Local
from test_first_output_timing import Engine, event, params
from test_nfs_client import obj, put, seal, stat_bytes
from test_nfs_timing import campaign as reuse_campaign

# First Party
from kvprobe.first_output_timing import capture_first_output
from kvprobe.nfs_admission_plan import write_admission_plan
from kvprobe.nfs_timing import write_timing_plan
from kvprobe.nfs_write_observation import capture_write_window

ROOT = Path(__file__).resolve().parents[1]


def canonical(value: Any) -> bytes:
    """Serialize synthetic comparison values without execution claims."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def timing(
    client: Path,
    name: str,
    request_id: str,
    tokens: list[int],
    start: int,
    end: int,
    first: int = 55,
) -> None:
    """Write mock first-output receipts through the real public observer."""
    path = client / name
    path.unlink(missing_ok=True)
    unit = (end - start) // 5
    with patch(
        "kvprobe.first_output_timing.time.monotonic_ns",
        side_effect=[
            start,
            start + unit,
            start + 2 * unit,
            start + 3 * unit,
            start + 4 * unit,
            end,
        ],
    ):
        capture_first_output(
            Engine(
                [
                    [event([first], False, request_id)],
                    [event([first, 21], True, request_id)],
                ]
            ),
            request_id,
            tokens,
            params(),
            path,
        )


def campaign(
    root: Path,
    expected_reuses: float = 2,
    *,
    reuse_duration: int = 6000,
    pair_ids: list[str] | None = None,
    source_override: bytes | None = None,
) -> dict[str, Any]:
    """Build fake three-process, one-entry raw G1/G2/G3 originals.

    All counters, device/source identities, payloads and timestamps are mock
    inputs. They are not live acceptance or a benchmark on the replay host.
    """
    source = (
        (ROOT / "tests/fixtures/nfs/admission-layout-source.txt").read_bytes()
        if source_override is None
        else source_override
    )
    cfg = reuse_campaign(root, layout_source=source)
    pair = root / "pairs/pair-1"
    candidate, baseline = pair / "candidate/client", pair / "baseline/client"
    first_ref = json.loads((candidate / "serving/serving-manifest.json").read_text())[
        "phases"
    ]["quiet_before"]["before"]
    first_snap = json.loads((candidate / "serving" / first_ref["path"]).read_text())
    anchor = first_snap["capture_interval_ns"][0]
    frozen = json.loads((candidate / "frozen.json").read_text())
    domain = {k: frozen[k] for k in ("boot_id", "time_namespace")}
    (root / "plan.json").unlink()
    with patch("kvprobe.nfs_timing.time.monotonic_ns", return_value=anchor - 120000):
        plan = write_timing_plan(
            root / "plan.json",
            ["pair-1"] if pair_ids is None else pair_ids,
            domain,
            [90] * 31,
        )
    with patch(
        "kvprobe.nfs_admission_plan.time.monotonic_ns", return_value=anchor - 119000
    ):
        admission = write_admission_plan(
            root / "admission-plan.json", plan, expected_reuses
        )
    for client, warm, start, end in [
        (baseline, anchor - 80000, anchor - 78000, anchor - 78000 + reuse_duration),
        (
            candidate,
            anchor - 70000,
            json.loads((candidate / "retrieve.json").read_text())["interval_ns"][0],
            json.loads((candidate / "retrieve.json").read_text())["interval_ns"][0]
            + 1000,
        ),
    ]:
        obj(client, "g2-plan.json", plan)
        timing(client, "warmup-0000.json", "warmup-0000", [90] * 31, warm, warm + 1000)
        request = json.loads((client / "retrieve.json").read_text())
        request["interval_ns"] = [start, end]
        obj(client, "retrieve.json", request)
        timing(
            client,
            "first-output-timing.json",
            "retrieve-1",
            request["input"]["prompt_token_ids"],
            start,
            end,
        )
    store_baseline = pair / "store-baseline/client"
    shutil.copytree(baseline, store_baseline)
    sf = json.loads((store_baseline / "frozen.json").read_text())
    sf["pid"] = 125
    s_input = {"prompt_token_ids": list(range(10, 42)) + [51]}
    sf["input_sha256"] = sha256(canonical(s_input)).hexdigest()
    obj(store_baseline, "frozen.json", sf)
    put(store_baseline, "input.bin", canonical(s_input))
    put(store_baseline, "output.bin", canonical([56, 21]))
    request = {
        "input": s_input,
        "input_sha256": sf["input_sha256"],
        "output_token_ids": [56, 21],
        "cached_tokens": 0,
        "interval_ns": [anchor - 88000, anchor - 87000],
    }
    obj(store_baseline, "retrieve.json", request)
    timing(
        store_baseline,
        "warmup-0000.json",
        "warmup-0000",
        [90] * 31,
        anchor - 90000,
        anchor - 89000,
    )
    timing(
        store_baseline,
        "first-output-timing.json",
        "recompute-store",
        s_input["prompt_token_ids"],
        anchor - 88000,
        anchor - 87000,
        56,
    )
    for name in ("before.stat.bin", "after-request.stat.bin"):
        put(store_baseline, name, stat_bytes(125, 1000))
    actual = json.loads((candidate / "actual-runtime.json").read_text())
    actual["lmcache"].update(save_decode_cache=False, enable_async_loading=False)
    obj(candidate, "actual-runtime.json", actual)
    common_helpers = {}
    for name in [
        "reference_client.py",
        "reference_copy.py",
        "io_receipts.py",
        "first_output_timing.py",
        "admission_ready.py",
        "nfs_admission_plan.py",
        "nfs_write_observation.py",
    ]:
        path = candidate / (name + ".source")
        common_helpers[name] = (
            path.read_bytes()
            if path.exists()
            else b"# synthetic admission helper identity\n"
        )
    for client, role in [
        (store_baseline, "recompute_store"),
        (baseline, "recompute_reuse"),
        (candidate, "candidate_store_reuse"),
    ]:
        obj(client, "admission-plan.json", admission)
        obj(client, "admission-role.json", {"role": role, "entry_id": "pair-1"})
        f = json.loads((client / "frozen.json").read_text())
        helpers = {}
        for name in [
            "reference_client.py",
            "reference_copy.py",
            "io_receipts.py",
            "first_output_timing.py",
            "admission_ready.py",
            "nfs_admission_plan.py",
            "nfs_write_observation.py",
        ]:
            path = client / (name + ".source")
            put(client, path.name, common_helpers[name])
            helpers[name] = sha256(path.read_bytes()).hexdigest()
        f.update(
            admission_role=role,
            admission_plan_sha256=sha256(canonical(admission)).hexdigest(),
            admission_sources=helpers,
        )
        obj(client, "frozen.json", f)
    # Explicitly source-bound inventory windows bracket S and store-S.
    for client, pid, labels in [
        (
            store_baseline,
            125,
            [
                ("pre-request", [anchor - 88500, anchor - 88400]),
                ("after-request", [anchor - 86500, anchor - 86400]),
            ],
        ),
        (
            candidate,
            frozen["pid"],
            [
                ("pre-store", [anchor - 66000, anchor - 65900]),
                ("after-store", [anchor - 57000, anchor - 56900]),
            ],
        ),
    ]:
        for label, bounds in labels:
            obj(
                client,
                label + ".gpu.json",
                {"exit_code": 0, "stdout": f"{pid}, synthetic-gpu\n"},
            )
            obj(
                client,
                label + ".inventory-window.json",
                {
                    "kind": "producer_inventory_window",
                    "phase": label,
                    "clock": "CLOCK_MONOTONIC",
                    "interval_ns": bounds,
                    "gpu_original_sha256": sha256(
                        (client / (label + ".gpu.json")).read_bytes()
                    ).hexdigest(),
                },
            )
    store_start, store_end = anchor - 61900, anchor - 59900
    store_request = {
        "input": s_input,
        "input_sha256": sha256(canonical(s_input)).hexdigest(),
        "output_token_ids": [56, 21],
        "cached_tokens": 0,
        "interval_ns": [store_start, store_end],
    }
    obj(candidate, "store.json", store_request)
    timing(
        candidate,
        "store-first-output-timing.json",
        "store-1",
        s_input["prompt_token_ids"],
        store_start,
        store_end,
        56,
    )
    write = json.loads((candidate / "io/0001-call.json").read_text())
    write["interval_ns"] = [anchor - 61700, anchor - 61600]
    obj(candidate, "io/0001-call.json", write)
    read = json.loads((candidate / "io/0002-call.json").read_text())
    rstart = json.loads((candidate / "retrieve.json").read_text())["interval_ns"][0]
    read["interval_ns"] = [rstart + 200, rstart + 300]
    obj(candidate, "io/0002-call.json", read)
    sub = {"key": "key-a", "submitted_ns": anchor - 61800, "pid": frozen["pid"]}
    completed = {
        "submitted": sub,
        "callback_key": "key-a",
        "contains": True,
        "pid": frozen["pid"],
        "thread_id": 1,
        "callback_interval_ns": [anchor - 61000, anchor - 60900],
        "scope": "synthetic source callback",
    }
    obj(candidate, "io/submission-0001.json", sub)
    obj(candidate, "io/completion-0001.json", completed)
    obj(candidate, "entry-ready.json", {"status": "observed", "gate3": "not_assessed"})
    obj(
        candidate,
        "entry-originals.json",
        {"status": "consistent", "gate3": "not_assessed"},
    )
    before = json.loads((candidate / "io/before-request-files.json").read_text())
    before["interval_ns"] = [anchor - 55000, anchor - 54000]
    obj(candidate, "io/before-request-files.json", before)
    # Reuse snapshots must keep the preceding store counters, not reset them.
    for path in (candidate / "serving").glob("*.mountstats.txt"):
        lines = []
        for line in path.read_text().splitlines():
            if line.strip().startswith("bytes:"):
                words = line.split()
                words[4] = "8192"
                words[6] = "8192"
                line = " ".join(words)
            lines.append(line)
        if not any(x.strip().startswith("WRITE:") for x in lines):
            lines.append("WRITE: 1 1 0 8392 100 0 0 0 0")
        path.write_text("\n".join(lines) + "\n")
    # Refresh every hash-bound snapshot/proc reference after mock counter changes.
    for path in (candidate / "serving").glob("*.snapshot.json"):
        snap = json.loads(path.read_text())
        for ref in snap["raw"].values():
            ref["sha256"] = sha256((path.parent / ref["path"]).read_bytes()).hexdigest()
        obj(path.parent, path.name, snap)
    path = candidate / "serving/serving-manifest.json"
    manifest = json.loads(path.read_text())
    for phase in manifest["phases"].values():
        for direction in ["before", "after"]:
            ref = phase[direction]
            ref["sha256"] = sha256((path.parent / ref["path"]).read_bytes()).hexdigest()
    manifest["preflight"]["sha256"] = sha256(
        (path.parent / manifest["preflight"]["path"]).read_bytes()
    ).hexdigest()
    obj(path.parent, path.name, manifest)
    mapping = candidate / "admission-write"
    mapping.mkdir()
    info_ref = first_snap["raw"]["mountinfo"]
    info = (candidate / "serving" / info_ref["path"]).read_bytes()
    mount = first_snap["mountpoint"]
    export = info.decode().split(" - nfs4 ", 1)[1].split()[0]
    state = {
        "boot": domain["boot_id"],
        "time_namespace": domain["time_namespace"],
        "namespace": first_snap["mount_namespace"],
    }
    controls = {}
    original_stats = write_fixture.stats
    with (
        patch.object(write_fixture, "INFO", info),
        patch.object(
            write_fixture, "stats", partial(original_stats, mount=mount, export=export)
        ),
        write_fixture.proc(state),
    ):
        for label, key, start, length in [
            ("store-quiet-before", "quiet_before", anchor - 65000, 300),
            ("store-1", "request", anchor - 62000, 3020),
            ("store-quiet-after", "quiet_after", anchor - 58000, 300),
        ]:

            def operation(key: str = key) -> None:
                if key == "request":
                    state.update(payload=8192, operations=1)

            ticks = [
                start,
                start + 10,
                start + 20,
                start + length - 20,
                start + length - 10,
                start + length,
            ]
            with patch(
                "kvprobe.nfs_write_observation.time.monotonic_ns", side_effect=ticks
            ):
                controls[key] = capture_write_window(mapping, mount, label, operation)
    obj(candidate, "store-controls.json", controls)
    obj(candidate, "admission-write-reference.json", controls["request"])
    scope = json.loads((pair / "scope-before.json").read_text())
    scope["interval_ns"] = [anchor - 110000, anchor - 109000]
    obj(pair, "scope-before.json", scope)
    # Each baseline must be captured before it is copied into the candidate seal.
    seal(store_baseline)
    seal(baseline)
    for name, source_client in [
        ("baseline", baseline),
        ("store-baseline", store_baseline),
    ]:
        shutil.rmtree(candidate / name, ignore_errors=True)
        shutil.copytree(source_client, candidate / name)
    seal(candidate)
    return cfg

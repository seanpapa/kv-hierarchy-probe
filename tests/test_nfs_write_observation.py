# SPDX-License-Identifier: Apache-2.0
"""WRITE observations retain raw facts and never grant serving or admission PASS."""

# Standard
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

# First Party
from kvprobe.nfs_observation import NfsObservationError, counter_delta, parse_mountstats
from kvprobe.nfs_write_observation import (
    capture_write_window,
    parse_write_mountstats,
    replay_write_window,
    write_counter_delta,
)

MOUNT = "/mnt/nfs-write-test"
INFO = f"10 1 0:55 / {MOUNT} rw - nfs4 storage.invalid:/export rw\n".encode()
BOOT = "00000000-0000-0000-0000-000000000001"


def stats(
    payload: int = 0,
    operations: int = 0,
    *,
    write: list[int] | None = None,
    mount: str = MOUNT,
    export: str = "storage.invalid:/export",
) -> str:
    """Build synthetic Linux counters; values are not storage measurements."""
    row = (
        write
        if write is not None
        else [
            operations,
            operations,
            0,
            payload + operations * 200,
            operations * 100,
            0,
            0,
            0,
            0,
        ]
    )
    return (
        f"device {export} mounted on {mount} with fstype nfs4 statvers=1.1\n"
        " opts: rw,vers=4.2,proto=rdma,nosharecache\n age: 10\n"
        f" bytes: 0 0 0 {payload} 0 {payload} 0 0\n"
        " xprt: rdma 0 0\n READ: 0 0 0 0 0 0 0 0 0\n"
        " WRITE: " + " ".join(map(str, row)) + "\n"
    )


@contextmanager
def proc(state: dict[str, Any]) -> Iterator[None]:
    """Mock Linux proc sources while leaving artifact IO real."""
    original_bytes, original_text, original_link = (
        Path.read_bytes,
        Path.read_text,
        os.readlink,
    )

    def read_bytes(path: Path) -> bytes:
        if str(path) == "/proc/self/mountstats":
            text = stats(state.get("payload", 0), state.get("operations", 0))
            if state.get("write_missing"):
                text = "\n".join(
                    x for x in text.splitlines() if not x.strip().startswith("WRITE:")
                )
            return text.encode()
        if str(path) == "/proc/self/mountinfo":
            return INFO
        return original_bytes(path)

    def read_text(path: Path, *args: Any, **kwargs: Any) -> str:
        if str(path) == "/proc/sys/kernel/random/boot_id":
            return state.get("boot", BOOT)
        return original_text(path, *args, **kwargs)

    def readlink(path: str, *args: Any, **kwargs: Any) -> str:
        if str(path) == "/proc/self/ns/mnt":
            return state.get("namespace", "mnt:[100]")
        if str(path) == "/proc/self/ns/time":
            return state.get("time_namespace", "time:[200]")
        return original_link(path, *args, **kwargs)

    with (
        patch.object(Path, "read_bytes", read_bytes),
        patch.object(Path, "read_text", read_text),
        patch("kvprobe.nfs_bundle.os.readlink", side_effect=readlink),
    ):
        yield


def capture(root: Path, state: dict[str, Any] | None = None) -> dict[str, str]:
    """Exercise the public collector against synthetic write activity."""
    state = {} if state is None else state

    def write() -> None:
        state.update(payload=8192, operations=1)

    with proc(state):
        return capture_write_window(root, MOUNT, "store-1", write)


def reseal(root: Path, ref: dict[str, str], record: dict[str, Any]) -> dict[str, str]:
    """Change mock originals to test semantic validation after integrity checks."""
    path = root / ref["path"]
    path.write_text(json.dumps(record))
    return {"path": ref["path"], "sha256": sha256(path.read_bytes()).hexdigest()}


class WriteCounterTests(unittest.TestCase):
    """Test exact mount selection, RPC fields and fail-closed reset handling."""

    def test_payload_and_rpc_overhead_are_separate(self) -> None:
        """Keep payload bytes distinct from RPC overhead and acknowledgements."""
        before = parse_write_mountstats(stats(), MOUNT)
        after = parse_write_mountstats(stats(8192, 1), MOUNT)
        delta = write_counter_delta(before, after)
        self.assertEqual(delta["server_write_payload_bytes"], 8192)
        self.assertEqual(delta["write_rpc_sent_bytes"], 8392)
        self.assertEqual(delta["write_rpc_received_bytes"], 100)
        self.assertEqual(delta["write_rpc_operations"], 1)
        self.assertEqual(delta["server_read_payload_bytes"], 0)
        self.assertEqual(delta["read_rpc_operations"], 0)

    def test_all_nine_write_fields_remain_independent(self) -> None:
        """Retain retries, timeouts and errors instead of hiding them in totals."""
        before = parse_write_mountstats(stats(write=[1] * 9), MOUNT)
        after = parse_write_mountstats(stats(write=list(range(2, 11))), MOUNT)
        delta = write_counter_delta(before, after)
        self.assertEqual(delta["write_rpc_operations"], 1)
        self.assertEqual(delta["write_rpc_transmissions"], 2)
        self.assertEqual(delta["write_rpc_timeouts"], 3)
        self.assertEqual(delta["write_rpc_errors"], 9)

    def test_missing_duplicate_or_unknown_write_layout_is_refused(self) -> None:
        """Unavailable or unsupported WRITE originals cannot become zero counters."""
        valid = stats()
        malformed = [
            valid.replace(" WRITE: 0 0 0 0 0 0 0 0 0\n", ""),
            valid + " WRITE: 0 0 0 0 0 0 0 0 0\n",
            stats(write=[0] * 8),
            stats(write=[0] * 10),
            valid.replace("WRITE: 0", "WRITE: -1"),
            valid.replace("WRITE: 0", "WRITE: bad"),
        ]
        for text in malformed:
            with self.subTest(text=text), self.assertRaises(NfsObservationError):
                parse_write_mountstats(text, MOUNT)

    def test_write_counters_come_from_selected_mount_only(self) -> None:
        """Another mount cannot supply the selected mount's missing WRITE row."""
        text = stats(4096, 1, mount=MOUNT + "-other") + stats(8192, 2)
        self.assertEqual(parse_write_mountstats(text, MOUNT).write_rpc_counts[0], 2)
        # A WRITE row from another mount cannot repair a missing selected row.
        text = stats(4096, 1, mount=MOUNT + "-other") + stats().split(" WRITE:")[0]
        with self.assertRaises(NfsObservationError):
            parse_write_mountstats(text, MOUNT)
        with self.assertRaises(NfsObservationError):
            parse_write_mountstats(stats(), "/mnt")

    def test_escaped_mountpoint_is_decoded_exactly(self) -> None:
        """Linux escaped mount names still require an exact match."""
        mount = "/mnt/nfs write"
        parsed = parse_write_mountstats(stats(mount=mount.replace(" ", r"\040")), mount)
        self.assertEqual(parsed.mount.mountpoint, mount)

    def test_every_write_counter_reset_is_refused(self) -> None:
        """Every WRITE counter participates in backwards-counter detection."""
        before = parse_write_mountstats(stats(write=[2] * 9), MOUNT)
        for index in range(9):
            values = [3] * 9
            values[index] = 1
            with self.subTest(index=index), self.assertRaises(NfsObservationError):
                write_counter_delta(
                    before, parse_write_mountstats(stats(write=values), MOUNT)
                )

    def test_existing_identity_byte_and_read_guards_stay_active(self) -> None:
        """WRITE support preserves transport, identity and READ/byte protections."""
        before = parse_write_mountstats(stats(8192, 1), MOUNT)
        afters = [
            stats(8192, 1, export="other.invalid:/export"),
            stats(8192, 1).replace("age: 10", "age: 9"),
            stats(4096, 1),
            stats(8192, 1).replace("nosharecache", "sharecache"),
        ]
        for text in afters:
            with self.subTest(text=text), self.assertRaises(NfsObservationError):
                write_counter_delta(before, parse_write_mountstats(text, MOUNT))
        before_text = stats().replace("READ: 0", "READ: 2")
        with self.assertRaises(NfsObservationError):
            write_counter_delta(
                parse_write_mountstats(before_text, MOUNT),
                parse_write_mountstats(stats(), MOUNT),
            )
        for text in [
            stats().replace("proto=rdma", "proto=tcp"),
            stats().replace("statvers=1.1", "statvers=1.0"),
            stats() + stats(),
        ]:
            with self.subTest(text=text), self.assertRaises(NfsObservationError):
                parse_write_mountstats(text, MOUNT)

    def test_existing_read_parser_does_not_start_requiring_write(self) -> None:
        """The existing read-only public contract remains unchanged."""
        original = stats().split(" WRITE:")[0]
        parsed = parse_mountstats(original, MOUNT)
        self.assertEqual(counter_delta(parsed, parsed)["server_write_payload_bytes"], 0)


class WriteWindowTests(unittest.TestCase):
    """Exercise real artifacts and observation-only capture/replay behavior."""

    def test_roundtrip_replays_without_live_proc_or_a_gate_verdict(self) -> None:
        """Retained originals replay offline without implying readiness or PASS."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = capture(root)
            original_link = os.readlink

            def offline_link(path: str, *args: Any, **kwargs: Any) -> str:
                if str(path).startswith("/proc/"):
                    raise AssertionError("offline replay queried proc")
                return original_link(path, *args, **kwargs)

            with patch("kvprobe.nfs_bundle.os.readlink", side_effect=offline_link):
                result = replay_write_window(root, ref)
            self.assertEqual(result["status"], "observed")
            self.assertEqual(
                result["counter_delta"]["server_write_payload_bytes"], 8192
            )
            self.assertEqual(result["gate3"], "not_assessed")
            self.assertEqual(result["serving_verification"], "not_assessed")
            self.assertNotIn("store_ready", result)
            self.assertNotIn("admission_cost_s", result)

    def test_zero_writes_are_observations_not_successful_stores(self) -> None:
        """A successful callback with zero WRITE bytes grants no store proof."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with proc({}):
                ref = capture_write_window(root, MOUNT, "store", lambda: None)
            result = replay_write_window(root, ref)
            self.assertEqual(result["counter_delta"]["server_write_payload_bytes"], 0)
            self.assertEqual(result["gate3"], "not_assessed")

    def test_failed_callback_retains_error_and_partial_write_activity(self) -> None:
        """A failed callback keeps its observed partial writes and explicit error."""
        with tempfile.TemporaryDirectory() as tmp:
            root, state = Path(tmp), {}

            def fail() -> None:
                state.update(payload=4096, operations=1)
                raise RuntimeError("synthetic store failure")

            with proc(state):
                ref = capture_write_window(root, MOUNT, "store", fail)
            result = replay_write_window(root, ref)
            self.assertEqual(result["status"], "callback_error")
            self.assertIn("synthetic store failure", result["callback_error"])
            self.assertEqual(
                result["counter_delta"]["server_write_payload_bytes"], 4096
            )

    def test_overwrite_and_missing_write_submit_no_callback(self) -> None:
        """Existing outputs and missing initial counters prevent submission."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls: list[int] = []
            capture(root)
            with self.assertRaises(FileExistsError):
                capture_write_window(root, MOUNT, "store-1", lambda: calls.append(1))
            with proc({"write_missing": True}), self.assertRaises(NfsObservationError):
                capture_write_window(root, MOUNT, "missing", lambda: calls.append(1))
            self.assertEqual(calls, [])
            self.assertTrue((root / "missing.write-window.json").exists())

    def test_unsafe_output_writes_nothing_and_submits_nothing(self) -> None:
        """Reject measured-mount output before reserving an artifact."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            child = root / "artifacts"
            child.mkdir()
            calls: list[int] = []
            with self.assertRaises(NfsObservationError):
                capture_write_window(child, str(root), "store", lambda: calls.append(1))
            self.assertEqual(list(child.iterdir()), [])
            self.assertEqual(calls, [])
            for mount in ["relative", None, True]:
                with self.subTest(mount=mount), self.assertRaises(NfsObservationError):
                    capture_write_window(child, mount, "store", lambda: calls.append(1))
            self.assertEqual(list(child.iterdir()), [])

    def test_invalid_id_and_non_none_result(self) -> None:
        """Reject unsafe IDs and record an invalid callback return as an error."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for identity in ["../escape", "", ".hidden", "a" * 65, True]:
                with (
                    self.subTest(identity=identity),
                    self.assertRaises(NfsObservationError),
                ):
                    capture_write_window(root, MOUNT, identity, lambda: None)
            with proc({}):
                ref = capture_write_window(
                    root, MOUNT, "bad-result", lambda: b"not a receipt"
                )
            self.assertEqual(replay_write_window(root, ref)["status"], "callback_error")

    def test_clock_and_namespace_changes_are_not_repaired(self) -> None:
        """An interval spanning provenance changes is refused."""
        for key, value in [
            ("boot", "00000000-0000-0000-0000-000000000002"),
            ("namespace", "mnt:[101]"),
            ("time_namespace", "time:[201]"),
        ]:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                root, state = Path(tmp), {}

                def change(
                    current: dict[str, Any] = state,
                    field: str = key,
                    replacement: str = value,
                ) -> None:
                    current[field] = replacement

                with proc(state):
                    ref = capture_write_window(root, MOUNT, "change", change)
                with self.assertRaises(NfsObservationError):
                    replay_write_window(root, ref)

    def test_hash_tamper_and_escaping_reference_are_refused(self) -> None:
        """Integrity failures and escaping artifact paths cannot be replayed."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = capture(root)
            path = root / ref["path"]
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaises(NfsObservationError):
                replay_write_window(root, ref)
            with self.assertRaises(NfsObservationError):
                replay_write_window(root, {"path": "../outside", "sha256": "a" * 64})

    def test_invalid_interval_contract_and_invented_verdict_are_refused(self) -> None:
        """Reject clock errors, unknown versions and an invented gate verdict."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref = capture(root)
            original = json.loads((root / ref["path"]).read_text())
            for key, value in [
                ("operation_interval_ns", [0, 1]),
                ("operation_interval_ns", [True, 2]),
                ("operation_interval_ns", [2, 2]),
                ("nfs_write_capture_version", "99.0.0"),
                ("gate3", "PASS"),
                ("callback_error", {}),
                ("callback_error", ""),
            ]:
                with self.subTest(key=key, value=value):
                    changed = {**original, key: value}
                    changed_ref = reseal(root, ref, changed)
                    with self.assertRaises(NfsObservationError):
                        replay_write_window(root, changed_ref)

    def test_duplicate_json_and_nonfinite_values_are_refused(self) -> None:
        """Malformed original JSON fails through the documented exception."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index, raw in enumerate(
                [b'{"kind": 1, "kind": 2}', b'{"x": NaN}', b"[]"]
            ):
                path = root / f"malformed-{index}.json"
                path.write_bytes(raw)
                with self.assertRaises(NfsObservationError):
                    replay_write_window(
                        root, {"path": path.name, "sha256": sha256(raw).hexdigest()}
                    )


if __name__ == "__main__":
    unittest.main()

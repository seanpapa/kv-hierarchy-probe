# SPDX-License-Identifier: Apache-2.0
"""Public-method IO/completion observations; no serving qualification."""

# Standard
import functools
from hashlib import sha256
import inspect
import os
from pathlib import Path
import threading
import time
from typing import Any

# Local
from sweep_common import read_json, write_json


def replay_ready(root: Path, phase: str) -> dict[str, Any]:
    """Recheck callback, write buffer and ordering originals, not a ready flag.

    Raises:
        ValueError: Missing, failed, duplicated or inconsistent tiny store originals.
        OSError: Required original cannot be read.
    """
    receipt = read_json(root / (phase + "-ready.json"))
    if (
        set(receipt)
        != {
            "phase",
            "started_ns",
            "ended_ns",
            "submissions",
            "completions",
            "errors",
            "status",
            "serving_verification",
        }
        or receipt["phase"] != phase
        or receipt["errors"]
        or len(receipt["submissions"]) != 1
        or len(receipt["completions"]) != 1
    ):
        raise ValueError("store callback originals unavailable")
    submission, completion = receipt["submissions"][0], receipt["completions"][0]
    index = submission["index"]
    io = root / "io"
    if (
        type(index) is not int
        or index < 0
        or read_json(io / f"submit-{index:04d}.json") != submission
        or read_json(io / f"complete-{index:04d}.json") != completion
        or completion["submission"] != submission
        or completion["callback_key"] != submission["key"]
        or completion["contains"] is not True
        or completion["pid"] != submission["pid"]
        or submission["phase"] != phase
        or not submission["submitted_ns"]
        <= completion["observed_ns"]
        <= receipt["ended_ns"]
        or not receipt["started_ns"] < receipt["ended_ns"]
    ):
        raise ValueError("store callback identity/order mismatch")
    writes = [(path, read_json(path)) for path in sorted(io.glob("call-*.json"))]
    writes = [
        (path, row)
        for path, row in writes
        if row["phase"] == phase and row["operation"] == "write"
    ]
    if len(writes) != 1:
        raise ValueError("one actual disk write is required")
    path, row = writes[0]
    index = path.stem.removeprefix("call-")
    data = (io / ("buffer-" + index + ".bin")).read_bytes()
    if (
        row["outcome"] != "returned"
        or row["use_odirect"] is not True
        or row["pid"] != submission["pid"]
        or row["requested_bytes"] != 8192
        or len(data) != 8192
        or sha256(data).hexdigest() != row["buffer_sha256"]
        or not submission["submitted_ns"]
        <= row["started_ns"]
        < row["ended_ns"]
        <= completion["observed_ns"]
    ):
        raise ValueError("write/completion/buffer originals mismatch")
    return receipt


class SweepIO:
    """Retain per-operation backend buffers, keys and source-reviewed callbacks."""

    def __init__(self, root: Path, tier: Path) -> None:
        """Bind new local originals and a fresh NFS tier without replacing IO."""
        self.root, self.tier = root.resolve(strict=True), tier.resolve(strict=True)
        if self.root.stat().st_dev == self.tier.stat().st_dev:
            raise ValueError("IO originals must be outside the measured filesystem")
        self.condition = threading.Condition()
        self.phase = "setup"
        self.counter = 0
        self.submissions: list[dict[str, Any]] = []
        self.completions: list[dict[str, Any]] = []
        self.failures: list[str] = []

    def set_phase(self, phase: str) -> None:
        """Set a caller-owned operation ID; callbacks keep their submission ID."""
        with self.condition:
            self.phase = phase

    def retain_source(self, cls: type, label: str) -> None:
        """Copy the loaded class implementation before installing any wrappers."""
        path = inspect.getsourcefile(cls)
        if path is None:
            raise ValueError("implementation source unavailable")
        data = Path(path).read_bytes()
        with (self.root / (label + ".source")).open("xb") as stream:
            stream.write(data)
        write_json(
            self.root / (label + ".source.json"),
            {
                "loaded_path": path,
                "sha256": sha256(data).hexdigest(),
            },
        )

    def install(self, backend: type) -> None:
        """Wrap public reads/writes/submissions and preserve every original call."""
        owner = self
        original_read, original_write = backend.read_file, backend.write_file
        original_submit = backend.submit_put_task
        self.retain_source(backend, "disk-backend")

        @functools.wraps(original_read)
        def read(instance: Any, key: Any, buffer: Any, path: str) -> Any:
            return owner.invoke(original_read, instance, "read", buffer, path, key)

        @functools.wraps(original_write)
        def write(instance: Any, buffer: Any, path: str) -> Any:
            return owner.invoke(original_write, instance, "write", buffer, path)

        @functools.wraps(original_submit)
        def submit(
            instance: Any, key: Any, memory_obj: Any, on_complete_callback: Any = None
        ) -> Any:
            with owner.condition:
                index = len(owner.submissions)
                row = {
                    "index": index,
                    "phase": owner.phase,
                    "key": key.to_string(),
                    "pid": os.getpid(),
                    "submitted_ns": time.monotonic_ns(),
                }
                owner.submissions.append(row)
            write_json(owner.root / f"submit-{index:04d}.json", row)

            def completed(actual_key: Any) -> None:
                try:
                    if on_complete_callback is not None:
                        on_complete_callback(actual_key)
                    event = {
                        "submission": row,
                        "callback_key": actual_key.to_string(),
                        "contains": instance.contains(actual_key),
                        "observed_ns": time.monotonic_ns(),
                        "pid": os.getpid(),
                    }
                    write_json(owner.root / f"complete-{index:04d}.json", event)
                    with owner.condition:
                        owner.completions.append(event)
                        owner.condition.notify_all()
                except Exception as exc:
                    with owner.condition:
                        owner.failures.append(type(exc).__name__ + ": " + str(exc))
                        owner.condition.notify_all()
                    raise

            return original_submit(
                instance, key, memory_obj, on_complete_callback=completed
            )

        backend.read_file, backend.write_file = read, write
        backend.submit_put_task = submit

    def invoke(
        self,
        original: Any,
        instance: Any,
        kind: str,
        buffer: Any,
        path: str,
        key: Any = None,
    ) -> Any:
        """Retain real buffer originals and preserve return values/exceptions."""
        target = Path(path)
        if (
            not target.is_absolute()
            or ".." in target.parts
            or not target.resolve().is_relative_to(self.tier)
        ):
            raise ValueError("backend target escapes fresh tier")
        with self.condition:
            self.counter += 1
            index, phase = self.counter, self.phase
        record = {
            "operation": kind,
            "phase": phase,
            "path": str(target),
            "key": None if key is None else key.to_string(),
            "pid": os.getpid(),
            "thread_id": threading.get_native_id(),
            "requested_bytes": memoryview(buffer).nbytes,
            "use_odirect": instance.use_odirect,
            "started_ns": time.monotonic_ns(),
            "outcome": "incomplete",
        }
        try:
            if kind == "write":
                data = memoryview(buffer).tobytes()
                with (self.root / f"buffer-{index:04d}.bin").open("xb") as stream:
                    stream.write(data)
                result = original(instance, buffer, path)
            else:
                result = original(instance, key, buffer, path)
                data = memoryview(buffer).tobytes()
                with (self.root / f"buffer-{index:04d}.bin").open("xb") as stream:
                    stream.write(data)
            record.update(outcome="returned", buffer_sha256=sha256(data).hexdigest())
            return result
        except BaseException as exc:
            record.update(outcome="raised", error=type(exc).__name__ + ": " + str(exc))
            raise
        finally:
            record["ended_ns"] = time.monotonic_ns()
            write_json(self.root / f"call-{index:04d}.json", record)

    def wait(self, phase: str, output: Path, seconds: int) -> None:
        """Wait for one submitted entry's actual callback, retaining failures.

        Args:
            phase: Exact store operation label, never inferred from timing.
            output: New local ready receipt path.
            seconds: Caller-supplied bounded timeout.

        Raises:
            ValueError: Missing/duplicate/mismatched callback or recorder failure.
            OSError: Even a failed wait cannot be retained.
        """
        start = time.monotonic_ns()
        with self.condition:
            self.condition.wait_for(
                lambda: (
                    self.failures
                    or any(x["submission"]["phase"] == phase for x in self.completions)
                ),
                timeout=seconds,
            )
            submissions = [x for x in self.submissions if x["phase"] == phase]
            completions = [
                x for x in self.completions if x["submission"]["phase"] == phase
            ]
            errors = list(self.failures)
        valid = (
            len(submissions) == len(completions) == 1
            and not errors
            and completions[0]["callback_key"] == submissions[0]["key"]
            and completions[0]["contains"] is True
            and completions[0]["pid"] == submissions[0]["pid"]
        )
        write_json(
            output,
            {
                "phase": phase,
                "started_ns": start,
                "ended_ns": time.monotonic_ns(),
                "submissions": submissions,
                "completions": completions,
                "errors": errors,
                "status": "observed" if valid else "incomplete",
                "serving_verification": "not_assessed",
            },
        )
        if not valid:
            raise ValueError("store completion unavailable or contradictory")

# SPDX-License-Identifier: Apache-2.0
"""Stack preflight: pinned versions and hooked API shapes, or refusal.

Synthetic only: a fake site directory with package metadata and minimal
source files stands in for an installed vLLM/LMCache/torch. Nothing is
imported from it; the preflight reads metadata and source text.
"""

# Standard
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/nfs_family"))

# Third Party
from preflight import PreflightError, preflight  # noqa: E402

PINS = {"lmcache": "0.5.7.post1", "torch": "2.14.0", "vllm": "0.33.0"}
LM = "lmcache/inprocess/v1/"
CONNECTOR = """
class {name}:
    def batched_from_gpu(self, memory_objs, starts, ends): ...
    def batched_to_gpu(self, memory_objs, starts, ends): ...
"""
SOURCES = {
    LM + "cache_engine.py": """
class LMCacheEngineBuilder:
    def get(self, instance_id): ...
""",
    LM + "storage_backend/local_cpu_backend.py": """
from lmcache.v1.memory_allocators.mixed_memory_allocator import MixedMemoryAllocator


class LocalCPUBackend:
    def get_memory_allocator(self): ...
    def get_keys(self): ...
    def clear(self): ...
""",
    LM + "storage_backend/storage_manager.py": """
class StorageManager:
    def get_active_storage_backends(self): ...
""",
    LM + "storage_backend/local_disk_backend.py": """
class LocalDiskBackend:
    def read_file(self, key, buffer, path): ...
    def write_file(self, buffer, path): ...
    def submit_put_task(self, key, obj, on_complete_callback=None): ...
""",
    "lmcache/v1/memory_allocators/mixed_memory_allocator.py": """
class MixedMemoryAllocator(MemoryAllocatorInterface):
    def __init__(self):
        self.buffer = None
""",
    LM + "gpu_connector/gpu_connectors.py": CONNECTOR.format(
        name="VLLMPagedMemGPUConnectorV2"
    )
    + CONNECTOR.format(name="VLLMPagedMemGPUConnectorV3"),
    "vllm/v1/engine/llm_engine.py": """
class LLMEngine:
    def add_request(self, request_id, prompt, params): ...
    def step(self): ...
    def has_unfinished_requests(self): ...
    def abort_request(self, request_ids, internal=False): ...
""",
}


class PreflightTests(unittest.TestCase):
    """The installed stack must equal the family's pins and API shapes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.site = self.dir / "site"
        for relative, text in SOURCES.items():
            path = self.site / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text))
        for package in ("lmcache", "vllm"):
            (self.site / package / "__init__.py").write_text("")
        for name, version in PINS.items():
            self.metadata(name, version)
        self.python = self.dir / "python"
        self.python.write_text(
            "#!/bin/sh\nPYTHONPATH="
            + str(self.site)
            + " exec "
            + sys.executable
            + ' "$@"\n'
        )
        self.python.chmod(0o755)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def metadata(self, name: str, version: str) -> None:
        for old in self.site.glob(name + "-*.dist-info"):
            (old / "METADATA").unlink()
            old.rmdir()
        info = self.site / (name + "-" + version + ".dist-info")
        info.mkdir()
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: " + name + "\nVersion: " + version + "\n"
        )

    def check(self) -> dict:
        return preflight(str(self.python), PINS, "inprocess.v1")

    def test_matching_stack_passes(self) -> None:
        record = self.check()
        self.assertEqual(record["status"], "passed")
        self.assertEqual(record["versions"], PINS)
        self.assertEqual(
            record["source_checks"]["status"], "source_declarations_match"
        )
        self.assertFalse(record["source_checks"]["package_imported"])

    def test_allocator_is_found_through_the_backend_import(self) -> None:
        rows = {r["class"]: r for r in self.check()["source_checks"]["checks"]}
        row = rows["MixedMemoryAllocator"]
        self.assertEqual(row["resolved_from"], "local_cpu_backend_import")
        self.assertEqual(
            row["path"], "lmcache/v1/memory_allocators/mixed_memory_allocator.py"
        )

    def test_allocator_at_the_fixed_path_is_read_there(self) -> None:
        moved = self.site / "lmcache/v1/memory_allocators/mixed_memory_allocator.py"
        (self.site / LM / "memory_management.py").write_text(moved.read_text())
        moved.unlink()
        rows = {r["class"]: r for r in self.check()["source_checks"]["checks"]}
        self.assertNotIn("resolved_from", rows["MixedMemoryAllocator"])

    def test_relative_allocator_import_is_resolved(self) -> None:
        backend = self.site / LM / "storage_backend/local_cpu_backend.py"
        backend.write_text(
            backend.read_text().replace(
                "from lmcache.v1.memory_allocators.mixed_memory_allocator",
                "from ..memory_allocators.mixed_memory_allocator",
            )
        )
        target = self.site / LM / "memory_allocators/mixed_memory_allocator.py"
        target.parent.mkdir()
        target.write_text(
            (self.site / "lmcache/v1/memory_allocators/mixed_memory_allocator.py").read_text()
        )
        rows = {r["class"]: r for r in self.check()["source_checks"]["checks"]}
        self.assertEqual(
            rows["MixedMemoryAllocator"]["path"],
            LM + "memory_allocators/mixed_memory_allocator.py",
        )

    def test_allocator_without_import_or_buffer_is_refused(self) -> None:
        allocator = self.site / "lmcache/v1/memory_allocators/mixed_memory_allocator.py"
        allocator.write_text(allocator.read_text().replace("self.buffer", "self.other"))
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("attribute_not_observed:buffer", str(caught.exception))
        backend = self.site / LM / "storage_backend/local_cpu_backend.py"
        backend.write_text(backend.read_text().split("\n\n\n", 1)[1])
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("allocator_import_not_observed", str(caught.exception))

    def test_other_or_missing_version_is_refused(self) -> None:
        self.metadata("vllm", "0.32.0")
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("vllm 0.32.0", str(caught.exception))
        self.metadata("vllm", PINS["vllm"])
        for old in self.site.glob("torch-*.dist-info"):
            (old / "METADATA").unlink()
            old.rmdir()
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("torch None", str(caught.exception))

    def test_changed_read_file_shape_is_refused(self) -> None:
        path = self.site / LM / "storage_backend/local_disk_backend.py"
        path.write_text(
            path.read_text().replace(
                "def read_file(self, key, buffer, path)", "def read_file(self, key)"
            )
        )
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn(
            "LocalDiskBackend: call_shape_mismatch:read_file", str(caught.exception)
        )

    def test_missing_class_or_package_is_refused(self) -> None:
        (self.site / "vllm/v1/engine/llm_engine.py").write_text("")
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("LLMEngine: class_not_observed", str(caught.exception))
        for path in sorted((self.site / "vllm").rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        (self.site / "vllm").rmdir()
        with self.assertRaises(PreflightError) as caught:
            self.check()
        self.assertIn("source directory not found", str(caught.exception))

    def test_interpreter_that_does_not_run_is_refused(self) -> None:
        with self.assertRaises(PreflightError):
            preflight(str(self.dir / "absent"), PINS, "inprocess.v1")
        self.python.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(PreflightError):
            self.check()


if __name__ == "__main__":
    unittest.main()

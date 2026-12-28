# SPDX-License-Identifier: Apache-2.0
"""Actual vLLM/LMCache tiny session, imported lazily by child groups."""

# Standard
from importlib import import_module
from importlib.metadata import version
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

# Local
from reference_environment import REFERENCE_CONTROLS
from offload_cleanup import CleanupMode, CleanupSelection
from reference_shutdown import shutdown_reference
from sweep_common import digest_file, model_inventory, read_json, write_json
from sweep_io import SweepIO


def runtime_inventory(root: Path, label: str) -> None:
    """Retain host process/GPU originals; no inventory alone proves placement."""
    for name, command in (
        (
            "gpu",
            [
                "nvidia-smi",
                "--query-compute-apps=pid,gpu_uuid",
                "--format=csv,noheader",
            ],
        ),
        ("processes", ["ps", "-eo", "pid,ppid,lstart,args"]),
    ):
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        write_json(
            root / f"{label}-{name}.json",
            {
                "command": command,
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
        )
        if result.returncode:
            raise ValueError("runtime inventory unavailable")
    for name in ("stat", "mountinfo", "mountstats", "cmdline"):
        with (root / f"{label}-{name}.bin").open("xb") as stream:
            stream.write(Path("/proc/self/" + name).read_bytes())


def check_runtime(actual: dict[str, Any], requested_bytes: int) -> None:
    """Refuse runtime contradictions before requests, without granting capacity.

    Args:
        actual: Independently queried public runtime/cache/allocator observations.
        requested_bytes: Declared physical CPU pool size; payload overhead is separate.

    Raises:
        ValueError: Required actual observations are absent or disagree.
    """
    expected = {
        "engine_core_client": "InprocClient",
        "prefix_caching": False,
        "tp": 1,
        "block_size": 16,
        "model_dtype": "torch.bfloat16",
        "kv_cache_dtype": "auto",
        "chunk_size": 32,
        "local_cpu": True,
        "use_odirect": True,
        "use_layerwise": False,
        "save_unfull_chunk": False,
        "save_decode_cache": False,
        "enable_async_loading": False,
        "store_location": None,
        "retrieve_locations": ["LocalCPUBackend", "LocalDiskBackend"],
    }
    if any(
        type(actual.get(key)) is not type(value) or actual[key] != value
        for key, value in expected.items()
    ):
        raise ValueError("actual runtime/cache contradicts the new tiny scope")
    if (
        type(actual.get("allocator_buffer_bytes")) is not int
        or actual["allocator_buffer_bytes"] != requested_bytes
    ):
        raise ValueError("actual CPU allocation differs from the declared pool")
    if actual.get("active_backends") != ["LocalCPUBackend", "LocalDiskBackend"]:
        raise ValueError("unexpected backend set or order")


def runtime_signature(root: Path) -> dict[str, Any]:
    """Recheck source originals and versions for cross-group consistency."""
    packages = read_json(root / "runtime-packages.json")
    environment = read_json(root / "runtime-environment.json")
    if environment != REFERENCE_CONTROLS:
        raise ValueError("reference environment originals disagree with the recipe")
    if set(packages) != {"vllm", "lmcache", "torch", "python"} or any(
        not isinstance(value, str) or not value for value in packages.values()
    ):
        raise ValueError("runtime version originals incomplete")
    sources = {}
    for label in (
        "disk-backend",
        "gpu-connector",
        "cpu-backend",
        "allocator",
        "engine",
    ):
        path = root / "io" / (label + ".source")
        original = read_json(path.with_name(path.name + ".json"))
        if digest_file(path) != original["sha256"]:
            raise ValueError("loaded-source original changed")
        sources[label] = original["sha256"]
    return {
        "packages": packages,
        "sources": sources,
        "reference_environment": environment,
    }


class TinySession:
    """Actual narrow reference stack, with all third-party imports deferred."""

    def __init__(self, bundle: dict[str, Any], root: Path, tier: Path) -> None:
        """Construct one fresh CPU-cache-on, direct-NFS, BF16/TP1 session.

        Raises:
            ValueError: Loaded model/runtime/allocator/source facts contradict inputs.
            ImportError: Reviewed stack APIs are unavailable; no fallback is used.
            OSError: Required originals cannot be retained.
        """
        cfg, plan = bundle["launch"], bundle["plan"]
        self.root, self.tier = root, tier
        if model_inventory(Path(cfg["model"])) != bundle["family"]["model_files"]:
            raise ValueError("model originals differ from the frozen family")
        environment = {key: os.environ.get(key) for key in REFERENCE_CONTROLS}
        write_json(root / "runtime-environment.json", environment)
        if environment != REFERENCE_CONTROLS:
            raise ValueError("reference process/sampler controls must precede imports")
        os.environ["CUDA_VISIBLE_DEVICES"] = cfg["gpu_uuid"]
        cache = {
            "chunk_size": 32,
            "local_cpu": True,
            "max_local_cpu_size": plan["upper_tier_capacity_bytes"] / 1024**3,
            "local_disk": str(tier),
            "max_local_disk_size": cfg["disk_budget_bytes"] / 1024**3,
            "store_location": None,
            "retrieve_locations": ["LocalCPUBackend", "LocalDiskBackend"],
            "save_unfull_chunk": False,
            "save_decode_cache": False,
            "use_layerwise": False,
            "enable_async_loading": False,
            "enable_scheduler_bypass_lookup": False,
            "extra_config": {"use_odirect": True, "local_cpu.pinned_align_bytes": 4096},
        }
        write_json(root / "lmcache.yaml", cache)
        os.environ["LMCACHE_CONFIG_FILE"] = str(root / "lmcache.yaml")
        self.cleanup = CleanupSelection(
            root,
            CleanupMode(cfg.get("offload_cleanup", "installed")),
            cfg["lmcache_namespace"],
        )
        from vllm import LLM, SamplingParams
        from vllm.config import KVTransferConfig
        from vllm.sampling_params import RequestOutputKind
        from lmcache.integration.vllm.utils import ENGINE_NAME
        import torch

        prefix = "lmcache." + cfg["lmcache_namespace"]
        disk = import_module(prefix + ".storage_backend.local_disk_backend")
        connectors = import_module(prefix + ".gpu_connector.gpu_connectors")
        builder = import_module(prefix + ".cache_engine").LMCacheEngineBuilder
        io_root, proof = root / "io", root / "proof"
        io_root.mkdir()
        proof.mkdir()
        self.io = SweepIO(io_root, tier)
        self.io.install(disk.LocalDiskBackend)
        from sweep_copy import install_copy_control

        install_copy_control(connectors, torch, proof, lambda: self.io.phase)
        self.io.retain_source(connectors.VLLMPagedMemGPUConnectorV3, "gpu-connector")
        write_json(
            root / "runtime-packages.json",
            {
                **{name: version(name) for name in ("vllm", "lmcache", "torch")},
                "python": sys.version,
            },
        )
        max_concurrency = max(
            [1] + [b["concurrency"] for b in plan["envelope_batches"]]
        )
        self.llm = LLM(
            model=cfg["model"],
            skip_tokenizer_init=True,
            trust_remote_code=False,
            dtype="bfloat16",
            kv_cache_dtype="auto",
            block_size=16,
            max_model_len=128,
            max_num_seqs=max_concurrency,
            enforce_eager=True,
            enable_prefix_caching=False,
            gpu_memory_utilization=cfg["gpu_memory_utilization"],
            tensor_parallel_size=1,
            seed=0,
            kv_transfer_config=KVTransferConfig(
                kv_connector="LMCacheConnectorV1Dynamic",
                kv_connector_module_path="lmcache.integration.vllm.lmcache_connector_v1",
                kv_role="kv_both",
                kv_load_failure_policy="fail",
            ),
        )
        self.engine = self.llm.llm_engine
        self.params = SamplingParams(
            temperature=0.0,
            max_tokens=2,
            ignore_eos=True,
            detokenize=False,
            seed=0,
            output_kind=RequestOutputKind.CUMULATIVE,
        )
        cache_engine = builder.get(ENGINE_NAME)
        if cache_engine is None:
            raise ValueError("actual LMCache engine missing")
        self.cache_engine = cache_engine
        self.builder = builder
        self.engine_name = ENGINE_NAME
        self.shutdown_drain_seconds = cfg["kill_grace_seconds"]
        manager = cache_engine.storage_manager
        backends = dict(manager.get_active_storage_backends())
        self.cpu = backends.get("LocalCPUBackend")
        if self.cpu is None:
            raise ValueError("actual CPU backend missing")
        allocator = self.cpu.get_memory_allocator()
        buffer = allocator.buffer
        actual_cache = cache_engine.config
        actual_vllm = self.engine.vllm_config
        actual = {
            "engine_core_client": type(self.engine.engine_core).__name__,
            "prefix_caching": actual_vllm.cache_config.enable_prefix_caching,
            "tp": actual_vllm.parallel_config.tensor_parallel_size,
            "block_size": actual_vllm.cache_config.block_size,
            "model_dtype": str(actual_vllm.model_config.dtype),
            "kv_cache_dtype": actual_vllm.cache_config.cache_dtype,
            "local_disk": actual_cache.local_disk,
            "allocator_buffer_bytes": buffer.numel() * buffer.element_size(),
            "active_backends": list(backends),
            "use_odirect": actual_cache.get_extra_config_value("use_odirect", False),
            **{
                name: getattr(actual_cache, name)
                for name in (
                    "chunk_size",
                    "local_cpu",
                    "use_layerwise",
                    "save_unfull_chunk",
                    "save_decode_cache",
                    "enable_async_loading",
                    "store_location",
                    "retrieve_locations",
                )
            },
        }
        write_json(root / "actual-runtime.json", actual)
        check_runtime(actual, plan["upper_tier_capacity_bytes"])
        self.cleanup.observe_ready()
        if Path(actual["local_disk"]).resolve() != tier.resolve():
            raise ValueError("actual disk backend differs from the fresh group tier")
        self.io.retain_source(type(self.cpu), "cpu-backend")
        self.io.retain_source(type(allocator), "allocator")
        self.io.retain_source(type(self.engine), "engine")
        (root / "actual-vllm-config.txt").write_text(repr(actual_vllm))
        runtime_inventory(root, "session-ready")

    def begin(self, label: str) -> None:
        """Select an operation label before requests and callbacks."""
        self.io.set_phase(label)
        runtime_inventory(self.root, label + "-before")

    def ready(self, label: str, seconds: int) -> None:
        """Wait on actual disk callbacks; no fixed sleeps or entry polling."""
        self.io.wait(label, self.root / (label + "-ready.json"), seconds)

    def after(self, label: str) -> None:
        """Retain process/GPU observations outside the request/quiet brackets."""
        runtime_inventory(self.root, label + "-after")

    def clear_cpu(self, label: str) -> None:
        """Retain an explicit public CPU-cache clear outside measured intervals."""
        before = [key.to_string() for key in self.cpu.get_keys()]
        cleared = self.cpu.clear()
        after = [key.to_string() for key in self.cpu.get_keys()]
        write_json(
            self.root / (label + "-cpu-clear.json"),
            {
                "policy": "prime_then_public_cpu_clear",
                "before_keys": before,
                "after_keys": after,
                "cleared_tokens": cleared,
                "serving_verification": "not_assessed",
            },
        )
        if after:
            raise ValueError("CPU cache clear left retained entries")

    def shutdown(self) -> dict[str, Any]:
        """Close the public in-process client and retain independent cleanup facts.

        The reviewed core path delegates cache destruction to LMCacheManager.
        A retained registry entry is recorded as incomplete rather than closed twice.
        Parent process exit/GPU checks remain separate from these API observations.
        """
        self.io.retain_source(type(self.engine.engine_core), "shutdown-core-client")
        self.io.retain_source(self.builder, "shutdown-cache-builder")
        return shutdown_reference(
            self.root,
            self.engine.engine_core,
            self.builder,
            self.engine_name,
            self.shutdown_drain_seconds,
            resource_check=(
                self.cleanup.observe_closed
                if self.cleanup.mode is CleanupMode.WAKEUP_REFERENCE
                else None
            ),
        )

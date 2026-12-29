# SPDX-License-Identifier: Apache-2.0
"""Explicit tiny recompute-only producer; imported offline without serving imports.

Copied whole from the maintainer's reviewed capture code; imports point at the
SDK. Records name their role (for example ``scope_capture.py``); the file that
fills each role is listed in ``kvprobe.nfs_capacity_capture_profile``. See
docs/NFS-CAPACITY-READER-EXPERIMENTAL.md.
"""

# Standard
import os
import sys
from importlib.metadata import version
from pathlib import Path
from typing import cast

# Local
from .first_output_timing import capture_first_output
from .nfs_capacity_artifacts import file_digest, object_value, read_object
from .nfs_capacity_capture_io import actor_context
from .nfs_capacity_replay import model_inventory, validate_bundle, write_json
from .nfs_capacity_serving_contract import VERSION, canonical_sha


def capture_baselines(campaign: Path, output: Path) -> None:
    """Run one independent cache-disabled engine for all planned unique entries.

    Args:
        campaign: Prepared immutable capacity campaign with bound model/launch data.
        output: New local directory outside campaign and measured NFS filesystem.
    Raises:
        ValueError: Model/source/config/actual runtime conflicts or a request fails.
        OSError: Originals or exclusive outputs cannot be read/written.
        ImportError: The explicitly invoked live serving stack is unavailable.
    Notes:
        Call only in a separate bounded subprocess on the selected idle GPU.
        Parent owns nohup, startup/operation deadlines, stopped-writer sealing and
        GPU recovery. This function is never called by offline replay. Teardown
        errors are retained separately from the already written request originals.
    """
    bundle = read_object(campaign / "bundle.json")
    validate_bundle(bundle)
    cfg = object_value(bundle["launch"], "launch")
    model = Path(cast(str, cfg["model"]))
    family = object_value(bundle["family"], "family")
    if model_inventory(model) != family["model_files"]:
        raise ValueError("recompute model originals differ from family")
    if output.resolve().is_relative_to(
        campaign.resolve()
    ) or output.resolve().is_relative_to(Path(cast(str, cfg["mountpoint"])).resolve()):
        raise ValueError("baseline originals must stay off the measured tier")
    output.mkdir(exist_ok=False)
    os.environ.update(
        {
            "CUDA_VISIBLE_DEVICES": cast(str, cfg["gpu_uuid"]),
            "VLLM_ENABLE_V1_MULTIPROCESSING": "0",
            "HF_HUB_OFFLINE": "1",
            "VLLM_USE_FLASHINFER_SAMPLER": "0",
            "OMP_NUM_THREADS": "1",
            "PYTHONHASHSEED": "0",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    from vllm import LLM, SamplingParams
    from vllm.sampling_params import RequestOutputKind

    llm = LLM(
        model=str(model),
        skip_tokenizer_init=True,
        trust_remote_code=False,
        dtype="bfloat16",
        kv_cache_dtype="auto",
        block_size=16,
        max_model_len=128,
        max_num_seqs=1,
        enforce_eager=True,
        enable_prefix_caching=False,
        gpu_memory_utilization=cfg["gpu_memory_utilization"],
        tensor_parallel_size=1,
        seed=0,
        kv_transfer_config=None,
    )
    engine = llm.llm_engine
    shutdown_error = None
    try:
        actual = engine.vllm_config
        runtime = {
            "engine_core_client": type(engine.engine_core).__name__,
            "prefix_caching": actual.cache_config.enable_prefix_caching,
            "kv_transfer_config": actual.kv_transfer_config,
            "tp": actual.parallel_config.tensor_parallel_size,
            "block_size": actual.cache_config.block_size,
            "model_dtype": str(actual.model_config.dtype),
            "kv_cache_dtype": actual.cache_config.cache_dtype,
        }
        expected = {
            "engine_core_client": "InprocClient",
            "prefix_caching": False,
            "kv_transfer_config": None,
            "tp": 1,
            "block_size": 16,
            "model_dtype": "torch.bfloat16",
            "kv_cache_dtype": "auto",
        }
        if any(
            type(runtime[key]) is not type(value) or runtime[key] != value
            for key, value in expected.items()
        ):
            raise ValueError(
                "recompute actual runtime is outside the controlled profile"
            )
        context = actor_context()
        runtime_record = {
            "g4_recompute_runtime_version": VERSION,
            "campaign_bundle_sha256": file_digest(campaign / "bundle.json"),
            "configuration_family_sha256": bundle["plan"][
                "configuration_family_sha256"
            ],
            "source_sha256": file_digest(Path(__file__)),
            "context": context,
            "model_files": family["model_files"],
            "runtime": runtime,
            "runtime_packages": {
                **{name: version(name) for name in ("vllm", "lmcache", "torch")},
                "python": sys.version,
            },
        }
        write_json(output / "runtime.json", runtime_record)
        params = SamplingParams(
            temperature=0.0,
            max_tokens=2,
            ignore_eos=True,
            detokenize=False,
            seed=0,
            output_kind=RequestOutputKind.CUMULATIVE,
        )
        warmups = []
        for index in range(cast(int, cfg["warmup_count"])):
            name = f"warmup-{index:03d}.json"
            timing, final = capture_first_output(
                engine,
                f"g4-warmup-{index}",
                cfg["warmup_token_ids"],
                params,
                output / name,
                timeout_seconds=cfg["observation_seconds"],
                max_steps=cfg["max_steps"],
            )
            if timing["status"] != "observed" or final is None:
                raise ValueError("recompute warmup incomplete")
            warmups.append({"path": name, "sha256": file_digest(output / name)})
        for entry in bundle["plan"]["entries"]:
            entry_id = entry["entry_id"]
            tokens = bundle["inputs"][entry_id]["prompt_token_ids"]
            name = entry_id + "-timing.json"
            timing, final = capture_first_output(
                engine,
                "g4-recompute-" + entry_id,
                tokens,
                params,
                output / name,
                timeout_seconds=cfg["observation_seconds"],
                max_steps=cfg["max_steps"],
            )
            write_json(
                output / (entry_id + ".json"),
                {
                    "g4_recompute_entry_version": VERSION,
                    "entry_id": entry_id,
                    "campaign_bundle_sha256": runtime_record["campaign_bundle_sha256"],
                    "configuration_family_sha256": runtime_record[
                        "configuration_family_sha256"
                    ],
                    "input_sha256": canonical_sha({"prompt_token_ids": tokens}),
                    "runtime": {
                        "path": "runtime.json",
                        "sha256": file_digest(output / "runtime.json"),
                    },
                    "timing": {"path": name, "sha256": file_digest(output / name)},
                    "warmups": warmups,
                },
            )
            if timing["status"] != "observed" or final is None:
                raise ValueError("recompute entry incomplete")
    finally:
        try:
            engine.engine_core.shutdown()
        except BaseException as exc:
            shutdown_error = type(exc).__name__ + ": " + str(exc)
        write_json(
            output / "shutdown.json",
            {"error": shutdown_error, "serving_verification": "not_assessed"},
        )

# SPDX-License-Identifier: Apache-2.0
"""Tiny reference-copy control with distinct per-object originals."""

# Standard
import functools
from collections.abc import Callable
from hashlib import sha256
import os
from pathlib import Path
import threading
import time
from typing import Any

# Local
from sweep_common import write_json


def install_copy_control(
    module: Any, torch: Any, root: Path, phase: Callable[[], str]
) -> None:
    """Install the existing split-K/V reference idea for bounded object batches.

    Args:
        module: Loaded public GPU connector module.
        torch: Loaded torch package; imported only by the live producer.
        root: Fresh local proof directory, outside NFS.
        phase: Current producer operation label, retained with physical-copy originals.

    Raises:
        ValueError: Layout/chunk/model shape is unsupported.
        AttributeError: Reviewed public connector entrypoints are unavailable.

    Notes:
        This replaces connector copying only for the tiny correctness control.
        It is not native-copy performance evidence or GPU-direct qualification.
    """
    lock = threading.Lock()
    sequence = 0

    def retain(stage: str, obj_index: int, start: int, end: int, tensor: Any) -> None:
        nonlocal sequence
        started = time.monotonic_ns()
        data = tensor.detach().cpu().contiguous().view(torch.int16).numpy().tobytes()
        with lock:
            sequence += 1
            index = sequence
        name = f"{index:06d}-{stage}-{obj_index}.bin"
        with (root / name).open("xb") as stream:
            stream.write(data)
        write_json(
            root / f"{index:06d}.json",
            {
                "stage": stage,
                "object_index": obj_index,
                "start": start,
                "end": end,
                "shape": list(tensor.shape),
                "path": name,
                "sha256": sha256(data).hexdigest(),
                "reference_copy_control": True,
                "phase": phase(),
                "pid": os.getpid(),
                "capture_interval_ns": [started, time.monotonic_ns()],
            },
        )

    def wrap(cls: type, direction: str) -> None:
        original = getattr(cls, "batched_" + direction + "_gpu")

        @functools.wraps(original)
        def copy(
            connector: Any, memory: Any, starts: Any, ends: Any, **kwargs: Any
        ) -> None:
            objects, begins, finishes = list(memory), list(starts), list(ends)
            if (
                not 1 <= len(objects) <= 64
                or len(objects) != len(begins)
                or len(objects) != len(finishes)
            ):
                raise ValueError("unsupported reference-copy object batch")
            caches = kwargs.get("kvcaches")
            if caches is None:
                caches = connector.kvcaches
            if len(caches) != 1 or kwargs.get("vllm_cached_tokens", 0) != 0:
                raise ValueError("requires one layer and no upper vLLM prefix hit")
            cache = caches[0]
            if (
                cache.ndim != 4
                or cache.shape[-1] != 128
                or cache.dtype != torch.bfloat16
            ):
                raise ValueError("unsupported tiny fused K/V layout")
            if tuple(cache.shape[1:3]) not in ((16, 1), (1, 16)):
                raise ValueError("unsupported block/head layout")
            for index, (obj, start, end) in enumerate(
                zip(objects, begins, finishes, strict=True)
            ):
                if end - start != 32 or obj.tensor.dtype != torch.bfloat16:
                    raise ValueError("requires full 32-token BF16 chunks")
                slots = kwargs["slot_mapping"][start:end].to(
                    dtype=torch.long, device=cache.device
                )
                if slots.numel() != 32 or not bool((slots >= 0).all()):
                    raise ValueError("invalid reference slot mapping")
                block, offset = slots // 16, slots % 16
                fused = (
                    cache[block, offset, 0]
                    if cache.shape[1] == 16
                    else cache[block, 0, offset]
                )
                packed = obj.tensor.reshape(2, 1, 32, 64)
                torch.cuda.synchronize()
                if direction == "from":
                    k, v = fused.split(64, dim=-1)
                    gpu = torch.stack((k, v)).unsqueeze(1)
                    retain("store-gpu", index, start, end, gpu)
                    packed.copy_(gpu, non_blocking=False)
                    retain("store-cpu", index, start, end, packed)
                else:
                    retain("load-cpu", index, start, end, packed)
                    loaded = torch.cat((packed[0, 0], packed[1, 0]), dim=-1).to(
                        cache.device
                    )
                    if cache.shape[1] == 16:
                        cache[block, offset, 0] = loaded
                    else:
                        cache[block, 0, offset] = loaded
                    torch.cuda.synchronize()
                    actual = (
                        cache[block, offset, 0]
                        if cache.shape[1] == 16
                        else cache[block, 0, offset]
                    )
                    k, v = actual.split(64, dim=-1)
                    retain(
                        "load-gpu", index, start, end, torch.stack((k, v)).unsqueeze(1)
                    )

        setattr(cls, "batched_" + direction + "_gpu", copy)

    for name in ("VLLMPagedMemGPUConnectorV2", "VLLMPagedMemGPUConnectorV3"):
        cls = getattr(module, name)
        wrap(cls, "from")
        wrap(cls, "to")

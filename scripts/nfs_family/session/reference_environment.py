# SPDX-License-Identifier: Apache-2.0
"""Explicit process/sampler controls for the instrumented tiny reference."""

# Standard
from collections.abc import Mapping

REFERENCE_CONTROLS = {
    "VLLM_ENABLE_V1_MULTIPROCESSING": "0",
    "VLLM_USE_FLASHINFER_SAMPLER": "0",
    "HF_HUB_OFFLINE": "1",
    "OMP_NUM_THREADS": "1",
    "PYTHONHASHSEED": "0",
    "PYTHONNOUSERSITE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


def reference_environment(base: Mapping[str, str]) -> dict[str, str]:
    """Build a child environment before any model/package imports.

    Args:
        base: Inherited environment, including the supervisor ownership nonce.

    Returns:
        A fresh mapping preserving unrelated values and the ownership nonce,
        overriding reference controls, and removing stale Python/cache config.
        The caller's mapping is never modified or logged.

    Notes:
        In-process execution is required for Python copy/I/O instrumentation.
        The native sampler avoids an unintended FlashInfer JIT/toolkit dependency.
        These are diagnostic reference controls, not performance optimizations.
    """
    result = dict(base)
    for key in ("PYTHONHOME", "LMCACHE_CONFIG_FILE"):
        result.pop(key, None)
    result.update(REFERENCE_CONTROLS)
    return result

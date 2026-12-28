# SPDX-License-Identifier: Apache-2.0
"""Write the one-layer BF16 Llama model of the NFS five-gate family run.

Shape: vocabulary 128, hidden 256, 4 attention heads, 1 KV head, head size 64,
intermediate 512, 128 positions. One LMCache chunk of 32 tokens is then
2 x 1 layer x 32 tokens x 1 KV head x 64 x 2 B = 8,192 bytes, the entry size
of the family contract. Weights come from seed 0; they are not trained, and
the run only compares generated tokens with a cache-disabled recompute of the
same model.

The family contract records the file digests of the model directory it was
made from, so make the model once and keep it. The digests depend on the
installed ``transformers`` and ``torch`` versions; a model made with other
versions is a different family.

Run it with the interpreter that runs the family (it needs ``torch`` and
``transformers``)::

    python scripts/nfs_family/tiny_model.py <new model directory>
"""

# Standard
from hashlib import sha256
from pathlib import Path
import sys

#: Seed of the random initial weights.
SEED = 0
#: Model shape (``transformers.LlamaConfig`` arguments).
SHAPE = {
    "vocab_size": 128,
    "hidden_size": 256,
    "intermediate_size": 512,
    "num_hidden_layers": 1,
    "num_attention_heads": 4,
    "num_key_value_heads": 1,
    "head_dim": 64,
    "max_position_embeddings": 128,
    "bos_token_id": 1,
    "eos_token_id": 2,
    "tie_word_embeddings": False,
}


def write_model(output: Path) -> dict[str, str]:
    """Create the model directory.

    Args:
        output: New directory; refused when it exists.

    Returns:
        File name to SHA-256 of every written file.

    Raises:
        FileExistsError: ``output`` exists.
        ImportError: ``torch`` or ``transformers`` is not installed.
    """
    if output.exists():
        raise FileExistsError(str(output))
    # Third Party
    from transformers import LlamaConfig, LlamaForCausalLM
    import torch

    config = LlamaConfig(**SHAPE, torch_dtype="bfloat16")
    torch.manual_seed(SEED)
    model = LlamaForCausalLM(config).to(torch.bfloat16)
    model.save_pretrained(output, safe_serialization=True)
    return {
        path.name: sha256(path.read_bytes()).hexdigest()
        for path in sorted(output.iterdir())
        if path.is_file()
    }


def main(argv: list[str] | None = None) -> int:
    """Write the model and print each file's digest.

    Returns:
        0 written, 2 refused.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: tiny_model.py <new model directory>", file=sys.stderr)
        return 2
    try:
        digests = write_model(Path(args[0]))
    except (FileExistsError, ImportError) as exc:
        print("refused: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2
    for name, digest in digests.items():
        print(digest + "  " + name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

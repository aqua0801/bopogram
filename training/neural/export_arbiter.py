"""Export a Qwen3 base model as the arbiter in the engine's own format
(prototype/bopogram/arbiter.py, and the Rust engine; prototype/docs/arbiter-native.md).

Usage (any environment with torch and safetensors, e.g. ~/bopogram-data/tools/llm-judge):
    .venv/bin/python training/neural/export_arbiter.py MODEL_DIR OUT_DIR

Writes OUT_DIR/arbiter.bin (weights), OUT_DIR/arbiter-tokenizer.json (byte-level BPE:
token -> id and the merges in rank order) and the model's LICENSE as OUT_DIR/LICENSE-arbiter.

Every matrix that multiplies activations (the seven projections of each layer, and the
token embedding, which is also the output layer) is stored as 8-bit integers per row
with one float32 scale per row, as in the character model:
    scale = max |row| / 127  (1 for a row of zeros),  q = round(w / scale)
rounding halves away from zero. The RMS norm weights stay float32.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
from pathlib import Path

import numpy as np
from safetensors import safe_open

MAGIC = b"BPARB\x00\x00\x01"
ALIGN = 64


def quantize_rows(w: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    w = w.astype(np.float32)
    scale = (np.abs(w).max(axis=1) / np.float32(127)).astype(np.float32)
    scale[scale == 0] = 1
    x = w / scale[:, None]
    q = np.sign(x) * np.floor(np.abs(x) + np.float32(0.5))
    return np.clip(q, -127, 127).astype(np.int8), scale


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model_dir", type=Path)
    ap.add_argument("out_dir", type=Path)
    args = ap.parse_args()
    cfg = json.loads((args.model_dir / "config.json").read_text())
    if cfg["model_type"] != "qwen3" or not cfg["tie_word_embeddings"]:
        raise SystemExit("only Qwen3 models with a tied output layer are supported")
    files = sorted(args.model_dir.glob("*.safetensors"))
    handles = [safe_open(f, "pt") for f in files]

    def get(name: str) -> np.ndarray:
        for h in handles:
            if name in h.keys():
                return h.get_tensor(name).float().numpy()
        raise KeyError(name)

    tensors: list[tuple[str, np.ndarray]] = []

    def add_q(name: str, w: np.ndarray) -> None:
        q, s = quantize_rows(w)
        tensors.extend([(name + ".q", q), (name + ".scale", s)])

    add_q("emb", get("model.embed_tokens.weight"))
    for i in range(cfg["num_hidden_layers"]):
        p = f"model.layers.{i}."
        tensors.append((f"{i}.attn_norm.w", get(p + "input_layernorm.weight")))
        for ours, theirs in (("q", "q_proj"), ("k", "k_proj"), ("v", "v_proj"), ("o", "o_proj")):
            add_q(f"{i}.{ours}", get(p + "self_attn." + theirs + ".weight"))
        tensors.append((f"{i}.q_norm.w", get(p + "self_attn.q_norm.weight")))
        tensors.append((f"{i}.k_norm.w", get(p + "self_attn.k_norm.weight")))
        tensors.append((f"{i}.mlp_norm.w", get(p + "post_attention_layernorm.weight")))
        for ours in ("gate", "up", "down"):
            add_q(f"{i}.{ours}", get(p + f"mlp.{ours}_proj.weight"))
    tensors.append(("norm.w", get("model.norm.weight")))

    index, blobs, offset = [], [], 0
    for name, arr in tensors:
        arr = np.ascontiguousarray(arr.astype(np.int8 if arr.dtype == np.int8 else np.float32))
        offset = (offset + ALIGN - 1) // ALIGN * ALIGN
        index.append({"name": name, "dtype": "i8" if arr.dtype == np.int8 else "f32",
                      "shape": list(arr.shape), "offset": offset})
        blobs.append((offset, arr.tobytes()))
        offset += arr.nbytes
    tok = json.loads((args.model_dir / "tokenizer.json").read_text(encoding="utf-8"))
    start = next(t["id"] for t in tok["added_tokens"] if t["content"] == "<|endoftext|>")
    header = json.dumps({
        "format": 1, "arch": "qwen3", "source": args.model_dir.name,
        "d_model": cfg["hidden_size"], "n_layers": cfg["num_hidden_layers"],
        "n_heads": cfg["num_attention_heads"], "n_kv_heads": cfg["num_key_value_heads"],
        "head_dim": cfg["head_dim"], "d_ff": cfg["intermediate_size"], "vocab": cfg["vocab_size"],
        "rms_eps": cfg["rms_norm_eps"], "rope_theta": cfg["rope_theta"], "start": start,
        "tensors": index}).encode("utf-8")
    data_start = (len(MAGIC) + 4 + len(header) + ALIGN - 1) // ALIGN * ALIGN
    args.out_dir.mkdir(parents=True, exist_ok=True)
    out = args.out_dir / "arbiter.bin"
    with open(out, "wb") as fh:
        fh.write(MAGIC + struct.pack("<I", len(header)) + header)
        for off, data in blobs:
            fh.seek(data_start + off)
            fh.write(data)
    m = tok["model"]
    merges = [x if isinstance(x, str) else " ".join(x) for x in m["merges"]]
    (args.out_dir / "arbiter-tokenizer.json").write_text(
        json.dumps({"vocab": m["vocab"], "merges": merges}, ensure_ascii=False), encoding="utf-8")
    shutil.copy(args.model_dir / "LICENSE", args.out_dir / "LICENSE-arbiter")
    print(f"{out}\t{out.stat().st_size / 1e6:.1f} MB\t{len(tensors)} tensors")


if __name__ == "__main__":
    main()

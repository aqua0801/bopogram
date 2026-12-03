"""Score the re-ranker's candidates with a large language model (evaluation only).

Usage (with the separate environment in ~/bopogram-data/tools/llm-judge; set
HF_HUB_OFFLINE=1 and USE_HUB_KERNELS=NO, or transformers fetches compute kernels from the
Hub at load time):
    HF_HUB_OFFLINE=1 USE_HUB_KERNELS=NO .venv/bin/python eval/tools/llm_judge.py MODEL_DIR OUT_JSONL DUMP_JSONL... \
        [--margin 4] [--top 5] [--context 300] [--bits 4]

Reads dump_rerank.py output. For each sentence whose best two candidates (by
n-gram + 0.5 x charlm, as the engine ranks them) are within MARGIN of each other,
writes {"id", "llm": [ln P(context + candidate) for the first TOP candidates]}.
The context is the same for every candidate of a sentence, so the totals compare
the candidates. Resumes when OUT_JSONL exists. Used only to measure how much an
arbiter called on unsure sentences could gain; nothing from it is shipped or trained on.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from bopogram.arbiter import context_window  # noqa: E402

WEIGHT = 0.5


def unsure(row: dict, top: int, margin: float) -> bool:
    hyps, lm = row["hyps"], row["charlm"]["std"]
    comb = sorted((hyps[i]["ngram"] + WEIGHT * lm[i] + hyps[i].get("extra", 0.0) for i in range(min(top, len(hyps)))), reverse=True)
    return len(comb) > 1 and comb[0] - comb[1] <= margin


@torch.no_grad()
def score(model, tok, texts: list[str]) -> list[float]:
    # A tokenizer that adds no start token (Qwen) would leave each text's first token unscored,
    # and that token differs between candidates when there is no context.
    texts = [getattr(tok, "start_text", "") + t for t in texts]
    enc = tok(texts, return_tensors="pt", padding=True, add_special_tokens=True).to(model.device)
    logits = model(**enc).logits[:, :-1]
    target = enc.input_ids[:, 1:]
    mask = enc.attention_mask[:, 1:].float()
    # One text at a time in float32: the whole batch's vocabulary-wide table filled the card,
    # and Windows then lends the card host memory.
    out = []
    for i in range(len(texts)):
        lp = -torch.nn.functional.cross_entropy(logits[i].float(), target[i], reduction="none")
        out.append(float((lp * mask[i]).sum()))
    del logits, enc
    torch.cuda.empty_cache()
    return out


@torch.no_grad()
def score_split(model, tok, context: str, texts: list[str]) -> list[float]:
    """As the engine scores (prototype/docs/arbiter-native.md): context and candidate tokenized
    separately, so the context's state can be cached; only the candidate's tokens are summed."""
    start = [tok.convert_tokens_to_ids(tok.start_text)] if getattr(tok, "start_text", "") else []
    c = start + tok(context, add_special_tokens=not start).input_ids
    seqs = [c + tok(t, add_special_tokens=False).input_ids for t in texts]
    width = max(map(len, seqs))
    ids = torch.tensor([q + [tok.pad_token_id] * (width - len(q)) for q in seqs], device=model.device)
    mask = torch.tensor([[1] * len(q) + [0] * (width - len(q)) for q in seqs], device=model.device)
    logits = model(input_ids=ids, attention_mask=mask).logits
    out = []
    for i, q in enumerate(seqs):
        lp = torch.log_softmax(logits[i, len(c) - 1: len(q) - 1].float(), -1)
        out.append(float(lp.gather(1, ids[i, len(c): len(q), None]).sum()))
    del logits
    torch.cuda.empty_cache()
    return out


def drop_from_page_cache(directory: Path) -> None:
    """Forget the weight files' cached pages: WSL keeps the page cache (15 GB here) as its own
    memory in Windows' eyes and does not hand it back."""
    for f in directory.iterdir():
        if f.is_file():
            fd = os.open(f, os.O_RDONLY)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)


def own_int8(model, group: int = 128) -> None:
    """Simulate the arbiter's own 8-bit format (prototype/docs/arbiter-native.md) on every linear
    layer: weights rounded per output row (scale = max|row| / 127), inputs per token in groups
    of GROUP values, each group with its own scale (Qwen's few huge activations would otherwise
    leave the rest of the vector with a handful of levels)."""
    def quant_input(_mod, args):
        x = args[0]
        g = x.reshape(*x.shape[:-1], x.shape[-1] // group, group)
        sx = g.abs().amax(-1, keepdim=True).clamp_min(1e-12) / 127
        return ((g / sx).round().clamp(-127, 127) * sx).reshape(x.shape),
    with torch.no_grad():
        for mod in model.modules():
            if isinstance(mod, torch.nn.Linear):
                w = mod.weight
                sc = w.abs().amax(1, keepdim=True).clamp_min(1e-12) / 127
                w.copy_((w / sc).round().clamp(-127, 127) * sc)
                mod.register_forward_pre_hook(quant_input)


def load(path: Path, bits: int):
    """The model (4 or 8 bit, bf16, or 0: float32 with the engine's own int8 rounding) on the GPU,
    and its tokenizer padding on the right."""
    tok = AutoTokenizer.from_pretrained(path)
    tok.padding_side = "right"
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    probe = tok("a", add_special_tokens=True).input_ids
    if tok.bos_token_id is None or probe[0] != tok.bos_token_id:
        tok.start_text = tok.bos_token or tok.eos_token
    quant = None
    if bits == 4:
        quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                   bnb_4bit_compute_dtype=torch.bfloat16)
    elif bits == 8:
        quant = BitsAndBytesConfig(load_in_8bit=True)
    model = AutoModelForCausalLM.from_pretrained(path, quantization_config=quant,
                                                 dtype=torch.float32 if bits == 0 else torch.bfloat16,
                                                 device_map="cuda:0")
    model.eval()
    if bits == 0:
        own_int8(model)
    return model, tok


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("dumps", nargs="+", type=Path)
    ap.add_argument("--margin", type=float, default=4.0)
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--context", type=int, default=300, help="characters of earlier text")
    ap.add_argument("--split", action="store_true",
                    help="score only the candidate, tokenized apart from the context (as the engine does)")
    ap.add_argument("--bits", type=int, default=4, choices=[0, 4, 8, 16],
                    help="0: float32 with the engine's own int8 rounding")
    args = ap.parse_args()

    model, tok = load(args.model, args.bits)
    drop_from_page_cache(args.model)

    done = set()
    if args.out.exists():
        done = {json.loads(line)["id"] for line in open(args.out, encoding="utf-8")}
    n = 0
    with open(args.out, "a", encoding="utf-8") as out:
        for path in args.dumps:
            for line in open(path, encoding="utf-8"):
                row = json.loads(line)
                if row["id"] in done or not unsure(row, args.top, args.margin):
                    continue
                ctx = row.get("context") or ""
                # --split mirrors the engine, which reads the context through context_window()
                ctx = context_window(ctx) if args.split else ctx[-args.context:]
                cands = [h["text"] for h in row["hyps"][: args.top]]
                vals = score_split(model, tok, ctx, cands) if args.split else score(model, tok, [ctx + t for t in cands])
                out.write(json.dumps({"id": row["id"], "llm": [round(v, 4) for v in vals]},
                                     ensure_ascii=False) + "\n")
                n += 1
                if n % 200 == 0:
                    out.flush()
                    print(n, flush=True)
    print("done", n)


if __name__ == "__main__":
    main()

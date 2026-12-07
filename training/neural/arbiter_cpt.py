"""Continue pre-training the arbiter's language model (Qwen3-0.6B-Base) on our Taiwan text.

Usage (in the llm-judge environment, from training/):
    HF_HUB_OFFLINE=1 ~/bopogram-data/tools/llm-judge/.venv/bin/python neural/arbiter_cpt.py \
        MODEL_DIR SHARD_DIR RUN_DIR [--tokens 100e6] [--seq 512] [--batch 8] [--accum 4] [--lr 2e-5] \
        [--save-every 500] [--val-chunks 200]

SHARD_DIR holds part-*.txt.gz, one sentence per line (pipeline output, decontaminated
against every evaluation set). Consecutive sentences are joined with "，" or "。" (the
corpus dropped the punctuation; typed text has it) or nothing, and packed into
sequences of SEQ tokens, each starting with the tokenizer's start-of-text token as the
arbiter scores (prototype/docs/arbiter-native.md). The first VAL_CHUNKS sequences are
held out for a validation loss (training starts after them).

Low learning rate, cosine decay: the point is to move the model toward Taiwan usage
without losing what it knows. Float32 weights, bfloat16 autocast, 8-bit AdamW,
gradient checkpointing (fits a 12 GB card).

RUN_DIR: stepN/ (a Hugging Face model directory, bfloat16, every SAVE_EVERY steps),
state.pt (weights, optimizer, step, sequences consumed; for resuming; written
atomically), log.tsv. Run again with the same arguments to resume.
"""

from __future__ import annotations

import argparse
import gzip
import math
import os
import random
import time
from pathlib import Path

import bitsandbytes as bnb
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

START = "<|endoftext|>"


def sequences(tok, shards: list[Path], seq: int, seed: int):
    """Packed token sequences, in a fixed order (resumable by skipping)."""
    rng = random.Random(seed)
    start = tok.convert_tokens_to_ids(START)
    buf: list[int] = []
    for shard in shards:
        text: list[str] = []
        with gzip.open(shard, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                text.append(line + rng.choices(["，", "。", ""], [0.6, 0.3, 0.1])[0])
                if len(text) >= 64:
                    buf += tok("".join(text), add_special_tokens=False).input_ids
                    text = []
                    while len(buf) >= seq - 1:
                        yield [start] + buf[:seq - 1]
                        buf = buf[seq - 1:]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model", type=Path)
    ap.add_argument("shards", type=Path)
    ap.add_argument("run", type=Path)
    ap.add_argument("--tokens", type=float, default=100e6)
    ap.add_argument("--seq", type=int, default=512)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--accum", type=int, default=4)
    ap.add_argument("--lr", type=float, default=2e-5)
    ap.add_argument("--warmup", type=int, default=100)
    ap.add_argument("--save-every", type=int, default=500)
    ap.add_argument("--val-chunks", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    args.run.mkdir(parents=True, exist_ok=True)
    torch.manual_seed(args.seed)

    tok = AutoTokenizer.from_pretrained(args.model)
    shards = sorted(args.shards.glob("part-*.txt.gz"))
    it = sequences(tok, shards, args.seq, args.seed)
    val = torch.tensor([next(it) for _ in range(args.val_chunks)])
    per_step = args.batch * args.accum * args.seq
    total = int(args.tokens // per_step)

    model = AutoModelForCausalLM.from_pretrained(args.model, dtype=torch.float32).cuda()
    model.gradient_checkpointing_enable()
    model.config.use_cache = False
    opt = bnb.optim.AdamW8bit(model.parameters(), lr=args.lr, betas=(0.9, 0.95), weight_decay=0.0)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, (s + 1) / args.warmup) *
                                              (0.1 + 0.9 * 0.5 * (1 + math.cos(math.pi * min(s, total) / total))))
    step, consumed = 0, 0
    state_path = args.run / "state.pt"
    if state_path.exists():
        st = torch.load(state_path, map_location="cuda", weights_only=False)
        model.load_state_dict(st["model"]); opt.load_state_dict(st["opt"]); sched.load_state_dict(st["sched"])
        step, consumed = st["step"], st["consumed"]
        print(f"resumed at step {step}", flush=True)

    @torch.no_grad()
    def validate() -> float:
        model.eval()
        tot = 0.0
        for i in range(0, len(val), args.batch):
            x = val[i:i + args.batch].cuda()
            with torch.autocast("cuda", dtype=torch.bfloat16):
                tot += float(model(input_ids=x, labels=x).loss) * len(x)
        model.train()
        return tot / len(val)

    log = open(args.run / "log.tsv", "a")
    if step == 0:
        v = validate()
        print(f"step 0 val {v:.4f}", flush=True)
        log.write(f"0\tval\t{v:.4f}\n"); log.flush()
    for _ in range(consumed):  # what earlier runs consumed
        next(it)
    model.train()
    t0, run_loss = time.time(), 0.0
    while step < total:
        for _ in range(args.accum):
            x = torch.tensor([next(it) for _ in range(args.batch)]).cuda()
            consumed += args.batch
            with torch.autocast("cuda", dtype=torch.bfloat16):
                loss = model(input_ids=x, labels=x).loss / args.accum
            loss.backward()
            run_loss += float(loss)
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step(); sched.step(); opt.zero_grad(set_to_none=True)
        step += 1
        if step % 20 == 0:
            dt = time.time() - t0
            print(f"step {step}/{total}\tloss {run_loss / 20:.4f}\tlr {sched.get_last_lr()[0]:.2e}\t"
                  f"{20 * per_step / dt:.0f} tok/s", flush=True)
            log.write(f"{step}\ttrain\t{run_loss / 20:.4f}\n"); log.flush()
            t0, run_loss = time.time(), 0.0
        if step % args.save_every == 0 or step == total:
            v = validate()
            print(f"step {step} val {v:.4f}", flush=True)
            log.write(f"{step}\tval\t{v:.4f}\n"); log.flush()
            out = args.run / f"step{step}"
            model.save_pretrained(out, state_dict={k: v.to(torch.bfloat16) for k, v in model.state_dict().items()})
            tok.save_pretrained(out)
            tmp = args.run / "state.tmp"
            torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                        "step": step, "consumed": consumed}, tmp)
            os.replace(tmp, state_path)
            t0 = time.time()


if __name__ == "__main__":
    main()

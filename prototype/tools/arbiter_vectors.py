"""Test vectors for another implementation of the arbiter in the engine's own format
(prototype/docs/arbiter-native.md).

Usage (WSL):
    uv run python tools/arbiter_vectors.py MODEL_DIR OUT_JSONL TESTSET... [--limit 60]

MODEL_DIR holds arbiter.bin and arbiter-tokenizer.json. Output lines:

  {"kind": "tokens", "text", "pieces", "ids"}       tokenizer cases (pre-tokenizer pieces too)
  {"kind": "window", "text_len", "start"}            context_window(): where the kept part starts
  {"kind": "call", "context", "window", "texts", "seqs", "first", "logp"}
      one arbiter call made from a test sentence (with a few variants of it); `logp` is
      computed from scratch for every sequence (no prefix cache). The first call also has
      "trace": x after the embedding and after each layer for the first 8 positions of its
      first sequence, rounded to 6 digits.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bopogram.arbiter import Arbiter, context_window, pretokenize  # noqa: E402

TOKEN_CASES = [
    "我再看看好了", "我在家等你，你呢？", "Hello world  ok\n\n  x", "I'm 3.14 好的!!  ", "It'S\tA  test\r\n\r\n",
    "abc，我們。。」「x", " ", "  \n a", "ＡＢＣ１２３", "😀表情符號", "é", "a\x1cb", "100%的人", "...?! ",
    "\t\tfoo", "臺灣　全形空白", "ㄅㄆㄇ注音", "COVID-19疫苗", "她說：「好。」", "a  b   c",
]


def variants(text: str, rng: random.Random) -> list[str]:
    out = [text]
    if len(text) > 2:
        i = rng.randrange(len(text) - 1)
        out.append(text[:i] + text[i + 1] + text[i] + text[i + 2:])
        out.append(text[:i] + text[i + 1:])
    out.append(text + "。")
    out.append(text[: max(1, len(text) // 2)])
    return list(dict.fromkeys(out))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model_dir", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("testsets", nargs="+", type=Path)
    ap.add_argument("--limit", type=int, default=60, help="calls per test set")
    args = ap.parse_args()
    arb = Arbiter(args.model_dir / "arbiter.bin")
    rng = random.Random(0)
    n = 0
    with open(args.out, "w", encoding="utf-8") as out:
        for text in TOKEN_CASES:
            out.write(json.dumps({"kind": "tokens", "text": text, "pieces": pretokenize(text),
                                  "ids": arb.tok.encode(text)}, ensure_ascii=False) + "\n")
        for length in (0, 1, 299, 300, 301, 449, 450, 451, 600, 1000):
            start = length - len(context_window("x" * length))
            out.write(json.dumps({"kind": "window", "text_len": length, "start": start}) + "\n")
        for ts in args.testsets:
            with open(ts, encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE))[: args.limit]
            for row in rows:
                context = row.get("context") or ""
                texts = variants(row["text"], rng)
                seqs, first = arb.sequences(context, texts)
                logp = []
                for s in seqs:
                    arb._cache.clear()
                    logp.append(arb.logp(s, first))
                rec = {"kind": "call", "context": context, "window": context_window(context), "texts": texts,
                       "seqs": seqs, "first": first, "logp": logp}
                if n == 0:
                    arb._cache.clear()
                    arb.trace = []
                    arb.logp(seqs[0][:8], 0)
                    rec["trace"] = [np.round(x.astype(np.float64), 6).tolist() for x in arb.trace]
                    arb.trace = None
                out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                n += 1
    print(f"{n} calls written to {args.out}")


if __name__ == "__main__":
    main()

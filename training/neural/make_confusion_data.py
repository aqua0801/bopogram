"""Pick the re-ranking examples that turn on characters the engine confuses
often (prototype/docs/charlm-rerank-training.md, 4th run).

Usage (from training/):
    uv run python neural/make_confusion_data.py DATA_DIR OUT_DIR [--pairs 100] [--min-count 50]

DATA_DIR holds make_rerank_data.py's shards. A confusion pair is two characters
{a, b} where a candidate differs from the right sentence by having b where the
right sentence has a (same length, position by position). Pairs are ranked by
how often the n-gram decoder's first result is wrong because of them, over the
whole of DATA_DIR. Left out, because they are not errors the model can or
should learn:
  * third-person pronouns (他她它牠祂妳你): often unknowable from the sentence;
  * 的/地/得: the engine's formal-style rule handles them;
  * pairs where both forms are standard (bopogram.evaluate VARIANT_CHARS, and
    the characters that differ inside VARIANT_WORDS).

Writes OUT_DIR/pairs.tsv (pair, n-gram-wrong count, count among candidates) and
OUT_DIR/shard-NNNN.jsonl: every example where a close rival differs from the
right sentence in one of the chosen pairs, unchanged. A close rival is a
candidate the n-gram ranks above the right one, or the one right after it
(so examples the n-gram gets right count too). The selection does not look at the development or test set.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from bopogram.evaluate import VARIANT_CHARS, VARIANT_WORDS  # noqa: E402

PRONOUNS = set("他她它牠祂妳你")
DE = set("的地得")
PER_SHARD = 20_000


def excluded_pairs() -> set[frozenset]:
    out = {p for p in VARIANT_CHARS if len(p) == 2}
    for words in VARIANT_WORDS:
        a, b = sorted(words)
        if len(a) == len(b):
            out |= {frozenset((x, y)) for x, y in zip(a, b) if x != y}
    return out


def diff_pairs(gold: str, text: str) -> set[frozenset]:
    if len(gold) != len(text) or gold == text:
        return set()
    out = set()
    for a, b in zip(gold, text):
        if a != b and not (a in PRONOUNS and b in PRONOUNS) and not (a in DE and b in DE):
            out.add(frozenset((a, b)))
    return out


def examples(data_dir: Path):
    for path in sorted(data_dir.glob("shard-*.jsonl")):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                yield line, json.loads(line)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("data_dir", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--pairs", type=int, default=100, help="how many pairs to keep")
    ap.add_argument("--min-count", type=int, default=50, help="n-gram-wrong count a pair needs")
    args = ap.parse_args()

    skip = excluded_pairs()
    wrong, seen = Counter(), Counter()
    for _, ex in examples(args.data_dir):
        found = set()
        for k, h in enumerate(ex["hyps"]):
            for p in diff_pairs(ex["gold"], h["text"]) - skip:
                if k == 0:
                    wrong[p] += 1
                found.add(p)
        seen.update(found)
    chosen = [p for p, n in wrong.most_common() if n >= args.min_count][: args.pairs]
    keep = set(chosen)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    with open(args.out_dir / "pairs.tsv", "w", encoding="utf-8") as fh:
        fh.write("pair\tngram_wrong\tamong_candidates\n")
        for p in chosen:
            fh.write(f"{''.join(sorted(p))}\t{wrong[p]}\t{seen[p]}\n")

    shard, n, out = 0, 0, None
    for line, ex in examples(args.data_dir):
        rivals = [h for k, h in enumerate(ex["hyps"]) if k < ex["label"] or k == ex["label"] + 1]
        if not any(diff_pairs(ex["gold"], h["text"]) & keep for h in rivals):
            continue
        if out is None or n % PER_SHARD == 0:
            if out is not None:
                out.close()
                os.replace(tmp, final)
                shard += 1
            final = args.out_dir / f"shard-{shard:04d}.jsonl"
            tmp = final.with_suffix(".tmp")
            out = open(tmp, "w", encoding="utf-8")
        out.write(line)
        n += 1
    if out is not None:
        out.close()
        os.replace(tmp, final)
    print(f"{len(chosen)} pairs; {n} examples; pairs.tsv and {shard + 1 if n else 0} shards in {args.out_dir}")


if __name__ == "__main__":
    main()

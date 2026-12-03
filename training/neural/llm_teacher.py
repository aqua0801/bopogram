"""Add a large language model's scores to re-ranking examples, as a teacher for the
character model (prototype/docs/llm-arbiter.md).

Usage (with the evaluation-only environment in ~/bopogram-data/tools/llm-judge):
    HF_HUB_OFFLINE=1 USE_HUB_KERNELS=NO .venv/bin/python training/neural/llm_teacher.py MODEL_DIR DATA_DIR OUT_DIR \
        [--margin 3] [--context 120] [--rows 4]

DATA_DIR holds make_rerank_data.py shards. Every example whose n-gram first and
second are within MARGIN of each other (the unsure ones, where an arbiter would be
called) is written to OUT_DIR's shard of the same name with "teacher": ln P(context
+ candidate) for each of its candidates; the others are left out. Resumes: shards
already complete are skipped and a partial one continues after its last line.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "eval" / "tools"))
from llm_judge import drop_from_page_cache, load, score  # noqa: E402


def unsure(ex: dict, margin: float) -> bool:
    h = ex["hyps"]
    return len(h) > 1 and h[0]["ngram"] - h[1]["ngram"] <= margin


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("model", type=Path)
    ap.add_argument("data_dir", type=Path)
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--margin", type=float, default=3.0)
    ap.add_argument("--context", type=int, default=120, help="characters of earlier text the teacher reads")
    ap.add_argument("--rows", type=int, default=4, help="examples per forward pass")
    ap.add_argument("--bits", type=int, default=4, choices=[4, 8, 16])
    args = ap.parse_args()
    model, tok = load(args.model, args.bits)
    drop_from_page_cache(args.model)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    for shard in sorted(args.data_dir.glob("shard-*.jsonl")):
        out_path, done_path = args.out_dir / shard.name, args.out_dir / (shard.name + ".done")
        if done_path.exists():
            continue
        rows = [ex for ex in map(json.loads, open(shard, encoding="utf-8")) if unsure(ex, args.margin)]
        have = sum(1 for _ in open(out_path, encoding="utf-8")) if out_path.exists() else 0
        with open(out_path, "a", encoding="utf-8") as out:
            for k in range(have, len(rows), args.rows):
                part = rows[k: k + args.rows]
                texts = [ex["context"][-args.context:] + h["text"] for ex in part for h in ex["hyps"]]
                scores, i = score(model, tok, texts), 0
                for ex in part:
                    m = len(ex["hyps"])
                    ex["teacher"] = [round(v, 4) for v in scores[i: i + m]]
                    i += m
                    out.write(json.dumps(ex, ensure_ascii=False) + "\n")
                out.flush()
        done_path.touch()
        total += len(rows) - have
        print(f"{shard.name}: {len(rows)} examples", flush=True)
    print("done", total)


if __name__ == "__main__":
    main()

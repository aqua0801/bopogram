"""Build a development set of sentences typed in context: whole blog and forum pages.

Usage (from prototype/, so the engine package is importable):
    uv run python ../eval/tools/make_context_set.py OUT_TSV [--docs 300] [--per-doc 30] [--seed 1]

The other evaluation sets are single sentences without any preceding text, so
they cannot show whether the text before the cursor (or earlier in the
session) helps. This set takes whole pages and lists their clauses in order;
each row's `context` is the page text before it, as the text before the cursor
would be when typing the page from the start.

Source: ~/bopogram-data/clean_conv/fineweb2_conv/part-fineweb-000_00008 (blogs
and forums). The n-gram models were trained on FineWeb2 files *_00000 and
*_00001 only. The character model's re-ranking fine-tuning sampled text from
files 5-8, so a page is left out when any of that text (a gold buffer or its
context, 8 characters or more) occurs in it. Pages with China-usage markers,
or with text from the dev or test sets, are left out too.

Rows: one per clause of 2-20 Chinese characters between punctuation marks (not
cut by digits or Latin letters), at most --per-doc per page. Pages need at least
8 such clauses and at least 3 written in the first or second person (我, 你, 妳),
so that the set is personal writing rather than reposted news. Spam pages of
random characters are dropped: at least 30% of a page's clause characters must
fall in words of two or more characters (dictionary segmentation; real pages
score 0.34 or more, spam 0.21 or less). Clauses found
in 5 or more pages (site boilerplate such as 部落格全站分類) are not rows.
Ids are D<page>-<clause>, so the rows of a page can be grouped and replayed in
order. The page id is in the note. The output is for tuning only (like the dev
set) and stays out of git: the text belongs to the pages' authors.

Training mode (--train SOURCE ...): the same rows from other files (5-7), for
teaching the character model to use the text before the cursor
(make_rerank_data.py --tsv). The re-ranking text is not excluded then, but every
page containing text of this development set, the context test set, the dev or
the test set is. Ids are P<page>-<clause>; --context-chars keeps only the end of
each context. Pages are streamed in file order (no shuffling, no boilerplate
count, which need every page in memory); --docs stops after that many pages.
"""

from __future__ import annotations

import argparse
import csv
import glob
import gzip
import json
import random
import re
import sys
from pathlib import Path

DATA = Path.home() / "bopogram-data"
ROOT = Path(__file__).resolve().parents[2]
SOURCE = DATA / "clean_conv/fineweb2_conv/part-fineweb-000_00008.jsonl.gz"
SEEN = ["rerank_conv", "rerank_conv_big", "rerank_confusion", "rerank_conv_val"]
KEY = 8
_RE_HAN = re.compile(r"[一-鿿]+")
_RE_WORD = re.compile(r"[0-9A-Za-z０-９Ａ-Ｚａ-ｚ]")
PERSONAL = set("我你妳")
BOILERPLATE = 5
MIN_WORDY = 0.3


def clauses(s: str):
    """(start, clause) for each run of Chinese characters bounded by punctuation or the line ends."""
    for m in _RE_HAN.finditer(s):
        a, b = m.start(), m.end()
        if (a and _RE_WORD.match(s[a - 1])) or (b < len(s) and _RE_WORD.match(s[b])):
            continue
        yield a, m.group(0)


def seen_text() -> dict[str, set[str]]:
    """First KEY characters -> strings (>= KEY characters) the character model trained on."""
    index: dict[str, set[str]] = {}

    def add(s: str) -> None:
        for run in re.split(r"[^一-鿿]+", s):
            if len(run) >= KEY:
                index.setdefault(run[:KEY], set()).add(run)

    for name in SEEN:
        for f in sorted(glob.glob(str(DATA / "neural" / name / "*.jsonl"))):
            for line in open(f, encoding="utf-8"):
                x = json.loads(line)
                add(x["gold"])
                add(x.get("context") or "")
    return index


def contains_any(text: str, index: dict[str, set[str]]) -> bool:
    for k in range(len(text) - KEY + 1):
        for s in index.get(text[k:k + KEY], ()):
            if text.startswith(s, k):
                return True
    return False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--docs", type=int, default=300)
    ap.add_argument("--per-doc", type=int, default=30)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--train", nargs="+", type=Path, help="training mode: these page files")
    ap.add_argument("--context-chars", type=int, default=0, help="keep the last N characters of a context (0: all)")
    args = ap.parse_args()

    from bopogram.context import segment
    from bopogram.engine import Engine
    engine = Engine(use_user_model=False)
    lexicon = engine.lexicon

    def wordy(cs: list[str]) -> float:
        words = [w for c in cs for w in segment(c, lexicon, engine.lm)]
        return sum(len(w) for w in words if len(w) > 1) / max(1, sum(len(w) for w in words))

    def typable(clause: str) -> bool:
        return 2 <= len(clause) <= 20 and all(c in lexicon for c in clause)

    index = {} if args.train else seen_text()
    print(f"{sum(len(v) for v in index.values())} seen strings", file=sys.stderr)
    held = [ROOT / "eval/devset/moztw_dev.tsv", ROOT / "eval/testset/testset.tsv"]
    if args.train:
        held += [DATA / "eval_context/context_dev.tsv", ROOT / "eval/testset/context_testset.tsv"]
    for path in held:
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f, delimiter="\t"):
                t = row["text"]
                if len(t) >= KEY:
                    index.setdefault(t[:KEY], set()).add(t)
    frequent = set(json.loads((DATA / "corpus_conv/plan.json").read_text(encoding="utf-8"))["frequent"])

    def page_lines():
        for source in args.train or [SOURCE]:
            with gzip.open(source, "rt", encoding="utf-8") as f:
                yield from f

    def rows(sents, page: int, keep) -> list[str]:
        done, k, out = "", 0, []
        for s in sents:
            for a, piece in clauses(s):
                if k < args.per_doc and typable(piece) and keep(piece):
                    k += 1
                    ctx = (done + s[:a]).replace("\t", " ")
                    if args.context_chars:
                        ctx = ctx[-args.context_chars:]
                    rid = f"P{page:05d}-{k:02d}" if args.train else f"D{page:03d}-{k:02d}"
                    out.append(f"{rid}\tcontext\t{ctx}\t{piece}\t")
            done += s + "。"
        return out

    pages = []
    out = None
    if args.train:  # streamed: the pages of several files do not fit in memory
        out = open(args.out, "w", encoding="utf-8", newline="")
        out.write("id\tcategory\tcontext\ttext\tnote\n")
    n_pages = n_rows = 0
    for line in page_lines():
        d = json.loads(line)
        if d.get("cn_density", 0) > 0 or d.get("cn_weak", 0) > 0:
            continue
        sents = [s for s in d["sents"] if s not in frequent]
        cs = [c for s in sents for _, c in clauses(s) if typable(c)]
        if len(cs) < 8 or sum(any(ch in PERSONAL for ch in c) for c in cs) < 3:
            continue
        if any(contains_any(s, index) for s in sents) or wordy(cs) < MIN_WORDY:
            continue
        if out is not None:
            n_pages += 1
            for r in rows(sents, n_pages, lambda piece: True):
                out.write(r + d["id"] + "\n")
                n_rows += 1
            if n_pages >= args.docs:
                break
            continue
        pages.append((d["id"], sents))
    if out is not None:
        out.close()
        print(f"{n_rows} rows from {n_pages} pages -> {args.out}", file=sys.stderr)
        return
    print(f"{len(pages)} usable pages", file=sys.stderr)
    seen_in: dict[str, int] = {}
    for _, sents in pages:
        for c in {c for s in sents for _, c in clauses(s)}:
            seen_in[c] = seen_in.get(c, 0) + 1

    random.Random(args.seed).shuffle(pages)
    with open(args.out, "w", encoding="utf-8", newline="") as out:
        out.write("id\tcategory\tcontext\ttext\tnote\n")
        for p, (page_id, sents) in enumerate(pages[: args.docs], 1):
            for r in rows(sents, p, lambda piece: seen_in.get(piece, 0) < BOILERPLATE):
                out.write(r + page_id + "\n")
                n_rows += 1
    print(f"{n_rows} rows from {min(args.docs, len(pages))} pages -> {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()

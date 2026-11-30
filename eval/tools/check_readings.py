"""Flag doubtful readings in a generated bopomofo file (g2p.py output).

Usage (from prototype/, so the engine package is importable):
    uv run python ../eval/tools/check_readings.py TESTSET_TSV READINGS_TSV PRIOR_TSV OUT_TSV [--threshold 0.05]

The sentence is segmented as g2p.py does it. A character is flagged when
  * default    it stands alone, has several readings, and char_defaults.tsv has
               no entry for it, so g2p.py fell back to the dictionary order; or
  * rare       its reading is rare for the character (P(reading | character) in
               PRIOR_TSV, the engine's reading_prior.tsv, below --threshold) and
               is not just the other tone of a common reading (輕聲／本調).
               Inside a multi-character word this is often right (會計), so the
               column `in_word` tells the two apart.
A reading fixed by reading_fixes.tsv is not flagged: it was reviewed.

Output: id, text, position, char, reading, reasons, token, in_word, p, and the
character's most likely reading. One line per flagged character.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from bopogram.context import segment
from bopogram.engine import Engine

HERE = Path(__file__).resolve().parent
TONES = "ˊˇˋ˙"


def bare(s: str) -> str:
    return "".join(c for c in s if c not in TONES)


def read_table(path: Path) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            out.setdefault(parts[0], {})[parts[1]] = float(parts[2])
    return out


def load_defaults() -> set[str]:
    out = set()
    for line in (HERE / "char_defaults.tsv").read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and len(parts[0]) == 1 and not line.startswith("#"):
            out.add(parts[0])
    return out


def fixed_spans(text: str, rid: str) -> set[int]:
    out: set[int] = set()
    path = HERE / "reading_fixes.tsv"
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        fid, _, rest = line.partition("\t")
        sub = rest.partition("=")[0]
        if fid in ("*", rid) and sub:
            at = text.find(sub)
            while at != -1:
                out.update(range(at, at + len(sub)))
                at = text.find(sub, at + 1)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("testset")
    ap.add_argument("readings")
    ap.add_argument("prior", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--threshold", type=float, default=0.05)
    args = ap.parse_args()

    engine = Engine(use_user_model=False)
    lex = engine.lexicon
    prior = read_table(args.prior)
    defaults = load_defaults()
    with open(args.readings, encoding="utf-8") as fh:
        readings = {r["id"]: r["bopomofo"].split() for r in csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)}

    flagged, sentences = 0, set()
    with open(args.testset, encoding="utf-8", newline="") as fh, open(args.out, "w", encoding="utf-8") as out:
        out.write("id\ttext\tpos\tchar\treading\treasons\ttoken\tin_word\tp\tlikely\n")
        for row in csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE):
            text, syls = row["text"], readings.get(row["id"])
            if not syls or len(syls) != len(text):
                continue
            reviewed = fixed_spans(text, row["id"])
            at = 0
            for word in segment(text, lex, engine.lm):
                for k, ch in enumerate(word):
                    i = at + k
                    if i in reviewed:
                        continue
                    syl, seen = syls[i], prior.get(ch, {})
                    reasons = []
                    if len(word) == 1 and ch not in defaults and len({s for s, _ in lex.readings(ch)}) > 1:
                        reasons.append("default")
                    p = seen.get(syl, 0.0)
                    if seen and p < args.threshold:
                        common = {bare(s) for s, q in seen.items() if q >= args.threshold}
                        if bare(syl) not in common:
                            reasons.append("rare")
                    if reasons:
                        likely = max(seen, key=seen.get) if seen else ""
                        out.write(f"{row['id']}\t{text}\t{i}\t{ch}\t{syl}\t{','.join(reasons)}\t{word}\t"
                                  f"{int(len(word) > 1)}\t{p:.4f}\t{likely}\n")
                        flagged += 1
                        sentences.add(row["id"])
                at += len(word)
    print(f"{flagged} characters flagged in {len(sentences)} sentences -> {args.out}")


if __name__ == "__main__":
    main()

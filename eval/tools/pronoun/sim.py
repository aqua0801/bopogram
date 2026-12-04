"""Simulate the pronoun rule on the items whose re-ranked best has a pronoun twin.
usage: sim.py [T...]   (run in this folder; parts/ and llm_*.jsonl from make_parts.py / llm_judge.py)

current: the arbiter as shipped (margin/weight by context length) over the top 5.
rule T:  after that, if the pick has pronoun twins in the top 5 and the neutral form
         (他/你) is among them, a non-neutral twin wins only if its arbiter score beats the
         neutral one by at least T; otherwise the neutral form.
Scoring follows the pronoun policy (eval/annotations/pronoun_cues.tsv).
"""
import csv, json, sys
sys.path.insert(0, "/home/peko/bopogram/prototype")
from bopogram.evaluate import accept_variants, accept_neutral

NEU = str.maketrans({"她": "他", "它": "他", "牠": "他", "祂": "他", "妳": "你"})
W, TOP = 0.5, 5
SHORT, LONG, SHORT_CTX = (1.5, 0.25), (4.0, 1.0), 20
no_cue, cue = set(), set()
for f in ["/home/peko/bopogram/eval/annotations/pronoun_cues.tsv", "/home/peko/bopogram-data/eval_context/pronoun_cues.tsv"]:
    for r in csv.DictReader(open(f, encoding="utf-8"), delimiter="\t"):
        (no_cue if r["cue"] == "0" else cue).add(r["id"])
notes = {r["id"]: r.get("note") or "" for r in csv.DictReader(
    open("/home/peko/bopogram/eval/testset/testset.tsv", encoding="utf-8"), delimiter="\t", quoting=csv.QUOTE_NONE)}


def ok(rid, gold, text):
    g = accept_variants(gold, text)
    if rid in no_cue:
        g = accept_neutral(g, text)
    return g == text


def load(name):
    llm = {}
    for line in open(f"llm_{name}.jsonl", encoding="utf-8"):
        r = json.loads(line); llm[r["id"]] = r["llm"]
    out = []
    for line in open(f"parts/{name}_00.jsonl", encoding="utf-8"):
        r = json.loads(line)
        hy = r["hyps"][:TOP]; lm = r["charlm"]["std"]
        comb = [h["ngram"] + W * lm[j] + h.get("extra", 0.0) for j, h in enumerate(hy)]
        a = llm.get(r["id"])
        if a is None or len(a) < len(hy):
            continue
        out.append(dict(id=r["id"], ctx=len(r.get("context") or ""), texts=[h["text"] for h in hy], comb=comb, llm=a,
                        ok=[ok(r["id"], r["gold"], h["text"]) for h in hy], gold=r["gold"]))
    return out


def current(x):
    c = x["comb"]; o = sorted(range(len(c)), key=lambda j: -c[j])
    margin, weight = SHORT if x["ctx"] < SHORT_CTX else LONG
    if len(c) > 1 and c[o[0]] - c[o[1]] <= margin:
        s = [v + weight * y for v, y in zip(c, x["llm"])]
        return max(range(len(s)), key=lambda j: (s[j], -j))
    return o[0]


def rule(x, t):
    q = current(x)
    key = x["texts"][q].translate(NEU)
    group = [j for j, s in enumerate(x["texts"]) if s.translate(NEU) == key]
    neutral = [j for j in group if x["texts"][j] == key]
    if len(group) < 2 or not neutral:
        return q
    n = neutral[0]
    others = [j for j in group if j != n]
    g = max(others, key=lambda j: x["llm"][j])
    return g if x["llm"][g] - x["llm"][n] >= t else n


def report(name, recs, pick):
    good = sum(x["ok"][pick(x)] for x in recs)
    base = sum(x["ok"][current(x)] for x in recs)
    fix = sum(x["ok"][pick(x)] and not x["ok"][current(x)] for x in recs)
    brk = sum(x["ok"][current(x)] and not x["ok"][pick(x)] for x in recs)
    # pronoun behaviour: no-cue items that end up non-neutral; cue items whose answer is non-neutral, got right
    nc = [x for x in recs if x["id"] in no_cue or x["gold"] == x["gold"].translate(NEU)]
    fp = sum(x["texts"][pick(x)] != x["texts"][pick(x)].translate(NEU) and not x["ok"][pick(x)] for x in nc)
    cu = [x for x in recs if x["id"] in cue and x["gold"] != x["gold"].translate(NEU)]
    hit = sum(x["ok"][pick(x)] for x in cu)
    return f"{name:<6}{len(recs):>5}  right {base:>4} -> {good:>4} (+{fix}/-{brk})  wrong non-neutral {fp:>3}/{len(nc):<4} cue right {hit:>3}/{len(cu)}"


sets = {s: load(s) for s in ["dev", "ctxc", "tst", "xtsc", "per"]}
ts = [float(a) for a in sys.argv[1:]] or [0, 0.5, 1, 1.5, 2, 3, 4, 5, 6, 8]
print("current (shipped arbiter)")
for s, recs in sets.items():
    print("  " + report(s, recs, current))
for t in ts:
    print(f"rule T={t}")
    for s, recs in sets.items():
        print("  " + report(s, recs, lambda x: rule(x, t)))
traps = [x for x in sets["tst"] if "陷阱" in notes.get(x["id"], "") or x["id"] in {f"R0{i}" for i in range(62, 80)}]
print("test set R062-R079 in these items:", len(traps))
for t in [None] + ts:
    pick = current if t is None else (lambda x, t=t: rule(x, t))
    print(f"  {'current' if t is None else 'T=' + str(t):<8}",
          " ".join(f"{x['id']}:{'o' if x['ok'][pick(x)] else 'x'}" for x in sorted(traps, key=lambda x: x["id"])))

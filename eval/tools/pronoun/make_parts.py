"""Keep the dumped re-ranking items whose re-ranked best has a pronoun twin in the top 5
(same text once 她/它/牠/祂 -> 他 and 妳 -> 你). usage: make_parts.py OUT_DIR SET=GLOB..."""
import glob, json, sys
NEU = str.maketrans({"她": "他", "它": "他", "牠": "他", "祂": "他", "妳": "你"})
W, TOP = 0.5, 5
out = sys.argv[1]
for spec in sys.argv[2:]:
    name, pat = spec.split("=", 1); n = k = 0
    with open(f"{out}/{name}_00.jsonl", "w", encoding="utf-8") as o:
        for f in sorted(glob.glob(pat)):
            for line in open(f, encoding="utf-8"):
                r = json.loads(line); n += 1
                hy = r["hyps"][:TOP]; lm = r["charlm"]["std"]
                comb = [h["ngram"] + W * lm[j] + h.get("extra", 0.0) for j, h in enumerate(hy)]
                b = max(range(len(hy)), key=lambda j: comb[j])
                key = hy[b]["text"].translate(NEU)
                if sum(h["text"].translate(NEU) == key for h in hy) >= 2:
                    o.write(line); k += 1
    print(name, n, "items,", k, "with a pronoun twin")

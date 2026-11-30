"""Estimate how many generated readings are wrong, from a random sample checked by hand.

Usage (from prototype/, so the engine package is importable):
    uv run python ../eval/tools/audit_readings.py sample DB [--dev 150] [--conv 75] [--corpus 75] [--seed 1]
    uv run python ../eval/tools/audit_readings.py serve DB [--port 8765]
    uv run python ../eval/tools/audit_readings.py report DB [--fixes OUT_TSV]

Strata (each estimated on its own):
    dev      eval/devset with eval/readings/moztw_dev_bopomofo.tsv (g2p.py)
    conv     ~/bopogram-data/neural/data_conv: the conversational sentences the
             re-ranking fine-tuning data was decoded from (readings.py)
    corpus   ~/bopogram-data/neural/data: the corpus the reading prior is
             counted from (readings.py)

`sample` draws sentences at random and keeps those with at least one
polyphonic character (one with more than one distinct reading in the
dictionary); the share of drawn sentences that had one is stored, so the
report can scale the estimate back to all sentences. Sentences shorter than 4
characters or longer than 40 are not drawn.

`serve` opens a review page at http://127.0.0.1:PORT/ (this machine only; the
page loads nothing from elsewhere). Every character shows its reading; the
polyphonic ones are marked: strongly when the given reading is not the
character's usual one (reading_prior.tsv below USUAL), faintly otherwise. Click a marked character whose reading is wrong
and pick the right one. Enter: this sentence is checked, next. Decisions are
saved in DB at once; stop and continue any time.

`report` prints, per stratum: sentences checked, how many had a wrong reading,
the share with a 95% Wilson interval (a correction that only swaps the
neutral tone for a tone, or back, is listed but not counted) (among sentences with a polyphonic
character, and scaled to all sentences), and the wrong (character, reading)
pairs. --fixes writes the corrections as id, text, position, char, was, right.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sqlite3
import sys
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = Path.home() / "bopogram-data" / "neural"
MIN_LEN, MAX_LEN = 4, 40
USUAL = 0.9
# make_data.py keeps one position for a run of digits or Latin letters, and
# for punctuation or a character without a reading; the text itself is gone.
SHOWN = {"<n>": "＃", "<e>": "Ａ", "<p>": "・", "<x>": "？"}


SCHEMA = """
CREATE TABLE IF NOT EXISTS item (
    n INTEGER PRIMARY KEY, stratum TEXT, ref TEXT, text TEXT, syls TEXT, options TEXT,
    status TEXT DEFAULT NULL, fixes TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS stratum (name TEXT PRIMARY KEY, drawn INTEGER, kept INTEGER);
"""


# -- sampling ---------------------------------------------------------------

def load_prior() -> dict[tuple[str, str], float]:
    out = {}
    path = Path.home() / "bopogram-data" / "models" / "reading_prior.tsv"
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            out[(parts[0], parts[1])] = float(parts[2])
    return out


def polyphone_options(lex, prior, text: str, syls: list[str]) -> dict[int, dict]:
    """Polyphonic positions: their readings, and whether the given one is the
    character's usual reading (P >= USUAL; shown faintly, still clickable)."""
    out = {}
    for i, (ch, s) in enumerate(zip(text, syls)):
        if not s:
            continue
        opts = list(dict.fromkeys(r[0] for r, _ in lex.readings(ch) if len(r) == 1))
        if s not in opts:
            opts.append(s)
        if len(opts) > 1:
            out[i] = {"opts": opts, "usual": prior.get((ch, s), 0.0) >= USUAL}
    return out


def draw_dev(rng, n):
    with open(ROOT / "eval/devset/moztw_dev.tsv", encoding="utf-8", newline="") as fh:
        rows = {r["id"]: r["text"] for r in csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)}
    with open(ROOT / "eval/readings/moztw_dev_bopomofo.tsv", encoding="utf-8", newline="") as fh:
        reads = {r["id"]: r["bopomofo"].split() for r in csv.DictReader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)}
    ids = [i for i in rows if i in reads and MIN_LEN <= len(rows[i]) <= MAX_LEN and len(reads[i]) == len(rows[i])]
    rng.shuffle(ids)
    for i in ids:
        yield i, rows[i], reads[i]


def draw_arrays(rng, data_dir: Path):
    """Random sentences from make_data.py arrays (all sources, uniform over sentences)."""
    import numpy as np

    vocab = json.loads((data_dir / "vocab.json").read_text(encoding="utf-8"))
    chars, sylls = vocab["chars"], vocab["syllables"]
    shards = []
    for offs in sorted(data_dir.glob("*/part-*.offs.npy")):
        stem = str(offs)[: -len(".offs.npy")]
        o = np.load(offs, mmap_mode="r")
        shards.append((stem, o, len(o) - 1))
    weights = [n for _, _, n in shards]
    loaded = {}
    while True:
        stem, offs, n = rng.choices(shards, weights=weights)[0]
        k = rng.randrange(n)
        a, b = int(offs[k]), int(offs[k + 1])
        if not MIN_LEN <= b - a <= MAX_LEN:
            yield None
            continue
        if stem not in loaded:
            loaded[stem] = (np.load(stem + ".chars.npy", mmap_mode="r"), np.load(stem + ".syls.npy", mmap_mode="r"))
        c, s = loaded[stem]
        text = "".join(chars[x] if len(chars[x]) == 1 else SHOWN.get(chars[x], "□") for x in c[a:b])
        syl = [sylls[x] if x > 0 else "" for x in s[a:b]]
        ref = f"{Path(stem).parent.name}/{Path(stem).name}#{k}"
        yield ref, text, syl


def cmd_sample(args) -> None:
    sys.path.insert(0, str(ROOT / "prototype"))
    from bopogram.engine import Engine

    lex = Engine(use_user_model=False).lexicon
    prior = load_prior()
    rng = random.Random(args.seed)
    db = sqlite3.connect(args.db)
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM item").fetchone()[0]:
        sys.exit(f"{args.db} already has a sample; use a new file")
    items = []
    plan = [("dev", args.dev, draw_dev(rng, args.dev)),
            ("conv", args.conv, draw_arrays(rng, DATA / "data_conv")),
            ("corpus", args.corpus, draw_arrays(rng, DATA / "data"))]
    for name, want, source in plan:
        drawn = kept = 0
        for got in source:
            if kept >= want:
                break
            if got is None:
                continue
            ref, text, syls = got
            if sum(1 for s in syls if s) < MIN_LEN:
                continue
            drawn += 1
            opts = polyphone_options(lex, prior, text, syls)
            if opts:
                kept += 1
                items.append((name, ref, text, " ".join(s or "-" for s in syls), json.dumps(opts, ensure_ascii=False)))
        db.execute("INSERT INTO stratum VALUES (?, ?, ?)", (name, drawn, kept))
        print(f"{name}: {kept} sentences kept of {drawn} drawn ({kept / max(drawn, 1):.1%} have a polyphonic character)")
    rng.shuffle(items)  # strata interleaved, so tiredness is spread evenly
    db.executemany("INSERT INTO item (stratum, ref, text, syls, options) VALUES (?, ?, ?, ?, ?)", items)
    db.commit()


# -- review page ------------------------------------------------------------

PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>讀音抽樣審核</title>
<style>
:root{--bg:#fafaf7;--fg:#1d1d1b;--muted:#6b6b66;--poly:#fff1c2;--wrong:#ffd0cc;--line:#ddd;--accent:#2f6fde}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b1a;--fg:#ecece8;--muted:#9a9a94;--poly:#4a3f14;--wrong:#5c2420;--line:#3a3a38;--accent:#7aa7ff}}
body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,"Noto Sans TC","Microsoft JhengHei",sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px}
.bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;color:var(--muted);font-size:14px}
.bar b{color:var(--fg)}
#sent{margin:40px 0 24px;line-height:1;display:flex;flex-wrap:wrap;gap:6px 2px}
.c{display:inline-flex;flex-direction:column;align-items:center;padding:4px 3px;border-radius:6px;min-width:2.2em}
.c .r{font-size:13px;color:var(--muted);height:1.4em;white-space:nowrap}
.c .h{font-size:34px}
.c.o .h{color:var(--muted)}
.c.p{background:var(--poly);cursor:pointer}
.c.u{background:transparent;border-bottom:2px dashed var(--line);border-radius:0;cursor:pointer}
.c.w{background:var(--wrong)}
.c.w .r{color:var(--fg);font-weight:600}
#menu{position:absolute;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:6px;display:none;box-shadow:0 4px 16px rgba(0,0,0,.2)}
#menu button{display:block;width:100%;text-align:left;margin:2px 0}
button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer}
button.main{background:var(--accent);border-color:var(--accent);color:#fff}
.help{color:var(--muted);font-size:14px;margin-top:28px;line-height:1.7}
</style></head><body><main>
<div class="bar"><span id="prog"></span><span id="src"></span><span id="st"></span></div>
<div id="sent"></div>
<div class="bar">
<button class="main" onclick="save('ok')">讀音都對／已標好 → 下一句（Enter）</button>
<button onclick="save('skip')">看不懂這句，略過（S）</button>
<button onclick="go(-1)">上一句（←）</button>
<button onclick="go(1)">下一句不存（→）</button>
</div>
<div class="help">黃底：多音字，而且標的不是它最常見的讀音，請仔細看。虛線：多音字，標的是最常見的讀音，掃過即可。<br>
讀音錯了就點那個字，選出正確的讀音（變紅）；選「原本」可以改回。<br>
只看「這句話裡這個字該怎麼念」：輕聲和本調、「一」「不」變調前後的寫法都算對。語料裡沒有保存原文的位置以灰色符號顯示：＃ 數字、Ａ 英文、・ 標點、？ 罕用字。</div>
<div id="menu"></div>
</main><script>
let n=1,total=0,item=null,fixes={};
const $=id=>document.getElementById(id);
async function load(k){
  const r=await fetch('/api/item?n='+k); if(!r.ok){$('sent').textContent='沒有這一句';return}
  item=await r.json(); n=item.n; total=item.total; fixes=Object.assign({},item.fixes); draw();
}
function draw(){
  $('prog').innerHTML='第 <b>'+n+'</b> / '+total+' 句　已審 '+item.done;
  $('src').textContent=item.stratum+'　'+item.ref;
  $('st').textContent=item.status?('（已存：'+({ok:'已審',skip:'略過'}[item.status])+'）'):'';
  const s=$('sent'); s.innerHTML='';
  [...item.text].forEach((ch,i)=>{
    const d=document.createElement('span'); d.className='c';
    const opts=item.options[i]; const syl=fixes[i]||item.syls[i];
    d.innerHTML='<span class="r"></span><span class="h"></span>';
    d.firstChild.textContent=syl==='-'?'':syl; d.lastChild.textContent=ch;
    if(syl==='-') d.classList.add('o');
    if(opts){d.classList.add(opts.usual?'u':'p'); d.onclick=e=>menu(e,i,opts.opts)}
    if(fixes[i]) d.classList.add('w');
    s.appendChild(d);
  });
}
function menu(e,i,opts){
  const m=$('menu'); m.innerHTML='';
  opts.forEach(o=>{const b=document.createElement('button');
    b.textContent=(o===item.syls[i]?o+'（原本）':o);
    b.onclick=()=>{ if(o===item.syls[i]) delete fixes[i]; else fixes[i]=o; m.style.display='none'; draw(); };
    m.appendChild(b)});
  m.style.left=e.pageX+'px'; m.style.top=e.pageY+'px'; m.style.display='block'; e.stopPropagation();
}
document.body.onclick=()=>{$('menu').style.display='none'};
async function save(status){
  await fetch('/api/mark',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({n,status,fixes})});
  go(1);
}
function go(d){ const k=n+d; if(k>=1&&k<=total) load(k); else if(d>0){$('sent').textContent='全部審完了，可以關掉這頁。'} }
document.onkeydown=e=>{ if(e.key==='Enter'){e.preventDefault();save('ok')} else if(e.key==='s'||e.key==='S') save('skip');
  else if(e.key==='ArrowLeft') go(-1); else if(e.key==='ArrowRight') go(1); };
fetch('/api/first').then(r=>r.json()).then(j=>load(j.n));
</script></body></html>
"""


def cmd_serve(args) -> None:
    db_path = args.db

    class Handler(BaseHTTPRequestHandler):
        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: C901
            db = sqlite3.connect(db_path)
            total = db.execute("SELECT COUNT(*) FROM item").fetchone()[0]
            if self.path == "/":
                body = PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/first":
                row = db.execute("SELECT MIN(n) FROM item WHERE status IS NULL").fetchone()
                self._json({"n": row[0] or total})
            elif self.path.startswith("/api/item?n="):
                k = int(self.path.split("=", 1)[1])
                row = db.execute("SELECT n, stratum, ref, text, syls, options, status, fixes FROM item WHERE n = ?", (k,)).fetchone()
                if not row:
                    self._json({}, 404)
                    return
                done = db.execute("SELECT COUNT(*) FROM item WHERE status IS NOT NULL").fetchone()[0]
                self._json({"n": row[0], "stratum": row[1], "ref": row[2], "text": row[3], "syls": row[4].split(),
                            "options": json.loads(row[5]), "status": row[6], "fixes": json.loads(row[7]),
                            "total": total, "done": done})
            else:
                self._json({}, 404)

        def do_POST(self):
            if self.path != "/api/mark":
                self._json({}, 404)
                return
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            db = sqlite3.connect(db_path)
            db.execute("UPDATE item SET status = ?, fixes = ? WHERE n = ?",
                       (data["status"], json.dumps(data["fixes"] if data["status"] == "ok" else {}, ensure_ascii=False),
                        int(data["n"])))
            db.commit()
            self._json({"ok": True})

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"open http://127.0.0.1:{args.port}/  (Ctrl+C to stop; decisions are saved as you go)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# -- report -----------------------------------------------------------------

TONES = "ˊˇˋ˙"


def tone_only(a: str, b: str) -> bool:
    """Neutral tone against a tone (˙ㄍㄜ / ㄍㄜˋ): typists write both, the engine
    accepts both, and the generated readings mix them on purpose."""
    bare = lambda s: "".join(c for c in s if c not in TONES)  # noqa: E731
    return bare(a) == bare(b) and (a.startswith("˙") or b.startswith("˙"))


def real_fixes(syls: list[str], fixes: dict) -> dict:
    return {i: r for i, r in fixes.items() if not tone_only(syls[int(i)], r)}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def cmd_report(args) -> None:
    db = sqlite3.connect(args.db)
    strata = {r[0]: (r[1], r[2]) for r in db.execute("SELECT name, drawn, kept FROM stratum")}
    rows = db.execute("SELECT stratum, ref, text, syls, options, fixes FROM item WHERE status = 'ok'").fetchall()
    skipped = Counter(r[0] for r in db.execute("SELECT stratum FROM item WHERE status = 'skip'"))
    out = []
    for name, (drawn, kept) in strata.items():
        mine = [r for r in rows if r[0] == name]
        n = len(mine)
        bad = [r for r in mine if real_fixes(r[3].split(), json.loads(r[5]))]
        tone = Counter()
        for r in mine:
            syls = r[3].split()
            for i, right in json.loads(r[5]).items():
                if tone_only(syls[int(i)], right):
                    tone[(r[2][int(i)], syls[int(i)], right)] += 1
        positions = sum(len(json.loads(r[4])) for r in mine)
        unusual = sum(1 for r in mine for o in json.loads(r[4]).values() if not o['usual'])
        wrong_pos = sum(len(real_fixes(r[3].split(), json.loads(r[5]))) for r in bad)
        share = kept / drawn if drawn else 0
        lo, hi = wilson(len(bad), n)
        print(f"\n[{name}] checked {n} sentences (skipped {skipped[name]}); {len(bad)} had a wrong reading")
        if n:
            print(f"  among sentences with a polyphonic character: {len(bad) / n:.1%}  (95% {lo:.1%}-{hi:.1%})")
            print(f"  scaled to all sentences (x{share:.2f}):       {share * len(bad) / n:.1%}  (95% {share * lo:.1%}-{share * hi:.1%})")
            plo, phi = wilson(wrong_pos, positions)
            print(f"  polyphonic positions: {wrong_pos} wrong of {positions}  ({wrong_pos / max(positions, 1):.2%}, 95% {plo:.2%}-{phi:.2%}); "
                  f"{unusual} of them not the usual reading")
        pairs = Counter()
        for r in bad:
            syls = r[3].split()
            for i, right in real_fixes(syls, json.loads(r[5])).items():
                i = int(i)
                pairs[(r[2][i], syls[i], right)] += 1
                out.append((name, r[1], r[2], i, r[2][i], syls[i], right))
        if tone:
            print("  tone spelling only (not counted): " + "  ".join(
                f"{c} {a}→{b}" + (f" x{k}" if k > 1 else "") for (c, a, b), k in tone.most_common()))
        if pairs:
            print("  wrong readings: " + "  ".join(f"{c} {a}→{b}" + (f" x{k}" if k > 1 else "") for (c, a, b), k in pairs.most_common()))
    if args.fixes:
        with open(args.fixes, "w", encoding="utf-8") as fh:
            fh.write("stratum\tref\ttext\tpos\tchar\twas\tright\n")
            for row in out:
                fh.write("\t".join(map(str, row)) + "\n")
        print(f"\n{len(out)} corrections written to {args.fixes}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample")
    s.add_argument("db")
    s.add_argument("--dev", type=int, default=150)
    s.add_argument("--conv", type=int, default=75)
    s.add_argument("--corpus", type=int, default=75)
    s.add_argument("--seed", type=int, default=1)
    v = sub.add_parser("serve")
    v.add_argument("db")
    v.add_argument("--port", type=int, default=8765)
    r = sub.add_parser("report")
    r.add_argument("db")
    r.add_argument("--fixes")
    args = ap.parse_args()
    {"sample": cmd_sample, "serve": cmd_serve, "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    main()

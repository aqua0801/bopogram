"""Find readings people type that the dictionary lacks, and review them by hand.

Usage (from the repository root; needs only the standard library):
    python training/dict/review_variants.py make DB [--min-count 50]
    python training/dict/review_variants.py serve DB [--port 8766]
    python training/dict/review_variants.py export DB

The dictionary gives some characters, inside words, a reading most people do
not type (強制 as ㄑㄧㄤˇ ㄓˋ, 參與 as ㄘㄢ ㄩˋ); typing the usual reading then
finds nothing (ㄑㄧㄤˊ ㄆㄛˋ gives 強破). typing_variants.tsv fixes that per
character: every entry where the character has the dictionary reading also
gets the typed one (":alt").

`make` lists candidates: (character, reading r, usual reading d) where d is the
character's usual reading (P(d | character) >= 0.6 in the runtime
reading_prior.tsv), r is rare (P <= 0.3), and r occurs in dictionary words
used at least --min-count times in the corpus (segmented/counts.tsv) that have
no entry with d already. Readings that differ only in the neutral tone are
left out (they are accepted already). Ranked by how often those words occur.

`serve` opens a review page at http://127.0.0.1:PORT/ (this machine only):
Y people type d in these words (add the variant), N they do not, M it depends
on the word. `export` prints the Y rows in typing_variants.tsv format, and
the M rows as comments.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path.home() / "bopogram-data"
TONES = "ˊˇˋ˙"
USUAL, RARE = 0.6, 0.3

SCHEMA = """CREATE TABLE IF NOT EXISTS cand (n INTEGER PRIMARY KEY, ch TEXT, dict TEXT, typed TEXT,
    count INTEGER, words TEXT, decision TEXT DEFAULT NULL)"""


def bare(s: str) -> str:
    return "".join(c for c in s if c not in TONES)


def cmd_make(args) -> None:
    prior: dict[str, dict[str, float]] = defaultdict(dict)
    for line in (DATA / "models/reading_prior.tsv").read_text(encoding="utf-8").splitlines():
        c, s, p = line.split("\t")
        prior[c][s] = float(p)
    counts = {}
    for line in open(DATA / "segmented/counts.tsv", encoding="utf-8"):
        w, n = line.rstrip("\n").split("\t")
        counts[w] = int(n)
    have, entries = set(), []
    for line in open(DATA / "dict/dict.tsv", encoding="utf-8"):
        p = line.rstrip("\n").split("\t")
        w, s, tag = p[0], tuple(p[1].split()), p[2] if len(p) > 2 else ""
        have.add((w, s))
        entries.append((w, s, tag))
    groups: dict[tuple, list] = defaultdict(list)
    for w, s, tag in entries:
        if len(w) < 2 or tag.endswith((":var", ":alt")) or tag == "cns":
            continue
        n = counts.get(w, 0)
        if n < args.min_count:
            continue
        for i, (c, r) in enumerate(zip(w, s)):
            pr = prior.get(c)
            if not pr:
                continue
            d = max(pr, key=pr.get)
            if d == r or pr[d] < USUAL or pr.get(r, 0.0) > RARE:
                continue
            if bare(d) == bare(r) and (d.startswith("˙") or r.startswith("˙")):
                continue
            if (w, s[:i] + (d,) + s[i + 1:]) in have:
                continue
            groups[(c, r, d)].append((n, w))
    db = sqlite3.connect(args.db)
    db.execute(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM cand").fetchone()[0]:
        raise SystemExit(f"{args.db} already has candidates; use a new file")
    rows = sorted(groups.items(), key=lambda kv: -sum(n for n, _ in kv[1]))
    for (c, r, d), ws in rows:
        ws.sort(reverse=True)
        db.execute("INSERT INTO cand (ch, dict, typed, count, words) VALUES (?, ?, ?, ?, ?)",
                   (c, r, d, sum(n for n, _ in ws), json.dumps(ws[:12], ensure_ascii=False)))
    db.commit()
    print(f"{len(rows)} candidates in {args.db}")


PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>打法審核</title>
<style>
:root{--bg:#fafaf7;--fg:#1d1d1b;--muted:#6b6b66;--line:#ddd;--accent:#2f6fde;--y:#d7f0d2;--n:#f3d6d3;--m:#f6ebc4}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b1a;--fg:#ecece8;--muted:#9a9a94;--line:#3a3a38;--accent:#7aa7ff;--y:#23401f;--n:#4a2320;--m:#4a3f14}}
body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,"Noto Sans TC","Microsoft JhengHei",sans-serif}
main{max-width:860px;margin:0 auto;padding:24px 16px}
.bar{color:var(--muted);font-size:14px;display:flex;gap:12px;flex-wrap:wrap}
.q{margin:36px 0 12px;font-size:30px}.q b{font-size:44px;margin-right:12px}
.q .d{color:var(--muted)}
.words{display:flex;flex-wrap:wrap;gap:8px 14px;margin:18px 0 28px;font-size:22px}
.words span small{color:var(--muted);font-size:13px;margin-left:4px}
.btns{display:flex;gap:10px;flex-wrap:wrap}
button{font:inherit;padding:10px 16px;border-radius:8px;border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer}
button.y{background:var(--y)}button.n{background:var(--n)}button.m{background:var(--m)}
.cur{font-weight:700;outline:2px solid var(--accent)}
.help{color:var(--muted);font-size:14px;margin-top:28px;line-height:1.7}
</style></head><body><main>
<div class="bar"><span id="prog"></span><span id="st"></span></div>
<div class="q" id="q"></div>
<div class="words" id="w"></div>
<div class="btns">
<button class="y" onclick="dec('Y')">Y　大家也會這樣打，加入</button>
<button class="n" onclick="dec('N')">N　不會，不加</button>
<button class="m" onclick="dec('M')">M　看詞而定</button>
<button onclick="go(-1)">← 上一組</button><button onclick="go(1)">下一組 →</button>
</div>
<div class="help">問題：在這些詞裡，一般人打這個字時，會不會打右邊的讀音？<br>
加入後，這個字在字典裡所有讀左邊讀音的詞，都會多一個右邊讀音的打法（原本的打法照樣可用）。<br>
大部分例詞都會 → Y；大部分不會 → N；一半一半 → M。數字是語料中出現的次數。</div>
</main><script>
let n=1,total=0,c=null;const $=id=>document.getElementById(id);
async function load(k){const r=await fetch('/api/cand?n='+k);if(!r.ok)return;c=await r.json();n=c.n;total=c.total;draw()}
function draw(){
 $('prog').innerHTML='第 <b>'+n+'</b> / '+total+' 組　已審 '+c.done;
 $('st').textContent=c.decision?('（已選 '+c.decision+'）'):'';
 $('q').innerHTML='<b></b><span class="d"></span>　→　<span class="t"></span>';
 $('q').querySelector('b').textContent=c.ch;$('q').querySelector('.d').textContent=c.dict+'（字典）';
 $('q').querySelector('.t').textContent=c.typed+'（常見讀音）';
 const w=$('w');w.innerHTML='';c.words.forEach(([k,x])=>{const s=document.createElement('span');s.textContent=x;
  const m=document.createElement('small');m.textContent=k;s.appendChild(m);w.appendChild(s)});
}
async function dec(d){await fetch('/api/decide',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({n,decision:d})});go(1)}
function go(d){const k=n+d;if(k>=1&&k<=total)load(k);else if(d>0){$('q').textContent='全部審完了，可以關掉這頁。';$('w').innerHTML=''}}
document.onkeydown=e=>{const k=e.key.toUpperCase();if(k==='Y'||k==='N'||k==='M')dec(k);else if(e.key==='ArrowLeft')go(-1);else if(e.key==='ArrowRight')go(1)};
fetch('/api/first').then(r=>r.json()).then(j=>load(j.n));
</script></body></html>
"""


def cmd_serve(args) -> None:
    db_path = args.db

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, ctype: str, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", code)

        def do_GET(self):
            db = sqlite3.connect(db_path)
            total = db.execute("SELECT COUNT(*) FROM cand").fetchone()[0]
            if self.path == "/":
                self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/first":
                self._json({"n": db.execute("SELECT MIN(n) FROM cand WHERE decision IS NULL").fetchone()[0] or total})
            elif self.path.startswith("/api/cand?n="):
                row = db.execute("SELECT n, ch, dict, typed, count, words, decision FROM cand WHERE n = ?",
                                 (int(self.path.split("=", 1)[1]),)).fetchone()
                if not row:
                    self._json({}, 404)
                    return
                done = db.execute("SELECT COUNT(*) FROM cand WHERE decision IS NOT NULL").fetchone()[0]
                self._json({"n": row[0], "ch": row[1], "dict": row[2], "typed": row[3], "count": row[4],
                            "words": json.loads(row[5]), "decision": row[6], "total": total, "done": done})
            else:
                self._json({}, 404)

        def do_POST(self):
            if self.path != "/api/decide":
                self._json({}, 404)
                return
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if data.get("decision") not in ("Y", "N", "M"):
                self._json({}, 400)
                return
            db = sqlite3.connect(db_path)
            db.execute("UPDATE cand SET decision = ? WHERE n = ?", (data["decision"], int(data["n"])))
            db.commit()
            self._json({"ok": True})

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"open http://127.0.0.1:{args.port}/  (Ctrl+C to stop; decisions are saved as you go)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_export(args) -> None:
    db = sqlite3.connect(args.db)
    for ch, r, d in db.execute("SELECT ch, dict, typed FROM cand WHERE decision = 'Y' ORDER BY n"):
        print(f"{ch}\t{r}\t{d}")
    for ch, r, d, words in db.execute("SELECT ch, dict, typed, words FROM cand WHERE decision = 'M' ORDER BY n"):
        print(f"# depends on the word: {ch}\t{r}\t{d}\t{'、'.join(w for _, w in json.loads(words)[:6])}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make")
    m.add_argument("db")
    m.add_argument("--min-count", type=int, default=50)
    s = sub.add_parser("serve")
    s.add_argument("db")
    s.add_argument("--port", type=int, default=8766)
    e = sub.add_parser("export")
    e.add_argument("db")
    args = ap.parse_args()
    {"make": cmd_make, "serve": cmd_serve, "export": cmd_export}[args.cmd](args)


if __name__ == "__main__":
    main()

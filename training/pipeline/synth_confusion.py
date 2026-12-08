"""Ask a local LLM (llama.cpp server) for everyday sentences that use one side of an
easily confused pair (再/在, 作/做, 程式/城市 ...), for experiments on those pairs.

Usage:
    uv run python pipeline/synth_confusion.py OUT_JSONL --url http://127.0.0.1:8080 \
        [--per 20] [--rounds 1] [--workers 8] [--tag MODEL] [--seed 1]

The pairs come from the most frequent wrong-character pairs of the engine's errors on
the development sets, but only the pairs are used: no evaluation sentence is shown
to the model. For each pair and each side, a request asks for PER short sentences in
which that side is the right word and the other one would be the typing mistake, in a
varied setting. Output lines: {"pair", "want", "other", "text", "model", "round"};
sentences without the wanted word are kept with "has_want": false for the quality count.
Resumes: requests already in OUT_JSONL are skipped.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PAIRS = [
    ("再", "在"), ("作", "做"), ("型", "形"), ("份", "分"), ("事", "是"), ("搜", "蒐"), ("已", "以"),
    ("工", "公"), ("載", "在"), ("程式", "城市"), ("快", "會"), ("託", "托"), ("或", "和"), ("坐", "做"),
    ("訂", "定"), ("加", "家"), ("教", "交"), ("遊", "游"), ("跟", "根"), ("見", "件"), ("連", "聯"),
    ("須", "需"), ("裡", "理"), ("應", "映"), ("力", "利"), ("及", "急"), ("講", "獎"), ("話", "化"),
    ("中", "終"), ("時", "實"), ("哪", "那"), ("嗎", "嘛"),
]
SETTINGS = ["LINE 聊天", "工作群組", "論壇回覆", "社群貼文", "手機備忘錄", "寫給老師或主管的訊息", "網購評價",
            "家族群組", "部落格心得", "和客服的對話"]

SYSTEM = ("你是住在台灣的人，只用台灣的日常用語和繁體中文打字，不用中國大陸的用語"
          "（例如：視頻、質量、信息、軟件、網絡、默認、屏幕、程序員、出租車、短信）。")
PROMPT = ("請寫 {n} 句在「{setting}」裡會打的句子，每句都要用到「{want}」，而且「{want}」在句子裡是正確的寫法"
          "（注音輸入法很容易把它選成「{other}」，但這裡不能是「{other}」）。\n"
          "要求：每句一行；8 到 30 個字；主題和句型盡量不同，「{want}」出現在句子不同的位置，也要有不同的用法；"
          "像真的人打字一樣自然；不要編號、引號、表情符號，也不要解釋。")
_RE_STRIP = re.compile(r"^\s*(?:[-*•]|\d+[.、)]|[（(]?\d+[）)])\s*")


def ask(url: str, prompt: str, seed: int) -> str:
    body = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt + " /no_think"}],
            "temperature": 0.9, "top_p": 0.95, "max_tokens": 1200, "seed": seed,
            "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        text = json.loads(r.read())["choices"][0]["message"].get("content") or ""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--per", type=int, default=20)
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--tag", default="")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    done = set()
    if args.out.exists():
        for line in open(args.out, encoding="utf-8"):
            r = json.loads(line)
            done.add((r["round"], r["want"], r["other"]))
    rng = random.Random(args.seed)
    jobs = []
    for rnd in range(args.rounds):
        for a, b in PAIRS:
            for want, other in ((a, b), (b, a)):
                setting = rng.choice(SETTINGS)
                if (rnd, want, other) not in done:
                    jobs.append((rnd, want, other, setting))

    def run(job):
        rnd, want, other, setting = job
        seed = args.seed * 1_000_003 + rnd * 1000 + sum(map(ord, want + other)) % 1000
        text = ask(args.url, PROMPT.format(n=args.per, setting=setting, want=want, other=other), seed)
        lines = [_RE_STRIP.sub("", ln).strip().strip("「」\"") for ln in text.splitlines()]
        return job, [ln for ln in lines if ln]

    with ThreadPoolExecutor(args.workers) as ex, open(args.out, "a", encoding="utf-8") as fh:
        for (rnd, want, other, setting), lines in ex.map(run, jobs):
            for ln in lines:
                fh.write(json.dumps({"pair": f"{want}/{other}", "want": want, "other": other, "text": ln,
                                     "has_want": want in ln, "setting": setting, "model": args.tag,
                                     "round": rnd}, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"{want}/{other}: {len(lines)} lines", flush=True)


if __name__ == "__main__":
    main()

"""Generate everyday Taiwan-Mandarin typed text with a local LLM (llama.cpp server).

Usage:
    uv run python pipeline/synth_generate.py OUT_DIR --url http://127.0.0.1:8080 --docs 2000 \
        [--seed 1] [--workers 8] [--tag qwen3-14b]

The text the input method is used for is what people type: chat messages, posts,
comments, notes, e-mails. Our corpora have little of it (no PTT: its terms forbid AI
training), so this asks a model with an output licence that allows training (see
THIRD_PARTY.md) for such text, one request per scenario: who is writing, where, about
what, in which tone. Scenarios are drawn from fixed lists with a seed, so a run can
be repeated or extended.

Output: OUT_DIR/part-NNNNN.jsonl.gz, {"id","source":"synth","title","text","meta"},
the layout pipeline/clean.py reads. 500 documents per shard; a shard is written
under .tmp and renamed, existing shards are skipped (resume by running again).
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PER_SHARD = 500

WRITERS = [
    "大學生", "高中生", "國中生", "上班族", "工程師", "設計師", "業務", "護理師", "老師", "家庭主婦",
    "退休的阿伯", "阿嬤", "新手爸媽", "店家老闆", "公務員", "研究生", "外送員", "計程車司機", "自由接案者",
    "剛出社會的新鮮人", "主管", "實習生", "社團幹部", "里長", "房東", "租屋的學生", "愛玩遊戲的人",
    "喜歡追劇的人", "喜歡爬山的人", "養貓的人", "養狗的人", "在國外念書的台灣人", "準備考試的考生",
]
MEDIA = [
    ("LINE 家族群組", 8), ("LINE 朋友群組", 8), ("LINE 私訊", 8), ("工作群組", 8), ("Facebook 貼文", 3),
    ("Facebook 留言", 6), ("Instagram 限動文字", 5), ("論壇的心得文", 2), ("論壇的回覆", 6),
    ("寫給同事的 Email", 2), ("手機備忘錄", 5), ("Google 地圖評論", 3), ("網購商品評價", 4),
    ("和客服的對話", 6), ("部落格日記", 2), ("Discord 聊天", 8), ("便利貼留言", 4), ("請假或請託的訊息", 3),
]
TOPICS = [
    "約吃飯", "週末出遊", "颱風天", "下雨忘了帶傘", "捷運誤點", "找停車位", "買手機", "電腦當機", "寫程式遇到 bug",
    "輸入法打錯字", "報告截止日", "期中考", "選課", "打工排班", "加班", "請假", "面試", "換工作", "薪水", "房租",
    "搬家", "室友", "養寵物", "寵物生病", "看醫生", "感冒", "健身", "減肥", "夜市美食", "早餐店", "手搖飲",
    "煮晚餐", "網購退貨", "包裹沒收到", "繳帳單", "信用卡", "投資股票", "存錢", "追劇", "看電影", "演唱會",
    "打電動", "手遊抽卡", "社團活動", "畢業典禮", "婚禮", "過年回家", "中秋烤肉", "生日禮物", "小孩上學",
    "家長會", "照顧長輩", "鄰居", "倒垃圾", "停水停電", "天氣太熱", "冷氣壞了", "機車保養", "高鐵訂票",
    "出國旅行", "簽證", "選舉投票", "地震", "朋友失戀", "吵架和好", "感謝幫忙", "道歉", "借東西", "團購",
    "二手拍賣", "租房看屋", "裝潢", "學開車", "學英文", "讀書會", "志工活動", "掃墓", "拜拜", "健康檢查",
]
TONES = ["很口語、輕鬆", "有點抱怨", "開心興奮", "客氣有禮", "簡短直接", "碎碎念", "幽默", "擔心焦慮"]

SYSTEM = ("你是住在台灣的人，只用台灣的日常用語和繁體中文打字。"
          "不要用中國大陸的用語（例如：視頻、質量、信息、軟件、網絡、默認、優化、屏幕、打印、U盤、程序員、"
          "土豆（指馬鈴薯）、出租車、地鐵（台灣說捷運）、短信、手機號碼叫手機號）。")
PROMPT = ("請寫出一位{writer}在「{medium}」打的 {n} 則文字，主題跟「{topic}」有關，語氣{tone}。\n"
          "要求：每則一行；只寫打出來的文字本身，不要編號、不要寫是誰說的、不要加引號、不要表情符號、"
          "不要附翻譯或說明；長短不一，像真的人在手機或電腦上打字，自然就好，不要每句都加語助詞，"
          "也不要故意寫錯字。")
_RE_RUN = re.compile(r"(.)\1{5,}")
_RE_STRIP = re.compile(r"^\s*(?:[-*•]|\d+[.、)]|[（(]?\d+[）)])\s*")


def scenario(rng: random.Random) -> dict:
    medium, n = rng.choice(MEDIA)
    return {"writer": rng.choice(WRITERS), "medium": medium, "n": n, "topic": rng.choice(TOPICS),
            "tone": rng.choice(TONES)}


def ask(url: str, sc: dict, seed: int, think_off: bool) -> str:
    user = PROMPT.format(**sc) + (" /no_think" if think_off else "")
    body = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            "temperature": 0.9, "top_p": 0.95, "repeat_penalty": 1.1, "max_tokens": 700, "seed": seed}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        text = json.loads(r.read())["choices"][0]["message"]["content"]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    lines = [_RE_STRIP.sub("", ln).strip().strip("「」\"") for ln in text.splitlines()]
    # a model can fall into repeating one character; such a line is not text anyone types
    return "\n".join(ln for ln in lines if ln and not _RE_RUN.search(ln))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("out_dir", type=Path)
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--docs", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--tag", default="", help="model name, kept in each document's meta")
    ap.add_argument("--no-think", action="store_true", help="append /no_think (Qwen3)")
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    jobs = [(i, scenario(rng)) for i in range(args.docs)]
    for start in range(0, args.docs, PER_SHARD):
        shard = args.out_dir / f"part-{start // PER_SHARD:05d}.jsonl.gz"
        if shard.exists():
            continue
        batch = jobs[start:start + PER_SHARD]
        with ThreadPoolExecutor(args.workers) as ex:
            texts = list(ex.map(lambda j: ask(args.url, j[1], args.seed * 1_000_003 + j[0], args.no_think), batch))
        tmp = shard.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            for (i, sc), text in zip(batch, texts):
                fh.write(json.dumps({"id": f"synth-{args.tag}-{args.seed}-{i}", "source": "synth",
                                     "title": sc["topic"], "text": text, "meta": dict(sc, model=args.tag)},
                                    ensure_ascii=False) + "\n")
        tmp.replace(shard)
        print(f"{shard.name}: {len(batch)} documents", flush=True)


if __name__ == "__main__":
    main()

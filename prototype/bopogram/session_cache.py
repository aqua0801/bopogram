"""Session cache: words of the text committed recently, in memory only.

A page is about one thing: once 程式 or 她 has been typed, the same word is
likely again a few sentences later, but the n-gram model only sees the current
clause and the character model the last 40 characters. The cache remembers the
words of the last `chars` committed characters and adds to the score of each
of them

    ln(1 + strength * P_cache(word) / P_unigram(word))

where P_cache is the word's share of the remembered words (the classic cache
language model, taken relative to the model's own context-free estimate so
that a rare word seen recently gains much and a common one little).

Privacy: nothing is written to disk. The cache is emptied when the engine
process ends, after `idle_minutes` without a commit, and on request (the
`clear_recent` op). Text is only added while learning is on, so password
fields never reach it. Development set results: prototype/docs/session-cache.md.
"""

from __future__ import annotations

import math
import time
from collections import deque

from .context import segment
from .lexicon import Lexicon
from .lm import MixtureLM


class SessionCache:
    def __init__(self, lexicon: Lexicon, lm: MixtureLM, strength: float = 0.1, chars: int = 2000,
                 idle_minutes: float = 30.0, clock=time.monotonic):
        self.lexicon, self.lm = lexicon, lm
        self.strength, self.chars, self.idle = strength, chars, idle_minutes * 60.0
        self.clock = clock
        self._words: deque[str] = deque()
        self._count: dict[str, int] = {}
        self._inv_p: dict[str, float] = {}  # word -> strength / P_unigram(word)
        self._size = 0                       # characters remembered
        self._last = clock()

    def __len__(self) -> int:
        return len(self._words)

    def clear(self) -> None:
        self._words.clear()
        self._count.clear()
        self._inv_p.clear()
        self._size = 0

    def expire(self) -> None:
        """Forget everything when nothing was committed for `idle_minutes`."""
        if self._words and self.clock() - self._last > self.idle:
            self.clear()

    def add(self, text: str) -> None:
        """Remember the dictionary words of committed `text`."""
        self.expire()
        self._last = self.clock()
        for w in segment(text, self.lexicon, self.lm):
            if w not in self.lexicon:
                continue
            self._words.append(w)
            self._count[w] = self._count.get(w, 0) + 1
            if w not in self._inv_p:
                self._inv_p[w] = self.strength / math.exp(self.lm.unigram(w))
            self._size += len(w)
        while self._size > self.chars:
            old = self._words.popleft()
            self._size -= len(old)
            n = self._count[old] - 1
            if n:
                self._count[old] = n
            else:
                del self._count[old], self._inv_p[old]

    def __contains__(self, word: str) -> bool:
        return word in self._count

    def bonus(self, prev: str | None, word: str) -> float:
        """Added log score for `word` (the previous word does not matter)."""
        c = self._count.get(word)
        if not c:
            return 0.0
        return math.log1p(self._inv_p[word] * c / len(self._words))

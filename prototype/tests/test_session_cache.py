"""Session cache: recently committed words are favoured; memory only, emptied when idle."""

import tempfile
import unittest
from types import SimpleNamespace

from bopogram.decoder import Decoder
from bopogram.lexicon import Lexicon
from bopogram.server import handle
from bopogram.session import Session
from bopogram.session_cache import SessionCache
from test_engine import DICT, FakeLM, type_keys


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(strength=0.1, word_bias=None):
    tmp = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False, encoding="utf-8")
    tmp.write(DICT)
    tmp.close()
    lexicon, lm, clock = Lexicon(tmp.name), FakeLM(), Clock()
    cache = SessionCache(lexicon, lm, strength=strength, chars=20, idle_minutes=30, clock=clock)

    def new_decoder():
        d = Decoder(lexicon, lm, extra_score=cache.bonus, word_bias=word_bias)
        d.bias_exempt = cache.__contains__
        return d

    engine = SimpleNamespace(lexicon=lexicon, lm=lm, new_decoder=new_decoder, user=None, session_cache=cache)
    return Session(engine), cache, clock


class SessionCacheTest(unittest.TestCase):
    def test_recent_word_wins(self):
        s, cache, _ = make()
        type_keys(s, "ru8 ")                 # ㄐㄧㄚ
        self.assertEqual(s.preedit(), "家")
        s.escape()
        cache.add("加")
        type_keys(s, "ru8 ")
        self.assertEqual(s.preedit(), "加")

    def test_commit_is_remembered_unless_learning_is_off(self):
        s, cache, _ = make()
        s.learn = False
        type_keys(s, "ji3")
        s.commit()
        self.assertEqual(len(cache), 0)
        s.learn = True
        type_keys(s, "ji3")
        s.commit()
        self.assertEqual(len(cache), 1)
        self.assertGreater(cache.bonus(None, "我"), 0.0)

    def test_oldest_words_drop_out(self):
        _, cache, _ = make()
        cache.add("加" + "我" * 20)
        self.assertEqual(cache.bonus(None, "加"), 0.0)
        self.assertEqual(len(cache), 20)

    def test_idle_cache_is_emptied_before_the_next_composition(self):
        s, cache, clock = make()
        cache.add("加")
        clock.t += 29 * 60
        type_keys(s, "ru8 ")
        self.assertEqual(s.preedit(), "加")
        s.escape()
        clock.t += 31 * 60
        type_keys(s, "ru8 ")
        self.assertEqual(len(cache), 0)
        self.assertEqual(s.preedit(), "家")

    def test_word_bias_is_skipped_for_a_recent_word(self):
        s, cache, _ = make(word_bias={"加": -5.0})
        cache.add("我")
        type_keys(s, "ru8 ")
        self.assertEqual(s.preedit(), "家")  # bias applies: no evidence for 加
        s.escape()
        cache.clear()
        cache.add("加")
        type_keys(s, "ru8 ")
        self.assertEqual(s.preedit(), "加")  # committed recently: no bias, cache bonus wins

    def test_engine_hands_an_empty_cache_to_its_decoders(self):
        from bopogram.engine import Engine
        _, cache, _ = make()
        engine = Engine.__new__(Engine)
        engine.user, engine.session_cache = None, cache
        self.assertEqual(len(cache), 0)
        self.assertIsNotNone(engine._extra_score())  # an empty cache is still the cache

    def test_clear_recent(self):
        s, cache, _ = make()
        cache.add("加")
        self.assertTrue(handle(s, {"op": "clear_recent"})["ok"])
        self.assertEqual(len(cache), 0)


if __name__ == "__main__":
    unittest.main()

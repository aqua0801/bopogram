"""Engine facade: configuration, loading, and one-call conversion."""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path

from .context import context_state
from .decoder import Decoder
from .layouts import LAYOUTS
from .lexicon import Lexicon
from .lm import MixtureLM
from .session_cache import SessionCache
from .typing_log import TypingLog
from .user import UserModel
from .userdict import UserDict

USER_DICT_BONUS = 6.0
# The models pick 她 / 它 where 他 is meant about as often as the reverse, and almost
# never get 她 right from the context (dev set 2026-11-21: 她 right 12 of 147 times,
# 他 wrong 34 of 360). A small handicap makes 他 the default; it moves 他 to 343 of
# 360 for 她 12 -> 5 and 它 6 -> 5 of 14. Overridden by "word_bias" in the config.
# 牠 is rare in everyday writing, and 他 -> 牠 is a worse mistake than a missed 牠: it is
# never chosen without the user having picked it by hand (session-cache.md).
WORD_BIAS = {"她": -1.0, "它": -1.0, "牠": -10.0}
# Words whose bias a recent commit does not lift (a page about a cat still has people
# in it); only the user's own choice does.
CACHE_KEEPS_BIAS = frozenset({"牠"})
DEFAULT_CONFIG = Path.home() / "bopogram-data" / "models" / "config.json"


def config_path(explicit: str | None = None) -> Path:
    return Path(explicit or os.environ.get("BOPOGRAM_CONFIG") or DEFAULT_CONFIG)


DE = frozenset("的地得")


def only_de(a: str, b: str) -> bool:
    """`b` differs from `a` only where both have one of 的 / 地 / 得."""
    return len(a) == len(b) and a != b and all(x == y or (x in DE and y in DE) for x, y in zip(a, b))


class Engine:
    """Config JSON (paths relative to the file):

    {"dict": "../dict/dict.tsv",
     "models": [{"path": "ly.binary", "weight": 0.4}, ...],
     "beam": 16, "max_candidates": 40, "word_penalty": 0.0, "eos_weight": 0.0,
     "style": "casual", "user_model": null, "typing_log": null,
     "user_dict": "userdata/userdict.tsv", "excluded_words": "userdata/excluded.tsv",
     "user_dict_bonus": 6.0,
     "neural": {"model": "neural/neural.int8.onnx", "weight": 0.3, "floor": -12.0, "threads": 2},
     "charlm": {"model": "charlm/charlm.int8.onnx", "weight": 0.5, "top": 5, "threads": 2},
     "session_cache": {"strength": 0.1, "chars": 2000, "idle_minutes": 30},
     "arbiter": {"model": "arbiter/arbiter.bin", "short_context": 20,
                 "short": {"margin": 1.5, "weight": 0.25}, "long": {"margin": 4.0, "weight": 1.0}}}

    "style" is "casual" (a lone neutral-tone ㄉㄜ is always 的) or "formal"
    (的 / 地 / 得 are chosen by the model); the default is "casual".
    "typing_log" names a local file that records committed compositions for
    later review (see typing_log.py); it is off when absent or null.
    "reading_prior" names the (character, syllable, count) table that makes a
    character less likely under a reading it seldom has; optional.
    "neural" adds the scores of the position-wise model (see neural.py) to the
    lattice; absent or null means the n-gram engine alone.
    "word_bias" maps words to a log score added wherever they are used (default
    WORD_BIAS); {} turns it off.
    "user_dict" and "excluded_words" are the user's own dictionary (userdict.py);
    each defaults to the path shown and null turns it off. "user_dict_bonus" is
    added to the score of every user word.
    "charlm" re-ranks the decoder's `top` best results with the character language
    model (see charlm.py); absent or null means no re-ranking.
    "session_cache" favours the words of recently committed text (in memory only,
    see session_cache.py); absent or null turns it off.
    "arbiter" (needs "charlm") re-decides the re-ranked choice with a small general
    language model when the best two are within "margin" of each other (arbiter.py,
    prototype/docs/llm-arbiter.md); contexts shorter than "short_context" characters use
    the "short" settings. Absent or null turns it off.
    """

    def __init__(self, config: str | Path | None = None, use_user_model: bool = True):
        path = config_path(str(config) if config else None)
        cfg = json.loads(path.read_text(encoding="utf-8"))
        base = path.parent
        self.lexicon = Lexicon((base / cfg["dict"]).resolve())
        if cfg.get("reading_prior"):
            self.lexicon.load_reading_prior((base / cfg["reading_prior"]).resolve(),
                                            cfg.get("reading_prior_weight", 1.0))
        self.lm = MixtureLM([(base / m["path"]).resolve() for m in cfg["models"]],
                            [m["weight"] for m in cfg["models"]])
        self.user = None
        if use_user_model and cfg.get("user_model"):
            user_path = Path(cfg["user_model"]).expanduser()
            self.user = UserModel(user_path if user_path.is_absolute() else base / user_path)
        self.userdict = None
        if use_user_model:
            def user_file(key: str, default: str):
                value = cfg.get(key, default)
                if not value:
                    return None
                p = Path(value).expanduser()
                return p if p.is_absolute() else base / p
            files = (user_file("user_dict", "userdata/userdict.tsv"),
                     user_file("excluded_words", "userdata/excluded.tsv"))
            if any(files):
                self.userdict = UserDict(*files)
                self.lexicon.attach(self.userdict, cfg.get("user_dict_bonus", USER_DICT_BONUS))
        self.typing_log = None
        if use_user_model and cfg.get("typing_log"):
            log_path = Path(cfg["typing_log"]).expanduser()
            self.typing_log = TypingLog(log_path if log_path.is_absolute() else base / log_path)
        self.neural = None
        self.neural_weight, self.neural_floor = 0.0, -12.0
        if cfg.get("neural"):
            self.set_neural(**{**cfg["neural"], "model": (base / cfg["neural"]["model"]).resolve()})
        self.charlm = None
        self.charlm_weight, self.charlm_top = 0.0, 5
        if cfg.get("charlm"):
            self.set_charlm(**{**cfg["charlm"], "model": (base / cfg["charlm"]["model"]).resolve()})
        self.arbiter = None
        if cfg.get("arbiter"):
            self.set_arbiter(**{**cfg["arbiter"], "model": (base / cfg["arbiter"]["model"]).resolve()})
        self.session_cache = None
        if cfg.get("session_cache"):
            self.session_cache = SessionCache(self.lexicon, self.lm, **cfg["session_cache"])
        self._decoder_args = dict(beam=cfg.get("beam", 16), max_candidates=cfg.get("max_candidates", 40),
                                  word_penalty=cfg.get("word_penalty", 0.0),
                                  eos_weight=cfg.get("eos_weight", 0.0),
                                  style=cfg.get("style", "casual"),
                                  word_bias=cfg.get("word_bias", WORD_BIAS))
        self.decoder = self.new_decoder()
        # The dictionary is millions of long-lived Python objects. Without this, every
        # full garbage collection walks all of them and a keystroke now and then takes
        # over 100 ms. Freezing moves what exists now out of the collector's sight.
        gc.collect()
        gc.freeze()

    def set_neural(self, model, weight: float = 0.3, floor: float = -12.0, threads: int = 2) -> None:
        from .neural import NeuralScorer  # imported only when used: ONNX Runtime is optional

        self.neural = NeuralScorer(model, threads)
        self.neural_weight, self.neural_floor = weight, floor

    def set_charlm(self, model, weight: float | None = None, top: int | None = None, threads: int = 2) -> None:
        """Weight and number of results re-ranked: as given, else the model's own
        settings ("rerank" in its table, one per tier), else 0.5 and 5."""
        from .charlm import CharLMScorer  # imported only when used: ONNX Runtime is optional

        self.charlm = CharLMScorer(model, threads)
        own = self.charlm.rerank
        self.charlm_weight = weight if weight is not None else own.get("weight", 0.5)
        self.charlm_top = top if top is not None else own.get("top", 5)
        # Merging hypotheses with equal n-gram state leaves near-identical results in
        # nbest(); without merging the top few are real alternatives worth re-ranking.
        if hasattr(self, "decoder"):
            self.decoder.merge = False

    def set_arbiter(self, model, short_context: int = 20, short: dict | None = None,
                    long: dict | None = None) -> None:
        from .arbiter import Arbiter

        self.arbiter = Arbiter(model)
        self.arbiter_short = short_context
        self.arbiter_settings = (short or {"margin": 1.5, "weight": 0.25}, long or {"margin": 4.0, "weight": 1.0})

    def arbitrate(self, context: str, texts: list[str], z: list[float]) -> int:
        """The index of the result to show given the combined scores `z` of `texts` (the
        re-ranker's choice unless the arbiter is on and the best two are close)."""
        pick = max(range(len(z)), key=z.__getitem__)
        if self.arbiter is None or len(z) < 2:
            return pick
        cfg = self.arbiter_settings[len(context) >= self.arbiter_short]
        top = sorted(z, reverse=True)
        if top[0] - top[1] > cfg["margin"]:
            return pick
        llm = self.arbiter.score(context, texts)
        return max(range(len(z)), key=lambda i: z[i] + cfg["weight"] * llm[i])

    def rescore(self, decoder: Decoder, context: str) -> None:
        """Refresh a decoder's model scores after its buffer changed (no-op without models)."""
        if self.neural is not None:
            scores = self.neural.score(context, decoder.syllables) if decoder.syllables else None
            decoder.rescore(scores, self.neural_weight, self.neural_floor)
        if self.charlm is not None and decoder.syllables:
            hyps = decoder.nbest(self.charlm_top)
            # The character model does not know the user's words and must not overrule
            # them: it only chooses among results that keep those of the best path.
            if len(hyps) > 1 and self.lexicon.is_user_active:
                keep = decoder.user_words(hyps[0][0])
                if keep:
                    hyps = [h for h in hyps if keep <= decoder.user_words(h[0])]
            if len(hyps) > 1:
                texts = ["".join(words) for words, _ in hyps]
                lm = self.charlm.score(context, texts)
                w = self.charlm_weight
                # The character model barely uses the words of earlier text: without the
                # recent words' bonus counted once more here it undoes them (n-gram 牠 /
                # 她 picked from the page, re-ranked back to 他; session-cache.md).
                cache = self.session_cache
                extra = [sum(cache.bonus(None, x) for x in h[0]) if cache is not None and len(cache) else 0.0
                         for h in hyps]
                pick = self.arbitrate(context, texts, [hyps[i][1] + w * lm[i] + extra[i] for i in range(len(hyps))])
                # Formal style: 的 / 地 / 得 stay as the n-gram model has them. The character
                # model learned from blogs, which write 的 for all three; in casual style the
                # three are shown as 的 anyway.
                if decoder.style == "formal" and only_de(texts[0], texts[pick]):
                    pick = 0
                decoder.choice = hyps[pick][0]

    def set_style(self, style: str) -> None:
        """Style for this engine's own decoder and for decoders created afterwards."""
        self.decoder.set_style(style)
        self._decoder_args["style"] = style

    def new_decoder(self) -> Decoder:
        """A decoder with its own buffer, sharing this engine's dictionary and models."""
        decoder = Decoder(self.lexicon, self.lm, extra_score=self._extra_score(), **self._decoder_args)
        decoder.bias_exempt = self._bias_exempt()
        decoder.merge = self.charlm is None
        return decoder

    def _bias_exempt(self):
        """word_bias (她 / 它 below 他, no 牠) is the choice without evidence. Evidence: the
        user picked the word by hand (user model), or committed it recently (session
        cache; not for CACHE_KEEPS_BIAS). See session-cache.md."""
        user, cache = self.user, self.session_cache
        if user is None and cache is None:
            return None

        def exempt(word: str) -> bool:
            if user is not None and word in user.unigrams:
                return True
            return cache is not None and word in cache and word not in CACHE_KEEPS_BIAS
        return exempt

    def _extra_score(self):
        """The decoder's added score: the user model's and the session cache's bonuses."""
        user, cache = self.user, self.session_cache
        if user is not None and cache is not None:
            return lambda prev, word: user.bonus(prev, word) + cache.bonus(prev, word)
        if user is not None:
            return user.bonus
        return cache.bonus if cache is not None else None

    def start(self, context: str = "") -> None:
        """Begin a composition; `context` is the text before the cursor (never modified)."""
        self.decoder.reset(context_state(context, self.lexicon, self.lm))

    def convert(self, syllables: list[str], context: str = "", nbest: int = 1) -> list[tuple[str, float]]:
        self.start(context)
        for s in syllables:
            self.decoder.push(s)
        self.rescore(self.decoder, context)
        show = self.decoder.show
        out = [("".join(show(words)), score) for words, score in self.decoder.nbest(max(nbest, self.charlm_top))]
        seen: set[str] = set()  # casual 地/得 -> 的 can make two results equal
        out = [r for r in out if not (r[0] in seen or seen.add(r[0]))]
        if self.decoder.choice is not None:  # the re-ranker's pick goes first
            pick = "".join(show(self.decoder.choice))
            out.sort(key=lambda r: r[0] != pick)
        return out[:nbest]

    def convert_keys(self, keys: str, layout: str = "dachen", **kw) -> list[tuple[str, float]]:
        return self.convert(LAYOUTS[layout].to_syllables(keys), **kw)

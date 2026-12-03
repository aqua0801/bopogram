"""The arbiter: a small general language model (Qwen3 architecture) that re-decides the
re-ranker's choice when the engine is unsure. Reference implementation of the engine's own
format (prototype/docs/arbiter-native.md); plain numpy, same arithmetic rules as the
character model (charlm_native.py): 8-bit integer matrix products done exactly, float32
between steps, float64 inside each step.

The score of a candidate is ln P(candidate tokens | start token + context tokens). The
context and the candidate are tokenized separately, so the context's keys and values are
computed once and serve every candidate, and the next keystroke as well (prefix cache).
"""

from __future__ import annotations

import json
import struct
import unicodedata
from pathlib import Path

import numpy as np

from .charlm_native import attention, round_half_away

MAGIC = b"BPARB\x00\x00\x01"
ALIGN = 64
PREFIX_CACHE = 8  # sequences whose state is kept (each holds every layer's keys and values)
GROUP = 128  # inputs per activation scale

F32 = np.float32
F64 = np.float64

CONTEXT_MAX = 300  # characters
CONTEXT_STEP = 150


def context_window(text: str) -> str:
    """The part of the earlier text the arbiter reads: all of it up to CONTEXT_MAX characters;
    beyond that, the cut moves only in steps of CONTEXT_STEP counted from the start of the
    text, so the cached state stays valid while text is appended (keeps 150-300 characters)."""
    if len(text) <= CONTEXT_MAX:
        return text
    return text[(len(text) // CONTEXT_STEP - 1) * CONTEXT_STEP:]


# -- tokenizer ---------------------------------------------------------------------------

def _bytes_to_unicode() -> dict[int, str]:
    """Byte-level BPE's printable stand-in for each byte."""
    keep = list(range(ord("!"), ord("~") + 1)) + list(range(0xA1, 0xAD)) + list(range(0xAE, 0x100))
    table, extra = {}, 0
    for b in range(256):
        if b in keep:
            table[b] = chr(b)
        else:
            table[b] = chr(256 + extra)
            extra += 1
    return table


BYTE_CHAR = _bytes_to_unicode()
NOT_WHITE = "\x1c\x1d\x1e\x1f"  # str.isspace() says yes, Unicode White_Space says no


def _space(c: str) -> bool:
    return c.isspace() and c not in NOT_WHITE


def _letter(c: str) -> bool:
    return unicodedata.category(c)[0] == "L"


def _number(c: str) -> bool:
    return unicodedata.category(c)[0] == "N"


def _other(c: str) -> bool:
    return not (_space(c) or _letter(c) or _number(c))


CONTRACTIONS = ("'s", "'t", "'re", "'ve", "'m", "'ll", "'d")


def pretokenize(text: str) -> list[str]:
    """Split as the regular expression
        (?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\r\\n\\p{L}\\p{N}]?\\p{L}+|\\p{N}| ?[^\\s\\p{L}\\p{N}]+[\\r\\n]*
        |\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+
    does (first alternative that matches at each position), written out by hand."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        j = 0
        low = text[i:i + 3].lower()
        for con in CONTRACTIONS:
            if low.startswith(con):
                j = i + len(con)
                break
        if not j and (_letter(c) or (c not in "\r\n" and not _number(c) and i + 1 < n and _letter(text[i + 1]))):
            j = i + 1
            while j < n and _letter(text[j]):
                j += 1
        if not j and _number(c):
            j = i + 1
        if not j:
            k = i + 1 if c == " " and i + 1 < n and _other(text[i + 1]) else i
            if _other(text[k]):
                j = k + 1
                while j < n and _other(text[j]):
                    j += 1
                while j < n and text[j] in "\r\n":
                    j += 1
        if not j and _space(c):
            e = i
            while e < n and _space(text[e]):
                e += 1
            last = max((r for r in range(i, e) if text[r] in "\r\n"), default=-1)
            if last >= 0:
                j = last + 1
            elif e == n or e - i == 1:
                j = e
            else:
                j = e - 1
        if not j:
            j = i + 1
        out.append(text[i:j])
        i = j
    return out


class Tokenizer:
    def __init__(self, path: str | Path):
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        self.vocab: dict[str, int] = d["vocab"]
        self.rank = {tuple(m.split(" ")): r for r, m in enumerate(d["merges"])}
        self._cache: dict[str, list[int]] = {}

    def _bpe(self, piece: str) -> list[int]:
        hit = self._cache.get(piece)
        if hit is not None:
            return hit
        word = [BYTE_CHAR[b] for b in piece.encode("utf-8")]
        while len(word) > 1:
            best, at = None, None
            for k in range(len(word) - 1):
                r = self.rank.get((word[k], word[k + 1]))
                if r is not None and (best is None or r < best):
                    best, at = r, k
            if best is None:
                break
            a, b = word[at], word[at + 1]
            merged, k = [], 0
            while k < len(word):
                if k < len(word) - 1 and word[k] == a and word[k + 1] == b:
                    merged.append(a + b)
                    k += 2
                else:
                    merged.append(word[k])
                    k += 1
            word = merged
        ids = [self.vocab[w] for w in word]
        self._cache[piece] = ids
        return ids

    def encode(self, text: str) -> list[int]:
        text = unicodedata.normalize("NFC", text)
        return [t for p in pretokenize(text) for t in self._bpe(p)]


# -- model -------------------------------------------------------------------------------

def quantize_groups(x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per position and group of GROUP inputs: (q as float32 integers in [-127, 127],
    scale [positions, groups] as float32), scale = max|group| / 127 (0 counts as 1 when dividing)."""
    m, d = x.shape
    g = x.reshape(m, d // GROUP, GROUP).astype(F64)
    scale = (np.abs(g).max(axis=-1) / 127.0).astype(F32)
    safe = np.where(scale == 0, F32(1), scale).astype(F64)
    q = np.clip(round_half_away(g / safe[..., None]), -127, 127)
    return q.reshape(m, d).astype(F32), scale


class QLinear:
    """y = W x with W as 8-bit rows and a float32 scale per row; x quantized per position in
    groups of GROUP inputs. Per group the integer sum is exact (at most 127 * 127 * 128, below
    2**24, so float32 gives it exactly); the groups are added in order in float64:
        y[j] = (sum over groups g of acc[g, j] * sx[g]) * scale[j]"""

    def __init__(self, q: np.ndarray, scale: np.ndarray):
        self.qt = q.astype(F32).T.copy()  # [in, out]
        self.scale = scale.astype(F64)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        qx, sx = quantize_groups(x)
        acc = np.zeros((x.shape[0], self.qt.shape[1]), dtype=F64)
        for g in range(sx.shape[1]):
            c = slice(g * GROUP, (g + 1) * GROUP)
            acc += (qx[:, c] @ self.qt[c]).astype(F64) * sx[:, g].astype(F64)[:, None]
        return (acc * self.scale[None, :]).astype(F32)


def rms_norm(x: np.ndarray, w: np.ndarray, eps: float) -> np.ndarray:
    x = x.astype(F64)
    return (x / np.sqrt((x * x).mean(axis=-1, keepdims=True) + eps) * w).astype(F32)


def silu_mul(g: np.ndarray, u: np.ndarray) -> np.ndarray:
    g = g.astype(F64)
    return (g / (1.0 + np.exp(-g)) * u.astype(F64)).astype(F32)


class Arbiter:
    def __init__(self, path: str | Path, tokenizer: str | Path | None = None):
        path = Path(path)
        raw = path.read_bytes()
        if raw[:8] != MAGIC:
            raise ValueError(f"{path}: not an arbiter model in the engine's format")
        (n,) = struct.unpack("<I", raw[8:12])
        head = json.loads(raw[12:12 + n].decode("utf-8"))
        start = (12 + n + ALIGN - 1) // ALIGN * ALIGN
        t = {}
        for e in head["tensors"]:
            dt = np.int8 if e["dtype"] == "i8" else F32
            t[e["name"]] = np.frombuffer(raw, dt, int(np.prod(e["shape"])), start + e["offset"]).reshape(e["shape"])
        self.head = head
        self.tok = Tokenizer(tokenizer or path.with_name("arbiter-tokenizer.json"))
        self.start = head["start"]
        self.eps = head["rms_eps"]
        self.nh, self.nkv, self.dh = head["n_heads"], head["n_kv_heads"], head["head_dim"]
        self.emb_q, self.emb_scale = t["emb.q"], t["emb.scale"]
        self.out = QLinear(t["emb.q"], t["emb.scale"])
        half = self.dh // 2
        self.inv_freq = 1.0 / (float(head["rope_theta"]) ** (np.arange(half, dtype=F64) * 2 / self.dh))
        self.layers = []
        for i in range(head["n_layers"]):
            g = lambda k: t[f"{i}.{k}"]
            self.layers.append({
                "attn_norm": g("attn_norm.w"), "mlp_norm": g("mlp_norm.w"),
                "q_norm": g("q_norm.w"), "k_norm": g("k_norm.w"),
                **{k: QLinear(g(k + ".q"), g(k + ".scale")) for k in ("q", "k", "v", "o", "gate", "up", "down")},
            })
        self.norm = t["norm.w"]
        self._cache: list[tuple[tuple[int, ...], dict]] = []
        self.trace: list[np.ndarray] | None = None  # set to [] to record x after the embedding and each layer

    def rope(self, x: np.ndarray, positions: np.ndarray) -> np.ndarray:
        """x: [m, heads, dh]. Rotates (x[j], x[j + dh/2]) by position x inv_freq[j]."""
        ang = positions.astype(F64)[:, None] * self.inv_freq[None, :]
        cos, sin = np.cos(ang)[:, None, :], np.sin(ang)[:, None, :]
        half = self.dh // 2
        a, b = x[..., :half].astype(F64), x[..., half:].astype(F64)
        return np.concatenate([a * cos - b * sin, b * cos + a * sin], axis=-1).astype(F32)

    # -- prefix cache --------------------------------------------------------------------
    def _state(self, seq: tuple[int, ...]) -> tuple[dict | None, int]:
        best, n = None, 0
        for key, st in self._cache:
            k = 0
            for a, b in zip(key, seq):
                if a != b:
                    break
                k += 1
            if k > n:
                best, n = st, k
        return best, n

    def _extend(self, seq: tuple[int, ...]) -> dict:
        """Per layer keys (after RoPE) and values, and the final normalized hidden vector,
        for every position of `seq`."""
        old, n = self._state(seq)
        n = min(n, len(seq))
        if old is not None and n == len(seq) and len(old["x"]) == n:
            return old
        # `seq` is a proper prefix of a cached sequence: recompute its last position, so
        # there is always at least one new position (the result is the same either way).
        n = min(n, len(seq) - 1)
        lp = np.full(len(seq) - 1, np.nan)
        if old is not None and n > 1:
            lp[:n - 1] = old["lp"][:n - 1]
        ids = np.array(seq[n:], dtype=np.int64)
        m = len(ids)
        pos = np.arange(n, len(seq))
        x = (self.emb_q[ids].astype(F64) * self.emb_scale[ids].astype(F64)[:, None]).astype(F32)
        group = self.nh // self.nkv
        if self.trace is not None:
            self.trace.append(x.copy())
        ks, vs = [], []
        for li, L in enumerate(self.layers):
            h = rms_norm(x, L["attn_norm"], self.eps)
            q = rms_norm(L["q"](h).reshape(m, self.nh, self.dh), L["q_norm"], self.eps)
            k = rms_norm(L["k"](h).reshape(m, self.nkv, self.dh), L["k_norm"], self.eps)
            v = L["v"](h).reshape(m, self.nkv, self.dh)
            q, k = self.rope(q, pos), self.rope(k, pos)
            if old is not None and n:
                k = np.concatenate([old["k"][li][:n], k])
                v = np.concatenate([old["v"][li][:n], v])
            ks.append(k)
            vs.append(v)
            visible = np.arange(len(k))[None, :] <= (n + np.arange(m))[:, None]
            a = np.empty((m, self.nh * self.dh), dtype=F32)
            for hd in range(self.nh):
                kv = hd // group
                a[:, hd * self.dh:(hd + 1) * self.dh] = attention(q[:, hd], k[:, kv], v[:, kv], visible, self.dh)
            x = x + L["o"](a)
            h = rms_norm(x, L["mlp_norm"], self.eps)
            x = x + L["down"](silu_mul(L["gate"](h), L["up"](h)))
            if self.trace is not None:
                self.trace.append(x.copy())
        xn = rms_norm(x, self.norm, self.eps)
        if old is not None and n:
            xn = np.concatenate([old["x"][:n], xn])
        st = {"k": ks, "v": vs, "x": xn, "lp": lp}
        self._cache.append((seq, st))
        if len(self._cache) > PREFIX_CACHE:
            self._cache.pop(0)
        return st

    def logp(self, seq: list[int], first: int) -> float:
        """Sum of ln P(seq[i + 1] | seq[: i + 1]) for i = first .. len(seq) - 2, added in
        that order in float64."""
        st = self._extend(tuple(seq))
        lp = st["lp"]
        todo = [i for i in range(first, len(seq) - 1) if np.isnan(lp[i])]
        if todo:
            logits = self.out(st["x"][todo]).astype(F64)
            top = logits.max(axis=1, keepdims=True)
            lse = np.log(np.exp(logits - top).sum(axis=1)) + top[:, 0]
            lp[todo] = logits[np.arange(len(todo)), [seq[i + 1] for i in todo]] - lse
        total = 0.0
        for i in range(first, len(seq) - 1):
            total += float(lp[i])
        return total

    def sequences(self, context: str, texts: list[str]) -> tuple[list[list[int]], int]:
        """Token sequences [start] + context + candidate, and the index of the last context
        token (candidate tokens are predicted from there on)."""
        ctx = [self.start] + self.tok.encode(context_window(context))
        return [ctx + self.tok.encode(t) for t in texts], len(ctx) - 1

    def score(self, context: str, texts: list[str]) -> list[float]:
        seqs, first = self.sequences(context, texts)
        return [self.logp(s, first) for s in seqs]

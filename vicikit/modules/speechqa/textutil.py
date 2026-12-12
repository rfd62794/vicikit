"""Text helpers: normalisation, fuzzy phrase spotting robust to ASR errors, lexicon sentiment."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Iterable, List, Optional, Sequence, Tuple

_WORD = re.compile(r"[a-z0-9']+")
_NUM = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
        "8": "eight", "9": "nine", "10": "ten"}


def words(text: str) -> List[str]:
    out = []
    for w in _WORD.findall((text or "").lower().replace("’", "'")):
        out.append(_NUM.get(w, w))
    return out


def norm(text: str) -> str:
    return " ".join(words(text))


def phrase_score(text: str, phrase: str) -> float:
    """Best fuzzy similarity (0..1) between ``phrase`` and any same-length word window of ``text``.

    Exact containment scores 1.0. Windows of len(phrase)±1 words are compared character-wise, which
    tolerates the substitutions a small ASR model makes ("brightline" -> "bright line")."""
    tw, pw = words(text), words(phrase)
    if not pw or not tw:
        return 0.0
    t, p = " ".join(tw), " ".join(pw)
    if f" {p} " in f" {t} ":
        return 1.0
    best = 0.0
    n = len(pw)
    for size in {max(1, n - 1), n, n + 1}:
        for i in range(0, max(1, len(tw) - size + 1)):
            r = SequenceMatcher(None, " ".join(tw[i:i + size]), p, autojunk=False).ratio()
            if r > best:
                best = r
                if best >= 0.999:
                    return best
    return best


def find_phrase(text: str, phrases: Iterable[str], threshold: float = 0.82) -> Optional[Tuple[str, float]]:
    """First phrase (by best score) at or above ``threshold``; None if nothing matches."""
    best: Optional[Tuple[str, float]] = None
    for ph in phrases:
        s = phrase_score(text, ph)
        if s >= threshold and (best is None or s > best[1]):
            best = (ph, s)
    return best


def wer(ref: str, hyp: str) -> float:
    """Word error rate (Levenshtein over words)."""
    r, h = words(ref), words(hyp)
    if not r:
        return 0.0 if not h else 1.0
    prev = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        cur = [i] + [0] * len(h)
        for j in range(1, len(h) + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (r[i - 1] != h[j - 1]))
        prev = cur
    return prev[-1] / len(r)


POSITIVE = set("""great good wonderful perfect thanks thank appreciate happy glad love excellent awesome sure absolutely
helpful nice fantastic yes interested sounds pleasure welcome understand fair definitely""".split())
NEGATIVE = set("""no not never annoying annoyed waste stop angry ridiculous terrible awful hate bad scam rude stupid
problem unhappy frustrated frustrating worst useless leave alone harassing complaint lying liar cancel busy
wrong pushy whatever""".split())
NEGATORS = {"not", "no", "never", "don't", "isn't", "wasn't", "can't", "won't", "didn't"}


def sentiment(text: str) -> float:
    """Lexicon polarity in [-1, 1] with simple negation flipping (no model download needed)."""
    ws = words(text)
    if not ws:
        return 0.0
    score, hits = 0.0, 0
    for i, w in enumerate(ws):
        v = 1.0 if w in POSITIVE else -1.0 if w in NEGATIVE else 0.0
        if w in NEGATORS:
            continue
        if v and i > 0 and ws[i - 1] in NEGATORS:
            v = -v
        if v:
            score += v
            hits += 1
    return 0.0 if not hits else max(-1.0, min(1.0, score / (hits + 2)))

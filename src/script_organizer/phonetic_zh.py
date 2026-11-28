"""Zero-dependency Chinese phonetic / pinyin similarity helpers for ASR-to-script matching."""
from __future__ import annotations

import array
import base64
import zlib
from difflib import SequenceMatcher
from functools import lru_cache

from ._zh_pinyin_table import SYLLABLES, TABLE_B85

_TABLE: array.array[int] | None = None


def _get_table() -> array.array[int]:
    global _TABLE
    if _TABLE is None:
        raw = zlib.decompress(base64.b85decode(TABLE_B85.encode("ascii")))
        arr = array.array("H")
        arr.frombytes(raw)
        _TABLE = arr
    return _TABLE


@lru_cache(maxsize=4096)
def to_pinyin_tokens(text: str) -> tuple[str, ...]:
    table = _get_table()
    tokens: list[str] = []
    ascii_buf: list[str] = []
    for ch in str(text or ""):
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF:
            if ascii_buf:
                tokens.append("".join(ascii_buf))
                ascii_buf.clear()
            idx = table[cp - 0x4E00]
            syl = SYLLABLES[idx] if 0 < idx < len(SYLLABLES) else ch
            tokens.append(syl)
        elif ch.isascii() and ch.isalnum():
            ascii_buf.append(ch.lower())
        else:
            if ascii_buf:
                tokens.append("".join(ascii_buf))
                ascii_buf.clear()
    if ascii_buf:
        tokens.append("".join(ascii_buf))
    return tuple(tokens)


def _fuzzy_syllable(syl: str) -> str:
    if not syl or not syl.isascii() or not syl.isalpha():
        return syl
    if syl.startswith(("zh", "ch", "sh")):
        syl = syl[0] + syl[2:]
    elif syl.startswith("l") and len(syl) > 1:
        syl = "n" + syl[1:]
    if syl.endswith(("ang", "eng", "ing")) and len(syl) > 3:
        syl = syl[:-1]
    return syl


@lru_cache(maxsize=4096)
def to_fuzzy_tokens(text: str) -> tuple[str, ...]:
    return tuple(_fuzzy_syllable(tok) for tok in to_pinyin_tokens(text))


def phonetic_ngrams(text: str, size: int = 2) -> list[str]:
    tokens = to_fuzzy_tokens(text)
    if size <= 0 or len(tokens) < size:
        return []
    return ["_".join(tokens[i : i + size]) for i in range(len(tokens) - size + 1)]


def _ordered_bigram_coverage(left: tuple[str, ...], right: tuple[str, ...]) -> float:
    if len(left) < 2 or len(right) < 2:
        return 0.0
    right_grams = ["_".join(right[i : i + 2]) for i in range(len(right) - 1)]
    left_grams = ["_".join(left[i : i + 2]) for i in range(len(left) - 1)]
    cursor = 0
    hits = 0
    for gram in left_grams:
        try:
            pos = right_grams.index(gram, cursor)
        except ValueError:
            try:
                pos = right_grams.index(gram)
            except ValueError:
                continue
        hits += 1
        cursor = min(len(right_grams), pos + 1)
    return hits / len(left_grams)


def _token_seq_sim(left: tuple[str, ...], right: tuple[str, ...]) -> float:
    if not left or not right:
        return 0.0
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    ratio = matcher.ratio()
    lcs_len = sum(block.size for block in matcher.get_matching_blocks())
    lcs = lcs_len / max(1, min(len(left), len(right)))
    ordered = _ordered_bigram_coverage(left, right)
    return ratio * 0.45 + lcs * 0.35 + ordered * 0.20


def phonetic_similarity(left: str, right: str) -> float:
    p_left = to_pinyin_tokens(left)
    p_right = to_pinyin_tokens(right)
    if not p_left or not p_right:
        return 0.0
    exact_sim = _token_seq_sim(p_left, p_right)
    f_left = to_fuzzy_tokens(left)
    f_right = to_fuzzy_tokens(right)
    fuzzy_sim = _token_seq_sim(f_left, f_right)
    return exact_sim * 0.65 + fuzzy_sim * 0.35


__all__ = [
    "phonetic_ngrams",
    "phonetic_similarity",
    "to_fuzzy_tokens",
    "to_pinyin_tokens",
]

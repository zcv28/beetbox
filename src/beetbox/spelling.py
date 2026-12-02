"""Names as uploaders spell them: in their own script, romanized, or read out in romaji.

A release known only by its Japanese name ("ぴ") is often shared under a romanized
one ("Nanawo Akari - pi"). When no romanized name is known, a machine reading
(cutlet) stands in for it, both to search with and to recognise the folder.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from .discography import written

# Katakana to hiragana, so "ピ" and "ぴ" are the same name.
_KATA = {c: c - 0x60 for c in range(0x30A1, 0x30F7)}
_WORD = re.compile(r"[^\W_]+")


def key(text: str) -> str:
    """Text reduced for matching: NFKC, casefolded, katakana as hiragana."""
    return unicodedata.normalize("NFKC", text or "").casefold().translate(_KATA)


def _weight(s: str) -> int:
    # A kana or kanji says about as much as two Latin letters.
    return sum(2 if ord(c) >= 0x2E80 else 1 for c in s)


def in_path(name: str, path: str) -> bool:
    """Is the name in the path? Long names anywhere in it, short ones ("pi", "ぴ",
    "OK") only as whole words, so "pi" doesn't match "Spirits"."""
    words = _WORD.findall(key(name))
    if not words:
        return False
    p = key(path)
    joined = "".join(words)
    if _weight(joined) >= 4:
        return joined in "".join(_WORD.findall(p))
    pattern = r"[\W_]*".join(map(re.escape, words))
    return re.search(rf"(?<![^\W_]){pattern}(?![^\W_])", p) is not None


@lru_cache(maxsize=512)
def reading(text: str) -> str:
    """The romaji reading of a name written in Japanese, or ""."""
    if not written(text):
        return ""
    from .romanize import reading as machine

    return machine(text)


def romanized(*names: str) -> str:
    """The first of the names not in its own script; else a reading of the first; else ""."""
    names = tuple(n for n in names if n)
    for n in names:
        if not written(n):
            return n
    return reading(names[0]) if names else ""

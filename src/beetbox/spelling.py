"""Names as uploaders spell them: in their own script, romanized, or read out in romaji.

A release known only by its Japanese name ("ぴ") is often shared under a romanized
one ("Nanawo Akari - pi"). When no romanized name is known, a machine reading
(cutlet) stands in for it, both to search with and to recognise the folder.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from unidecode import unidecode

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


# Hangul syllables take their letters apart by number: first, middle, last.
_FIRST = [
    "g",
    "kk",
    "n",
    "d",
    "tt",
    "r",
    "m",
    "b",
    "pp",
    "s",
    "ss",
    "_",
    "j",
    "jj",
    "ch",
    "k",
    "t",
    "p",
    "h",
]
_MIDDLE = [
    "a",
    "ae",
    "ya",
    "yae",
    "eo",
    "e",
    "yeo",
    "ye",
    "o",
    "wa",
    "wae",
    "oe",
    "yo",
    "u",
    "wo",
    "we",
    "wi",
    "yu",
    "eu",
    "ui",
    "i",
]
_LAST = [
    "_",
    "k",
    "k",
    "k",
    "n",
    "n",
    "n",
    "t",
    "l",
    "k",
    "m",
    "l",
    "l",
    "l",
    "p",
    "l",
    "m",
    "p",
    "p",
    "t",
    "t",
    "ng",
    "t",
    "t",
    "k",
    "t",
    "p",
    "t",
]
_HANGUL = re.compile(r"[가-힣]")
_OTHER = re.compile(r"[\u0370-\u052f]+")  # Greek and Cyrillic


def _hangul(m: re.Match) -> str:
    n = ord(m.group()) - 0xAC00
    return (_FIRST[n // 588] + _MIDDLE[n % 588 // 28] + _LAST[n % 28]).replace("_", "")


def foreign(text: str) -> bool:
    """Is a name written in anything but Latin letters?"""
    from .romanize import is_latin

    return not is_latin(text)


@lru_cache(maxsize=512)
def reading(text: str) -> str:
    """A name written in Japanese, Korean, Cyrillic or Greek read out in Latin letters,
    or "" when there is nothing to read."""
    if not text or text.isascii():
        return ""
    s = _HANGUL.sub(_hangul, unicodedata.normalize("NFC", text))
    s = _OTHER.sub(lambda m: unidecode(m.group()).replace("'", ""), s)
    if written(s):
        from .romanize import reading as machine

        s = machine(s) or s
    return s if s != text else ""


def shortened(romaji: str) -> str:
    """Romaji with its long vowels written short, as many do: Tosaku for Tousaku."""
    return re.sub(r"(?<=[Oo])[uo]|(?<=[Uu])u", "", plain(romaji))


def plain(text: str) -> str:
    """Latin letters without their accents: Bjork, Sigur Ros."""
    out = unicodedata.normalize("NFKD", text or "")
    out = "".join(c for c in out if not 0x300 <= ord(c) < 0x370)
    return unicodedata.normalize("NFC", out)


def romanized(*names: str) -> str:
    """The first of the names not in its own script; else a reading of the first; else ""."""
    names = tuple(n for n in names if n)
    for n in names:
        if not foreign(n):
            return n
    return reading(names[0]) if names else ""

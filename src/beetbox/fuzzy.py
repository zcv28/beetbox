"""How well a release fits what was typed, whatever alphabet either is written in.

Names are compared by how they sound in Latin letters, spelled loosely: "盗作",
"Tousaku" and "tōsaku" are one name, and so are "Молчат Дома" and "molchat doma". What
was typed is usually an artist and a title in one line, so the artist's part is found
first (by any of their names) and the rest is compared with the titles.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher
from functools import lru_cache

from unidecode import unidecode

from . import spelling

_WORD = re.compile(r"[^\W_]+")
# Spellings of the same Japanese sounds, after long vowels are cut short.
_SAME = (
    ("wo", "o"), ("dzu", "zu"), ("du", "zu"), ("tsu", "tu"), ("shi", "si"), ("chi", "ti"),
    ("fu", "hu"), ("ji", "zi"), ("mb", "nb"), ("mp", "np"),
)  # fmt: skip
# Where a subtitle or an edition starts: "Title ~sub~", "Title (Deluxe)", "Title: sub".
SUBTITLE = re.compile(r"\s*[~～〜(（\[【「:：]|\s[-–—]\s*")
SURE = 0.95  # an artist and a title that both fit


def words(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text or ""))


def _loose(text: str) -> str:
    """Letters and digits only, without accents, long vowels cut short."""
    s = "".join(words(text)).casefold()
    if any(ord(c) >= 0x370 for c in s):  # not in Latin letters: as it is
        return spelling.key(s)
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = s.replace("ou", "o")
    s = re.sub(r"([aeiou])\1+", r"\1", s)
    for a, b in _SAME:
        s = s.replace(a, b)
    return s


@lru_cache(maxsize=4096)
def sounds(text: str) -> frozenset[str]:
    """The ways a name may be spelled: as written, and read out in Latin letters
    (Japanese by its reading; any other script, and kanji that may be Chinese, letter
    by letter)."""
    out = {_loose(text)}
    if not (text or "").isascii():
        out |= {_loose(spelling.reading(text)), _loose(unidecode(text))}
    return frozenset(out - {""})


def close(a: str, names: Iterable[str]) -> float:
    """How alike what was typed is to the closest of ``names``: 1 the same, 0 nothing alike."""
    best = 0.0
    mine = sounds(a)
    for name in names:
        for x in mine:
            for y in sounds(name or ""):
                if x == y:
                    return 1.0
                if len(x) >= 3 and x in y:
                    # "Discovery" for "Discovery (Deluxe Edition)"; not the other way
                    # round, or a title of one word would fit any line that has it.
                    r = 0.55 + 0.35 * len(x) / len(y)
                else:
                    # Readings differ by a letter or two; less alike is another name.
                    r = 0.9 * SequenceMatcher(None, x, y, autojunk=False).ratio()
                best = max(best, r)
    return best if best >= 0.55 else 0.0


def _title(typed: str, titles: list[str]) -> float:
    """close(), where a title without its subtitle or edition is nearly the title."""
    main = [m for t in titles if (m := SUBTITLE.split(t, maxsplit=1)[0].strip()) and m != t]
    return max(close(typed, titles), 0.97 * (close(typed, main) == 1))


def in_path(name: str, path: str) -> bool:
    """spelling.in_path, or the name spelled another way there: "Tōsaku" for Tousaku."""
    if spelling.in_path(name, path):
        return True
    x = _loose(name)
    return len(x) >= 6 and x.isascii() and x in _loose(spelling.plain(path))


def without(text: str, names: Iterable[str]) -> str | None:
    """What is left of ``text`` without the artist, named at its start or end by any of
    ``names`` (family name first or last); None when it doesn't name them."""
    parts = (text or "").split()
    known: set[str] = set()
    for name in names:
        known |= sounds(name)
        turned = words(name)[::-1]
        if 2 <= len(turned) <= 3:
            known |= sounds(" ".join(turned))
    if not parts or not known:
        return None
    for n in range(len(parts), 0, -1):
        if sounds(" ".join(parts[:n])) & known:
            return " ".join(parts[n:])
        if sounds(" ".join(parts[-n:])) & known:
            return " ".join(parts[:-n])
    # Written without a space in between: 米津玄師BOOTLEG.
    if any(ord(c) >= 0x2E80 for c in text):
        whole = " ".join(parts)
        for n in range(len(whole) - 1, 1, -1):
            if _loose(whole[:n]) in known:
                return whole[n:].strip()
    return None


def score(text: str, artists: Iterable[str], titles: Iterable[str]) -> float:
    """How well a release or track fits what was typed. 1: its artist and its title;
    0.9: exactly its title; under 0.4: only its artist."""
    titles = [t for t in titles if t]
    alone = 0.9 * _title(text, titles)
    rest = without(text, [a for a in artists if a])
    if rest is None:
        return alone
    if not rest:
        return max(alone, 0.7)
    fits = _title(rest, titles)
    # Only the artist: the more of the line their name takes, the likelier it is them.
    return max(alone, 0.4 + 0.6 * fits if fits else 0.4 * (1 - len(rest) / len(text)))

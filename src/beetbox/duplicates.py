"""Albums the library may have twice.

    same      the same release, or the same artist and title (in Japanese and in romaji
              count as one)
    edition   the same album, apart from what is in brackets ("(Deluxe Edition)"), or two
              releases of one MusicBrainz release group

Discs or volumes filed as albums of their own ("Best (Disc 1)") are not duplicates. Which
one to keep is yours to say; the better copy is only pointed out.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Any

from . import health, spelling
from .discography import BRACKETS, bare, norm
from .state import State
from .upgrades import LOSSY

DISMISS_KIND = "duplicate"
SAME, EDITION = "same", "edition"
KINDS = {SAME: "The same album", EDITION: "Two editions"}
# What sets the parts of one album apart: "disc 2", "vol.3", "上巻".
PART = re.compile(
    r"(?:dis[ck]|cd|vol(?:ume)?|part|pt|side)[\s.#]*([0-9]+|[a-d]\b)|([上中下前後])[巻編]?$", re.I
)


def _part(title: str) -> str:
    """Which part of an album a title is, by what its brackets say."""
    found = []
    for b in BRACKETS.findall(unicodedata.normalize("NFKC", title or "")):
        inner = b.strip(" ()[]{}「」【】〔〕")
        m = PART.search(inner)
        if m or inner.isdigit():
            found.append((m.group(1) or m.group(2)) if m else inner)
    return "/".join(found).lower()


def _keys(a: dict[str, Any]) -> list[tuple[str, tuple]]:
    """What another album has to share to be a duplicate: [(kind, key)]."""
    out: list[tuple[str, tuple]] = []
    if a["release"]:
        out.append((SAME, ("id", a["release"])))
    if a["group"]:
        out.append((EDITION, ("group", a["group"])))
    artists = {norm(n) for n in (a["albumartist"], a["artist_original"])} - {""}
    # The part by the title as written: a reading of it says "Joukan", not "上巻".
    titles = [(t, _part(t)) for t in (a["album"], a["original"]) if t]
    titles += [(r, part) for t, part in titles if (r := spelling.reading(t))]
    for artist in artists:
        for t, part in titles:
            if norm(t):
                out.append((SAME, ("name", artist, norm(t))))
                out.append((EDITION, ("bare", artist, bare(t), part)))
    return out


def _albums(lib: Any) -> dict[int, dict[str, Any]]:
    out = {}
    for a in lib.albums():
        out[a.id] = {
            "id": a.id,
            "albumartist": a.albumartist or "",
            "artist_original": a.get("albumartist_original") or "",
            "album": a.album or "",
            "original": a.get("album_original") or "",
            "year": a.year or "",
            "release": str(a.mb_albumid or ""),
            "group": str(a.mb_releasegroupid or ""),
            "added": a.added,
            **{"tracks": 0, "kbps": 0, "lossless": 0, "formats": set(), "length": 0.0},
        }
    with lib.transaction() as tx:
        for album, fmt, rate, length in tx.query(
            "SELECT album_id, format, bitrate, length FROM items WHERE album_id IS NOT NULL"
        ):
            if a := out.get(album):
                a["tracks"] += 1
                a["kbps"] += int(rate or 0)
                a["lossless"] += (fmt or "").upper() not in LOSSY
                a["formats"].add(fmt or "?")
                a["length"] += float(length or 0)
    return {i: a for i, a in out.items() if a["tracks"]}


def key(ids: list[int]) -> str:
    return ",".join(str(i) for i in sorted(ids))


def find(lib: Any, state: State) -> dict[str, Any]:
    """Groups of albums that may be one, the surest first."""
    albums = _albums(lib)
    holders: dict[tuple, list[int]] = defaultdict(list)
    kinds: dict[tuple, str] = {}
    for a in albums.values():
        for kind, k in _keys(a):
            kinds[k] = kind
            if a["id"] not in holders[k]:
                holders[k].append(a["id"])
    parent = {i: i for i in albums}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    links: list[tuple[int, str]] = []
    for k, ids in holders.items():
        for other in ids[1:]:
            parent[root(other)] = root(ids[0])
        if len(ids) > 1:
            links.append((ids[0], kinds[k]))
    sure = {root(i) for i, kind in links if kind == SAME}
    groups: dict[int, list[dict]] = defaultdict(list)
    for i, a in albums.items():
        groups[root(i)].append(a)
    broken = health.problems(lib, state)
    dismissed, hidden, out = state.dismissed(DISMISS_KIND), 0, []
    for r, members in groups.items():
        if len(members) < 2:
            continue
        ids = key([a["id"] for a in members])
        if ids in dismissed:
            hidden += 1
            continue
        for a in members:
            a["kbps"] = round(a["kbps"] / a["tracks"] / 1000)
            a["all_lossless"] = a["lossless"] == a["tracks"]
            a["problems"] = broken.get(a["id"], {})
        members.sort(key=_worth, reverse=True)
        # Only said when it is better by something, not for being the first of two alike.
        members[0]["best"] = _worth(members[0])[:4] > _worth(members[1])[:4]
        out.append({"kind": SAME if r in sure else EDITION, "key": ids, "albums": members})
    out.sort(key=lambda g: (g["kind"] != SAME, g["albums"][0]["albumartist"].casefold(), g["key"]))
    return {"groups": out, "dismissed": hidden}


def _worth(a: dict[str, Any]) -> tuple:
    """A better copy sorts higher: whole, with more tracks, lossless, the higher bitrate."""
    sound = not (a["problems"].keys() & {health.DAMAGED, health.GONE})
    real = a["all_lossless"] and health.FAKE not in a["problems"]
    return (sound, a["tracks"], real, 0 if real else a["kbps"], -(a["added"] or 0))

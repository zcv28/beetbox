"""Albums worth replacing with a better copy.

Read straight from the beets library, so the list is always current:

* ``lossy``: tracks in a lossy format (MP3, AAC, Vorbis, Opus, WMA, ...).
* ``bitrate``: lossy tracks below a usable bitrate (a subset of ``lossy``).
* ``incomplete``: fewer tracks than the track or disc totals say.
* ``mixed``: tracks in more than one format.

From the check of the library's files (health.py), when that is on:

* ``damaged``, ``gone``: a file that can't be read through, or isn't there.
* ``fake``: saved as lossless, but likely made from a lossy file.

Low-resolution and missing covers are already listed on the Artwork page.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import acquire, health
from .state import State

LOSSY = {"MP3", "AAC", "OGG", "OPUS", "WINDOWS MEDIA", "MUSEPACK"}
# Average bitrate (kbps) below which a lossy album is worth replacing.
LOW_KBPS = {"OPUS": 96}
LOW_KBPS_DEFAULT = 192

REASONS = {
    "damaged": "Damaged",
    "gone": "Files gone",
    "lossy": "Lossy",
    "bitrate": "Low bitrate",
    "incomplete": "Incomplete",
    "mixed": "Mixed formats",
    "fake": "Maybe lossy inside",
}
# What is worth getting without asking: a "fake" is a guess, and "mixed" is often on purpose.
AUTOMATIC = ("damaged", "gone", "incomplete", "bitrate", "lossy")
BROKEN = ("damaged", "gone")


def dismiss_key(album_id: int, reason: str) -> str:
    return f"{album_id}:{reason}"


def _albums(lib: Any) -> tuple[dict[int, dict], dict[int, list[tuple]]]:
    with lib.transaction() as tx:
        albums = {
            r[0]: {"id": r[0], "albumartist": r[1], "album": r[2], "year": r[3]}
            for r in tx.query("SELECT id, albumartist, album, year FROM albums")
        }
        items: dict[int, list[tuple]] = defaultdict(list)
        for r in tx.query(
            "SELECT album_id, format, bitrate, track, tracktotal, disc, disctotal "
            "FROM items WHERE album_id IS NOT NULL"
        ):
            items[r[0]].append(r[1:])
    return albums, items


def _issues(tracks: list[tuple]) -> dict[str, str]:
    out: dict[str, str] = {}
    formats: dict[str, list[int]] = defaultdict(list)
    for fmt, bitrate, *_ in tracks:
        formats[(fmt or "?").upper()].append(int(bitrate or 0))
    lossy = {f: rates for f, rates in formats.items() if f in LOSSY}
    if lossy:
        parts = []
        low = False
        for f, rates in sorted(lossy.items()):
            kbps = round(sum(rates) / len(rates) / 1000) if rates else 0
            parts.append(f"{f} {kbps} kbps" if kbps else f)
            low |= bool(kbps) and kbps < LOW_KBPS.get(f, LOW_KBPS_DEFAULT)
        out["lossy"] = ", ".join(parts)
        if low:
            out["bitrate"] = out["lossy"]
    if len(formats) > 1:
        out["mixed"] = ", ".join(f"{f} ×{len(r)}" for f, r in sorted(formats.items()))

    discs: dict[int, list[tuple]] = defaultdict(list)
    for t in tracks:
        discs[int(t[4] or 1)].append(t)
    missing = 0
    for disc_tracks in discs.values():
        total = max(int(t[3] or 0) for t in disc_tracks)
        numbers = {int(t[2] or 0) for t in disc_tracks}
        if total:
            missing += max(0, total - len(numbers - {0}))
    disctotal = max(int(t[5] or 0) for t in tracks)
    gone_discs = max(0, disctotal - len(discs)) if disctotal else 0
    if missing or gone_discs:
        bits = []
        if missing:
            bits.append(f"{missing} track{'s' if missing != 1 else ''} missing")
        if gone_discs:
            bits.append(f"{gone_discs} disc{'s' if gone_discs != 1 else ''} missing")
        out["incomplete"] = ", ".join(bits)
    return out


def album_issues(lib: Any, state: State, album_id: int) -> dict[str, str]:
    """Why one album is worth replacing (not counting dismissed reasons)."""
    with lib.transaction() as tx:
        tracks = [
            tuple(r)
            for r in tx.query(
                "SELECT format, bitrate, track, tracktotal, disc, disctotal "
                "FROM items WHERE album_id=?",
                (album_id,),
            )
        ]
    if not tracks:
        return {}
    dismissed = state.dismissed("upgrade")
    issues = {**health.problems(lib, state, album_id).get(album_id, {}), **_issues(tracks)}
    return {k: v for k, v in issues.items() if dismiss_key(album_id, k) not in dismissed}


def find(lib: Any, state: State, reason: str = "") -> dict[str, Any]:
    """Albums with issues (``reason`` narrows to one kind) and counts per kind."""
    albums, items = _albums(lib)
    dismissed = state.dismissed("upgrade")
    counts = dict.fromkeys(REASONS, 0)
    hidden = 0
    rows = []
    checked = health.problems(lib, state)
    for album_id, tracks in items.items():
        a = albums.get(album_id)
        if a is None:
            continue
        issues = {**checked.get(album_id, {}), **_issues(tracks)}
        issues = {k: v for k, v in issues.items() if dismiss_key(album_id, k) not in dismissed}
        hidden += sum(1 for k in REASONS if dismiss_key(album_id, k) in dismissed)
        for k in issues:
            counts[k] += 1
        if issues and (not reason or reason in issues):
            rows.append({**a, "issues": issues, "tracks": len(tracks)})
    # Broken ones first: they can't be played as they are.
    rows.sort(
        key=lambda r: (
            not any(k in r["issues"] for k in BROKEN),
            (r["albumartist"] or "").casefold(),
            r["year"] or 0,
            r["album"],
        )
    )
    return {"rows": rows, "counts": counts, "dismissed": hidden}


# ------------------------------------------------------------- by itself


def _plays(lib: Any, state: State) -> dict[int, int]:
    """How often each album's tracks were played, all together."""
    plays = state.plays()
    out: dict[int, int] = defaultdict(int)
    with lib.transaction() as tx:
        for item_id, album_id in tx.query("SELECT id, album_id FROM items WHERE album_id > 0"):
            out[album_id] += int((plays.get(item_id) or {}).get("count") or 0)
    return out


def next_up(lib: Any, state: State, n: int) -> list[dict[str, Any]]:
    """The ``n`` albums to get a better copy of next: broken ones, then the most played.

    One that was asked for before is not picked again: it is still being looked for, or
    you cancelled it, or it was the best there is."""
    asked = {w["album_id"] for w in state.wanted_list() if w["album_id"]}
    plays = _plays(lib, state)
    rows = [
        {**r, "plays": plays.get(r["id"], 0)}
        for r in find(lib, state)["rows"]
        if r["id"] not in asked and any(k in r["issues"] for k in AUTOMATIC)
    ]
    rows.sort(key=lambda r: (not any(k in r["issues"] for k in BROKEN), -r["plays"], r["id"]))
    return rows[:n]


def run_automatic(lib: Any, state: State, n: int) -> int:
    """Ask for the next ``n`` better copies. Returns how many were asked for."""
    # Not on top of ones that still wait for you, or to download.
    open_now = [
        w
        for w in state.wanted_list((*acquire.DRIVEN, "choosing", "review"))
        if w["via"] == "upgrade"
    ]
    made = 0
    for r in next_up(lib, state, max(0, min(n, 2 * n - len(open_now)))):
        album = lib.get_album(r["id"])
        if album is None:
            continue
        broken = any(k in r["issues"] for k in BROKEN)
        wid, created = acquire.from_album(state, album, same_quality=broken)
        if created:
            why = next(REASONS[k] for k in AUTOMATIC if k in r["issues"])
            played = (
                f", played {r['plays']} time{'s' if r['plays'] != 1 else ''}" if r["plays"] else ""
            )
            state.update_wanted(wid, via="upgrade")
            acquire.note(state, state.wanted(wid), f"Asked for by itself: {why.lower()}{played}")
            made += 1
    return made


def is_broken(lib: Any, state: State, album_id: int) -> bool:
    """Are some of its files damaged or gone, so that a copy just as good is better?"""
    return any(k in BROKEN for k in health.problems(lib, state, album_id).get(album_id, {}))

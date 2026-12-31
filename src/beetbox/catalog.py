"""Looking music up where releases are catalogued: MusicBrainz, Deezer, VocaDB, TouhouDB,
UtaiteDB.

Find searches these for artists, releases and tracks (not the download source),
and any artist or release found gets a page of its own: an artist's whole
discography to get all or some of, a release's tracklist to get it. Every release
here is one the Get engine can fetch: a MusicBrainz release group, a Deezer album, or
a VocaDB (TouhouDB, UtaiteDB) album. Deezer is there for when MusicBrainz is slow or
down: what is got from it is still tagged from MusicBrainz on import, found by name.

One rate-limited client is shared by all pages, so lookups from several page
parts at once queue politely at each site (MusicBrainz allows one request a second).
Pages don't wait long: a busy site (MusicBrainz often answers "busy" under load) is
asked again for up to BUDGET seconds, one that times out or can't be reached once
more; a site that still failed is left alone for a short while, so the lookups queued
behind it say so at once instead of each waiting in turn. An answer kept from earlier
is shown when the site can't be asked, however old it is.

Answers are kept in memory; artists' discographies go in the state database, next to
the ones Missing looks up.
"""

from __future__ import annotations

import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from typing import Any

import httpx
from unidecode import unidecode

from . import discography, fuzzy, spelling
from .discography import DEEZER, MB_VARIOUS, MUSICBRAINZ, UUID, VOCADB, DiscographyError
from .state import State

SOURCES = ("musicbrainz", "deezer", "vocadb", "touhoudb", "utaitedb")
NAMES = discography.SOURCE_NAMES
KINDS = ("artists", "releases", "tracks")
DAY = 86400
SEARCH_KEEP = 600
SHOWN = 12  # results of a search
# Between the artists of a credit: "A, B feat. C".
CREDITED = re.compile(r"\s*(?:,|&| x | feat\.? | with )\s*", re.IGNORECASE)
LOOKUP_KEEP = 3600
# Pages ask quickly; the jobs (Missing, Get) are more patient.
TIMEOUT = httpx.Timeout(12, connect=5)
ATTEMPTS = 5
BUDGET = 10.0
# A site that can't be reached is left alone this long; one still busy, BUSY_REST.
# (A 500 is left out: it is more often about the one query than the whole site.)
REST = 30.0
BUSY_REST = 10.0
DOWN = {429, 502, 503, 504}
# Answers kept in memory, old ones too (shown when the site can't be asked).
MAX_KEPT = 1000
DIGITS = re.compile(r"^\d{1,12}$")
# Characters with a meaning in MusicBrainz's (Lucene) search syntax.
LUCENE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
# Who a VocaDB album or song is "by", in this order: the circle, then its producers.
VOCADB_MAIN = ("Circle", "Producer", "Band")


class CatalogError(RuntimeError):
    pass


class _Partial(Exception):
    """The site stopped answering half way: what it gave is shown, but not kept."""

    def __init__(self, found: list[dict[str, Any]]):
        super().__init__("partial")
        self.found = found


def valid(source: str, ident: str) -> bool:
    """Whether an ID can belong to this source (pages are addressed by them)."""
    if source == "musicbrainz":
        return bool(UUID.match(ident or ""))
    return (source in VOCADB or source == "deezer") and bool(DIGITS.match(ident or ""))


def artist_url(source: str, artist_id: str) -> str:
    """The artist's page on the catalogue's own site."""
    if source == "musicbrainz":
        return f"{MUSICBRAINZ}/artist/{artist_id}"
    if source == "deezer":
        return f"https://www.deezer.com/artist/{artist_id}"
    return f"{VOCADB[source]}/Ar/{artist_id}"


def reason(e: Exception) -> str:
    """What went wrong asking a catalogue, said plainly for the page."""
    if isinstance(e, DiscographyError):
        # The shared client calls every 404 a missing artist.
        return "not found" if "not found" in str(e) else str(e)
    if isinstance(e, httpx.HTTPStatusError):
        r = e.response
        return f"{r.request.url.host} answered {r.status_code} {r.reason_phrase}".strip()
    if isinstance(e, httpx.TimeoutException):
        return "it took too long to answer"
    if isinstance(e, httpx.HTTPError):
        return f"it couldn't be reached ({e.__class__.__name__})"
    return "its answer couldn't be read"


class Resting(DiscographyError):
    """A site that just failed to answer, not asked again yet."""


class _Shared:
    """discography.Client, one request at a time to each site (it keeps to each site's
    rate); sites don't wait for each other, so a slow MusicBrainz doesn't hold up Deezer.
    A site that couldn't answer (after asking again) rests for REST seconds."""

    def __init__(self, http: httpx.Client | None = None):
        self._client = discography.Client(http, attempts=ATTEMPTS, timeout=TIMEOUT, budget=BUDGET)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._resting: dict[str, float] = {}

    def get(self, url: str, params: dict[str, Any], interval: float) -> Any:
        host = httpx.URL(url).host
        with self._guard:
            lock = self._locks.setdefault(host, threading.Lock())
        with lock:
            # Checked once in line: lookups that queued behind the failing one fail fast.
            left = self._resting.get(host, 0) - time.monotonic()
            if left > 0:
                raise Resting(f"it didn't answer just now; asking again in {math.ceil(left)}s")
            try:
                data = self._client.get(url, params, interval)
            except httpx.TransportError:
                self._resting[host] = time.monotonic() + REST
                raise
            except httpx.HTTPStatusError as e:
                if e.response.status_code in DOWN:
                    self._resting[host] = time.monotonic() + BUSY_REST
                raise
            self._resting.pop(host, None)
            return data


# ------------------------------------------------------------ MusicBrainz


def _mb_credit(credit: list[dict] | None) -> tuple[str, list[dict[str, str]]]:
    """(the credit as printed, the artists in it)."""
    credit = credit or []
    name = "".join((c.get("name") or "") + (c.get("joinphrase") or "") for c in credit)
    artists = [
        {
            "id": c["artist"]["id"],
            "name": c["artist"].get("name") or c.get("name") or "",
            "roman": _roman(c["artist"]),
            "names": _mb_names(c["artist"]),
        }
        for c in credit
        if (c.get("artist") or {}).get("id")
    ]
    return name.strip(), artists


def _mb_names(a: dict[str, Any]) -> list[str]:
    """Every name MusicBrainz knows an artist by."""
    names = [a.get("name"), a.get("sort-name"), *(x.get("name") for x in a.get("aliases") or [])]
    return list(dict.fromkeys(n for n in names if n))


def _roman(a: dict[str, Any]) -> str:
    """An artist's name in Latin letters, when theirs isn't and MusicBrainz knows one."""
    from .romanize import is_latin, latin_name

    return "" if is_latin(a.get("name") or "") else latin_name(a)


def _latin(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text)) and not re.search(r"[぀-ヿ㐀-鿿]", text)


def _mb_artist(a: dict[str, Any]) -> dict[str, Any]:
    """An artist from MusicBrainz, named in Latin letters when only their sort name is
    (ヨルシカ is Yorushika), the name as written kept next to it, as the library does."""
    name, sort = a.get("name") or "", a.get("sort-name") or ""
    roman = _roman(a) or (sort if sort and not _latin(name) and _latin(sort) else "")
    return {
        "source": "musicbrainz",
        "id": a["id"],
        "name": roman or name,
        "original": name if roman else "",
        "detail": ", ".join(
            x for x in (a.get("disambiguation"), a.get("type"), a.get("country")) if x
        ),
    }


def _mb_group(rg: dict[str, Any], credit: list[dict] | None = None) -> dict[str, Any]:
    primary = rg.get("primary-type") or ""
    secondary = rg.get("secondary-types") or []
    name, artists = _mb_credit(credit if credit is not None else rg.get("artist-credit"))
    title = rg.get("title") or ""
    names = [title, *(r.get("title") or "" for r in rg.get("releases") or [])]
    names = list(dict.fromkeys(n for n in names if n))
    # Its romanized edition ("Tousaku" for 盗作), told from a translated one by its sound.
    roman = ""
    if discography.written(title):
        latin = [n for n in names if _latin(n)]
        roman = max(latin, key=lambda n: fuzzy.close(n, [title]), default="")
        if fuzzy.close(roman, [title]) < 0.75:
            roman = ""
    return {
        "source": "musicbrainz",
        "id": rg["id"],
        "title": roman or title,
        "original": title if roman else "",
        "artist": name,
        "artists": artists,
        "date": rg.get("first-release-date") or "",
        "type": " + ".join([primary or "Other", *secondary]),
        "kind": discography._mb_kind(primary, secondary),
        "catalog": "",
        "url": f"{MUSICBRAINZ}/release-group/{rg['id']}",
        "names": names or [title],
    }


def _mb_release_of(rec: dict[str, Any]) -> dict[str, Any] | None:
    """The release group a recording is best known from: an official album or EP before
    a single, anything before a compilation, the earliest first."""

    def rank(r: dict[str, Any]) -> tuple:
        rg = r.get("release-group") or {}
        secondary = rg.get("secondary-types") or []
        return (
            (r.get("status") or "Official") != "Official",
            bool(secondary),
            {"Album": 0, "EP": 1, "Single": 2}.get(rg.get("primary-type") or "", 3),
            r.get("date") or "9999",
        )

    releases = [r for r in rec.get("releases") or [] if (r.get("release-group") or {}).get("id")]
    if not releases:
        return None
    best = min(releases, key=rank)
    rg = {"title": best.get("title") or "", **best["release-group"]}
    rel = _mb_group(rg, best.get("artist-credit") or rec.get("artist-credit"))
    rel["date"] = rel["date"] or best.get("date") or ""
    return rel


def _mb_query(text: str) -> str:
    return LUCENE.sub(r"\\\1", text.strip())


def _mb_track(rec: dict[str, Any]) -> dict[str, Any]:
    name, artists = _mb_credit(rec.get("artist-credit"))
    return {
        "source": "musicbrainz",
        "id": rec["id"],
        "title": rec.get("title") or "",
        "original": "",
        "artist": name,
        "artists": artists,
        "length": round((rec.get("length") or 0) / 1000),
        "release": _mb_release_of(rec),
    }


# ------------------------------------------------------------------ VocaDB


def _vdb_main(entries: list[dict] | None) -> list[dict[str, str]]:
    """The main artists of a VocaDB album or song: its circle, else its producers."""
    entries = [
        e for e in entries or [] if not e.get("isSupport") and (e.get("artist") or {}).get("id")
    ]
    for cat in VOCADB_MAIN:
        found = [e for e in entries if cat in (e.get("categories") or "")]
        if found:
            entries = found
            break
    return [{"id": str(e["artist"]["id"]), "name": e["artist"].get("name") or ""} for e in entries]


def _vdb_names(it: dict[str, Any]) -> list[str]:
    names = [it.get("name"), it.get("defaultName"), *(it.get("additionalNames") or "").split(", ")]
    return list(dict.fromkeys(n.strip() for n in names if n and n.strip()))


def _vdb_album(source: str, it: dict[str, Any]) -> dict[str, Any]:
    title = it.get("name") or it.get("defaultName") or ""
    original = it.get("defaultName") or ""
    return {
        "source": source,
        "id": str(it["id"]),
        "title": title,
        "original": original if original != title else "",
        "artist": it.get("artistString") or "",
        "artists": _vdb_main(it.get("artists")),
        "date": discography._date(it.get("releaseDate")),
        "type": it.get("discType") or "",
        "kind": discography.VOCADB_KINDS.get(it.get("discType") or "", "other"),
        "catalog": it.get("catalogNumber") or "",
        "url": f"{VOCADB[source]}/Al/{it['id']}",
        "names": sorted(_vdb_names(it)),
    }


def _vdb_album_of(source: str, song: dict[str, Any]) -> dict[str, Any] | None:
    def rank(a: dict[str, Any]) -> tuple:
        kind = discography.VOCADB_KINDS.get(a.get("discType") or "", "other")
        return (
            {"album": 0, "ep": 1, "single": 2}.get(kind, 3),
            discography._date(a.get("releaseDate")) or "9999",
        )

    albums = [a for a in song.get("albums") or [] if a.get("id")]
    return _vdb_album(source, min(albums, key=rank)) if albums else None


# ------------------------------------------------------------------ Deezer


def _dz_artists(it: dict[str, Any]) -> list[dict[str, str]]:
    """Who a Deezer album is by: its main contributors, else its artist."""
    listed = [c for c in it.get("contributors") or [] if c.get("role") == "Main" and c.get("id")]
    if not listed and (it.get("artist") or {}).get("id"):
        listed = [it["artist"]]
    return [{"id": str(a["id"]), "name": a.get("name") or ""} for a in listed]


def _dz_album(it: dict[str, Any], by: dict[str, Any] | None = None) -> dict[str, Any]:
    """A release from a Deezer album. Searches give less than a lookup (no date, no
    contributors): those are marked ``partial``, and their page looks the album up."""
    row = discography.deezer_release(it)
    if by and not it.get("artist"):
        it = {**it, "artist": by}
    artists = _dz_artists(it)
    return {
        **row,
        "source": "deezer",
        "artist": ", ".join(a["name"] for a in artists),
        "artists": artists,
        "partial": "release_date" not in it,
    }


def _dz_artist(a: dict[str, Any]) -> dict[str, Any]:
    n = int(a.get("nb_album") or 0)
    return {
        "source": "deezer",
        "id": str(a["id"]),
        "name": a.get("name") or "",
        "original": "",
        "detail": f"{n} release{'s' if n != 1 else ''}" if n else "",
    }


def other_names(client: Any, source: str, release_id: str) -> dict[str, list[str]]:
    """Every name a catalogue knows a release and its main artist by, the usual ones
    first: {"artists", "albums"}. Copies are shared under any of them."""
    if source == "musicbrainz":
        url = f"{MUSICBRAINZ}/ws/2/release-group/{release_id}"
        inc = "artist-credits+aliases+releases"
        rel = _mb_group(client.get(url, {"inc": inc, "fmt": "json"}, interval=1.1))
        who = next((a for a in rel["artists"] if a["id"] != MB_VARIOUS), None)
        artists = [who["roman"], who["name"], *who["names"]] if who else []
    elif source in VOCADB:
        rel = _vdb_album(
            source,
            client.get(
                f"{VOCADB[source]}/api/albums/{release_id}",
                {"lang": "Romaji", "fields": "Artists,AdditionalNames"},
                interval=0.5,
            ),
        )
        artists = [a["name"] for a in rel["artists"][:1]]
    else:
        return {"artists": [], "albums": []}
    albums = [rel["title"], rel["original"], *rel["names"]]
    return {
        "artists": list(dict.fromkeys(n for n in artists if n)),
        "albums": list(dict.fromkeys(n for n in albums if n)),
    }


# ------------------------------------------------------------ how well it fits


def _fit(text: str, r: dict[str, Any]) -> float:
    """How well a release or track found fits the line typed (see fuzzy.score)."""
    listed = r.get("artists") or []
    each = [n for a in listed for n in (a.get("names") or [a["name"]])]
    titles = [r["title"], r.get("original") or "", *(r.get("names") or [])]
    credit = r.get("artist") or ""
    return fuzzy.score(text, [credit, *CREDITED.split(credit), *each, *(r.get("by") or [])], titles)


def _sure(text: str, found: list[dict[str, Any]]) -> bool:
    """Does something found fit so well that there is no need to look further? A title
    alone will do for one word; more are likely to name the artist too."""
    enough = 0.9 if len(text.split()) == 1 else fuzzy.SURE
    return any(_fit(text, r) >= enough for r in found)


def _best(text: str, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What was found, each once, the best fit first (as the site had them when equal)."""
    once: dict[str, dict[str, Any]] = {}
    fits: dict[str, float] = {}
    for r in found:
        fit = round(_fit(text, r), 2)
        if fit > fits.get(r["id"], -1):
            # Its place stays the first it had.
            once[r["id"]], fits[r["id"]] = r, fit
    order = {i: n for n, i in enumerate(once)}
    # Of an album and a single by one name, the album.
    kinds = {"album": 0, "ep": 1, "single": 2}
    out = sorted(
        once.values(),
        key=lambda r: (
            -fits[r["id"]],
            kinds.get(r.get("kind", ""), 3) if fits[r["id"]] >= 0.9 else 0,
            order[r["id"]],
        ),
    )
    if out and fits[out[0]["id"]] >= fuzzy.SURE:
        # Found: what only shares a word with it, or only its artist, is noise.
        out = [r for r in out if fits[r["id"]] >= 0.6]
    return [{k: v for k, v in r.items() if k != "by"} for r in out]


# ------------------------------------------------------------------ catalog


class Catalog:
    def __init__(self, state: State, http: httpx.Client | None = None):
        self.state = state
        self.client = _Shared(http)
        self._cache: dict[tuple, tuple[float, Any]] = {}
        self._cache_lock = threading.Lock()

    def _get(self, url: str, params: dict[str, Any], interval: float) -> Any:
        try:
            return self.client.get(url, params, interval)
        except (DiscographyError, httpx.HTTPError, ValueError) as e:
            raise CatalogError(reason(e)) from e

    def _mb(self, path: str, params: dict[str, Any]) -> Any:
        return self._get(f"{MUSICBRAINZ}/ws/2/{path}", {**params, "fmt": "json"}, 1.1)

    def _dz(self, path: str, params: dict[str, Any]) -> Any:
        # Deezer allows 50 requests every 5 seconds.
        return self._get(f"{DEEZER}/{path}", params, 0.15)

    def _vdb(self, source: str, path: str, params: dict[str, Any]) -> Any:
        return self._get(f"{VOCADB[source]}/api/{path}", {"lang": "Romaji", **params}, 0.5)

    def _kept(self, key: tuple, keep: float, fetch: Callable[[], Any]) -> Any:
        """The answer kept for ``key`` if younger than ``keep``, else a fresh one; when
        the site can't give one, the old answer (if any) rather than an error."""
        now = time.monotonic()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < keep:
                return hit[1]
        try:
            value = fetch()
        except CatalogError as e:
            if hit and str(e) != "not found":
                return hit[1]
            raise
        with self._cache_lock:
            if len(self._cache) >= MAX_KEPT:
                # The oldest half goes.
                ordered = sorted(self._cache.items(), key=lambda kv: kv[1][0])
                self._cache = dict(ordered[MAX_KEPT // 2 :])
            self._cache[key] = (now, value)
        return value

    def _keep_release(self, rel: dict[str, Any]) -> None:
        """A release found by a search is remembered, so its page and Get need no lookup."""
        if rel.get("partial"):
            return
        with self._cache_lock:
            self._cache.setdefault(("release", rel["source"], rel["id"]), (time.monotonic(), rel))

    # ------------------------------------------------------------ search

    def search(self, source: str, kind: str, text: str) -> list[dict[str, Any]]:
        """Artists, releases or tracks matching ``text``, best first."""
        if source not in SOURCES or kind not in KINDS:
            raise CatalogError(f"can't search {source} for {kind}")
        text = " ".join(text.split())
        try:
            found = self._kept(
                ("search", source, kind, text.casefold()),
                SEARCH_KEEP,
                lambda: self._find(source, kind, text),
            )
        except _Partial as e:
            found = e.found
        for r in found:
            rel = r if kind == "releases" else r.get("release") if kind == "tracks" else None
            if rel:
                self._keep_release(rel)
        return found

    def _find(self, source: str, kind: str, text: str) -> list[dict[str, Any]]:
        # Full-width letters and half-width kana, as some keyboards type them, made usual.
        text = unicodedata.normalize("NFKC", text)
        ask, by_artist = {
            "musicbrainz": (self._search_mb, self._by_artist_mb),
            "deezer": (self._search_dz, self._by_artist_dz),
        }.get(source, (self._search_vdb, self._by_artist_vdb))
        found = ask(source, kind, text)
        if kind == "artists":
            if not found and (roman := spelling.reading(text) or unidecode(text)) != text:
                found = ask(source, kind, roman)
            return found
        if not _sure(text, found):
            try:
                found = [*found, *by_artist(source, kind, text)]
            except CatalogError as e:
                if not found:
                    raise
                raise _Partial(_best(text, found)[:SHOWN]) from e
        return _best(text, found)[:SHOWN]

    def _search_mb(self, _source: str, kind: str, text: str) -> list[dict[str, Any]]:
        q = _mb_query(text)
        if kind == "artists":
            data = self._mb("artist", {"query": q, "limit": 8})
            return [
                _mb_artist(a)
                for a in data.get("artists") or []
                if a.get("id") and a["id"] != MB_VARIOUS
            ]
        # By its title or by who it is by ("yorushika elma" finds Elma by Yorushika first).
        if kind == "releases":
            return self._mb_groups(f"releasegroup:({q}) OR release:({q}) OR artist:({q})", 25)
        return self._mb_tracks(f"recording:({q}) OR artist:({q})", 25)

    def _mb_groups(self, query: str, limit: int) -> list[dict[str, Any]]:
        data = self._mb("release-group", {"query": query, "limit": limit})
        return [_mb_group(rg) for rg in data.get("release-groups") or [] if rg.get("id")]

    def _mb_tracks(self, query: str, limit: int) -> list[dict[str, Any]]:
        data = self._mb("recording", {"query": query, "limit": limit})
        return [_mb_track(rec) for rec in data.get("recordings") or [] if rec.get("id")]

    # A site matches the whole line typed against one name, so "artist title" finds little,
    # and nothing when either is known there in another alphabet. These look for the
    # artist in the line first, then for the title among what is theirs.

    def _by_artist_mb(self, _source: str, kind: str, text: str) -> list[dict[str, Any]]:
        # Their name or an alias is the first or last words of the line.
        names = [f'"{_mb_query(name)}"^{len(name.split())}' for name, _ in self._parts(text)]
        either = " OR ".join(names)
        data = self._mb("artist", {"query": f"artist:({either}) OR alias:({either})", "limit": 50})
        named: dict[str, list[str]] = {}  # the title that leaves: the artists
        for a in data.get("artists") or []:
            rest = fuzzy.without(text, _mb_names(a)) if a.get("id") else None
            if rest is not None and a["id"] != MB_VARIOUS:
                named.setdefault(rest, []).append(a["id"])
        if not named:
            return []
        # Namesakes are asked for together, and so are the few ways to read the line. Theirs
        # that name the title come first; the rest too, to compare by sound.
        field = "recording" if kind == "tracks" else "releasegroup"
        asked = []
        for rest in sorted(named, key=len)[:3]:
            title = f' {field}:({_mb_query(rest)})^4 {field}:"{_mb_query(rest)}"^8' if rest else ""
            if rest and kind == "releases":
                title += f" release:({_mb_query(rest)})^2"
            if kind == "releases":
                title += " primarytype:(album OR ep)^2"
            # In MusicBrainz's order: of many namesakes the likeliest leads.
            who = " OR ".join(f"{i}^{10 - n}" for n, i in enumerate(named[rest][:10]))
            # A name of two words is no accident: Teresa Teng before everyone called Teresa.
            took = len(text.split()) - len(rest.split())
            asked.append(f"(+arid:({who}){title})" + (f"^{10**took}" if took > 1 else ""))
        find = self._mb_tracks if kind == "tracks" else self._mb_groups
        return find(" OR ".join(asked), 100)

    def _parts(self, text: str) -> list[tuple[str, str]]:
        """Where the artist may be in the line: (artist, title), the likeliest first."""
        w = text.split()
        cuts = [(w[:n], w[n:]) for n in (1, 2, 3)] + [(w[-n:], w[:-n]) for n in (1, 2)]
        out = [(" ".join(a), " ".join(b)) for a, b in cuts if a and b]
        return list(dict.fromkeys(out)) or [(text, "")]

    def _by_artist_vdb(self, source: str, kind: str, text: str) -> list[dict[str, Any]]:
        best: list[dict[str, Any]] = []
        for name, title in self._parts(text):
            data = self._vdb(
                source,
                "artists",
                {
                    "query": name,
                    "nameMatchMode": "Auto",
                    "preferAccurateMatches": "true",
                    "maxResults": 5,
                    "sort": "FollowerCount",
                    "fields": "AdditionalNames",
                },
            )
            who = [a for a in data.get("items") or [] if fuzzy.without(name, _vdb_names(a)) == ""]
            for a in who[:1]:
                found = self._vdb_found(source, kind, {"query": title, "artistId[]": a["id"]}, 12)
                if not found:  # its title is kept in another alphabet: compare by sound
                    mine = {"artistId[]": a["id"], "artistParticipationStatus": "OnlyMainAlbums"}
                    # The best known first: more than these are asked for by name.
                    mine["sort"] = "RatingAverage" if kind == "releases" else "RatingScore"
                    found = self._vdb_found(source, kind, mine, 100)
                for x in found:
                    x["by"] = _vdb_names(a)
                best += found
            if _sure(text, best):
                break
        return best

    def _by_artist_dz(self, _source: str, kind: str, text: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if len(text.split()) == 1:  # its own search looks at artists too
            return out
        for name, title in self._parts(text):
            data = self._dz("search/artist", {"q": name, "limit": 5})
            who = [a for a in data.get("data") or [] if fuzzy.without(name, [a.get("name")]) == ""]
            for a in sorted(who, key=lambda a: -int(a.get("nb_album") or 0))[:2]:
                if kind == "tracks":
                    found = self._search_dz("", kind, f'artist:"{a["name"]}" track:"{title}"')
                else:
                    data = self._dz(f"artist/{a['id']}/albums", {"limit": 100})
                    found = [
                        {**_dz_album(it, a), "partial": True}
                        for it in data.get("data") or []
                        if it.get("id")
                    ]
                for x in found:
                    x["by"] = [a["name"], name]
                out += found
            if _sure(text, out):
                break
        return out

    def _search_dz(self, _source: str, kind: str, text: str) -> list[dict[str, Any]]:
        if kind == "artists":
            data = self._dz("search/artist", {"q": text, "limit": 8})
            return [_dz_artist(a) for a in data.get("data") or [] if a.get("id")]
        if kind == "releases":
            data = self._dz("search/album", {"q": text, "limit": 12})
            return [_dz_album(it) for it in data.get("data") or [] if it.get("id")]
        data = self._dz("search/track", {"q": text, "limit": 12})
        out = []
        for t in data.get("data") or []:
            artist = t.get("artist") or {}
            album = t.get("album") or {}
            artists = (
                [{"id": str(artist["id"]), "name": artist.get("name") or ""}]
                if artist.get("id")
                else []
            )
            out.append(
                {
                    "source": "deezer",
                    "id": str(t["id"]),
                    "title": t.get("title") or "",
                    "original": "",
                    "artist": artist.get("name") or "",
                    "artists": artists,
                    "length": int(t.get("duration") or 0),
                    # Its album's artist isn't given: the track's is taken (for a
                    # compilation the release page, looked up, says who it is by).
                    "release": _dz_album(album, artist) if album.get("id") else None,
                }
            )
        return out

    def _search_vdb(self, source: str, kind: str, text: str) -> list[dict[str, Any]]:
        common = {"query": text, "preferAccurateMatches": "true", "nameMatchMode": "Auto"}
        if kind == "artists":
            data = self._vdb(
                source, "artists", {**common, "maxResults": 8, "sort": "FollowerCount"}
            )
            out = []
            for a in data.get("items") or []:
                name = a.get("name") or a.get("defaultName") or ""
                original = a.get("defaultName") or ""
                out.append(
                    {
                        "source": source,
                        "id": str(a["id"]),
                        "name": name,
                        "original": original if original != name else "",
                        "detail": a.get("artistType") or "",
                    }
                )
            return out
        return self._vdb_found(source, kind, {"query": text}, 12)

    def _vdb_found(
        self, source: str, kind: str, what: dict[str, Any], limit: int
    ) -> list[dict[str, Any]]:
        params = {
            "preferAccurateMatches": "true",
            "nameMatchMode": "Auto",
            "maxResults": limit,
            **what,
        }
        if kind == "releases":
            params["fields"] = "Artists,AdditionalNames"
            data = self._vdb(source, "albums", params)
            return [_vdb_album(source, it) for it in data.get("items") or []]
        params["fields"] = "Albums,Artists,AdditionalNames"
        data = self._vdb(source, "songs", params)
        out = []
        for s in data.get("items") or []:
            title = s.get("name") or s.get("defaultName") or ""
            original = s.get("defaultName") or ""
            out.append(
                {
                    "source": source,
                    "id": str(s["id"]),
                    "title": title,
                    "original": original if original != title else "",
                    "artist": s.get("artistString") or "",
                    "artists": _vdb_main(s.get("artists")),
                    "length": int(s.get("lengthSeconds") or 0),
                    "names": _vdb_names(s),
                    "release": _vdb_album_of(source, s),
                }
            )
        return out

    # ----------------------------------------------------------- lookups

    def release(self, source: str, release_id: str) -> dict[str, Any]:
        """A release group (MusicBrainz) or album (VocaDB and its sisters)."""
        if not valid(source, release_id):
            raise CatalogError("not a release ID")

        def fetch() -> dict[str, Any]:
            if source == "musicbrainz":
                return _mb_group(
                    self._mb(
                        f"release-group/{release_id}", {"inc": "artist-credits+aliases+releases"}
                    )
                )
            if source == "deezer":
                return _dz_album(self._dz(f"album/{release_id}", {}))
            data = self._vdb(source, f"albums/{release_id}", {"fields": "Artists,AdditionalNames"})
            return _vdb_album(source, data)

        return self._kept(("release", source, release_id), LOOKUP_KEEP, fetch)

    def peek_release(self, source: str, release_id: str) -> dict[str, Any] | None:
        """A release already looked up, without asking the catalogue."""
        with self._cache_lock:
            hit = self._cache.get(("release", source, release_id))
        return hit[1] if hit else None

    def tracks(self, source: str, release_id: str) -> list[dict[str, Any]]:
        """The release's tracklist (for MusicBrainz, of its usual release)."""
        from .acquire import tracklist

        if not valid(source, release_id):
            raise CatalogError("not a release ID")

        def fetch() -> list[dict[str, Any]]:
            try:
                return tracklist(self.client, source, release_id)[0]  # type: ignore[arg-type]
            except (DiscographyError, httpx.HTTPError, ValueError) as e:
                raise CatalogError(reason(e)) from e

        return self._kept(("tracks", source, release_id), LOOKUP_KEEP, fetch)

    def artist(self, source: str, artist_id: str) -> dict[str, Any]:
        """An artist's name (and, from VocaDB, as written) and a word on who they are."""
        if not valid(source, artist_id):
            raise CatalogError("not an artist ID")

        def fetch() -> dict[str, Any]:
            if source == "musicbrainz":
                a = _mb_artist(self._mb(f"artist/{artist_id}", {}))
                return {**a, "url": artist_url(source, artist_id)}
            if source == "deezer":
                a = _dz_artist(self._dz(f"artist/{artist_id}", {}))
                return {**a, "url": artist_url(source, artist_id)}
            a = self._vdb(source, f"artists/{artist_id}", {})
            name = a.get("name") or a.get("defaultName") or ""
            original = a.get("defaultName") or ""
            return {
                "source": source,
                "id": artist_id,
                "name": name,
                "original": original if original != name else "",
                "detail": a.get("artistType") or "",
                "url": artist_url(source, artist_id),
            }

        return self._kept(("artist", source, artist_id), DAY, fetch)

    def main_artist(self, source: str, release_id: str) -> dict[str, str] | None:
        """The artist a release is by ({"id", "name"}), or None for various artists."""
        rel = self.release(source, release_id)
        return next((a for a in rel["artists"] if a["id"] != MB_VARIOUS), None)

    def discography(
        self, source: str, artist_id: str, name: str = "", fresh: bool = False
    ) -> tuple[list[dict[str, Any]], float]:
        """(the artist's releases, when they were looked up), from the state database when
        looked up within a day (by Missing, or by an earlier visit)."""
        if not valid(source, artist_id):
            raise CatalogError("not an artist ID")
        cached = self.state.discography(source, artist_id)
        if (
            cached
            and not fresh
            and not cached["error"]
            and time.time() - cached["updated_at"] < DAY
        ):
            return cached["releases"], cached["updated_at"]
        name = name or (cached or {}).get("artist") or self.artist(source, artist_id)["name"]
        try:
            releases = discography.fetch(self.client, source, artist_id)  # type: ignore[arg-type]
        except (DiscographyError, httpx.HTTPError, ValueError) as e:
            if cached and cached["releases"]:
                return cached["releases"], cached["updated_at"]
            raise CatalogError(reason(e)) from e
        self.state.set_discography(source, artist_id, name, releases)
        return releases, time.time()


def request_row(rel: dict[str, Any], artist: str = "") -> dict[str, Any]:
    """What acquire.from_gap needs to know of who a release is by: the artist named,
    else its main artist (searches find a copy by name, so not "A feat. B")."""
    main = next((a for a in rel.get("artists") or [] if a["id"] != MB_VARIOUS), {})
    name, roman = main.get("name") or "", main.get("roman") or ""
    shown = artist or roman or name or rel["artist"]
    return {
        "source": rel["source"],
        "artist": shown,
        # The other spelling is searched for too.
        "artist_original": name if roman and shown != name else "",
    }

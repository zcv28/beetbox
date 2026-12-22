"""Following: new releases by an artist, on a label or at an event, as they come out.

A follow is one entry of a catalogue: an artist (or circle), a label, or an event held
again and again (Comiket). A job asks the catalogue for what came out since you followed
it, so its back catalogue is never fetched: that stays under Missing. Each release is
then one of:

    upcoming   not out yet: looked at again once it is
    got        asked for, and on its way like anything else in Get
    new        for you to decide: the follow only lists them, or it may be yours already
    owned      in the library
    other      by nobody in your library, on a label or at an event you follow for them
    before     out before you followed (its date only says the year or the month)
    dismissed  you didn't want it (here, under Missing, or by cancelling its request)

VocaDB, TouhouDB and UtaiteDB know circles and labels as artists.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from . import acquire, beets_ctx, discography
from .catalog import Catalog, _mb_group, _mb_query, _vdb_album, request_row
from .discography import MB_VARIOUS, MUSICBRAINZ, VOCADB, DiscographyError, norm
from .jobs import JobContext, JobQueue
from .state import State

log = logging.getLogger("beetbox.follow")

JOB_KIND = "follow"
KINDS = {"artist": "Artist or circle", "label": "Label", "event": "Event"}
MODES = {"get": "Get them", "list": "Only list them"}
SOURCES = {
    "artist": ("musicbrainz", "deezer", *VOCADB),
    "label": ("musicbrainz", *VOCADB),
    "event": tuple(VOCADB),
}
PAGE, MAX_PAGES = 100, 5
# Catalogues hear of a release late: how far back a check looks, once you have followed
# for longer than that.
LOOK_BACK_DAYS = 180
KEEP_DAYS = 400  # releases decided longer ago than this are forgotten


# ------------------------------------------------------------------ catalogues


def search(catalog: Catalog, kind: str, source: str, text: str) -> list[dict[str, Any]]:
    """What could be followed: [{"source", "id", "name", "original", "detail"}]."""
    text = " ".join(text.split())
    if source not in SOURCES.get(kind, ()) or not text:
        return []
    if kind == "artist":
        found = catalog.search(source, "artists", text)
        return [a for a in found if a.get("detail") != "Label"]
    if source == "musicbrainz":
        data = catalog._mb("label", {"query": _mb_query(text), "limit": 8})
        return [
            {
                "source": source,
                "id": x["id"],
                "name": x.get("name") or "",
                "original": "",
                "detail": ", ".join(
                    v for v in (x.get("disambiguation"), x.get("type"), x.get("country")) if v
                ),
            }
            for x in data.get("labels") or []
            if x.get("id")
        ]
    params: dict[str, Any] = {"query": text, "nameMatchMode": "Auto", "maxResults": 8}
    if kind == "label":
        params["artistTypes"] = "Label"
    data = catalog._vdb(source, "artists" if kind == "label" else "releaseEventSeries", params)
    out = []
    for x in data.get("items") or []:
        name = x.get("name") or x.get("defaultName") or ""
        original = x.get("defaultName") or name
        out.append(
            {
                "source": source,
                "id": str(x["id"]),
                "name": name,
                "original": original if original != name else "",
                "detail": x.get("artistType") or ("Event" if kind == "event" else ""),
            }
        )
    return out


def url(f: dict[str, Any]) -> str:
    """Its page on the catalogue's own site."""
    if f["source"] == "musicbrainz":
        return f"{MUSICBRAINZ}/{f['kind']}/{f['ref']}"
    if f["source"] == "deezer":
        return f"https://www.deezer.com/artist/{f['ref']}"
    return f"{VOCADB[f['source']]}/{'Es' if f['kind'] == 'event' else 'Ar'}/{f['ref']}"


def releases_since(client: discography.Client, f: dict[str, Any], since: str) -> list[dict]:
    """Its releases dated ``since`` (YYYY-MM-DD) or later, the ones not out yet included."""
    kind, source, ref = f["kind"], f["source"], f["ref"]
    out: dict[str, dict[str, Any]] = {}
    if source == "deezer":
        rows = discography.fetch_deezer(client, ref)
        who = [{"id": ref, "name": f["name"]}]
        return [
            {**r, "source": source, "artist": f["name"], "artists": who}
            for r in rows
            if _since(r["date"], since)
        ]
    for page in range(MAX_PAGES):
        start = page * PAGE
        if source == "musicbrainz":
            entity, query = (
                ("release-group", f"arid:{ref} AND firstreleasedate:[{since} TO *]")
                if kind == "artist"
                else ("release", f"laid:{ref} AND date:[{since} TO *]")
            )
            params = {"query": query, "fmt": "json", "limit": PAGE, "offset": start}
            data = client.get(f"{MUSICBRAINZ}/ws/2/{entity}", params, interval=1.1)
            for x in data.get(f"{entity}s") or []:
                rel = _mb_group(x) if kind == "artist" else _mb_label_release(x)
                if rel:
                    out.setdefault(rel["id"], rel)
            total = int(data.get("count") or 0)
        else:
            params = {
                "releaseDateAfter": since,
                "maxResults": PAGE,
                "start": start,
                "getTotalCount": "true",
                "lang": "Romaji",
                "fields": "Artists,AdditionalNames",
                "sort": "ReleaseDate",
            }
            if kind == "event":
                params["releaseEventSeriesId"] = ref
            else:
                params["artistId[]"] = ref
                params["artistParticipationStatus"] = "OnlyMainAlbums"
            data = client.get(f"{VOCADB[source]}/api/albums", params, interval=0.5)
            for x in data.get("items") or []:
                rel = _vdb_album(source, x)
                out.setdefault(rel["id"], rel)
            total = int(data.get("totalCount") or 0)
        if start + PAGE >= total:
            break
    return [r for r in out.values() if _since(r["date"], since)]


def _mb_label_release(r: dict[str, Any]) -> dict[str, Any] | None:
    """The release group of a release on a label; not a reissue of an older one, which the
    group's own first date would say (search results leave it out)."""
    rg = r.get("release-group") or {}
    if not rg.get("id"):
        return None
    rel = _mb_group({"title": r.get("title") or "", **rg}, r.get("artist-credit"))
    rel["date"] = rel["date"] or r.get("date") or ""
    return rel


def _since(date: str, since: str) -> bool:
    """Is a date, which may be only a year or a month, ``since`` or later (or could be)?"""
    return bool(date) and date >= since[: len(date)]


# ----------------------------------------------------------------- checking


def _library_names(lib: Any) -> tuple[set[str], set[tuple[str, str]]]:
    """Who is in the library: names (as shown and as written), and catalogue IDs."""
    names: set[str] = set()
    for a in lib.albums():
        names |= {norm(a.albumartist), norm(a.get("albumartist_original") or "")}
    return names - {""}, set(discography.library_groups(lib))


class Following:
    def __init__(self, state: State, jobs: JobQueue, client_factory=discography.Client):
        self.state = state
        self.jobs = jobs
        self.client_factory = client_factory
        # Wired by the app: is there a download source, and what to do once asked for.
        self.can_get: Callable[[], bool] = lambda: False
        self.on_asked: Callable[[], None] = lambda: None
        jobs.register(JOB_KIND, lane="net")(self._job)

    def add(self, kind: str, source: str, ref: str, name: str, original: str = "", **kw) -> int:
        """Follow something. Labels and events only for artists in the library, unless said."""
        fields = {
            "mode": "get",
            "kinds": list(discography.DEFAULT_KINDS),
            "mine": kind != "artist",
            **kw,
        }
        fid = self.state.add_follow(kind, source, ref, name, original, **fields)
        self.check([fid])
        return fid

    def check(self, ids: list[int] | None = None, user: str | None = None) -> int | None:
        """Queue a check of some follows (default: all). None when there is nothing to do."""
        follows = [f for f in self.state.follows() if ids is None or f["id"] in ids]
        if not follows:
            return None
        one = follows[0]["name"] if len(follows) == 1 else f"{len(follows)} you follow"
        return self.jobs.submit(
            JOB_KIND, f"New releases: {one}", {"ids": ids} if ids is not None else {}, user
        )

    def _job(self, ctx: JobContext) -> None:
        ids = ctx.params.get("ids")
        follows = [f for f in self.state.follows() if ids is None or f["id"] in ids]
        client = self.client_factory()
        lib = beets_ctx.lib()
        index, mine = discography.owned_index(lib), _library_names(lib)
        asked = new = failed = 0
        for f in follows:
            since = max(
                dt.date.fromtimestamp(f["created_at"]),
                dt.date.today() - dt.timedelta(days=LOOK_BACK_DAYS),
            )
            try:
                releases = releases_since(client, f, since.isoformat())
                got = self._take(client, f, releases, index, mine)
            except (httpx.HTTPError, DiscographyError, ValueError) as e:
                failed += 1
                self.state.update_follow(f["id"], error=str(e)[:300])
                ctx.log(f"  {f['name']}: {e}")
                continue
            self.state.update_follow(f["id"], checked_at=time.time(), error=None)
            asked += got["got"]
            new += got["new"]
            if got["got"] or got["new"]:
                ctx.log(f"  {f['name']}: {got['got']} asked for, {got['new']} for you to decide")
        self.state.prune_follow_releases(time.time() - KEEP_DAYS * 86400)
        if asked:
            self.on_asked()
        ctx.log(
            f"Checked {len(follows) - failed} of {len(follows)}: {asked} new release(s) asked "
            f"for, {new} for you to decide"
        )
        if failed and failed == len(follows):
            raise DiscographyError("no catalogue answered")

    def _take(
        self, client: discography.Client, f: dict, releases: list[dict], index: dict, mine: tuple
    ) -> dict[str, int]:
        """Decide what each release is, once: see the module's list."""
        known = {r["release_id"]: r for r in self.state.follow_releases(f["id"])}
        today = time.strftime("%Y-%m-%d")
        since = dt.date.fromtimestamp(f["created_at"]).isoformat()
        unwanted = self.state.dismissed("release")
        counts = {"got": 0, "new": 0}
        for rel in releases:
            if rel["kind"] not in f["kinds"]:
                continue
            old = known.get(rel["id"])
            if old and old["state"] != "upcoming":
                continue
            state, note, wanted_id = "", "", None
            if f["mine"] and not self._by_mine(rel, mine):
                state = "other"
            elif rel["date"] > today:
                state = "upcoming"
            elif not old and not f["checked_at"] and len(rel["date"]) < 10 and rel["date"] <= since:
                state = "before"
            elif self._turned_down(rel, unwanted):
                state = "dismissed"
            elif f["kind"] == "label" and self._reissue(client, rel, since):
                state = "before"
            else:
                state, note, wanted_id = self._decide(f, rel, index)
            if state in counts:
                counts[state] += 1
            self.state.save_follow_release(f["id"], rel, state, note, wanted_id)
        return counts

    def _turned_down(self, rel: dict[str, Any], unwanted: Any) -> bool:
        if discography.dismiss_key(rel["source"], rel["id"]) in unwanted:
            return True
        w = self.state.wanted_for_release(rel["source"], rel["id"])
        return bool(w and w["status"] == "cancelled")

    @staticmethod
    def _reissue(client: discography.Client, rel: dict[str, Any], since: str) -> bool:
        """A new pressing of an older album, which MusicBrainz only says when asked for it."""
        if rel["source"] != "musicbrainz":
            return False
        group = client.get(f"{MUSICBRAINZ}/ws/2/release-group/{rel['id']}", {"fmt": "json"}, 1.1)
        first = group.get("first-release-date") or ""
        return bool(first) and not _since(first, since)

    @staticmethod
    def _by_mine(rel: dict[str, Any], mine: tuple[set[str], set[tuple[str, str]]]) -> bool:
        names, ids = mine
        credited = [a["name"] for a in rel["artists"]] or [rel["artist"]]
        return any(norm(n) in names for n in credited) or any(
            (rel["source"], a["id"]) in ids for a in rel["artists"] if a["id"] != MB_VARIOUS
        )

    def _decide(self, f: dict, rel: dict, index: dict) -> tuple[str, str, int | None]:
        names = [rel["artist"], *(a["name"] for a in rel["artists"])]
        if f["kind"] == "artist":
            names += [f["name"], f["original"]]
        sure, suspect = discography.match(
            index,
            discography.owned_ids(rel["source"], rel["id"]),
            names,
            rel["names"],
            rel["date"],
        )
        if sure == discography.YOURS:
            return "owned", "", None
        if f["mode"] != "get" or not self.can_get():
            return "new", "", None
        if sure == discography.MAYBE:
            return "new", f"Maybe your {suspect['album']}" if suspect else "Maybe yours", None
        wid = self.request(f, rel)
        return "got", "", wid

    def request(self, f: dict[str, Any], rel: dict[str, Any]) -> int:
        """Ask for a release, saying in its history who it is there for."""
        row = request_row(rel)
        if f["kind"] == "artist":
            # By the name followed: it is the one searches find copies under.
            row = {**row, "artist": f["name"], "artist_original": f["original"]}
        wid, created = acquire.from_gap(self.state, row, rel)
        if created:
            w = self.state.wanted(wid)
            self.state.update_wanted(wid, via=f"follow:{f['id']}")
            what = {"artist": "by", "label": "on", "event": "at"}[f["kind"]]
            acquire.note(self.state, w, f"New release {what} {f['name']}, which you follow")
        return wid


def news(state: State) -> list[dict[str, Any]]:
    """Releases waiting for you to decide, newest first, with who they came from."""
    return state.follow_releases(None, ("new",))


def button(
    request: Any, kind: str, source: str, ref: str, name: str, original: str = ""
) -> dict[str, Any] | None:
    """What get/_follow.html needs: this artist or label, and the follow if there is one."""
    if source not in SOURCES[kind] or not name:
        return None
    state = request.app.state.state
    ids = (kind, source, ref)
    found = next((f for f in state.follows() if (f["kind"], f["source"], f["ref"]) == ids), None)
    return {
        **{"kind": kind, "source": source, "ref": ref, "name": name, "original": original},
        "follow": found,
    }

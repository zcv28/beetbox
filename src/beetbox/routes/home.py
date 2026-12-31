"""Home: what needs you, what is coming in, what is missing, and how the library is doing.

Everything here is a cheap query or cached state, so the page opens at once on
a large library. The left column refreshes itself with live updates.
"""

from __future__ import annotations

import time
from urllib.parse import quote

from fastapi import APIRouter, Request

from .. import beets_ctx, discography, follow, upgrades
from .. import library as libsvc
from ..sources import asks, coming
from ..web import partial, render
from .inbox import REVIEW, _queue
from .inbox import folders as inbox_folders

router = APIRouter()

RECENT_FAILURES = 86400  # failed jobs show for a day
SHOWN = 5  # rows of a list on Home; its own page has them all
NAMED = 2  # releases named in a row that stands for several

# A row for one stopped release, and a row for several that ask the same.
_ONE = {
    "choose": "Pick a copy of {}",
    "stuck": "Stuck: {}",
    "again": "Search again for {}",
    "failed": "Couldn't get {}",
    "broken": "Download failed: {}",
}
_MANY = {
    "choose": "{} albums to pick a copy of",
    "stuck": "{} downloads are stuck",
    "again": "{} albums to search for again",
    "failed": "Couldn't get {} albums",
    "broken": "{} downloads failed",
}


def _stopped(ask: str, items: list[dict]) -> dict:
    """The row for the releases that ask the same of you: by name if it is only one."""
    it = items[0]
    if len(items) > 1:
        return {
            "tone": it["tone"],
            "title": _MANY[ask].format(len(items)),
            "names": [i["title"] for i in items[:NAMED]],
            "more": max(0, len(items) - NAMED),
            "href": f"/get/coming#ask-{ask}",
            "action": "Open",
        }
    request = it["kind"] == "request"
    return {
        "tone": it["tone"],
        "title": _ONE[ask].format(it["title"]),
        "detail": it["reason"],
        "href": f"/wanted/{it['w']['id']}" if request else f"/get/coming#c-{it['key']}",
        "action": "Open",
        "name": it["title"],
    }


def _now(app) -> dict:
    """The left column: what needs you, and what is on its way."""
    state = app.state.state
    # Folders a download is still writing to are not up for review, or for a lookup, yet.
    folders = inbox_folders(app)
    queue = _queue(folders, "")
    needs = []
    watch = getattr(app.state, "source_watch", None)
    status = watch.status if watch else None
    if status and not status.get("connected"):
        label = getattr(app.state.source, "label", "The download source")
        reachable = status.get("reachable")
        needs.append(
            {
                "tone": "destructive" if not reachable else "warning",
                "title": f"Can't reach {label}" if not reachable else "Downloads are paused",
                "detail": "Get can't search or download until it's back."
                if not reachable
                else f"{label} isn't connected.",
                "href": "/get/coming",
                "action": "Open",
            }
        )
    if queue["total"]:
        needs.append(
            {
                "tone": "warning",
                "title": f"{queue['total']} folder{'s' if queue['total'] != 1 else ''} to review",
                "detail": "Looked up and waiting for your decision",
                "href": f"/inbox/folder?f={quote(queue['next'], safe='')}"
                if queue["next"]
                else "/inbox",
                "action": "Review",
                "path": queue["next"],
            }
        )
    unlooked = sum(1 for f in folders if f["shown"] == "new")
    if unlooked and not app.state.settings.auto_preview:
        needs.append(
            {
                "tone": "warning",
                "title": f"{unlooked} folder{'s' if unlooked != 1 else ''} not looked up",
                "detail": "Look them up to review them",
                "href": "/inbox?status=new",
                "action": "Open",
            }
        )
    # Requests and downloads that stopped for you: the same ones as Coming in.
    items = coming(app)
    for ask, stopped in asks(items):
        needs.append(_stopped(ask, stopped))
    fresh = follow.news(state)
    if fresh:
        names = list(dict.fromkeys(r["follow"] for r in fresh))
        needs.append(
            {
                "tone": "warning",
                "title": f"{len(fresh)} new release{'s' if len(fresh) != 1 else ''} to decide on",
                "detail": f"From {', '.join(names[:3])}{' and others' if len(names) > 3 else ''}",
                "href": "/get/following",
                "action": "Open",
            }
        )
    since = time.time() - RECENT_FAILURES
    broken = [
        j
        for j in state.jobs(30, dismissed=False)
        if j["status"] == "failed" and (j["finished_at"] or 0) > since and j["kind"] != "preview"
    ]
    if len(broken) == 1:
        j = broken[0]
        needs.append(
            {
                "tone": "destructive",
                "title": f"Job failed: {j['title']}",
                "detail": (j["error"] or "")[:140],
                "href": f"/jobs/{j['id']}",
                "action": "Open",
                "dismiss": f"/jobs/{j['id']}/dismiss",
            }
        )
    elif broken:
        needs.append(
            {
                "tone": "destructive",
                "title": f"{len(broken)} jobs failed",
                "names": [j["title"] for j in broken[:NAMED]],
                "more": max(0, len(broken) - NAMED),
                "href": "/jobs",
                "action": "Open",
            }
        )
    on_way = [it for it in items if it["group"] not in ("needs", "looking")]
    return {
        "needs": needs,
        "coming": on_way[:SHOWN],
        "coming_total": len(on_way),
        "looking": sum(1 for it in items if it["group"] == "looking"),
        "running": len(app.state.jobs.running()),
        "pending": app.state.jobs.pending(),
        "review_states": REVIEW,
        # The column also refreshes on its own, outside the full page's context.
        "sources_enabled": getattr(app.state, "source", None) is not None,
    }


def _care(lib, state) -> list[dict]:
    """Library upkeep, in counts that link to where you fix them."""
    with lib.transaction() as tx:
        no_cover = tx.query("SELECT COUNT(*) FROM albums WHERE artpath IS NULL OR artpath = ''")[0][
            0
        ]
        tracks, synced = tx.query(
            "SELECT COUNT(*), COALESCE(SUM(lyrics LIKE '[%:%]%'), 0) FROM items"
        )[0]
    counts = upgrades.find(lib, state)["counts"]
    rows = []

    def albums(n: int) -> str:
        return "album" if n == 1 else "albums"

    if no_cover:
        rows.append(("No cover file", no_cover, albums(no_cover), "/library/covers?filter=nofile"))
    for reason, label in (("damaged", "Damaged"), ("gone", "Files gone")):
        if n := counts.get(reason):
            rows.append((label, n, albums(n), f"/insights/upgrades?reason={reason}"))
    # A low bitrate is always lossy too: one row, with how many of them are low.
    if counts.get("lossy"):
        n, low = counts["lossy"], counts.get("bitrate") or 0
        unit = albums(n) + (f", {low} at a low bitrate" if low else "")
        rows.append(("Lossy", n, unit, "/insights/upgrades?reason=lossy"))
    if counts.get("incomplete"):
        n = counts["incomplete"]
        rows.append(("Incomplete", n, albums(n), "/insights/upgrades?reason=incomplete"))
    if tracks:
        rows.append(
            ("Synced lyrics", f"{round(100 * synced / tracks)}%", "of tracks", "/insights/lyrics")
        )
    return [{"label": a, "count": b, "unit": c, "href": d} for a, b, c, d in rows]


def _missing(lib, state, wanted) -> dict:
    rows = [r for r in discography.gaps(lib, state) if r["looked_up"]]
    with_gaps = sorted((r for r in rows if r["missing"]), key=lambda r: -len(r["missing"]))
    open_ids = {
        (w["source"], w["release_id"])
        for w in wanted
        if w["kind"] == "missing" and w["status"] not in ("cancelled", "failed")
    }
    for r in with_gaps:
        r["gettable"] = sum(1 for rel in r["missing"] if (r["source"], rel["id"]) not in open_ids)
    # An artist two catalogues know is one row here, the one with more missing.
    top: dict[str, dict] = {}
    for r in with_gaps:
        top.setdefault(discography.norm(r["artist"]), r)
    return {
        "looked": len(rows),
        "artists": len(with_gaps),
        "releases": sum(len(r["missing"]) for r in with_gaps),
        "top": list(top.values())[:SHOWN],
        "groups": len(discography.library_groups(lib)),
    }


@router.get("/")
def home(request: Request):
    app = request.app
    state = app.state.state
    lib = beets_ctx.lib()
    recent, _ = libsvc.albums("", "added", per_page=12)
    return render(
        request,
        "home.html",
        nav="home",
        **_now(app),
        missing=_missing(lib, state, state.wanted_list()),
        care=_care(lib, state),
        recent=recent,
        stats=libsvc.stats(),
        get_enabled=getattr(app.state, "acquirer", None) is not None,
    )


@router.get("/home/now")
def home_now(request: Request):
    return partial(request, "home/_now.html", **_now(request.app))

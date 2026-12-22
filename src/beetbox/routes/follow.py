"""Get › Following: artists, labels and events whose new releases come by themselves."""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from .. import discography, follow
from ..catalog import NAMES, CatalogError, valid
from ..web import flash, is_fragment, partial, redirect, render, toast, user

router = APIRouter(prefix="/get")

PAGE = "/get/following"
LATELY = 20
# What a row's menu can change: field, value -> (value stored, what the message says).
CHANGES: dict[str, dict[str, tuple[Any, str]]] = {
    "mode": {
        "get": ("get", "New releases are fetched for you"),
        "list": ("list", "New releases are only listed"),
    },
    "mine": {
        "1": (1, "Only artists in your library count"),
        "0": (0, "Every artist counts"),
    },
    "kinds": {
        "singles": (("album", "ep", "single"), "Singles count too"),
        "albums": (discography.DEFAULT_KINDS, "Only albums and EPs count"),
    },
}


def _follow_or_404(request: Request, follow_id: int) -> dict[str, Any]:
    f = request.app.state.state.follow(follow_id)
    if f is None:
        raise HTTPException(404, "you don't follow that")
    return f


def _busy(request: Request) -> bool:
    jobs = request.app.state.state.jobs(1, kind=follow.JOB_KIND)
    return bool(jobs and jobs[0]["status"] in ("queued", "running"))


@router.get("/following")
def following_page(request: Request, kind: str = "artist", source: str = "vocadb", q: str = ""):
    st = request.app.state
    if kind not in follow.KINDS:
        kind = "artist"
    if source not in follow.SOURCES[kind]:
        source = "vocadb"
    found, error = [], ""
    if q.strip():
        try:
            found = follow.search(st.catalog, kind, source, q)
        except CatalogError as e:
            error = str(e)
    follows = st.state.follows()
    for f in follows:
        f["url"] = follow.url(f)
    taken = {(f["kind"], f["source"], f["ref"]) for f in follows}
    lately = st.state.follow_releases(None, ("got",))[:LATELY]
    return render(
        request,
        "get/following.html",
        nav="get",
        news=follow.news(st.state),
        upcoming=list(reversed(st.state.follow_releases(None, ("upcoming",)))),
        lately=[{**r, "w": st.state.wanted(r["wanted_id"])} for r in lately],
        follows=follows,
        kind=kind,
        source=source,
        q=q,
        found=[{**x, "taken": (kind, x["source"], x["id"]) in taken} for x in found],
        error=error,
        kinds=follow.KINDS,
        kind_sources=follow.SOURCES,
        names=NAMES,
        busy=_busy(request),
        hours=st.settings.follow_hours,
        get_enabled=st.acquirer is not None,
    )


@router.get("/following/busy")
def following_busy(request: Request):
    """Polled while a check runs: 204 until it is done, then the page reloads itself."""
    if _busy(request):
        return Response(status_code=204)
    return Response(headers={"HX-Refresh": "true"})


@router.post("/following/check")
def check_now(request: Request, id: int | None = Form(None)):
    request.app.state.following.check([id] if id else None, user(request))
    return redirect(PAGE)


def _button(request: Request, vals: dict[str, str], title: str, text: str = ""):
    resp = partial(request, "get/_follow.html", follow=follow.button(request, **vals))
    resp.headers["HX-Trigger"] = toast(title, text).headers["HX-Trigger"]
    return resp


@router.post("/follow")
def follow_it(
    request: Request,
    kind: str = Form(...),
    source: str = Form(...),
    ref: str = Form(...),
    name: str = Form(...),
    original: str = Form(""),
    in_place: int = Form(0),
):
    if source not in follow.SOURCES.get(kind, ()) or not valid(source, ref) or not name.strip():
        raise HTTPException(400, "that can't be followed")
    request.app.state.following.add(kind, source, ref, name.strip(), original.strip())
    text = "What comes out from now on is fetched for you."
    if request.app.state.acquirer is None:
        text = "What comes out from now on is listed under Following."
    if in_place and is_fragment(request):
        vals = {"kind": kind, "source": source, "ref": ref, "name": name, "original": original}
        return _button(request, vals, f"Following {name}", text)
    flash(request, f"Following {name}. {text}", "ok")
    return redirect(PAGE)


@router.post("/follow/{follow_id}/stop")
def unfollow(request: Request, follow_id: int, in_place: int = Form(0)):
    f = _follow_or_404(request, follow_id)
    request.app.state.state.delete_follow(follow_id)
    if in_place and is_fragment(request):
        vals = {k: f[k] for k in ("kind", "source", "ref", "name", "original")}
        return _button(request, vals, f"Unfollowed {f['name']}", "What was asked for goes on.")
    flash(request, f"Unfollowed {f['name']}. What was asked for goes on.", "ok")
    return redirect(PAGE)


@router.post("/follow/{follow_id}/set")
def change(request: Request, follow_id: int, field: str = Form(...), value: str = Form(...)):
    f = _follow_or_404(request, follow_id)
    choice = CHANGES.get(field, {}).get(value)
    if choice is None:
        raise HTTPException(400, "unknown setting")
    st = request.app.state
    st.state.update_follow(follow_id, **{field: choice[0]})
    if field == "mine":
        # Those left out may count now.
        st.state.reconsider_follow_releases(follow_id)
    if field != "mode":
        st.following.check([follow_id], user(request))
    flash(request, f"{f['name']}: {choice[1][0].lower()}{choice[1][1:]}.", "ok")
    return redirect(PAGE)


def _release_or_404(request: Request, follow_id: int, release_id: str) -> dict[str, Any]:
    rows = request.app.state.state.follow_releases(follow_id)
    rel = next((r for r in rows if r["release_id"] == release_id), None)
    if rel is None:
        raise HTTPException(404, "release not found")
    return rel


@router.post("/following/get")
def get_one(request: Request, follow_id: int = Form(...), release_id: str = Form(...)):
    st = request.app.state
    if st.acquirer is None:
        raise HTTPException(404, "Get needs a download source")
    f = _follow_or_404(request, follow_id)
    rel = _release_or_404(request, follow_id, release_id)
    wid = st.following.request(f, rel)
    st.state.set_follow_release(follow_id, release_id, "got", note="", wanted_id=wid)
    st.acquirer.wake()
    if is_fragment(request):
        resp = partial(request, "wanted/_chip.html", w=st.state.wanted(wid))
        done = toast(f"Getting {rel['title']}", "Follow it under Coming in.")
        resp.headers["HX-Trigger"] = done.headers["HX-Trigger"]
        return resp
    flash(request, f"Getting {rel['title']}. Follow it under Coming in.", "ok")
    return redirect(PAGE)


@router.post("/following/dismiss")
def dismiss(request: Request, follow_id: int = Form(...), release_id: str = Form(...)):
    rel = _release_or_404(request, follow_id, release_id)
    request.app.state.state.set_follow_release(follow_id, release_id, "dismissed")
    undo = {
        "url": "/get/following/restore",
        "vals": {"follow_id": follow_id, "release_id": release_id},
    }
    if is_fragment(request):
        return toast(f"Dismissed {rel['title']}", undo=undo)
    flash(request, f"Dismissed {rel['title']}.", "ok", undo)
    return redirect(PAGE)


@router.post("/following/restore")
def restore(request: Request, follow_id: int = Form(...), release_id: str = Form(...)):
    rel = _release_or_404(request, follow_id, release_id)
    later = (rel["date"] or "") > time.strftime("%Y-%m-%d")
    st = request.app.state.state
    st.set_follow_release(follow_id, release_id, "upcoming" if later else "new")
    return redirect(PAGE)

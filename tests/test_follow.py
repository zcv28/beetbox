"""Following an artist, a label or an event: what comes out afterwards is fetched."""

# ruff: noqa: F811

from __future__ import annotations

import datetime as dt
import time

import httpx
import pytest

from beetbox import beets_ctx, follow
from beetbox.schedule import Scheduler

from conftest import make_album
from test_get import app, client, engine, want  # noqa: F401

LABEL = "11111111-1111-4111-8111-111111111111"
RG_NEW = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RG_OLD = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def day(offset=0):
    return dt.date.today() + dt.timedelta(days=offset)


def album(ident, title, date, artist="Test Artist", disc="Album", artist_id=7):
    if isinstance(date, dt.date):
        date = {"year": date.year, "month": date.month, "day": date.day}
    else:
        date = {"year": date}
    entry = {"categories": "Circle", "artist": {"id": artist_id, "name": artist}}
    return {
        **{"id": ident, "name": title, "defaultName": title, "artistString": artist},
        **{"discType": disc, "releaseDate": date, "artists": [entry]},
    }


class Site:
    """Answers the catalogue's searches; ``asked`` keeps what was asked for."""

    def __init__(self):
        self.albums, self.pages, self.asked, self.down = [], {}, [], False

    def get(self, url, params, interval):
        self.asked.append((url, params))
        if self.down:
            raise httpx.ConnectError("no answer")
        for part, answer in self.pages.items():
            if part in url:
                return answer
        start = params.get("start", 0)
        rows = self.albums[start : start + params.get("maxResults", 100)]
        return {"items": rows, "totalCount": len(self.albums)}


@pytest.fixture
def site(app, engine):
    acq, _ = engine
    s, fol = Site(), app.state.following
    fol.client_factory = lambda: s
    fol.can_get, fol.on_asked = (lambda: True), acq.wake
    app.state.acquirer = acq
    return s


def go(app, *args, **kw):
    """Follow something and let its first check run."""
    fid = app.state.following.add(*args, **kw)
    app.state.jobs.run_pending_sync()
    return fid


def check(app):
    app.state.following.check()
    app.state.jobs.run_pending_sync()


def states(app, fid):
    return {r["title"]: r["state"] for r in app.state.state.follow_releases(fid)}


def test_only_what_comes_out_afterwards_is_fetched(app, site):
    st = app.state.state
    site.albums = [
        album(1, "Out today", day()),
        album(2, "Back catalogue", day(-400)),
        album(3, "Some time this year", dt.date.today().year),
        album(4, "Next month", day(30)),
        album(5, "A single", day(), disc="Single"),
    ]
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    assert states(app, fid) == {
        "Out today": "got",
        "Some time this year": "before",
        "Next month": "upcoming",
    }
    (w,) = st.wanted_list()
    assert w["album"] == "Out today" and w["status"] == "queued" and w["via"] == f"follow:{fid}"
    assert w["history"][0]["text"] == "New release by Test Artist, which you follow"
    url, params = site.asked[0]
    assert params["releaseDateAfter"] == day().isoformat() and params["artistId[]"] == "7"
    check(app)  # nothing is asked for twice
    assert len(st.wanted_list()) == 1


def test_an_upcoming_release_is_fetched_once_it_is_out(app, site):
    st = app.state.state
    site.albums = [album(4, "Next month", day(30))]
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    assert not st.wanted_list()
    site.albums = [album(4, "Next month", day())]
    check(app)
    assert states(app, fid) == {"Next month": "got"} and len(st.wanted_list()) == 1


def test_a_release_whose_date_is_only_a_year_counts_when_it_appears_later(app, site):
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    site.albums = [album(3, "Added later", dt.date.today().year)]
    check(app)
    assert states(app, fid) == {"Added later": "got"}


def test_what_you_have_or_may_have_is_not_fetched(app, site, tmp_path):
    lib = beets_ctx.lib()
    from beets.library import Item

    folder = make_album(tmp_path / "x")
    for title in ("Mine", "Elma"):
        items = [Item.from_path(str(p).encode()) for p in sorted(folder.glob("*"))[:1]]
        a = lib.add_album(items)
        a.album, a.albumartist, a.year = title, "Test Artist", day().year
        a.store()
    site.albums = [
        album(1, "Mine", day()),
        album(2, "Elma (Limited Edition)", day()),
        album(3, "Fresh", day()),
    ]
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    got = states(app, fid)
    assert got["Mine"] == "owned" and got["Fresh"] == "got"
    assert got["Elma (Limited Edition)"] != "got"
    assert [w["album"] for w in app.state.state.wanted_list()] == ["Fresh"]


def test_what_you_turned_down_is_not_asked_for_again(app, site):
    st = app.state.state
    st.dismiss("release", follow.discography.dismiss_key("vocadb", "1"), "x")
    want(st, album="Cancelled", source="vocadb", release_id="2", status="cancelled")
    site.albums = [album(1, "Dismissed", day()), album(2, "Cancelled", day())]
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    assert set(states(app, fid).values()) == {"dismissed"}
    assert len(st.wanted_list()) == 1


def test_an_event_brings_only_artists_of_yours_until_you_say_otherwise(app, client, site, tmp_path):
    from beets.library import Item

    folder = make_album(tmp_path / "x")
    a = beets_ctx.lib().add_album([Item.from_path(str(sorted(folder.glob("*"))[0]).encode())])
    a.album, a.albumartist = "Old one", "Test Artist"
    a.store()
    site.albums = [
        album(1, "By mine", day()),
        album(2, "By a stranger", day(), artist="Stranger", artist_id=9),
    ]
    fid = go(app, "event", "touhoudb", "1", "Comiket")
    assert site.asked[0][1]["releaseEventSeriesId"] == "1"
    assert states(app, fid) == {"By mine": "got", "By a stranger": "other"}
    client.post(f"/get/follow/{fid}/set", data={"field": "mine", "value": "0"})
    app.state.jobs.run_pending_sync()
    assert states(app, fid)["By a stranger"] == "got"


def test_a_label_leaves_out_new_pressings_of_old_albums(app, site):
    def release(rg, title):
        credit = [{"name": "Someone", "artist": {"id": LABEL, "name": "Someone"}}]
        group = {"id": rg, "primary-type": "Album"}
        return {
            **{"id": rg, "title": title, "date": day().isoformat()},
            **{"release-group": group, "artist-credit": credit},
        }

    site.pages = {
        "/ws/2/release-group/" + RG_NEW: {"first-release-date": day().isoformat()},
        "/ws/2/release-group/" + RG_OLD: {"first-release-date": "2004-01-01"},
        "/ws/2/release": {
            "count": 2,
            "releases": [release(RG_NEW, "New"), release(RG_OLD, "Reissue")],
        },
    }
    fid = go(app, "label", "musicbrainz", LABEL, "A Label", mine=False)
    assert states(app, fid) == {"New": "got", "Reissue": "before"}


def test_listing_only_and_no_download_source_leave_it_to_you(app, client, site):
    st = app.state.state
    site.albums = [album(1, "First", day())]
    fid = go(app, "artist", "vocadb", "7", "Test Artist", mode="list")
    assert states(app, fid) == {"First": "new"} and not st.wanted_list()
    page = client.get("/get/following").text
    assert "For you to decide" in page and "First" in page
    assert "1 new release to decide on" in client.get("/").text
    ids = {"follow_id": fid, "release_id": "1"}
    client.post("/get/following/dismiss", data=ids)
    assert states(app, fid) == {"First": "dismissed"}
    client.post("/get/following/restore", data=ids)
    client.post("/get/following/get", data=ids)
    assert states(app, fid) == {"First": "got"} and len(st.wanted_list()) == 1


def test_a_site_that_is_down_is_said_and_tried_again(app, client, site):
    site.down = True
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    f = app.state.state.follow(fid)
    assert f["error"] and not f["checked_at"]
    assert "Couldn&#39;t check" in client.get("/get/following").text
    site.down, site.albums = False, [album(1, "First", day())]
    check(app)
    f = app.state.state.follow(fid)
    assert not f["error"] and f["checked_at"] and states(app, fid) == {"First": "got"}


def test_long_followed_looks_back_half_a_year_at_most(app, site):
    st = app.state.state
    fid = go(app, "artist", "vocadb", "7", "Test Artist")
    st.update_follow(fid, created_at=time.time() - 900 * 86400)
    check(app)
    assert site.asked[-1][1]["releaseDateAfter"] == day(-follow.LOOK_BACK_DAYS).isoformat()


def test_follow_and_unfollow_from_a_page(app, client, site):
    vals = {"kind": "artist", "source": "vocadb", "ref": "7", "name": "Test Artist"}
    r = client.post("/get/follow", data={**vals, "in_place": 1}, headers={"HX-Request": "true"})
    assert "Unfollow" in r.text and "Following Test Artist" in r.headers["HX-Trigger"]
    (f,) = app.state.state.follows()
    client.post("/get/follow", data=vals)  # twice is once
    assert len(app.state.state.follows()) == 1
    url = f"/get/follow/{f['id']}/stop"
    r = client.post(url, data={"in_place": 1}, headers={"HX-Request": "true"})
    assert ">Follow<" in r.text and not app.state.state.follows()
    for bad in ({"source": "nowhere"}, {"kind": "event", "source": "musicbrainz"}, {"ref": "x/y"}):
        assert client.post("/get/follow", data={**vals, **bad}).status_code == 400


def test_looking_up_who_to_follow(app, client, site, monkeypatch):
    def vdb(source, path, params):
        assert (source, path) == ("touhoudb", "releaseEventSeries")
        return {"items": [{"id": 1, "name": "Comiket", "defaultName": "コミックマーケット"}]}

    monkeypatch.setattr(app.state.catalog, "_vdb", vdb)
    page = client.get("/get/following?kind=event&source=touhoudb&q=comiket").text
    assert "コミックマーケット" in page and 'aria-label="Follow Comiket"' in page


def test_the_schedule_runs_what_is_due_and_survives_a_failure(app):
    st, ran = app.state.state, []
    s = Scheduler(st)

    def bad():
        ran.append("bad")
        raise RuntimeError("no")

    s.add("bad", lambda: 100, bad)
    s.add("good", lambda: 100, lambda: ran.append("good"))
    s.add("off", lambda: 0, lambda: ran.append("off"))
    s.tick(1000)
    s.tick(1050)
    assert ran == ["bad", "good"]
    again = Scheduler(st)  # a restart remembers
    again.add("good", lambda: 100, lambda: ran.append("again"))
    again.tick(1090)
    again.tick(1100)
    assert ran == ["bad", "good", "again"]
    again.tick(500)  # the clock was set back
    assert ran[-2:] == ["again", "again"]

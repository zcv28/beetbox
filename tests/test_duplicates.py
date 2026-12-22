"""Albums that are in the library twice."""

# ruff: noqa: F811

from __future__ import annotations

import pytest
from beets.library import Item

from beetbox import beets_ctx, duplicates

from test_get import app, client, engine  # noqa: F401


@pytest.fixture
def add(app):
    def make(album, artist="Yorushika", tracks=3, fmt="MP3", rate=320, **fields):
        items = [
            Item(title=f"T{i}", track=i, format=fmt, bitrate=rate * 1000, length=60,
                 path=f"/m/{artist}/{album}/{fmt}{rate}/{i}".encode())
            for i in range(tracks)
        ]  # fmt: skip
        a = beets_ctx.lib().add_album(items)
        a.album, a.albumartist = album, artist
        a.update(fields)
        a.store()
        return a.id

    return make


def found(app):
    groups = duplicates.find(beets_ctx.lib(), app.state.state)["groups"]
    return [(g["kind"], [a["id"] for a in g["albums"]]) for g in groups]


def test_the_same_album_under_either_script(app, add):
    kana = add("さよなら", artist="ヨルシカ")
    roman = add("Sayonara", albumartist_original="ヨルシカ", fmt="FLAC", rate=900)
    kept = add("Elma", album_original="エルマ")
    other = add("エルマ", rate=128)
    assert sorted(found(app)) == sorted([("same", [kept, other]), ("same", [roman, kana])])


def test_editions_are_told_apart_and_discs_are_not_duplicates(app, add):
    plain, deluxe = add("Best"), add("Best (Deluxe Edition)", tracks=9)
    add("Live (Disc 1)")
    add("Live (Disc 2)")
    add("Songs Vol. 1")
    add("Songs Vol. 2")
    add("Works [上巻]")
    add("Works [下巻]")
    add("Best", artist="Somebody Else")
    assert found(app) == [("edition", [deluxe, plain])]


def test_same_release_and_same_release_group(app, add):
    a, b = add("One", mb_albumid="r1"), add("Uno", mb_albumid="r1", tracks=2)
    c, d = add("Two", mb_releasegroupid="g"), add("Dos", mb_releasegroupid="g", tracks=2)
    assert sorted(found(app)) == [("edition", [c, d]), ("same", [a, b])]


def test_the_better_copy_is_pointed_out_only_when_it_is(app, add):
    st = app.state.state
    good, _ = add("A", fmt="FLAC", rate=900), add("A", rate=320)
    add("B")
    add("B")
    a, b = duplicates.find(beets_ctx.lib(), st)["groups"]
    assert a["albums"][0]["id"] == good and a["albums"][0]["best"]
    assert not b["albums"][0]["best"]
    # A damaged lossless copy is not the better one.
    item = beets_ctx.lib().get_album(good).items()[0]
    st.set_health(item.id, item.added, "damaged", "x")
    a = duplicates.find(beets_ctx.lib(), st)["groups"][0]
    assert a["albums"][0]["id"] != good


def test_the_page_keeps_deletes_and_lists_again(app, client, add):
    add("A", fmt="FLAC", rate=900)
    worse = add("A")
    page = client.get("/insights/duplicates").text
    assert "The same album" in page and "Better copy" in page and "Delete this copy" in page
    key = duplicates.find(beets_ctx.lib(), app.state.state)["groups"][0]["key"]
    client.post("/insights/duplicates/dismiss", data={"key": key})
    assert "No album is in the library twice" in client.get("/insights/duplicates").text
    client.post("/insights/duplicates/restore")
    data = {"delete": "1", "back": "/insights/duplicates"}
    r = client.post(f"/library/album/{worse}/remove", data=data, follow_redirects=False)
    assert r.headers["location"] == "/insights/duplicates"
    app.state.jobs.run_pending_sync()
    assert found(app) == []

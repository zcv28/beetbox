"""Home: what needs you, what is coming in, what is missing, how the library is doing."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from beetbox import beets_ctx, importer
from beetbox.settings import Settings

from conftest import make_album


@pytest.fixture
def app(env, fake_source):
    from beetbox.main import create_app

    return create_app(Settings.from_env(), background=False)


@pytest.fixture
def client(app):
    c = TestClient(app)
    assert c.post("/login", data={"password": "secret"}, follow_redirects=False).status_code == 303
    return c


def test_home_is_the_start_page(app, client):
    r = TestClient(app).get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    page = client.get("/").text
    nav = page.split('aria-label="Sections"')[1].split("</nav>")[0]
    assert nav.index('href="/"') < nav.index('href="/inbox"')
    assert "Nothing needs you right now." in page and "Nothing is downloading." in page
    assert "Your library is empty." in page


def test_needs_you_and_coming_in(app, client, env):
    state = app.state.state
    make_album(env["inbox"] / "Some rip")
    app.state.inbox.scan()
    state.upsert_folder("Some rip", status="ready")
    state.add_wanted(
        kind="missing",
        artist="A",
        album="Choose Me",
        status="choosing",
        status_text="No copy was clearly right",
        offers=[{"origin": "bob", "folder": "x", "folder_name": "Choose Me", "tracks": 3}],
    )
    # Copies it found that are gone: what is left is to search again, not to pick.
    state.add_wanted(
        kind="missing",
        artist="A",
        album="Gone Copies",
        status="choosing",
        status_text="No copy was clearly right",
    )
    state.add_wanted(
        kind="missing",
        artist="A",
        album="Never Found",
        status="failed",
        status_text="Nothing found",
    )
    state.add_wanted(
        kind="missing",
        artist="A",
        album="On Its Way",
        status="searching",
        status_text="Searching for A On Its Way",
    )
    page = client.get("/").text
    assert "1 folder to review" in page and "/inbox/folder?f=Some%20rip" in page
    assert "Pick a copy of Choose Me" in page and "Couldn&#39;t get Never Found" in page
    assert "Search again for Gone Copies" in page
    assert "On Its Way" in page and "Searching for A On Its Way" in page
    # The left column reloads on its own.
    now = client.get("/home/now").text
    assert "Pick a copy of Choose Me" in now and "<html" not in now


def test_many_of_a_kind_are_one_row(app, client):
    state = app.state.state
    for i in range(12):
        state.add_wanted(
            kind="missing",
            artist="A",
            album=f"Never Found {i:02d}",
            status="failed",
            status_text="Nothing found",
        )
    state.add_wanted(kind="missing", artist="A", album="Gone Copies", status="choosing")
    for i in range(7):
        state.add_wanted(kind="missing", artist="A", album=f"Next {i}", status="queued")
    for i in range(3):
        job = state.create_job("console", f"Broken {i}", {})
        state.set_job(job, status="failed", error="boom", finished_at=time.time())

    page = client.get("/home/now").text
    assert "Couldn&#39;t get 12 albums" in page and "and 10 more" in page
    assert "/get/coming#ask-failed" in page
    assert page.count("Never Found") == 2
    assert "3 jobs failed" in page
    # One of its kind keeps its name, and what is on its way stops at five.
    assert "Search again for Gone Copies" in page
    assert page.count('class="strong"') == 3 + 5
    assert '<span class="count">7</span>' in page

    # Coming in has them all, by what they ask, the long part closed.
    page = client.get("/get/coming").text
    assert 'id="ask-failed"' in page and 'id="ask-again"' in page
    assert 'id="more-failed"' in page and "Show 4 more" in page
    assert all(f"Never Found {i:02d}" in page for i in range(12))


def test_missing_and_library_care(app, client, env):
    folder = make_album(env["tmp"] / "seed" / "Test Album")
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "apply", "id": "fake-1", "source": "Fake"}})
    album = beets_ctx.lib().albums()[0]
    album["data_source"] = "VocaDB"
    album["mb_albumartistid"] = "77"
    album.store()
    rels = [
        {
            "id": str(i),
            "title": f"EP {i}",
            "original": "",
            "kind": "ep",
            "type": "EP",
            "date": "2020-01-01",
            "catalog": "",
            "artists": "",
            "url": "",
            "names": [f"EP {i}"],
        }
        for i in (1, 2)
    ]
    app.state.state.set_discography("vocadb", "77", "Test Artist", rels)
    page = client.get("/").text
    assert "2 releases by 1 artist" in page and "/library/artist?name=Test%20Artist" in page
    # Lossy 128 kbps test files, no cover file, no synced lyrics.
    assert "/insights/upgrades?reason=lossy" in page and "/library/covers?filter=nofile" in page
    assert '>0%</span> <span class="hint">of tracks' in page
    assert "Recently added" in page and "Test Album" in page

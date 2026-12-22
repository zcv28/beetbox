"""What must hold when something goes wrong, or two things happen at once."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from beetbox import acquire, beets_ctx, importer
from beetbox.auth import TrustedProxies, attempt_keys
from beetbox.inbox import deletable
from beetbox.routes.events import versions
from beetbox.state import State

from conftest import make_album
from test_get import app, engine, offer, transfer, want  # noqa: F401


@pytest.fixture
def client(app):  # noqa: F811
    c = TestClient(app)
    c.post("/login", data={"password": "secret"})
    return c


def wanted_id(w):
    return w if isinstance(w, int) else w["id"]


# ------------------------------------------------------------------ inbox


def two_albums(env, app):  # noqa: F811
    root = env["inbox"] / "box"
    make_album(root / "A", album="Test Album")
    make_album(root / "B", artist="Zed", album="Rare Demo")
    app.state.inbox.scan()
    app.state.inbox.queue_preview("box")
    app.state.jobs.run_pending_sync()
    return root


def decide(app, **by_album):  # noqa: F811
    row = app.state.state.folder("box")
    choices = {t["key"]: {"action": by_album[t["cur_album"][:4]]} for t in row["tasks"]}
    app.state.inbox.queue_import("box", choices)
    app.state.jobs.run_pending_sync()


def test_a_skipped_album_is_not_deleted_after_import(app, client, env):  # noqa: F811
    app.state.settings.delete_after_import = True
    root = two_albums(env, app)
    decide(app, Test="asis", Rare="skip")
    assert [a.album for a in beets_ctx.lib().albums()] == ["Test Album"]
    assert (root / "B").is_dir()
    row = app.state.state.folder("box")
    assert row["status"] == "imported" and row["kept"] == ["Rare Demo"]
    # Nor by "Delete imported", and the pages say what is left.
    client.post("/inbox/delete-imported")
    assert (root / "B").is_dir()
    page = client.get("/inbox/folder", params={"f": "box"}).text
    assert "Partly imported" in page and "Rare Demo" in page
    assert "Not imported: Rare Demo" in client.get("/inbox").text
    assert "Delete imported" not in client.get("/inbox").text


def test_a_fully_imported_folder_is_deleted_after_import(app, env):  # noqa: F811
    app.state.settings.delete_after_import = True
    root = two_albums(env, app)
    decide(app, Test="asis", Rare="asis")
    assert not root.exists() and app.state.state.folder("box") is None


def test_the_rest_of_a_folder_can_be_imported_later(app, client, env):  # noqa: F811
    root = two_albums(env, app)
    decide(app, Test="asis", Rare="skip")
    # Looked up again, as the page's search does: what was imported is still known.
    app.state.inbox.queue_preview("box")
    app.state.jobs.run_pending_sync()
    app.state.settings.delete_after_import = True
    decide(app, Test="skip", Rare="asis")
    assert {a.album for a in beets_ctx.lib().albums()} == {"Test Album", "Rare Demo"}
    assert not root.exists()


def test_a_folder_imported_in_two_goes_can_be_deleted_in_bulk(app, client, env):  # noqa: F811
    root = two_albums(env, app)
    decide(app, Test="asis", Rare="skip")
    decide(app, Test="skip", Rare="asis")
    row = app.state.state.folder("box")
    assert row["kept"] == [] and deletable(row)
    client.post("/inbox/delete-imported")
    assert not root.exists()


def test_imports_before_a_duplicate_question_are_remembered(app, env):  # noqa: F811
    lib = beets_ctx.lib()
    have = make_album(env["inbox"] / "have", artist="Zed", album="Rare Demo")
    importer.apply_folder(
        str(have), {importer.preview_folder(str(have))[0]["key"]: {"action": "asis"}}
    )
    two_albums(env, app)
    decide(app, Test="asis", Rare="asis")
    row = app.state.state.folder("box")
    assert row["status"] == "duplicate" and len(lib.albums()) == 2
    choices = {
        t["key"]: {"action": "skip"}
        if t["cur_album"] == "Test Album"
        else {"action": "asis", "duplicate": "keep"}
        for t in row["tasks"]
    }
    app.state.inbox.queue_import("box", choices)
    app.state.jobs.run_pending_sync()
    row = app.state.state.folder("box")
    assert row["status"] == "imported" and row["kept"] == [] and deletable(row)


def test_new_files_in_a_folder_forget_what_was_imported(app, env):  # noqa: F811
    root = two_albums(env, app)
    decide(app, Test="asis", Rare="skip")
    assert app.state.state.folder("box")["imports"]
    make_album(root / "A", album="Test Album", n=4)
    app.state.inbox.scan()
    assert app.state.state.folder("box")["imports"] == {}


def test_files_matching_no_track_are_not_deleted(app, env):  # noqa: F811
    app.state.settings.delete_after_import = True
    folder = make_album(env["inbox"] / "box", n=4)  # the release has three tracks
    app.state.inbox.scan()
    app.state.inbox.queue_preview("box")
    app.state.jobs.run_pending_sync()
    key = app.state.state.folder("box")["tasks"][0]["key"]
    choice = {key: {"action": "apply", "id": "fake-1", "source": "Fake"}}
    app.state.inbox.queue_import("box", choice)
    app.state.jobs.run_pending_sync()
    assert len(beets_ctx.lib().items()) == 3
    assert app.state.state.folder("box")["kept"] == ["04 Track 4.mp3"]
    assert (folder / "04 Track 4.mp3").is_file()


def test_only_folders_wholly_in_the_library_go_in_bulk():
    def row(**kw):
        base = {"status": "ready", "library": [{"album": "One"}], "tasks": [], "files": []}
        return {**base, "tagkeys": {"pairs": [["A", "One"]]}, "decisions": {}, **kw}

    assert deletable(row())
    assert deletable(row(tasks=[{"cur_album": "Eins"}]))  # matched by its ID
    assert not deletable(row(library=[]))
    assert not deletable(row(tagkeys={"pairs": [["A", "One"], ["B", "Two"]]}))
    assert not deletable(row(tasks=[{"cur_album": "One"}, {"cur_album": ""}]))
    assert not deletable(row(status="importing"))
    assert deletable(row(status="imported", library=[]))
    # Imported before the folder's row said what was left out.
    assert not deletable(row(status="imported", decisions={"k": {"action": "skip"}}))


# ------------------------------------------------------------------- undo


def test_a_job_that_stops_part_way_can_be_undone(app, client, env, monkeypatch):  # noqa: F811
    import beets.library

    lib = beets_ctx.lib()
    for n, name in (("a", "こい"), ("b", "よる")):
        folder = make_album(env["inbox"] / n, artist=f"Art {n}", album=name, n=1)
        key = importer.preview_folder(str(folder))[0]["key"]
        importer.apply_folder(str(folder), {key: {"action": "asis"}})
    sync, calls = beets.library.Album.try_sync, []

    def full(self, *a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("No space left on device")
        return sync(self, *a, **k)

    monkeypatch.setattr(beets.library.Album, "try_sync", full)
    job = app.state.jobs.submit("romanize", "r", {"write": True, "move": True, "dictionary": True})
    app.state.jobs.run_pending_sync()
    assert app.state.state.job(job)["status"] == "failed"
    assert {a.album for a in lib.albums()} == {"Koi", "Yoru"}

    assert "Undo" in client.get(f"/jobs/{job}").text
    client.post(f"/jobs/{job}/undo")
    app.state.jobs.run_pending_sync()
    assert {a.album for a in lib.albums()} == {"こい", "よる"}
    assert not any("album_original" in a for a in lib.albums())


def test_undo_outlives_the_lookups_after_it(app, client):  # noqa: F811
    st = app.state.state

    def old(title, undone=None):
        job = st.create_job("romanize", title, {})
        st.set_job(job, status="done")
        snap = st.add_snapshot(job, title, {})
        st.extend_snapshot(snap, [{"type": "item", "id": 1, "fields": {}, "absent": []}])
        if undone:
            st.mark_snapshot_undone(snap, undone)
        return job, snap

    (kept, snap), (gone, gone_snap) = old("Whole library"), old("Undone before", undone=1)
    for _ in range(510):
        st.set_job(st.create_job("preview", "Look up", {}), status="done")
    st.prune_jobs()
    assert st.snapshot_for_job(kept)["data"]["entries"][0]["id"] == 1
    assert st.job(gone) is None and st.snapshot(gone_snap) is None
    rows = st._exec("SELECT DISTINCT snapshot_id FROM snapshot_entries").fetchall()
    assert [r[0] for r in rows] == [snap]
    assert "Whole library" in client.get("/jobs").text  # and it can be found
    assert len(st.jobs(limit=100)) == 100


def test_forgetting_a_job_forgets_its_old_values(app):  # noqa: F811
    st = app.state.state
    snaps = []
    for _ in range(3):
        job = st.create_job("romanize", "r", {})
        st.set_job(job, status="done")
        snaps.append(st.add_snapshot(job, "r", {}))
        st.extend_snapshot(snaps[-1], [{"type": "item", "id": 1, "fields": {}, "absent": []}])
    st.prune_jobs(keep=1, keep_undo=1)
    rows = st._exec("SELECT snapshot_id FROM snapshot_entries").fetchall()
    assert [r[0] for r in rows] == snaps[-1:]
    assert st.snapshot(snaps[0]) is None


def test_snapshots_from_before_entries_had_a_table(app):  # noqa: F811
    st = app.state.state
    entry = {"type": "album", "id": 7, "fields": {"album": "x"}, "absent": []}
    snap = st.add_snapshot(1, "old", {"entries": [entry], "write": True, "move": False})
    assert st.snapshot(snap)["data"] == {"entries": [entry], "write": True, "move": False}


# ------------------------------------------------------------------- jobs


def until(check, seconds=5):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    return check()


def test_a_full_disk_does_not_stop_the_queue(app, monkeypatch):  # noqa: F811
    from beetbox import jobs as jobs_mod

    monkeypatch.setattr(jobs_mod, "RETRY_SAVE", 0.05)
    jobs, st = app.state.jobs, app.state.state
    jobs.register("noop")(lambda ctx: ctx.log("hi"))
    disk = {"full": True}
    append, set_job = st.append_log, st.set_job

    def refuse(fn):
        def call(*a, **k):
            if disk["full"]:
                raise sqlite3.OperationalError("database or disk is full")
            return fn(*a, **k)

        return call

    monkeypatch.setattr(st, "append_log", refuse(append))
    monkeypatch.setattr(st, "set_job", refuse(set_job))
    client = TestClient(app)
    jobs.start()
    try:
        first = jobs.submit("noop", "a")
        assert until(lambda: first in jobs._unsaved)
        assert jobs.alive() and client.get("/healthz").status_code == 200
        disk["full"] = False
        # Its result is written once there is room, without another job coming along.
        assert until(lambda: st.job(first)["status"] == "failed")
        second = jobs.submit("noop", "b")
        assert until(lambda: st.job(second)["status"] == "done")
    finally:
        jobs.stop()
    assert until(lambda: not jobs.alive())
    assert client.get("/healthz").status_code == 503


def test_reading_the_same_thing_from_two_threads(tmp_path):
    st = State(tmp_path / "state.db")
    ids = [st.create_job("noop", f"job {i}", {"n": i}) for i in range(4)]
    wrong, end = [], time.monotonic() + 1.5

    def read(n):
        while time.monotonic() < end and not wrong:
            try:
                job = st.job(ids[n])
                if job is None or job["params"] != {"n": n}:
                    wrong.append(job)
            except Exception as e:  # noqa: BLE001 - whatever it is, it is the failure
                wrong.append(e)

    threads = [threading.Thread(target=read, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not wrong


def test_a_job_that_exits_has_failed(app):  # noqa: F811
    def leave(ctx):
        raise SystemExit(2)

    app.state.jobs.register("leave")(leave)
    job = app.state.jobs.submit("leave", "x")
    app.state.jobs.run_pending_sync()
    assert app.state.state.job(job)["status"] == "failed"


# --------------------------------------------------------------- requests


def test_cancel_while_another_request_is_searched(app, client, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    want(st)
    second = wanted_id(want(st, album="Second", release_id="fake-2", lookup_id="fake-2"))
    search = src.search

    def and_cancel(text, **k):
        client.post(f"/wanted/{second}/cancel")
        return search(text, **k)

    src.search = and_cancel
    acq.tick()
    assert st.wanted(second)["status"] == "cancelled" and len(src.searched) == 1


@pytest.mark.parametrize("action", ["cancel", "remove"])
def test_stopping_a_request_during_its_own_search(app, client, engine, action):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = wanted_id(want(st))
    search = src.search

    def and_stop(text, **k):
        client.post(f"/wanted/{wid}/{action}")
        return search(text, **k)

    src.search = and_stop
    acq.tick()
    acq.tick()
    now = st.wanted(wid)
    assert (now is None) if action == "remove" else now["status"] == "cancelled"
    assert not src.fetched


def test_cancel_as_the_download_starts_stops_it_there_too(app, client, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = wanted_id(want(st))
    copy = offer("u1", "Test Artist - Test Album")
    fetch = src.fetch

    def and_cancel(origin, files):
        fetch(origin, files)
        src.rows = [{**transfer(copy, "queued"), "files": [{"id": "f1", "kind": "queued"}]}]
        client.post(f"/wanted/{wid}/cancel")

    src.fetch, src.offered = and_cancel, [copy]
    for _ in range(6):
        acq.tick()
    assert src.fetched and st.wanted(wid)["status"] == "cancelled"
    assert src.cancelled == [("u1", ["f1"], True)]


def test_cancel_while_its_download_is_checked(app, client, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = wanted_id(want(st))
    copy = offer("u1", "Test Artist - Test Album")
    src.offered = [copy]
    for _ in range(6):
        acq.tick()
    assert st.wanted(wid)["status"] == "downloading"
    src.rows = [{**transfer(copy, "downloading"), "percent": 40}]
    listed = acq.transfers

    def and_cancel():
        rows = listed()
        client.post(f"/wanted/{wid}/cancel")
        return rows

    acq.transfers = and_cancel
    acq.tick()
    w = st.wanted(wid)
    assert (w["status"], w["status_text"]) == ("cancelled", "Cancelled")


def test_a_request_cancelled_while_find_hands_it_a_download(app, engine, monkeypatch):  # noqa: F811
    acq, _ = engine
    st = app.state.state
    w = st.wanted(wanted_id(want(st)))
    monkeypatch.setattr(st, "move_wanted", lambda *a, **k: False)  # it moved on just now
    assert acq.adopt(w, "u1", "Music/Album", "Album") is False


def test_a_download_started_while_the_loop_works_is_kept(app, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    one = offer("u1", "One")
    src.rows = [{**transfer(one, "failed"), "transferred": 0}]
    acquire.remember_fetch(st, "u1", one["folder"], "One", "", "One", 3)
    search = src.search

    def and_start(text, **k):
        acquire.remember_fetch(st, "u9", "Music/New", "New", "", "New", 3)
        return search(text, **k)

    src.search = and_start
    acq.tick()
    fetches = st.meta(acquire.FETCHES_KEY)
    assert set(fetches) == {f"u1|{one['folder']}", "u9|Music/New"}
    assert fetches[f"u1|{one['folder']}"]["searching"]  # the loop's own change is there too


# ---------------------------------------------------------------- sign-in


def test_attempts_count_against_the_address_the_proxy_saw():
    proxies = TrustedProxies(["10.0.0.0/24"])

    def keys(peer, forwarded, by=proxies):
        return [k for k, _ in attempt_keys(by, peer, forwarded)]

    assert keys("10.0.0.2", "6.6.6.6, 203.0.113.9") == ["203.0.113.9"]
    assert keys("10.0.0.2", "6.6.6.6, 203.0.113.9, 10.0.0.3") == ["203.0.113.9"]
    assert keys("10.0.0.2", "") == ["10.0.0.2"]
    assert keys("192.0.2.1", "") == ["192.0.2.1"]
    # Not a known proxy: what it says counts, and so does the connection itself.
    for by in (proxies, TrustedProxies([])):
        assert keys("192.0.2.1", "6.6.6.6, 7.7.7.7", by) == ["192.0.2.1 for 7.7.7.7", "192.0.2.1"]


@pytest.fixture
def sign_in(app):  # noqa: F811
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from beetbox.main import RecordPeer

    c = TestClient(RecordPeer(ProxyHeadersMiddleware(app, trusted_hosts="*")))

    def post(address, password="no"):
        headers = {"X-Forwarded-For": address}
        r = c.post("/login", data={"password": password}, headers=headers, follow_redirects=False)
        return "ok" if r.status_code == 303 else "wait" if "Too many" in r.text else "wrong"

    return post


def test_made_up_addresses_run_into_a_limit(sign_in):
    assert {sign_in(f"198.51.100.{i}") for i in range(50)} == {"wrong"}
    assert sign_in("198.51.100.99", "secret") == "wait"


def test_one_visitor_does_not_lock_out_the_rest_of_a_proxy(sign_in):
    """Behind a proxy that isn't in BEETBOX_TRUSTED_PROXIES."""
    tries = [sign_in(f"6.6.6.{i}, 203.0.113.9") for i in range(80)]
    assert tries == ["wrong"] * 10 + ["wait"] * 70
    assert sign_in("203.0.113.10", "secret") == "ok"


# ----------------------------------------------------------- live updates


def test_inbox_version_follows_every_change(app, env):  # noqa: F811
    st = app.state.state
    seen = [versions(app)["inbox"]]

    def changed():
        seen.append(versions(app)["inbox"])
        return seen[-1] != seen[-2]

    st.upsert_folder("a", status="new")
    assert changed()
    assert not changed()
    st.upsert_folder("a", status="ready")
    assert changed()
    st.link_folder("a", 5)
    assert changed()
    st.link_folder("a", 5)
    assert not changed()  # tied to it already
    st.unlink_wanted(5)
    assert changed()
    st.delete_folder("a")
    assert changed()


# -------------------------------------------------------------- the pages


def test_flash_undo_is_an_action_of_the_alert(app, client):  # noqa: F811
    wid = wanted_id(want(app.state.state))
    page = client.post(f"/wanted/{wid}/remove").text
    action = page.split('<div class="alert-action">')[1].split("</div>")[0]
    assert f'action="/wanted/{wid}/restore"' in action and "Undo" in action


def test_a_thumbnail_is_never_seen_half_written(app, env, monkeypatch):  # noqa: F811
    import os

    from PIL import Image

    src = env["tmp"] / "cover.png"
    Image.new("RGB", (600, 600), "red").save(src)
    art = app.state.artwork
    replace, before = os.replace, []

    def look(tmp, out):
        before.append(out.exists())  # not there until it is whole
        replace(tmp, out)

    monkeypatch.setattr(os, "replace", look)
    out = art.thumbnail(src, 100)
    assert before == [False] and Image.open(out).size == (100, 100)
    assert [p.name for p in out.parent.iterdir()] == [out.name]

    def no_room(tmp, out):
        raise OSError("No space left on device")

    monkeypatch.setattr(os, "replace", no_room)
    with pytest.raises(OSError):
        art.thumbnail(src, 50)
    assert [p.name for p in out.parent.iterdir()] == [out.name]

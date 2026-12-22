from __future__ import annotations

# ruff: noqa: F811
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from beetbox import backup, restart
from beetbox.backup import Backups

from test_get import app, client, engine  # noqa: F401


def _db(path, value):
    with sqlite3.connect(path) as c:
        c.execute("create table t (v text)")
        c.execute("insert into t values (?)", (value,))
    return path


def _read(path):
    with sqlite3.connect(path) as c:
        return [r[0] for r in c.execute("select v from t")]


@pytest.fixture
def backups(tmp_path):
    dbs = {"library.db": _db(tmp_path / "lib.db", "lib"), "state.db": _db(tmp_path / "st.db", "st")}
    return Backups(tmp_path / "backups", dbs, hours=24, keep=3)


T0 = datetime(2026, 11, 15, 3, 0, 0)


def test_copies_both_databases(backups):
    folder = backups.run_once(T0)
    assert folder.name == "2026-11-15_030000"
    assert _read(folder / "library.db") == ["lib"]
    assert _read(folder / "state.db") == ["st"]


def test_copy_is_consistent_while_open_for_writing(backups, tmp_path):
    writer = sqlite3.connect(tmp_path / "lib.db")
    writer.execute("insert into t values ('more')")
    writer.commit()
    writer.execute("insert into t values ('uncommitted')")  # left open
    folder = backups.run_once(T0)
    writer.rollback()
    writer.close()
    assert _read(folder / "library.db") == ["lib", "more"]


def test_keeps_only_the_newest(backups):
    for d in range(5):
        backups.run_once(T0 + timedelta(days=d))
    assert [p.name[:10] for _, p in backups.copies()] == [
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
    ]


def test_due_after_the_newest_copy(backups):
    assert backups.due(T0) == T0  # none yet: now
    backups.run_once(T0)
    assert backups.due(T0) == T0 + timedelta(hours=24)


def test_failed_copy_leaves_nothing_behind(backups, monkeypatch):
    def boom(src, dest):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "copy_db", boom)
    with pytest.raises(OSError):
        backups.run_once(T0)
    assert list(backups.folder.iterdir()) == []
    assert backups.due(T0) == T0


def test_off_when_hours_is_zero(tmp_path):
    b = Backups(tmp_path / "backups", {}, hours=0, keep=7)
    b.start()
    assert not b.enabled
    # Turned on from the Settings page: the first copy is taken without a restart.
    b.configure(hours=24, keep=2)
    end = time.monotonic() + 5
    while not b.copies() and time.monotonic() < end:
        time.sleep(0.01)
    b.stop()
    assert len(b.copies()) == 1


# --------------------------------------------------------- going back to one


def _put(path, value):
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS t (v)")
        con.execute("DELETE FROM t")
        con.execute("INSERT INTO t VALUES (?)", (value,))
        con.commit()


def _value(path):
    with closing(sqlite3.connect(path)) as con:
        return con.execute("SELECT v FROM t").fetchone()[0]


@pytest.fixture
def two(tmp_path):
    dbs = {"library.db": tmp_path / "library.db", "state.db": tmp_path / "state.db"}
    b = backup.Backups(tmp_path / "backups", dbs, 24, 1)
    for p in dbs.values():
        _put(p, "old")
    copy = b.run_once(datetime(2026, 1, 1))
    for p in dbs.values():
        _put(p, "new")
    return b, dbs, copy


def test_a_backup_is_put_back_at_the_next_start(tmp_path, two):
    b, dbs, copy = two
    assert backup.apply_pending(tmp_path) is None  # nothing asked for
    backup.ask_restore(tmp_path, b, copy.name)
    result = backup.apply_pending(tmp_path)
    assert [_value(p) for p in dbs.values()] == ["old", "old"]
    assert result["from"] == copy.name and copy.exists()  # though only one is to be kept
    assert _value(b.folder / result["kept"] / "library.db") == "new"
    assert backup.apply_pending(tmp_path) is None
    assert not list(tmp_path.glob("*.restoring"))
    assert sorted(p.name for p in copy.iterdir()) == ["library.db", "state.db"]


@pytest.mark.parametrize("broken, junk", [("", b"broken" * 1000), ("-wal", b"left over")])
def test_a_database_that_can_not_be_read_is_set_aside_and_replaced(tmp_path, two, broken, junk):
    b, dbs, copy = two
    # The file itself, or the log next to it: that must not be applied to the copy put back.
    (tmp_path / f"library.db{broken}").write_bytes(junk)
    backup.ask_restore(tmp_path, b, copy.name)
    result = backup.apply_pending(tmp_path)
    assert "error" not in result
    assert [_value(p) for p in dbs.values()] == ["old", "old"]
    aside = b.folder / result["kept"]
    assert (aside / f"library.db{broken}").read_bytes() == junk
    assert _value(aside / "state.db") == "new" and [p for _, p in b.copies()] == [copy]


def test_a_damaged_backup_changes_nothing(tmp_path, two):
    b, dbs, copy = two
    (copy / "state.db").write_bytes(b"SQLite format 3\0" + b"x" * 5000)
    backup.ask_restore(tmp_path, b, copy.name)
    assert "state.db can't be read" in backup.apply_pending(tmp_path)["error"]
    assert [_value(p) for p in dbs.values()] == ["new", "new"]
    assert not (tmp_path / backup.PENDING).exists()  # not tried at every start


def test_going_back_from_the_page(app, client, monkeypatch):
    client.post("/settings/backups/now")
    copy = app.state.backups.copies()[-1][1]
    page = client.get("/settings/backups").text
    assert copy.name in page and "0 albums" in page
    data = {"name": copy.name}
    marker = app.state.settings.data_dir / backup.PENDING
    assert client.post("/settings/backups/restore", data={"name": "../x"}).status_code == 404
    job = app.state.jobs.submit("undo", "x", {"snapshot_id": 1})
    assert "Jobs are still running" in client.post("/settings/backups/restore", data=data).text
    assert not marker.exists()
    app.state.jobs.run_pending_sync()
    assert app.state.state.job(job)["status"] == "failed"
    # Not started by main.run: it says to restart by hand.
    assert "Restart beetbox to finish" in client.post("/settings/backups/restore", data=data).text
    assert marker.exists()
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(restart, "server", server)
    monkeypatch.setattr(restart, "_wanted", False)
    assert "starting over" in client.post("/settings/backups/restore", data=data).text
    assert server.should_exit

"""Small SQLite store for beetbox's own state (inbox folders and jobs).

This is separate from the beets library database.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    path TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'new',
    signature TEXT NOT NULL DEFAULT '',
    changed_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    best REAL,
    mode TEXT NOT NULL DEFAULT 'albums',
    error TEXT,
    tasks TEXT NOT NULL DEFAULT '[]',
    duplicates TEXT NOT NULL DEFAULT '{}',
    decisions TEXT NOT NULL DEFAULT '{}',
    job_id INTEGER
);
CREATE TABLE IF NOT EXISTS wanted (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    artist_original TEXT NOT NULL DEFAULT '',
    album_original TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    release_id TEXT NOT NULL DEFAULT '',
    lookup_id TEXT NOT NULL DEFAULT '',
    album_id INTEGER,
    want_lossless INTEGER NOT NULL DEFAULT 0,
    min_bitrate INTEGER NOT NULL DEFAULT 0,
    tracks TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    status_text TEXT NOT NULL DEFAULT '',
    query_idx INTEGER NOT NULL DEFAULT 0,
    search_id TEXT NOT NULL DEFAULT '',
    offers TEXT NOT NULL DEFAULT '[]',
    tried TEXT NOT NULL DEFAULT '[]',
    origin TEXT NOT NULL DEFAULT '',
    remote_folder TEXT NOT NULL DEFAULT '',
    folder TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS wanted_status ON wanted(status);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    params TEXT NOT NULL DEFAULT '{}',
    log TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    user TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
CREATE TABLE IF NOT EXISTS artist_art (
    name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);
-- Art embedded in an album's first track (width NULL: none), so the covers page
-- doesn't open every file again after a restart.
CREATE TABLE IF NOT EXISTS embedded_art (
    path TEXT PRIMARY KEY,
    mtime INTEGER NOT NULL,
    width INTEGER,
    height INTEGER
);
CREATE TABLE IF NOT EXISTS artist_aliases (
    alias TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    label TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL,
    undone_by INTEGER
);
CREATE INDEX IF NOT EXISTS snapshots_job ON snapshots(job_id);
-- The old values themselves, one album or track per row, written as the job goes: a job
-- that fails or is cut short part way can still be undone.
CREATE TABLE IF NOT EXISTS snapshot_entries (
    snapshot_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    object_id INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, type, object_id)
);
CREATE TABLE IF NOT EXISTS artist_romaji (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS discography (
    source TEXT NOT NULL,
    artist_id TEXT NOT NULL,
    artist TEXT NOT NULL,
    releases TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source, artist_id)
);
CREATE TABLE IF NOT EXISTS dismissed (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS plays (
    item_id INTEGER PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_played REAL,
    favorite INTEGER NOT NULL DEFAULT 0
);
-- Searches at the download source, and the release each was for (Find groups them by it).
CREATE TABLE IF NOT EXISTS searches (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    album TEXT NOT NULL DEFAULT '',
    wanted_id INTEGER,
    answers INTEGER,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS searches_wanted ON searches(wanted_id);
-- Artists, labels and events you follow, and what came out since (see follow.py).
CREATE TABLE IF NOT EXISTS follows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    original TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'get',
    kinds TEXT NOT NULL DEFAULT '[]',
    mine INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    checked_at REAL,
    UNIQUE (kind, source, ref)
);
-- What the check of the library's files found (health.py). ``added`` is the track's: beets
-- gives the number of a removed track to a new one.
CREATE TABLE IF NOT EXISTS health (
    item_id INTEGER PRIMARY KEY,
    added REAL NOT NULL,
    state TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    checked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS follow_releases (
    follow_id INTEGER NOT NULL,
    release_id TEXT NOT NULL,
    state TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    date TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL,
    wanted_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (follow_id, release_id)
);
CREATE INDEX IF NOT EXISTS follow_releases_state ON follow_releases(state);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after the first release: (name, definition).
FOLDER_MIGRATIONS = (
    ("files", "TEXT NOT NULL DEFAULT '[]'"),
    ("tagkeys", "TEXT NOT NULL DEFAULT '{}'"),
    ("library", "TEXT NOT NULL DEFAULT '[]'"),
    ("wanted_id", "INTEGER"),
    # Albums (or files) in an imported folder that were not imported with it.
    ("kept", "TEXT NOT NULL DEFAULT '[]'"),
    # What was imported from it so far: {task key: [its files that matched no track]}.
    ("imports", "TEXT NOT NULL DEFAULT '{}'"),
)

JOB_MIGRATIONS = (
    # Hidden from the jobs list and Home once you dismiss it (kept, with its log and undo).
    ("dismissed_at", "REAL"),
)

WANTED_MIGRATIONS = (
    # Every name its catalogue knows it by: {"artists": [...], "albums": [...]}, once asked.
    ("names", "TEXT"),
    # Bytes received from the current copy, and when they last grew (stall detection).
    ("progress_bytes", "INTEGER NOT NULL DEFAULT 0"),
    ("progress_at", "REAL"),
    ("progress_place", "INTEGER"),  # place in the uploader's queue: moving up counts as progress
    # Searches started again after every copy found had been tried.
    ("researched", "INTEGER NOT NULL DEFAULT 0"),
    # What happened to the request, oldest first: [{"at": ts, "text": "..."}].
    ("history", "TEXT NOT NULL DEFAULT '[]'"),
    # Searched for again by itself: when next, how often it was, and the copies ("origin|
    # folder") you turned down. quiet: back where it was, so nothing new to tell you.
    ("next_try", "REAL"),
    ("retries", "INTEGER NOT NULL DEFAULT 0"),
    ("refused", "TEXT NOT NULL DEFAULT '[]'"),
    ("quiet", "INTEGER NOT NULL DEFAULT 0"),
    # What asked for it when it wasn't you: "follow:3".
    ("via", "TEXT NOT NULL DEFAULT ''"),
)

WANTED_JSON = ("tracks", "offers", "tried", "history", "refused", "names")
FOLDER_JSON = (
    "tasks", "duplicates", "decisions", "files", "tagkeys", "library", "kept", "imports",
)  # fmt: skip
FOLDER_JSON_LISTS = ("tasks", "files", "library", "kept")


class Result:
    """What a query gave, complete: used like a cursor, but no longer tied to the database."""

    def __init__(self, rows: list[sqlite3.Row], lastrowid: int | None, rowcount: int):
        self._rows, self.lastrowid, self.rowcount = rows, lastrowid, rowcount

    def fetchall(self) -> list[sqlite3.Row]:
        return self._rows

    def fetchone(self) -> sqlite3.Row | None:
        return self._rows[0] if self._rows else None


class State:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(folders)")}
            for name, definition in FOLDER_MIGRATIONS:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE folders ADD COLUMN {name} {definition}")
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(jobs)")}
            for name, definition in JOB_MIGRATIONS:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(wanted)")}
            for name, definition in WANTED_MIGRATIONS:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE wanted ADD COLUMN {name} {definition}")
            # Jobs interrupted by a restart can never finish.
            self._conn.execute(
                "UPDATE jobs SET status='failed', error='interrupted by restart', "
                "finished_at=? WHERE status IN ('queued','running')",
                (time.time(),),
            )
            self._conn.execute(
                "UPDATE folders SET status='new', job_id=NULL "
                "WHERE status IN ('queued','previewing','importing')"
            )
            # Their folders are looked up again, so their requests pick up from there.
            self._conn.execute(
                "UPDATE wanted SET status='arrived' WHERE status IN ('lookup','importing')"
            )

    def _exec(self, sql: str, args: tuple = ()) -> Result:
        # The rows are read before the lock is let go: another thread that runs the same
        # query on this connection would change them while they are read.
        with self._lock:
            cur = self._conn.execute(sql, args)
            return Result(cur.fetchall(), cur.lastrowid, cur.rowcount)

    # ----------------------------------------------------------------- folders

    @staticmethod
    def _folder(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        for k in FOLDER_JSON:
            d[k] = json.loads(d[k] or ("[]" if k in FOLDER_JSON_LISTS else "{}"))
        return d

    def folders(self) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM folders ORDER BY path COLLATE NOCASE").fetchall()
        return [self._folder(r) for r in rows]  # type: ignore[misc]

    def folder(self, path: str) -> dict[str, Any] | None:
        return self._folder(self._exec("SELECT * FROM folders WHERE path=?", (path,)).fetchone())

    def upsert_folder(self, path: str, **fields: Any) -> None:
        fields = {k: (json.dumps(v) if k in FOLDER_JSON else v) for k, v in fields.items()}
        fields["updated_at"] = time.time()
        with self._lock:
            exists = self._conn.execute("SELECT 1 FROM folders WHERE path=?", (path,)).fetchone()
            if exists:
                sets = ", ".join(f"{k}=?" for k in fields)
                self._conn.execute(
                    f"UPDATE folders SET {sets} WHERE path=?", (*fields.values(), path)
                )
            else:
                cols = ", ".join(["path", *fields])
                qs = ", ".join("?" * (len(fields) + 1))
                self._conn.execute(
                    f"INSERT INTO folders ({cols}) VALUES ({qs})", (path, *fields.values())
                )

    def folders_version(self) -> str:
        """Changes whenever a folder is added, changes or goes away (cheap: no JSON is read)."""
        row = self._exec(
            "SELECT COUNT(*), MAX(updated_at), SUM(updated_at) FROM folders"
        ).fetchone()
        return ":".join(str(v) for v in tuple(row))

    def delete_folder(self, path: str) -> None:
        self._exec("DELETE FROM folders WHERE path=?", (path,))

    # ------------------------------------------------------------------ wanted
    # Albums you asked beetbox to get (see acquire.py).

    @staticmethod
    def _wanted(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        for k in WANTED_JSON:
            d[k] = json.loads(d[k]) if d[k] is not None else None
        d["want_lossless"] = bool(d["want_lossless"])
        return d

    def add_wanted(self, **fields: Any) -> int:
        now = time.time()
        fields = {k: (json.dumps(v) if k in WANTED_JSON else v) for k, v in fields.items()}
        fields.setdefault("created_at", now)
        fields["updated_at"] = now
        cols = ", ".join(fields)
        qs = ", ".join("?" * len(fields))
        cur = self._exec(f"INSERT INTO wanted ({cols}) VALUES ({qs})", tuple(fields.values()))
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def wanted(self, wanted_id: int) -> dict[str, Any] | None:
        return self._wanted(self._exec("SELECT * FROM wanted WHERE id=?", (wanted_id,)).fetchone())

    def wanted_list(self, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        if statuses:
            qs = ", ".join("?" * len(statuses))
            rows = self._exec(
                f"SELECT * FROM wanted WHERE status IN ({qs}) ORDER BY id", statuses
            ).fetchall()
        else:
            rows = self._exec("SELECT * FROM wanted ORDER BY id").fetchall()
        return [self._wanted(r) for r in rows]  # type: ignore[misc]

    def wanted_for_release(self, source: str, release_id: str) -> dict[str, Any] | None:
        row = self._exec(
            "SELECT * FROM wanted WHERE source=? AND release_id=? ORDER BY id DESC LIMIT 1",
            (source, release_id),
        ).fetchone()
        return self._wanted(row)

    def wanted_for_album(self, album_id: int) -> dict[str, Any] | None:
        row = self._exec(
            "SELECT * FROM wanted WHERE album_id=? ORDER BY id DESC LIMIT 1", (album_id,)
        ).fetchone()
        return self._wanted(row)

    def update_wanted(self, wanted_id: int, **fields: Any) -> None:
        fields = {k: (json.dumps(v) if k in WANTED_JSON else v) for k, v in fields.items()}
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE wanted SET {sets} WHERE id=?", (*fields.values(), wanted_id))

    def move_wanted(self, wanted_id: int, was: str, **fields: Any) -> bool:
        """Update a request only if its status is still ``was``. False when it isn't: you
        cancelled or removed it, or it moved on, since it was read."""
        fields = {k: (json.dumps(v) if k in WANTED_JSON else v) for k, v in fields.items()}
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        cur = self._exec(
            f"UPDATE wanted SET {sets} WHERE id=? AND status=?", (*fields.values(), wanted_id, was)
        )
        return cur.rowcount > 0

    def link_folder(self, path: str, wanted_id: int) -> None:
        """Mark an inbox folder as the download for a request."""
        self._exec(
            "UPDATE folders SET wanted_id=?, updated_at=? WHERE path=? AND wanted_id IS NOT ?",
            (wanted_id, time.time(), path, wanted_id),
        )

    def unlink_wanted(self, wanted_id: int) -> None:
        """Its inbox folder is an ordinary folder again (the request was stopped or removed)."""
        self._exec(
            "UPDATE folders SET wanted_id=NULL, updated_at=? WHERE wanted_id=?",
            (time.time(), wanted_id),
        )

    def delete_wanted(self, wanted_id: int) -> None:
        self._exec("DELETE FROM wanted WHERE id=?", (wanted_id,))
        self.unlink_wanted(wanted_id)

    REMOVED_KEY = "removed_wanted"

    def remove_wanted(self, wanted_id: int) -> None:
        """Delete a request, keeping a copy (the last 20) so Undo can bring it back."""
        with self._lock:
            w = self.wanted(wanted_id)
            if w is None:
                return
            kept = self.meta(self.REMOVED_KEY) or {}
            kept.pop(str(wanted_id), None)
            kept[str(wanted_id)] = w
            self.set_meta(self.REMOVED_KEY, dict(list(kept.items())[-20:]))
            self.delete_wanted(wanted_id)

    def restore_wanted(self, wanted_id: int) -> bool:
        """Bring back a request removed with remove_wanted (same ID, same history)."""
        with self._lock:
            kept = self.meta(self.REMOVED_KEY) or {}
            w = kept.pop(str(wanted_id), None)
            if w is None or self.wanted(wanted_id) is not None:
                return False
            self.add_wanted(**w)
            self.set_meta(self.REMOVED_KEY, kept)
            return True

    # ---------------------------------------------------------------- searches

    def log_search(
        self,
        search_id: str,
        text: str,
        artist: str = "",
        album: str = "",
        wanted_id: int | None = None,
    ) -> None:
        """Remember which release a search at the download source was for."""
        self._exec(
            "INSERT OR REPLACE INTO searches (id, text, artist, album, wanted_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (search_id, text, artist, album, wanted_id, time.time()),
        )
        # The source forgets searches long before this.
        self._exec("DELETE FROM searches WHERE created_at < ?", (time.time() - 180 * 86400,))

    def search_answered(self, search_id: str, answers: int) -> None:
        self._exec("UPDATE searches SET answers=? WHERE id=?", (answers, search_id))

    def searches_logged(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        qs = ",".join("?" * len(ids))
        rows = self._exec(f"SELECT * FROM searches WHERE id IN ({qs})", tuple(ids)).fetchall()
        return {r["id"]: dict(r) for r in rows}

    def searches_for_wanted(self, wanted_id: int) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT * FROM searches WHERE wanted_id=? ORDER BY created_at DESC", (wanted_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def wanted_changed_since(self, ts: float) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT * FROM wanted WHERE updated_at > ? ORDER BY updated_at LIMIT 20", (ts,)
        ).fetchall()
        return [self._wanted(r) for r in rows]  # type: ignore[misc]

    def wanted_version(self) -> str:
        """Changes whenever a request is added, moves on or goes away."""
        row = self._exec("SELECT COUNT(*), MAX(updated_at) FROM wanted").fetchone()
        return ":".join(str(v) for v in tuple(row))

    # -------------------------------------------------------------------- jobs

    def create_job(self, kind: str, title: str, params: dict, user: str | None = None) -> int:
        cur = self._exec(
            "INSERT INTO jobs (kind, title, params, created_at, user) VALUES (?,?,?,?,?)",
            (kind, title, json.dumps(params), time.time(), user),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def job(self, job_id: int) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["params"] = json.loads(d["params"])
        return d

    def jobs(
        self,
        limit: int = 100,
        kind: str | None = None,
        dismissed: bool | None = None,
        undoable: bool = False,
    ) -> list[dict[str, Any]]:
        """The latest jobs. ``dismissed``: only those you dismissed (True), only the
        others (False), or all of them (None). ``undoable``: older ones that can still be
        undone as well."""
        where, args = [], []
        if kind:
            where.append("kind=?")
            args.append(kind)
        if dismissed is not None:
            where.append(f"dismissed_at IS {'NOT ' if dismissed else ''}NULL")
        match = f" WHERE {' AND '.join(where)}" if where else ""
        pick = f"id IN (SELECT id FROM jobs{match} ORDER BY id DESC LIMIT ?)"
        if undoable:
            pick = f"({pick} OR id IN (SELECT job_id FROM snapshots WHERE undone_by IS NULL))"
        rows = self._exec(
            "SELECT id, kind, title, status, error, created_at, started_at, finished_at, user, "
            f"dismissed_at FROM jobs WHERE {' AND '.join([*where, pick])} ORDER BY id DESC",
            (*args, *args, limit),
        )
        return [dict(r) for r in rows.fetchall()]

    def dismissed_jobs(self) -> int:
        return self._exec("SELECT COUNT(*) FROM jobs WHERE dismissed_at IS NOT NULL").fetchone()[0]

    def dismiss_jobs(self, ids: list[int] | None = None) -> int:
        """Hide finished jobs (these, or every one) from the jobs list and Home."""
        sql = (
            "UPDATE jobs SET dismissed_at=? WHERE dismissed_at IS NULL "
            "AND status NOT IN ('queued', 'running')"
        )
        args: tuple = (time.time(),)
        if ids is not None:
            if not ids:
                return 0
            sql += f" AND id IN ({','.join('?' * len(ids))})"
            args += tuple(ids)
        return self._exec(sql, args).rowcount

    def restore_jobs(self, ids: list[int] | None = None) -> int:
        """Show dismissed jobs again (these, or every one)."""
        sql = "UPDATE jobs SET dismissed_at=NULL WHERE dismissed_at IS NOT NULL"
        args: tuple = ()
        if ids is not None:
            if not ids:
                return 0
            sql += f" AND id IN ({','.join('?' * len(ids))})"
            args = tuple(ids)
        return self._exec(sql, args).rowcount

    def jobs_version(self) -> str:
        """Changes whenever a job is added, starts, finishes, is dismissed or restored."""
        row = self._exec(
            "SELECT MAX(id), SUM(status IN ('queued', 'running')), MAX(started_at), "
            "MAX(finished_at), COUNT(dismissed_at), MAX(dismissed_at) FROM jobs"
        ).fetchone()
        return ":".join(str(v) for v in tuple(row))

    def jobs_finished_since(self, ts: float) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT id, kind, title, status, error, finished_at FROM jobs "
            "WHERE finished_at > ? ORDER BY finished_at LIMIT 20",
            (ts,),
        )
        return [dict(r) for r in rows.fetchall()]

    def set_job(self, job_id: int, **fields: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE jobs SET {sets} WHERE id=?", (*fields.values(), job_id))

    def append_log(self, job_id: int, text: str) -> None:
        self._exec("UPDATE jobs SET log = log || ? WHERE id=?", (text, job_id))

    def prune_jobs(self, keep: int = 500, keep_undo: int = 100) -> None:
        """Forget old jobs. The latest ``keep_undo`` that can still be undone stay however
        many lookups and imports ran since."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM jobs WHERE id NOT IN (SELECT id FROM jobs ORDER BY id DESC LIMIT ?) "
                "AND id NOT IN (SELECT DISTINCT job_id FROM snapshots WHERE undone_by IS NULL "
                "ORDER BY job_id DESC LIMIT ?) "
                "AND status NOT IN ('queued','running')",
                (keep, keep_undo),
            )
            # By snapshot, so the entries (one per album and track) are found by their key
            # instead of all being read after every job.
            gone = "FROM snapshots WHERE job_id NOT IN (SELECT id FROM jobs)"
            self._conn.execute(
                f"DELETE FROM snapshot_entries WHERE snapshot_id IN (SELECT id {gone})"
            )
            self._conn.execute(f"DELETE {gone}")

    # -------------------------------------------------------------- artist art

    def artist_art(self) -> dict[str, dict[str, Any]]:
        rows = self._exec("SELECT * FROM artist_art").fetchall()
        return {r["name"]: dict(r) for r in rows}

    def set_artist_art(
        self, name: str, status: str, source: str = "", url: str = "", note: str = ""
    ) -> None:
        self._exec(
            "INSERT INTO artist_art (name, status, source, url, note, updated_at) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status, "
            "source=excluded.source, url=excluded.url, note=excluded.note, "
            "updated_at=excluded.updated_at",
            (name, status, source, url, note[:500], time.time()),
        )

    # ------------------------------------------------------------ embedded art

    def embedded_art(self) -> dict[tuple[str, int], tuple[int, int] | None]:
        rows = self._exec("SELECT path, mtime, width, height FROM embedded_art").fetchall()
        return {(r[0], r[1]): None if r[2] is None else (r[2], r[3]) for r in rows}

    def set_embedded_art(self, path: str, mtime: int, size: tuple[int, int] | None) -> None:
        w, h = size if size is not None else (None, None)
        self._exec(
            "INSERT OR REPLACE INTO embedded_art (path, mtime, width, height) VALUES (?,?,?,?)",
            (path, mtime, w, h),
        )

    # ---------------------------------------------------------- artist aliases

    def artist_aliases(self) -> dict[str, str]:
        """Casefolded alias -> the album artist name it is merged into."""
        rows = self._exec("SELECT alias, name FROM artist_aliases").fetchall()
        return {r["alias"]: r["name"] for r in rows}

    def set_artist_alias(self, alias: str, name: str) -> None:
        key = alias.strip().casefold()
        if not key or key == name.strip().casefold():
            return
        with self._lock:
            # Aliases that pointed at ``alias`` now point at its new name.
            self._conn.execute("UPDATE artist_aliases SET name=? WHERE name=?", (name, alias))
            self._conn.execute(
                "INSERT INTO artist_aliases (alias, name, created_at) VALUES (?,?,?) "
                "ON CONFLICT(alias) DO UPDATE SET name=excluded.name",
                (key, name, time.time()),
            )
            self._conn.execute(
                "DELETE FROM artist_aliases WHERE alias=?", (name.strip().casefold(),)
            )

    def delete_artist_alias(self, alias: str) -> None:
        self._exec("DELETE FROM artist_aliases WHERE alias=?", (alias.casefold(),))

    # ----------------------------------------------------------- artist romaji

    def artist_romaji(self, key: str) -> tuple[str, float] | None:
        """Cached romanized artist name ("" = none found) and when it was looked up."""
        row = self._exec(
            "SELECT name, updated_at FROM artist_romaji WHERE key=?", (key,)
        ).fetchone()
        return (row["name"], row["updated_at"]) if row else None

    def set_artist_romaji(self, key: str, name: str) -> None:
        self._exec(
            "INSERT INTO artist_romaji (key, name, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
            (key, name, time.time()),
        )

    # --------------------------------------------------------------- snapshots

    def add_snapshot(self, job_id: int, label: str, data: dict[str, Any]) -> int:
        cur = self._exec(
            "INSERT INTO snapshots (job_id, label, data, created_at) VALUES (?,?,?,?)",
            (job_id, label, json.dumps(data), time.time()),
        )
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def extend_snapshot(
        self, snap_id: int, entries: list[dict[str, Any]], data: dict[str, Any] | None = None
    ) -> None:
        """Add records to a snapshot (one saved again replaces itself), and update its options."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO snapshot_entries (snapshot_id, type, object_id, data) "
                    "VALUES (?,?,?,?)",
                    [(snap_id, e["type"], e["id"], json.dumps(e)) for e in entries],
                )
                if data is not None:
                    self._conn.execute(
                        "UPDATE snapshots SET data=? WHERE id=?", (json.dumps(data), snap_id)
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def snapshot(self, snap_id: int) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM snapshots WHERE id=?", (snap_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["data"] = json.loads(d["data"])
        rows = self._exec(
            "SELECT data FROM snapshot_entries WHERE snapshot_id=? ORDER BY rowid", (snap_id,)
        ).fetchall()
        # Snapshots from before 1.1.1 hold their records in ``data`` itself.
        d["data"]["entries"] = [*d["data"].get("entries", []), *(json.loads(r[0]) for r in rows)]
        return d

    def snapshot_for_job(self, job_id: int) -> dict[str, Any] | None:
        row = self._exec(
            "SELECT id FROM snapshots WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,)
        ).fetchone()
        return self.snapshot(row["id"]) if row else None

    def mark_snapshot_undone(self, snap_id: int, job_id: int) -> None:
        self._exec("UPDATE snapshots SET undone_by=? WHERE id=?", (job_id, snap_id))

    # ------------------------------------------------------------ discography

    def discographies(self) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM discography").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["releases"] = json.loads(d["releases"] or "[]")
            out.append(d)
        return out

    def discography(self, source: str, artist_id: str) -> dict[str, Any] | None:
        r = self._exec(
            "SELECT * FROM discography WHERE source=? AND artist_id=?", (source, artist_id)
        ).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["releases"] = json.loads(d["releases"] or "[]")
        return d

    def set_discography(
        self, source: str, artist_id: str, artist: str, releases: list[dict], error: str = ""
    ) -> None:
        with self._lock:
            if error:
                # Keep the releases from the last good lookup.
                self._conn.execute(
                    "INSERT INTO discography (source, artist_id, artist, error, updated_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(source, artist_id) DO UPDATE SET "
                    "artist=excluded.artist, error=excluded.error, updated_at=excluded.updated_at",
                    (source, artist_id, artist, error[:500], time.time()),
                )
                return
            self._conn.execute(
                "INSERT INTO discography (source, artist_id, artist, releases, error, updated_at) "
                "VALUES (?,?,?,?,NULL,?) ON CONFLICT(source, artist_id) DO UPDATE SET "
                "artist=excluded.artist, releases=excluded.releases, error=NULL, "
                "updated_at=excluded.updated_at",
                (source, artist_id, artist, json.dumps(releases), time.time()),
            )

    def prune_discography(self, keep: set[tuple[str, str]]) -> None:
        """Forget artists that are no longer in the library."""
        with self._lock:
            for r in self._conn.execute("SELECT source, artist_id FROM discography").fetchall():
                if (r["source"], r["artist_id"]) not in keep:
                    self._conn.execute(
                        "DELETE FROM discography WHERE source=? AND artist_id=?",
                        (r["source"], r["artist_id"]),
                    )

    # -------------------------------------------------------------- dismissed

    def dismissed(self, kind: str) -> dict[str, str]:
        rows = self._exec("SELECT key, label FROM dismissed WHERE kind=?", (kind,)).fetchall()
        return {r["key"]: r["label"] for r in rows}

    # --------------------------------------------------------------- following

    def follows(self) -> list[dict[str, Any]]:
        rows = self._exec("SELECT * FROM follows ORDER BY name COLLATE NOCASE").fetchall()
        return [{**dict(r), "kinds": json.loads(r["kinds"]), "mine": bool(r["mine"])} for r in rows]

    def follow(self, follow_id: int) -> dict[str, Any] | None:
        return next((f for f in self.follows() if f["id"] == follow_id), None)

    def add_follow(
        self, kind: str, source: str, ref: str, name: str, original: str = "", **fields: Any
    ) -> int:
        """Follow something; what is followed already stays as it is."""
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO follows "
                "(kind, source, ref, name, original, mode, kinds, mine, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    *(kind, source, ref, name, original, fields["mode"]),
                    *(json.dumps(list(fields["kinds"])), int(fields["mine"]), time.time()),
                ),
            )
            row = self._conn.execute(
                "SELECT id FROM follows WHERE kind=? AND source=? AND ref=?", (kind, source, ref)
            ).fetchone()
        return int(row["id"])

    def update_follow(self, follow_id: int, **fields: Any) -> None:
        if "kinds" in fields:
            fields["kinds"] = json.dumps(list(fields["kinds"]))
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE follows SET {sets} WHERE id=?", (*fields.values(), follow_id))

    def delete_follow(self, follow_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM follows WHERE id=?", (follow_id,))
            self._conn.execute("DELETE FROM follow_releases WHERE follow_id=?", (follow_id,))

    def follow_releases(
        self, follow_id: int | None, states: tuple[str, ...] = ()
    ) -> list[dict[str, Any]]:
        """What came out from one follow, or all (None), newest first. Each is the release
        with ``follow_id``, ``release_id``, ``state``, ``note``, ``wanted_id`` and ``follow``
        (its name)."""
        where, args = ["1"], []
        if follow_id is not None:
            where.append("r.follow_id=?")
            args.append(follow_id)
        if states:
            where.append(f"r.state IN ({','.join('?' * len(states))})")
            args += states
        rows = self._exec(
            "SELECT r.*, f.name AS follow, f.kind AS follow_kind FROM follow_releases r "
            f"JOIN follows f ON f.id = r.follow_id WHERE {' AND '.join(where)} "
            "ORDER BY r.date DESC, r.release_id",
            tuple(args),
        ).fetchall()
        out = []
        for r in map(dict, rows):
            out.append({**json.loads(r.pop("data")), **r})
        return out

    def save_follow_release(
        self,
        follow_id: int,
        rel: dict[str, Any],
        state: str,
        note: str = "",
        wanted_id: int | None = None,
    ) -> None:
        self._exec(
            "INSERT OR REPLACE INTO follow_releases "
            "(follow_id, release_id, state, note, date, data, wanted_id, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                *(follow_id, rel["id"], state, note, rel.get("date") or ""),
                *(json.dumps(rel), wanted_id, time.time()),
            ),
        )

    def set_follow_release(
        self, follow_id: int, release_id: str, state: str, **fields: Any
    ) -> None:
        fields = {"state": state, "updated_at": time.time(), **fields}
        sets = ", ".join(f"{k}=?" for k in fields)
        self._exec(
            f"UPDATE follow_releases SET {sets} WHERE follow_id=? AND release_id=?",
            (*fields.values(), follow_id, release_id),
        )

    def reconsider_follow_releases(self, follow_id: int) -> None:
        """Forget which were left out as nobody's of yours, so the next check looks again."""
        self._exec("DELETE FROM follow_releases WHERE follow_id=? AND state='other'", (follow_id,))

    def prune_follow_releases(self, before: float) -> None:
        """Forget old "not by anyone of yours" rows: a label's or an event's pile up."""
        self._exec("DELETE FROM follow_releases WHERE state='other' AND updated_at < ?", (before,))

    def dismiss(self, kind: str, key: str, label: str = "") -> None:
        self._exec(
            "INSERT INTO dismissed (kind, key, label, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(kind, key) DO UPDATE SET label=excluded.label",
            (kind, key, label[:300], time.time()),
        )

    def undismiss(self, kind: str, key: str) -> None:
        self._exec("DELETE FROM dismissed WHERE kind=? AND key=?", (kind, key))

    # ----------------------------------------------------------------- health

    def health(self) -> dict[int, dict[str, Any]]:
        return {r["item_id"]: dict(r) for r in self._exec("SELECT * FROM health").fetchall()}

    def set_health(self, item_id: int, added: float, state: str, detail: str = "") -> None:
        self._exec(
            "INSERT OR REPLACE INTO health (item_id, added, state, detail, checked_at) "
            "VALUES (?,?,?,?,?)",
            (item_id, added, state, detail, time.time()),
        )

    def prune_health(self, keep: list[int]) -> None:
        """Forget tracks that left the library."""
        with self._lock:
            known = {r[0] for r in self._conn.execute("SELECT item_id FROM health")}
            gone = [(i,) for i in known - set(keep)]
            if gone:
                self._conn.executemany("DELETE FROM health WHERE item_id=?", gone)

    # ------------------------------------------------------------------ plays

    def plays(self) -> dict[int, dict[str, Any]]:
        rows = self._exec("SELECT * FROM plays").fetchall()
        return {r["item_id"]: dict(r) for r in rows}

    def replace_plays(self, rows: list[tuple[int, int, float | None, bool]]) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute("DELETE FROM plays")
                self._conn.executemany(
                    "INSERT OR REPLACE INTO plays (item_id, count, last_played, favorite) "
                    "VALUES (?,?,?,?)",
                    [(i, c, last, int(fav)) for i, c, last, fav in rows],
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------- meta

    def meta(self, key: str, default: Any = None) -> Any:
        row = self._exec("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def edit_meta(self, key: str, change: Callable[[dict], None]) -> None:
        """Read, change and write a stored dict in one step, so no other thread's change
        to it in between is lost."""
        with self._lock:
            value = self.meta(key) or {}
            change(value)
            self.set_meta(key, value)

    def set_meta(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO meta (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

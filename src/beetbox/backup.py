"""Copies of the beets library database and beetbox's own state.

beetbox makes bulk changes to library.db (romanizing, primary artists, upgrades, console
commands). Undo covers single edits; these copies cover the rest. One is taken at start
when the newest is older than the interval, then once per interval, and only the newest
``keep`` are kept. SQLite's backup API copies a consistent snapshot while beets writes.

Each copy is a folder ``backups/YYYY-MM-DD_HHMMSS`` holding ``library.db`` and
``state.db``.

To restore one (Settings › Go back to a backup), beetbox notes which, starts over, and puts
the files back before it opens them (``apply_pending``). What was there is copied first.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

STAMP = "%Y-%m-%d_%H%M%S"
PARTIAL = ".partial-"
PENDING = "restore.json"  # which copy to put back at the next start
RESTORED = "restored.json"  # how that went


def copy_db(src: Path, dest: Path) -> None:
    """Copy one SQLite database to ``dest`` without stopping its writers."""
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as source:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()


class Backups:
    def __init__(self, folder: Path, databases: dict[str, Path], hours: int, keep: int):
        self.folder = folder
        self.databases = databases  # file name in a copy -> database to copy
        self.interval = timedelta(hours=hours)
        self.keep = max(1, keep)
        self._stop = threading.Event()
        self._wake = threading.Event()  # set when the interval changes, or to stop
        self._thread: threading.Thread | None = None

    def configure(self, hours: int, keep: int) -> None:
        """Take a new interval and count, from now on."""
        self.interval, self.keep = timedelta(hours=hours), max(1, keep)
        self._wake.set()

    @property
    def enabled(self) -> bool:
        return self.interval > timedelta(0)

    def copies(self) -> list[tuple[datetime, Path]]:
        """Finished copies, oldest first."""
        found = []
        if self.folder.is_dir():
            for p in self.folder.iterdir():
                try:
                    found.append((datetime.strptime(p.name, STAMP), p))
                except ValueError:
                    continue  # a partial copy, or something the owner put there
        return sorted(found)

    def due(self, now: datetime) -> datetime:
        copies = self.copies()
        return copies[-1][0] + self.interval if copies else now

    def run_once(self, now: datetime | None = None, spare: Path | None = None) -> Path | None:
        """Take a copy now. ``spare``: one that isn't removed for being too old."""
        now = now or datetime.now()
        final = self.folder / now.strftime(STAMP)
        if final.exists():
            return None
        partial = self.folder / (PARTIAL + final.name)
        shutil.rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        try:
            for name, src in self.databases.items():
                if src.exists():
                    copy_db(src, partial / name)
            partial.rename(final)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        self.prune(spare)
        log.info("backed up %s to %s", ", ".join(self.databases), final)
        return final

    def prune(self, spare: Path | None = None) -> None:
        copies = self.copies()
        for _, path in copies[: max(0, len(copies) - self.keep)]:
            if path == spare:
                continue
            shutil.rmtree(path, ignore_errors=True)
        if self.folder.is_dir():  # leftovers from a copy cut short by a restart
            for p in self.folder.glob(PARTIAL + "*"):
                shutil.rmtree(p, ignore_errors=True)

    def start(self) -> None:
        if not self._thread:
            self._thread = threading.Thread(target=self._run, name="beetbox-backup", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            wait = 3600.0
            if self.enabled:
                wait = (self.due(datetime.now()) - datetime.now()).total_seconds()
            if wait > 0:
                self._wake.wait(min(wait, 3600))  # wake hourly, in case the clock jumps
                continue
            try:
                self.run_once()
            except Exception:  # noqa: BLE001 - try again next interval
                log.exception("backup failed")
                self._wake.wait(self.interval.total_seconds())


def _open_copy(db: Path) -> sqlite3.Connection:
    """A finished copy: nobody writes to it, so nothing is left next to it either."""
    return sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)


def _set_aside(folder: Path, databases: dict[str, Path]) -> Path:
    """The databases' files as they are, when they can't be read and so not be copied
    properly. The folder's name isn't a copy's: it is neither listed nor removed."""
    aside = folder / f"unreadable-{datetime.now().strftime(STAMP)}"
    aside.mkdir(parents=True)
    for name, path in databases.items():
        for tail in ("", "-wal", "-journal"):
            if Path(f"{path}{tail}").exists():
                shutil.copyfile(f"{path}{tail}", aside / f"{name}{tail}")
    return aside


def about(path: Path) -> dict[str, Any]:
    """What a copy holds: {"albums", "tracks", "size", "ok"}."""
    out: dict[str, Any] = {"albums": 0, "tracks": 0, "size": 0, "ok": False}
    try:
        out["size"] = sum(p.stat().st_size for p in path.iterdir())
        with closing(_open_copy(path / "library.db")) as db:
            out["albums"] = db.execute("SELECT COUNT(*) FROM albums").fetchone()[0]
            out["tracks"] = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        out["ok"] = (path / "state.db").exists()
    except (OSError, sqlite3.Error):
        pass
    return out


def ask_restore(data_dir: Path, backups: Backups, name: str) -> None:
    """Note a copy to put back at the next start."""
    plan = {
        "name": name,
        "folder": str(backups.folder),
        "keep": backups.keep,
        "to": {file: str(path) for file, path in backups.databases.items()},
    }
    partial = data_dir / (PENDING + ".part")
    partial.write_text(json.dumps(plan))
    partial.replace(data_dir / PENDING)


def _sound(db: Path) -> bool:
    try:
        with closing(_open_copy(db)) as con:
            return con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except sqlite3.Error:
        return False


def apply_pending(data_dir: Path) -> dict[str, str] | None:
    """Put back the copy asked for, if one was: before anything opens the databases.
    Returns how it went ({"from", "kept"} or {"from", "error"}), also kept for the page."""
    marker = data_dir / PENDING
    if not marker.exists():
        return None
    result: dict[str, str] = {"from": ""}
    try:
        plan = json.loads(marker.read_text())
        # Only ever tried once: a restore that fails must not stop every start.
        marker.unlink()
        result["from"] = plan["name"]
        source = Path(plan["folder"]) / plan["name"]
        targets = {name: Path(p) for name, p in plan["to"].items()}
        for name in targets:
            if not _sound(source / name):
                raise OSError(f"the copy's {name} can't be read")
        backups = Backups(Path(plan["folder"]), targets, 0, plan["keep"])
        try:
            kept = backups.run_once(spare=source)
        except sqlite3.Error as e:  # a broken database is a good reason to go back
            log.warning("what is there now can't be read (%s): set aside as it is", e)
            kept = _set_aside(backups.folder, targets)
        result["kept"] = kept.name if kept else ""
        for name, target in targets.items():
            shutil.copyfile(source / name, f"{target}.restoring")
        for target in targets.values():
            # What a database writes next to itself belongs to the one that is replaced.
            for tail in ("-wal", "-shm", "-journal"):
                Path(f"{target}{tail}").unlink(missing_ok=True)
            os.replace(f"{target}.restoring", target)
        log.warning("restored the backup %s; what was there is in %s", plan["name"], kept)
    except (OSError, KeyError, ValueError, sqlite3.Error) as e:
        marker.unlink(missing_ok=True)
        result["error"] = str(e)
        log.exception("could not restore a backup")
    (data_dir / RESTORED).write_text(json.dumps(result))
    return result


def last_restore(data_dir: Path) -> dict[str, str] | None:
    try:
        return json.loads((data_dir / RESTORED).read_text())
    except (OSError, ValueError):
        return None


def library_path(lib) -> Path:
    return Path(os.fsdecode(lib.path))

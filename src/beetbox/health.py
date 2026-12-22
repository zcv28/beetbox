"""Are the library's files all right? Each one is read through in the background.

    damaged   it doesn't decode cleanly, or ends early
    gone      the library has it, the disk doesn't
    fake      saved as lossless, but made from a lossy file: nothing is left above a
              sharp cut in the treble, as MP3 and AAC encoders leave it

One file at a time at the lowest priority, resting nine times as long as each took, and
not while a job changes the library: a big library takes days, and the server hardly
notices. What is found shows under Insights › Upgrades.

A cut is no proof (some albums were mastered that way), so "fake" is only said of an
album when most of its tracks have it, and nothing is ever replaced for it by itself.
320 kbps files keep too much treble to be told apart.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import beets_ctx
from .settings import Settings
from .state import State

log = logging.getLogger("beetbox.health")

OK, DAMAGED, GONE, FAKE = "ok", "damaged", "gone", "fake"
LOSSLESS = {"FLAC", "ALAC", "WAVE", "WAV", "AIFF", "APE", "WAVPACK"}
REST = 9  # times as long as a file took
IDLE = 6 * 3600  # between looks for files to check, once all are done
PROBLEM_AGAIN = 7 * 86400  # one with a problem is looked at again sooner
TIMEOUT = 900
SAMPLE = 60  # seconds of a file whose treble is looked at
NOISY = 10  # errors a lossy file may have: a stray tag or a cut frame is not damage

# The cut: how far (dB) the level drops across it, and where it is looked for (Hz). From
# FAIR on it can be the mastering's own.
DROP = 25
LOWEST, HIGHEST, FAIR = 14_500, 20_500, 19_500


def cutoff(samples: Any, rate: int) -> int | None:
    """Where (Hz) the treble ends as if cut with a knife, or None if it doesn't."""
    import numpy as np

    size = 4096
    n = len(samples) // size
    if rate < 44_100 or n < 20:
        return None
    frames = np.asarray(samples[: n * size], dtype=np.float32).reshape(n, size)
    loud = np.sqrt((frames**2).mean(axis=1))
    # The loud half: in quiet parts there is little treble to miss.
    frames = frames[loud >= np.median(loud)]
    if not len(frames) or loud.max() < 1e-3:
        return None
    power = (np.abs(np.fft.rfft(frames * np.hanning(size), axis=1)) ** 2).mean(axis=0)
    level = 10 * np.log10(power + 1e-12)
    hz = rate / size

    def mean(low: float, high: float) -> float:
        return float(level[int(low / hz) : int(high / hz)].mean())

    best, where = 0.0, None
    for f in range(LOWEST, HIGHEST + 1, 100):
        drop = mean(f - 700, f - 200) - mean(f + 200, f + 700)
        # And nothing comes back above it.
        if drop > best and mean(f - 700, f - 200) - mean(f + 700, 21_800) >= DROP:
            best, where = drop, f
    return where if where and best >= DROP and where <= FAIR else None


def _ffmpeg(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    cmd = ["nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", *args]
    return subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, check=False)


def examine(path: str, fmt: str, length: float) -> tuple[str, str]:
    """(state, what is wrong) of one file. Raises FileNotFoundError without ffmpeg."""
    source = ["-i", f"file:{path}", "-map", "0:a:0"]
    lossless = (fmt or "").upper() in LOSSLESS
    try:
        r = _ffmpeg([*source, "-nostats", "-progress", "pipe:1", "-f", "null", "-"])
    except subprocess.TimeoutExpired:
        return DAMAGED, "it took too long to read"
    if r.returncode == 127:  # nice's way to say that ffmpeg isn't there
        raise FileNotFoundError("ffmpeg")
    errors = [x for x in r.stderr.decode(errors="replace").splitlines() if x.strip()]
    if r.returncode:
        return DAMAGED, "it can't be played"
    times = [
        x[12:] for x in r.stdout.decode(errors="replace").splitlines() if x[:12] == "out_time_us="
    ]
    played = int(times[-1]) / 1e6 if times and times[-1].isdigit() else 0
    if length and played < length * 0.97 - 1:
        return DAMAGED, f"it ends at {_clock(played)} of {_clock(length)}"
    if errors and (lossless or len(errors) >= NOISY):
        return DAMAGED, f"{len(errors)} reading error{'s' if len(errors) != 1 else ''}"
    if lossless:
        import numpy as np

        start = max(0, (length - SAMPLE) / 2)
        r = _ffmpeg(
            ["-ss", f"{start:.0f}", "-t", str(SAMPLE), *source]
            + ["-ac", "1", "-ar", "44100", "-f", "s16le", "-"]
        )
        cut = cutoff(np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], "<i2") / 32768, 44_100)
        if cut:
            return FAKE, str(cut)
    return OK, ""


def _clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def problems(lib: Any, state: State, album_id: int | None = None) -> dict[int, dict[str, str]]:
    """What is wrong with each album's files: {album: {"damaged" | "gone" | "fake": detail}}."""
    found = state.health()
    if not any(r["state"] != OK for r in found.values()):
        return {}
    where, args = ("AND album_id=?", (album_id,)) if album_id else ("", ())
    with lib.transaction() as tx:
        items = tx.query(
            f"SELECT id, album_id, title, added FROM items WHERE album_id IS NOT NULL {where} "
            "ORDER BY disc, track",
            args,
        )
    tracks: dict[int, int] = defaultdict(int)
    bad: dict[int, dict[str, list[tuple[str, str]]]] = defaultdict(lambda: defaultdict(list))
    for item_id, album, title, added in items:
        tracks[album] += 1
        row = found.get(item_id)
        if row and row["state"] != OK and row["added"] == (added or 0):
            bad[album][row["state"]].append((title, row["detail"]))
    out: dict[int, dict[str, str]] = {}
    for album, kinds in bad.items():
        said = {}
        for kind in (DAMAGED, GONE):
            if hits := kinds.get(kind):
                more = f" and {len(hits) - 1} more" if len(hits) > 1 else ""
                said[kind] = (
                    f"{hits[0][0]}: {hits[0][1]}{more}" if hits[0][1] else f"{hits[0][0]}{more}"
                )
        fakes = kinds.get(FAKE) or []
        if len(fakes) * 2 > tracks[album]:
            cut = sorted(int(d) for _, d in fakes)[len(fakes) // 2]
            said[FAKE] = f"no treble above {cut / 1000:.1f} kHz"
        if said:
            out[album] = said
    return out


class Health:
    def __init__(self, settings: Settings, state: State):
        self.settings = settings
        self.state = state
        self.busy: Callable[[], bool] = lambda: False
        self.error = ""
        self._due: list[tuple[int, bytes, str, float, float]] = []
        self._stop = threading.Event()
        self._wake = threading.Event()

    def wake(self) -> None:
        self._wake.set()

    def progress(self) -> dict[str, int]:
        lib = beets_ctx.lib()
        with lib.transaction() as tx:
            ids = {r[0]: r[1] or 0 for r in tx.query("SELECT id, added FROM items")}
        rows = self.state.health()
        done = sum(1 for i, added in ids.items() if i in rows and rows[i]["added"] == added)
        return {"done": done, "total": len(ids)}

    def _find_due(self) -> None:
        """The files to check now: the ones never checked first, then the longest ago."""
        with beets_ctx.lib().transaction() as tx:
            items = tx.query("SELECT id, path, format, length, added FROM items")
        rows, now, due = self.state.health(), time.time(), []
        for item in items:
            row = rows.get(item[0])
            if not row or row["added"] != (item[4] or 0):
                due.append((0.0, item))
                continue
            keep = self.settings.health_days * 86400
            if row["state"] != OK:
                keep = min(keep, PROBLEM_AGAIN)
            if now - row["checked_at"] > keep:
                due.append((row["checked_at"], item))
        due.sort(key=lambda d: (d[0], d[1][0]), reverse=True)
        self._due = [tuple(item) for _, item in due]
        self.state.prune_health([i[0] for i in items])

    def step(self) -> float:
        """Check one file. Returns how many seconds to rest."""
        if not self.settings.health_days:
            self._due = []
            return IDLE
        if self.busy():
            return 30
        lib = beets_ctx.lib()
        root = Path(os.fsdecode(lib.directory))
        # A disk that isn't mounted: not every file is gone.
        if not root.is_dir() or not any(root.iterdir()):
            return 600
        if not self._due:
            self._find_due()
        if not self._due:
            return IDLE
        item_id, _, fmt, length, added = self._due.pop()
        item = lib.get_item(item_id)  # where it is now: it may have been moved or removed
        if item is None:
            return 0
        start = time.monotonic()
        path = os.fsdecode(item.path)
        if not os.path.exists(path):
            found = (GONE, "")
        else:
            try:
                found = examine(path, fmt, float(length or 0))
            except FileNotFoundError:
                self.error = "ffmpeg isn't installed"
                self._due = []
                return IDLE
            if not os.path.exists(path):
                return 0  # moved while it was read: next time
        self.error = ""
        self.state.set_health(item_id, float(added or 0), *found)
        return max(0.2, (time.monotonic() - start) * REST)

    def _run(self) -> None:
        rest = 60.0
        while True:
            self._wake.wait(rest)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                rest = self.step()
            except Exception:  # one file must not end the check
                log.exception("health check")
                rest = 60

    def start(self) -> None:
        threading.Thread(target=self._run, name="beetbox-health", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

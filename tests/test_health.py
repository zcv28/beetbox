"""The check of the library's files, and better copies got by themselves."""

# ruff: noqa: F811

from __future__ import annotations

import subprocess
import time

import numpy as np
import pytest

from beetbox import beets_ctx, health, importer, upgrades

from conftest import make_album
from test_get import app, client, engine, want  # noqa: F401


def add(env, name, n=2, **fields):
    folder = make_album(env["inbox"] / name, artist=f"Artist {name}", album=f"Album {name}", n=n)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = next(a for a in beets_ctx.lib().albums() if a.album == f"Album {name}")
    for item in album.items():
        item.update(fields)
        item.store()
    return album


def noise(cut=None, seconds=20, rate=44100, level=0.3):
    rng = np.random.default_rng(1)
    spec = np.fft.rfft(rng.standard_normal(rate * seconds))
    if cut:
        spec[np.fft.rfftfreq(rate * seconds, 1 / rate) > cut] = 0
    x = np.fft.irfft(spec)
    return x / np.abs(x).max() * level + rng.uniform(-1, 1, len(x)) / 32768


@pytest.mark.parametrize(
    "cut, found", [(16000, True), (19000, True), (20000, False), (None, False)]
)
def test_a_sharp_cut_in_the_treble_is_found(cut, found):
    got = health.cutoff(noise(cut), 44100)
    assert bool(got) == found and (not found or abs(got - cut) < 300)


def test_silence_and_short_clips_are_not_judged():
    assert health.cutoff(np.zeros(44100 * 20), 44100) is None
    assert health.cutoff(noise(16000, seconds=1), 44100) is None


def answer(code=0, played=60.0, errors=(), pcm=b""):
    def run(args):
        progress = f"out_time_us={int(played * 1e6)}\nprogress=end\n".encode()
        out = pcm if "s16le" in args else progress
        return subprocess.CompletedProcess(args, code, out, "\n".join(errors).encode())

    return run


@pytest.mark.parametrize(
    "fmt, reply, state",
    [
        ("MP3", {}, "ok"),
        ("MP3", {"errors": ["Header missing"]}, "ok"),  # a stray tag
        ("MP3", {"errors": ["x"] * 30}, "damaged"),
        ("FLAC", {"errors": ["invalid residual"]}, "damaged"),
        ("MP3", {"played": 30}, "damaged"),
        ("FLAC", {"code": 1}, "damaged"),
        ("FLAC", {"pcm": (noise(16000) * 32767).astype("<i2").tobytes()}, "fake"),
        ("FLAC", {"pcm": (noise() * 32767).astype("<i2").tobytes()}, "ok"),
    ],
)
def test_what_a_file_turns_out_to_be(monkeypatch, fmt, reply, state):
    monkeypatch.setattr(health, "_ffmpeg", answer(**reply))
    assert health.examine("/x", fmt, 60.0)[0] == state


def test_without_ffmpeg_nothing_is_called_damaged(monkeypatch):
    monkeypatch.setattr(health, "_ffmpeg", answer(code=127))
    with pytest.raises(FileNotFoundError):
        health.examine("/x", "FLAC", 60.0)


def drain(h, n=20):
    for _ in range(n):
        if h.step() == health.IDLE:
            break


def test_problems_show_under_upgrades(app, client, env, monkeypatch):
    st, h = app.state.state, app.state.health
    good, bad, fake = add(env, "a"), add(env, "b"), add(env, "c", format="FLAC")
    gone = bad.items()[1]
    first = str(bad.items()[0].filepath)
    gone.filepath.unlink()

    def examine(path, fmt, length):
        if path == first:
            return "damaged", "3 reading errors"
        return ("fake", "16000") if fmt == "FLAC" else ("ok", "")

    monkeypatch.setattr(health, "examine", examine)
    drain(h)
    assert st.health() == {}  # off until you turn it on
    client.post("/insights/upgrades/check")
    assert app.state.settings.health_days == 180
    drain(h)
    assert h.progress() == {"done": 6, "total": 6}
    lib = beets_ctx.lib()
    found = health.problems(lib, st)
    assert found[bad.id] == {"damaged": "Track 1: 3 reading errors", "gone": "Track 2"}
    assert found[fake.id] == {"fake": "no treble above 16.0 kHz"} and good.id not in found
    page = client.get("/insights/upgrades?reason=damaged").text
    assert "Album b" in page and "Album a" not in page and "3 reading errors" in page
    assert "Every file was checked" in page
    assert "Files gone" in client.get("/").text


def test_a_disk_that_is_not_mounted_is_not_a_lost_library(app, env, monkeypatch):
    add(env, "a")
    app.state.settings.health_days = 180
    lib = beets_ctx.lib()
    monkeypatch.setattr(lib, "directory", str(env["inbox"] / "nowhere").encode())
    assert app.state.health.step() == 600
    assert app.state.state.health() == {}


def test_only_new_files_and_old_results_are_checked_again(app, env, monkeypatch):
    st, h, seen = app.state.state, app.state.health, []
    app.state.settings.health_days = 100
    monkeypatch.setattr(health, "examine", lambda p, f, n: seen.append(p) or ("ok", ""))
    add(env, "a")
    drain(h)
    drain(h)
    assert len(seen) == 2
    add(env, "b", n=1)
    drain(h)
    assert len(seen) == 3
    st._exec("UPDATE health SET checked_at=?", (time.time() - 101 * 86400,))
    drain(h)
    assert len(seen) == 6
    # A new track that got the number of one that was removed is a new track.
    st._exec("UPDATE health SET added=1")
    drain(h)
    assert len(seen) == 9
    h.busy = lambda: True
    st._exec("DELETE FROM health")
    assert h.step() == 30 and len(seen) == 9


def test_better_copies_by_themselves(app, env):
    st, lib = app.state.state, beets_ctx.lib()
    albums = {n: add(env, n) for n in ("rare", "loved", "hurt", "asked", "liked")}
    plays = {"loved": 40, "asked": 99, "liked": 5}
    st.replace_plays([(albums[n].items()[0].id, c, None, False) for n, c in plays.items()])
    st.set_health(albums["hurt"].items()[0].id, albums["hurt"].items()[0].added, "damaged", "x")
    want(st, kind="upgrade", album_id=albums["asked"].id, status="cancelled", release_id="q")

    assert upgrades.run_automatic(lib, st, 2) == 2
    made = {w["album"]: w for w in st.wanted_list() if w["via"] == "upgrade"}
    assert set(made) == {"Album hurt", "Album loved"}
    assert "damaged" in made["Album hurt"]["history"][0]["text"]
    assert "low bitrate, played 40 times" in made["Album loved"]["history"][0]["text"]
    # A damaged album is better replaced by a copy just as good.
    assert made["Album hurt"]["min_bitrate"] == made["Album loved"]["min_bitrate"] - 1
    # They pile up no further than two days' worth, and never the same album twice.
    assert upgrades.run_automatic(lib, st, 2) == 2
    assert upgrades.run_automatic(lib, st, 2) == 0
    names = [w["album"] for w in st.wanted_list() if w["via"] == "upgrade"]
    assert sorted(names) == ["Album hurt", "Album liked", "Album loved", "Album rare"]


def test_a_guess_is_never_acted_on(app, env):
    st = app.state.state
    a = add(env, "a", format="FLAC")
    for i in a.items():
        st.set_health(i.id, i.added, "fake", "16000")
    assert upgrades.album_issues(beets_ctx.lib(), st, a.id) == {"fake": "no treble above 16.0 kHz"}
    assert upgrades.run_automatic(beets_ctx.lib(), st, 5) == 0

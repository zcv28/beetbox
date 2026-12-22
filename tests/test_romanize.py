"""Romanized main names with the originals kept alongside."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from mediafile import MediaFile

from beetbox import beets_ctx, importer, romanize
from beetbox.settings import Settings

from conftest import make_album

JP = {
    "album": "東方紅魔郷",
    "artist": "上海アリス幻樂団",
    "titles": ["赤より紅い夢", "ほおずきみたいに紅い魂"],
}
RO = {
    "album": "Touhou Koumakyou",
    "artist": "Shanghai Alice Gensoukyoku",
    "titles": ["Aka yori Akai Yume", "Hoozuki Mitai ni Akai Tamashii"],
}


def album_info(names: dict, album_id="42", source="VocaDB"):
    from beets.autotag import AlbumInfo, TrackInfo

    tracks = [
        TrackInfo(
            title=t,
            track_id=f"s{i}",
            artist=names["artist"],
            index=i,
            medium=1,
            medium_index=i,
            length=1.0,
            data_source=source,
        )
        for i, t in enumerate(names["titles"], 1)
    ]
    return AlbumInfo(
        tracks=tracks,
        album=names["album"],
        album_id=album_id,
        artist=names["artist"],
        year=2002,
        data_source=source,
        mediums=1,
    )


@pytest.fixture
def pair(monkeypatch):
    calls = []

    def fake(source, album_id):
        calls.append((source, album_id))
        if album_id == "none":
            return None
        return album_info(RO, album_id), album_info(JP, album_id)

    monkeypatch.setattr(romanize, "fetch_pair", fake)
    return calls


@pytest.fixture
def app(env, fake_source, monkeypatch):
    from beetbox.main import create_app

    monkeypatch.setenv("BEETBOX_ROMANIZE", "true")
    return create_app(Settings.from_env(), background=False)


@pytest.fixture
def client(app):
    c = TestClient(app)
    c.post("/login", data={"password": "secret"})
    return c


def run_jobs(app):
    app.state.jobs.run_pending_sync()


def last_log(app):
    state = app.state.state
    return state.job(state.jobs()[0]["id"])["log"]


def test_romanize_info_keeps_originals(pair):
    info = album_info(JP)
    assert romanize.romanize_info(info)
    assert (info.album, info.artist, info.artists) == (RO["album"], RO["artist"], [RO["artist"]])
    assert info["album_original"] == JP["album"]
    assert info["albumartist_original"] == JP["artist"]
    assert [t.title for t in info.tracks] == RO["titles"]
    assert [t["title_original"] for t in info.tracks] == JP["titles"]
    assert info.tracks[0]["artist_original"] == JP["artist"]
    # Nothing romanized at the source: nothing changes.
    plain = album_info(JP, album_id="none")
    assert not romanize.romanize_info(plain)
    assert plain.album == JP["album"] and "album_original" not in plain


def test_import_writes_romanized_names_and_original_tags(app, client, env, fake_source, pair):
    fake_source["42"] = album_info(JP)
    folder = make_album(env["inbox"] / "eosd", artist=JP["artist"], album=JP["album"], n=2)
    client.post("/inbox/scan")
    client.post("/inbox/folder/preview", data={"f": "eosd", "ids": "42"})
    run_jobs(app)
    row = app.state.state.folder("eosd")
    idx = next(i for i, c in enumerate(row["tasks"][0]["candidates"]) if c["id"] == "42")
    client.post("/inbox/folder/import", data={"f": "eosd", "choice-0": f"c:{idx}"})
    run_jobs(app)
    assert app.state.state.folder("eosd")["status"] == "imported"
    assert ", romanized names" in last_log(app)

    album = beets_ctx.lib().albums()[0]
    assert (album.album, album.albumartist) == (RO["album"], RO["artist"])
    assert album["album_original"] == JP["album"]
    assert album["albumartist_original"] == JP["artist"]
    items = sorted(album.items(), key=lambda i: i.track)
    assert [i.title for i in items] == RO["titles"]
    assert [i.title_original for i in items] == JP["titles"]
    mf = MediaFile(str(items[0].filepath))
    assert (mf.title, mf.artist, mf.album) == (RO["titles"][0], RO["artist"], RO["album"])
    assert (mf.title_original, mf.album_original) == (JP["titles"][0], JP["album"])
    assert items[0].filepath.parent == env["music"] / RO["artist"] / RO["album"]
    assert folder.exists()

    # Both versions are shown and searchable.
    page = client.get(f"/library/album/{album.id}").text
    assert JP["album"] in page and RO["titles"][0] in page and JP["titles"][1] in page
    assert RO["album"] in client.get("/library?q=" + JP["album"]).text
    assert RO["titles"][1] in client.get("/library/tracks?q=" + JP["titles"][1]).text
    assert RO["album"] in client.get("/library?q=Koumakyou").text
    assert JP["artist"] in client.get("/library/artists").text


def test_import_without_setting_keeps_source_names(env, fake_source, pair):
    fake_source["42"] = album_info(JP)
    folder = make_album(env["inbox"] / "eosd", artist=JP["artist"], album=JP["album"], n=2)
    key = importer.preview_folder(str(folder), search_ids=["42"])[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "apply", "id": "42", "source": "VocaDB"}})
    assert beets_ctx.lib().albums()[0].album == JP["album"]
    assert pair == []


def test_romanize_library_job_and_undo(app, client, env, pair):
    lib = beets_ctx.lib()
    folder = make_album(env["inbox"] / "x", artist=JP["artist"], album=JP["album"], n=2)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = lib.albums()[0]
    album.data_source, album.mb_albumid = "VocaDB", "42"
    album.store()
    for n, item in enumerate(sorted(album.items(), key=lambda i: i.track), 1):
        item.title, item.mb_trackid = JP["titles"][n - 1], f"s{n}"
        item.store()
    old_artist_dir = env["music"] / JP["artist"]
    (old_artist_dir / "folder.jpg").write_bytes(b"jpg")

    page = client.get("/library/romanize").text
    assert "0 of 1 supported album" in page
    r = client.post(
        "/library/romanize",
        data={"write": "1", "move": "1", "only_new": "1"},
        follow_redirects=False,
    )
    job_id = int(r.headers["location"].rsplit("/", 1)[1])
    run_jobs(app)
    job = app.state.state.job(job_id)
    assert job["status"] == "done", job["log"]
    assert "Romanized 1 album(s)" in job["log"]

    album = lib.get_album(album.id)
    assert (album.album, album.albumartist) == (RO["album"], RO["artist"])
    assert album.album_original == JP["album"]
    items = sorted(album.items(), key=lambda i: i.track)
    assert [i.title for i in items] == RO["titles"]
    assert [i.title_original for i in items] == JP["titles"]
    assert items[0].filepath.parent == env["music"] / RO["artist"] / RO["album"]
    assert MediaFile(str(items[0].filepath)).title_original == JP["titles"][0]
    # The artist picture moved with the folder; the old folder is gone.
    assert (env["music"] / RO["artist"] / "folder.jpg").read_bytes() == b"jpg"
    assert not old_artist_dir.exists()
    assert "1 of 1 supported album" in client.get("/library/romanize").text

    # Running again changes nothing.
    client.post("/library/romanize", data={"write": "1", "move": "1"})
    run_jobs(app)
    assert "already romanized" in last_log(app)

    client.post(f"/jobs/{job_id}/undo")
    run_jobs(app)
    album = lib.get_album(album.id)
    assert (album.album, album.albumartist) == (JP["album"], JP["artist"])
    assert "album_original" not in album
    items = sorted(album.items(), key=lambda i: i.track)
    assert [i.title for i in items] == JP["titles"]
    assert "title_original" not in items[0]
    assert items[0].filepath.parent == env["music"] / JP["artist"] / JP["album"]


def test_romanize_skips_latin_albums_and_reports_missing_romaji(app, client, env, pair):
    lib = beets_ctx.lib()
    for name, source, mbid in (("Latin", "Discogs", "1"), ("ナンバーガール", "VocaDB", "none")):
        folder = make_album(env["inbox"] / name, artist=name, album=name)
        key = importer.preview_folder(str(folder))[0]["key"]
        importer.apply_folder(str(folder), {key: {"action": "asis"}})
        album = next(a for a in lib.albums() if a.album == name)
        album.data_source, album.mb_albumid = source, mbid
        album.store()
    client.post("/library/romanize", data={"only_new": "1"})
    run_jobs(app)
    log = last_log(app)
    assert (
        'ナンバーガール - ナンバーガール: nothing romanized; 1 name still not in Latin letters, like "ナンバーガール"'
        in log
    )
    assert "run it again with dictionary readings" in log
    assert "Romanized 0 album(s); 1 still have names nobody has romanized, 1 were in Latin" in log
    assert pair == [("VocaDB", "none")]  # the Latin album needed no lookup


def test_mbsync_button_romanizes_again(app, client, env):
    folder = make_album(env["inbox"] / "x")
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = beets_ctx.lib().albums()[0]
    album.data_source = "MusicBrainz"
    album.store()
    client.post(f"/library/album/{album.id}/run", data={"action": "mbsync"})
    kinds = [j["kind"] for j in app.state.state.jobs()]
    assert kinds == ["romanize", "console"]
    assert 'action="/library/album/' in client.get(f"/library/album/{album.id}").text


def test_originals_query():
    q = romanize.originals_query
    assert q(["foo", "bar"], ("a", "b")) == [
        "foo",
        "bar",
        ",",
        "a:foo",
        "a:bar",
        ",",
        "b:foo",
        "b:bar",
    ]
    assert q(["artist:foo"], ("a",)) == ["artist:foo"]
    assert q(["x"], ("a",), always=["singleton:true"]) == [
        "x",
        "singleton:true",
        ",",
        "a:x",
        "singleton:true",
    ]
    assert q([], ("a",)) == []


# --------------------------------------------------------- source lookups


def test_musicbrainz_pair_from_official_and_pseudo_release():
    releases = {
        "official": {
            "id": "official",
            "status": "Official",
            "text_representation": {"script": "Jpan"},
            "release_relations": [
                {
                    "type": "transl-tracklisting",
                    "direction": "forward",
                    "release": {"id": "kana", "text_representation": {"script": "Kana"}},
                },
                {
                    "type": "transl-tracklisting",
                    "direction": "forward",
                    "release": {"id": "latin", "text_representation": {"script": "Latn"}},
                },
            ],
        },
        "latin": {
            "id": "latin",
            "status": "Pseudo-Release",
            "text_representation": {"script": "Latn"},
            "release_relations": [
                {
                    "type": "transl-tracklisting",
                    "direction": "backward",
                    "release": {"id": "official"},
                },
            ],
        },
        "english": {
            "id": "english",
            "status": "Official",
            "text_representation": {"script": "Latn"},
        },
        "lonely": {"id": "lonely", "status": "Official", "text_representation": {"script": "Jpan"}},
    }
    plugin = SimpleNamespace(
        mb_api=SimpleNamespace(get_release=lambda i: releases[i]),
        album_info=lambda raw: raw["id"],
    )
    assert romanize._musicbrainz(plugin, "official") == ("latin", "official")
    assert romanize._musicbrainz(plugin, "latin") == ("latin", "official")
    assert romanize._musicbrainz(plugin, "english") is None
    assert romanize._musicbrainz(plugin, "lonely") is None


@respx.mock
def test_vocadb_lookup_asks_for_both_languages(monkeypatch):
    seen = []

    def album_info(data, search_lang=None):
        seen.append(search_lang)
        return data["name"]

    plugin = SimpleNamespace(
        data_source="TouhouDB",
        instance_info=SimpleNamespace(api_url="https://touhoudb.com/api/"),
        song_fields="Artists",
        headers={"accept": "application/json"},
        album_info=album_info,
    )
    monkeypatch.setattr(romanize, "_plugin", lambda source: plugin)
    route = respx.get(url__startswith="https://touhoudb.com/api/albums/7").mock(
        side_effect=lambda req: httpx.Response(
            200, json={"name": "Romaji" if "lang=Romaji" in str(req.url) else "日本語"}
        )
    )
    assert romanize.fetch_pair("TouhouDB", "7") == ("Romaji", "日本語")
    assert seen == ["Romaji", "Japanese"] and route.call_count == 2
    assert romanize.fetch_pair("Discogs", "7") is None


def test_romanized_import_follows_alias_saved_under_original_name(env, fake_source, pair):
    fake_source["42"] = album_info(JP)
    folder = make_album(env["inbox"] / "eosd", artist=JP["artist"], album=JP["album"], n=2)
    key = importer.preview_folder(str(folder), search_ids=["42"])[0]["key"]
    importer.apply_folder(
        str(folder),
        {key: {"action": "apply", "id": "42", "source": "VocaDB"}},
        aliases={JP["artist"].casefold(): "ZUN"},
        romanize=True,
    )
    album = beets_ctx.lib().albums()[0]
    assert album.albumartist == "ZUN" and album.album == RO["album"]


# --------------------------------------------------------------- artists

YORUSHIKA = {
    "id": "11111111-1111-1111-1111-111111111111",
    "name": "ヨルシカ",
    "sort_name": "Yorushika",
    "type": "Group",
    "aliases": [
        {"name": "YORUSHIKA", "locale": None, "type": None, "primary": None},
        {"name": "Yorushika", "locale": "en", "type": "Artist name", "primary": True},
        {"name": "ヨルシカ", "locale": "ja", "type": "Artist name", "primary": True},
    ],
}
NUMBER_GIRL = {
    "id": "22222222-2222-2222-2222-222222222222",
    "name": "NUMBER GIRL",
    "sort_name": "NUMBER GIRL",
    "type": "Group",
    "aliases": [{"name": "ナンバーガール", "locale": "ja", "type": "Artist name", "primary": True}],
}


def test_is_latin_and_latin_name():
    assert romanize.is_latin("Ryūichi Sakamoto & co.") and not romanize.is_latin("ヨルシカ")
    assert not romanize.is_latin("파란노을")
    # Fullwidth letters, modifier apostrophes and Greek symbols read as Latin text.
    for name in (
        "ＢＯＸ",
        "oʼclock",
        "Nº 1",
        "pressing slight against Ω",
        "PON＊",
        "TA・MA・TE・BOX",
    ):
        assert romanize.is_latin(name), name
    for name in ("μ's", "Ω", "α・β"):
        assert romanize.is_latin(name), name
    # A word in Greek is a name to romanize, with or without Latin next to it.
    assert not romanize.is_latin("Βασίλης Παπακωνσταντίνου")
    assert not romanize.is_latin("Χάρις Αλεξίου feat. Someone")
    assert romanize.latin_name(YORUSHIKA) == "Yorushika"
    assert romanize.latin_name(NUMBER_GIRL) == "NUMBER GIRL"
    person = {"name": "米津玄師", "sort_name": "Yonezu, Kenshi", "type": "Person", "aliases": []}
    assert romanize.latin_name(person) == "Kenshi Yonezu"
    hint = {
        "name": "宇宙ネコ子",
        "sort_name": "宇宙ネコ子",
        "aliases": [{"name": "Uchuu Nekoko", "type": "Search hint", "primary": None}],
    }
    assert romanize.latin_name(hint) == ""


class FakeApi:
    api_root = "https://musicbrainz.org/ws/2"

    def __init__(self, artists):
        self.artists = {a["id"]: a for a in artists}
        self.calls = []

    def get_json(self, url, params=None):
        self.calls.append(url)
        return self.artists[url.rsplit("/", 1)[1]]

    def search(self, entity, filters, limit=None):
        self.calls.append(("search", filters[""]))
        return list(self.artists.values())


@pytest.fixture
def mb(monkeypatch):
    api = FakeApi([YORUSHIKA, NUMBER_GIRL])
    monkeypatch.setattr(romanize.ArtistRomanizer, "_api", staticmethod(lambda: api))
    return api


def test_artist_romanizer(app, mb):
    r = romanize.ArtistRomanizer(app.state.state)
    assert r.resolve("ヨルシカ", YORUSHIKA["id"]) == "Yorushika"
    assert r.resolve("ナンバーガール") == "NUMBER GIRL"  # by alias, one match
    assert r.resolve("ヨルシカ & ナンバーガール") == ""  # joined credit: not looked up
    assert r.resolve("ナンバーガール", YORUSHIKA["id"]) == ""  # the ID is another artist
    assert r.resolve("Already Latin") == ""
    assert r.resolve("サテライト・ラヴァーズ") == ""  # no match
    calls = len(mb.calls)
    # Cached in state.db: a new resolver needs no lookups.
    again = romanize.ArtistRomanizer(app.state.state)
    assert again.resolve("ナンバーガール") == "NUMBER GIRL"
    assert again.resolve("サテライト・ラヴァーズ") == ""
    assert len(mb.calls) == calls


def test_romanize_job_romanizes_artists_of_any_album(app, client, env, mb):
    lib = beets_ctx.lib()
    folder = make_album(env["inbox"] / "x", artist="ヨルシカ", album="Elma", n=2)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = lib.albums()[0]
    album.mb_albumartistid = YORUSHIKA["id"]
    album.store()
    client.post("/library/romanize", data={"only_new": "1", "write": "1", "move": "1"})
    run_jobs(app)
    assert "Romanized 1 album(s)" in last_log(app)
    album = lib.get_album(album.id)
    assert album.albumartist == "Yorushika" and album.albumartist_original == "ヨルシカ"
    items = list(album.items())
    assert {i.artist for i in items} == {"Yorushika"}
    assert {i.artist_original for i in items} == {"ヨルシカ"}
    assert items[0].filepath.parent == env["music"] / "Yorushika" / "Elma"
    assert MediaFile(str(items[0].filepath)).artist == "Yorushika"


def test_import_romanizes_artists(env, fake_source, mb):
    info = album_info({"album": "Elma", "artist": "ヨルシカ", "titles": ["Hitchcock", "Elma"]})
    info.data_source = "Fake"
    for t in info.tracks:
        t.data_source = "Fake"
    fake_source["elma"] = info
    info.album_id = "elma"
    folder = make_album(env["inbox"] / "elma", artist="ヨルシカ", album="Elma", n=2)
    key = importer.preview_folder(str(folder), search_ids=["elma"])[0]["key"]
    out = importer.apply_folder(
        str(folder), {key: {"action": "apply", "id": "elma", "source": "Fake"}}, romanize=True
    )
    assert ", romanized artists" in out[key].detail
    album = beets_ctx.lib().albums()[0]
    romanize.copy_originals_to_albums()
    album.load()
    assert album.albumartist == "Yorushika" and album.albumartist_original == "ヨルシカ"
    assert {i.artist for i in album.items()} == {"Yorushika"}


def test_rename_one_artist_by_hand(app, client, env):
    folder = make_album(env["inbox"] / "s", artist="サテライト・ラヴァーズ", album="S")
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    r = client.post(
        "/library/artists/merge",
        data={
            "name": ["サテライト・ラヴァーズ"],
            "target": "Satellite Lovers",
            "write": "1",
            "tracks": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and "/jobs/" in r.headers["location"]
    run_jobs(app)
    album = beets_ctx.lib().albums()[0]
    assert album.albumartist == "Satellite Lovers"
    assert album.albumartist_original == "サテライト・ラヴァーズ"
    assert {i.artist_original for i in album.items()} == {"サテライト・ラヴァーズ"}
    assert app.state.state.artist_aliases() == {"サテライト・ラヴァーズ": "Satellite Lovers"}


KESSOKU = {
    "id": "33333333-3333-3333-3333-333333333333",
    "name": "結束バンド",
    "sort_name": "Kessoku Band",
    "type": "Group",
    "aliases": [{"name": "kessoku band", "locale": "en", "type": "Artist name", "primary": True}],
}


def _two_kessoku_albums(env):
    for album in ("Kessoku Band", "Seisyun Complex"):
        folder = make_album(env["inbox"] / album, artist="結束バンド", album=album, n=2)
        key = importer.preview_folder(str(folder))[0]["key"]
        importer.apply_folder(str(folder), {key: {"action": "asis"}})
    (env["music"] / "結束バンド" / "folder.jpg").write_bytes(b"\xff\xd8picture")


def test_picture_survives_beets_cleaning_the_old_folder(app, client, env, monkeypatch):
    from beets import config

    api = FakeApi([KESSOKU])
    monkeypatch.setattr(romanize.ArtistRomanizer, "_api", staticmethod(lambda: api))
    _two_kessoku_albums(env)
    # With folder.jpg as "clutter", beets deletes it while moving the last album out.
    config["clutter"] = ["folder.jpg"]
    client.post("/library/romanize", data={"only_new": "1", "write": "1", "move": "1"})
    run_jobs(app)
    assert (env["music"] / "kessoku band" / "folder.jpg").read_bytes() == b"\xff\xd8picture"
    assert not (env["music"] / "結束バンド").exists()
    assert app.state.artwork.artist_info("kessoku band")["image"] is not None


def test_artist_links_work_for_names_with_spaces(app, client, env, monkeypatch):
    api = FakeApi([KESSOKU])
    monkeypatch.setattr(romanize.ArtistRomanizer, "_api", staticmethod(lambda: api))
    _two_kessoku_albums(env)
    client.post("/library/romanize", data={"only_new": "1", "write": "1", "move": "1"})
    run_jobs(app)
    page = client.get("/library/artists").text
    link = "/library/artist?name=" + quote("kessoku band", safe="")
    assert link in page
    hits = client.get(link).text
    assert "Seisyun Complex" in hits and "Kessoku Band" in hits
    album = beets_ctx.lib().albums()[0]
    assert link in client.get(f"/library/album/{album.id}").text


def test_renaming_by_hand_keeps_the_picture(app, client, env):
    _two_kessoku_albums(env)
    client.post(
        "/library/artists/merge",
        data={"name": ["結束バンド"], "target": "Kessoku Band", "write": "1", "move": "1"},
    )
    run_jobs(app)
    assert (env["music"] / "Kessoku Band" / "folder.jpg").read_bytes() == b"\xff\xd8picture"
    assert not (env["music"] / "結束バンド").exists()


def test_missing_artist_picture_is_not_cached(client):
    r = client.get("/artwork/artist/image?name=nobody")
    assert r.headers["cache-control"] == "no-store"


def test_romanize_by_hand_starts_from_a_reading_and_can_be_undone(app, client, env, monkeypatch):
    """Yorushika's 二人称: no source romanizes it, so the album page offers it by hand."""
    lib = beets_ctx.lib()
    folder = make_album(env["inbox"] / "y", artist="Yorushika", album="二人称", n=2)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = lib.albums()[0]
    items = sorted(album.items(), key=lambda i: i.track)
    items[0].title = "火星人"
    items[0].store()
    # Another album already romanizes this circle: its name is offered as it is.
    other = make_album(env["inbox"] / "z", artist="ヨルシカ", album="Other", n=1)
    key = importer.preview_folder(str(other))[0]["key"]
    importer.apply_folder(str(other), {key: {"action": "asis"}})
    items[1].artist = "ヨルシカ"
    items[1].store()
    o = next(a for a in lib.albums() if a.album == "Other")
    o.albumartist, o.albumartist_original = "Yorushika", "ヨルシカ"
    o.store(inherit=False)

    assert "Romanize by hand" in client.get(f"/library/album/{album.id}").text
    rows = {r["key"]: r for r in romanize.by_hand(album, items, lib)}
    assert set(rows) == {"album", f"title-{items[0].id}", f"artist-{items[1].id}"}
    assert rows["album"]["guess"] and rows["album"]["value"] == "Ni Ninshou"
    assert rows[f"artist-{items[1].id}"] == {
        "key": f"artist-{items[1].id}",
        "label": "Track 2 artist",
        "written": "ヨルシカ",
        "value": "Yorushika",
        "guess": False,
        "read": "",
    }
    page = client.get(f"/library/album/{album.id}/romanize").text
    assert "Check the machine readings" in page and 'value="Ni Ninshou"' in page

    r = client.post(
        f"/library/album/{album.id}/romanize/names",
        data={
            "album": "Nininshou",
            f"title-{items[0].id}": "Kaseijin",
            f"artist-{items[1].id}": "Yorushika",
            "write": "1",
        },
        follow_redirects=False,
    )
    job_id = int(r.headers["location"].rsplit("/", 1)[1])
    run_jobs(app)
    job = app.state.state.job(job_id)
    assert job["status"] == "done", job["log"]
    album = lib.get_album(album.id)
    assert (album.album, album.album_original) == ("Nininshou", "二人称")
    items = sorted(album.items(), key=lambda i: i.track)
    assert (items[0].title, items[0].title_original) == ("Kaseijin", "火星人")
    assert (items[1].artist, items[1].artist_original) == ("Yorushika", "ヨルシカ")
    assert MediaFile(str(items[0].filepath)).title_original == "火星人"
    # Romanized names can be corrected later: the page shows them, as written alongside.
    rows = {r["key"]: r for r in romanize.by_hand(album, items, lib)}
    assert rows["album"] == {**rows["album"], "written": "二人称", "value": "Nininshou"}
    assert not rows["album"]["guess"]

    client.post(f"/jobs/{job_id}/undo")
    run_jobs(app)
    album = lib.get_album(album.id)
    assert album.album == "二人称" and "album_original" not in album


def test_romanize_by_hand_with_nothing_to_do(app, client, env):
    folder = make_album(env["inbox"] / "l", artist="Latin", album="Latin")
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = beets_ctx.lib().albums()[0]
    page = client.get(f"/library/album/{album.id}/romanize").text
    assert "in Latin script already" in page
    assert client.get("/library/album/999/romanize").status_code == 404


@pytest.mark.parametrize(
    "written, read",
    [
        ("君の知らない物語", "Kimi no Shiranai Monogatari"),
        ("Like a 雷火", "Like a Raika"),
        ("I LOVE MEでいられるように", "I LOVE ME de Irareru You ni"),
        (
            "明日の私に幸あれ - From THE FIRST TAKE",
            "Asu no Watashi ni Sachi Are - From THE FIRST TAKE",
        ),
        ("東方紅魔郷 ～ the Embodiment", "Touhou Koumakyou ~ the Embodiment"),
        ("鏡音リンと私たち", "Kagamine Rin to Watashitachi"),
        ("ﾊﾛｰ｡｢夜｣", 'Haroo. "Yoru"'),
        ("私立", "Shiritsu"),
        ("空間、事情、時間、事象。", "Kuukan, Jijou, Jikan, Jishou."),
        (
            "劇場版アニメ映画「ねらわれた学園」特報用BGM",
            'Gekijou Ban Anime Eiga "Nerawareta Gakuen" Tokuhouyou BGM',
        ),
        (
            "フライングベスト〜知らないの?巷で噂のダメ天使〜",
            "Furaingu Besuto ~Shiranai no? Chimata de Uwasa no Dame Tenshi~",
        ),
        ("note: (不完全なふたりの日々Version)", "note: (Fukanzen na Futari no Hibi Version)"),
        ("Black★Rock Shooter", ""),
        ("파란노을", ""),
    ],
)
def test_reading_is_title_case_romaji(written, read):
    assert romanize.reading(written) == read


def test_dictionary_readings_for_names_no_source_romanizes(app, client, env):
    """kinoue64's 日常消滅 on MusicBrainz, without a transliterated release."""
    lib = beets_ctx.lib()
    folder = make_album(env["inbox"] / "k", artist="kinoue64", album="日常消滅", n=2)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = lib.albums()[0]
    album.data_source = "Discogs"
    album.store()
    items = sorted(album.items(), key=lambda i: i.track)
    items[0].title, items[1].title, items[1].artist = "君の知らない物語", "Latin", "ヨルシカ"
    for it in items:
        it.store()
    # Another album already romanizes the track's artist: that name is used.
    other = make_album(env["inbox"] / "o", artist="Yorushika", album="Other", n=1)
    key = importer.preview_folder(str(other))[0]["key"]
    importer.apply_folder(str(other), {key: {"action": "asis"}})
    o = next(a for a in lib.albums() if a.album == "Other")
    o.albumartist_original = "ヨルシカ"
    o.store(inherit=False)

    page = client.get("/library/romanize").text
    assert 'name="dictionary"' in page
    r = client.post(
        "/library/romanize",
        data={"write": "1", "only_new": "1", "dictionary": "1"},
        follow_redirects=False,
    )
    job_id = int(r.headers["location"].rsplit("/", 1)[1])
    run_jobs(app)
    job = app.state.state.job(job_id)
    assert job["status"] == "done", job["log"]
    assert (
        "kinoue64 - 日常消滅 -> kinoue64 - Nichijou Shoumetsu (1 track title, 1 track artist)"
        in job["log"]
    )
    assert "3 name(s) read from the dictionary" in job["log"]

    album = lib.get_album(album.id)
    assert (album.album, album.album_original) == ("Nichijou Shoumetsu", "日常消滅")
    items = sorted(album.items(), key=lambda i: i.track)
    assert (items[0].title, items[0].title_original) == (
        "Kimi no Shiranai Monogatari",
        "君の知らない物語",
    )
    assert items[1].title == "Latin" and "title_original" not in items[1]
    assert (items[1].artist, items[1].artist_original) == ("Yorushika", "ヨルシカ")
    assert MediaFile(str(items[0].filepath)).title_original == "君の知らない物語"

    client.post(f"/jobs/{job_id}/undo")
    run_jobs(app)
    album = lib.get_album(album.id)
    assert album.album == "日常消滅" and "album_original" not in album
    items = sorted(album.items(), key=lambda i: i.track)
    assert items[0].title == "君の知らない物語"


def _as_is(env, name, album, title="Latin", **fields):
    folder = make_album(env["inbox"] / name, artist=f"Artist {name}", album=album, n=1)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    a = next(a for a in beets_ctx.lib().albums() if a.album == album)
    it = a.items()[0]
    it.title = title
    it.store()
    a.update(fields)
    a.store()
    return a.id


def _read_library(app):
    params = {"write": False, "move": False, "only_new": True, "dictionary": True}
    job = app.state.jobs.submit("romanize", "r", params)
    run_jobs(app)
    return app.state.state.job(job)["log"]


def test_chinese_names_get_no_japanese_reading(app, env):
    lib = beets_ctx.lib()
    plain = _as_is(env, "a", "七里香")
    tagged = _as_is(env, "b", "我们的歌", title="ありがとう", language="zho", script="Hans")
    japanese = _as_is(env, "c", "日常消滅", language="jpn", script="Jpan")
    kana = _as_is(env, "d", "残響", title="さよなら")
    touhou = _as_is(env, "e", "東方紅魔郷")
    log = _read_library(app)
    assert lib.get_album(plain).album == "七里香"
    assert lib.get_album(tagged).album == "我们的歌"
    assert lib.get_album(tagged).items()[0].title == "Arigatou"  # a cover, in Japanese
    assert lib.get_album(japanese).album == "Nichijou Shoumetsu"
    assert lib.get_album(kana).album == "Zankyou"
    assert lib.get_album(touhou).album == "Touhou Koumakyou"
    assert "2 album(s) have names in kanji that may be Chinese" in log


def test_no_dictionary_readings_when_the_source_did_not_answer(app, env, monkeypatch):
    lib = beets_ctx.lib()
    fields = {"data_source": "VocaDB", "mb_albumid": "1", "language": "jpn"}
    album = _as_is(env, "a", "火星人", title="さよなら", **fields)

    def down(source, album_id):
        raise OSError("timed out")

    monkeypatch.setattr(romanize, "fetch_pair", down)
    log = _read_library(app)
    assert "lookup failed" in log and lib.get_album(album).album == "火星人"
    assert lib.get_album(album).items()[0].title == "さよなら"
    # It answers the next time, without names of its own: now they are read.
    monkeypatch.setattr(romanize, "fetch_pair", lambda source, album_id: None)
    _read_library(app)
    assert lib.get_album(album).items()[0].title == "Sayonara"


def test_mbsync_keeps_names_no_source_has(app, client, env, monkeypatch):
    """mbsync writes the names as written back: the ones typed or read before return."""
    lib = beets_ctx.lib()
    folder = make_album(env["inbox"] / "k", artist="kinoue64", album="日常消滅", n=1)
    key = importer.preview_folder(str(folder))[0]["key"]
    importer.apply_folder(str(folder), {key: {"action": "asis"}})
    album = lib.albums()[0]
    album.album, album.album_original = "Everyday Vanishing", "日常消滅"
    album.store()

    def mbsync(argv, user=None):
        a = lib.get_album(album.id)
        a.album = "日常消滅"
        a.store()
        return 0

    monkeypatch.setattr(app.state.console, "submit_argv", mbsync)
    client.post(f"/library/album/{album.id}/run", data={"action": "mbsync"})
    run_jobs(app)
    assert lib.get_album(album.id).album == "Everyday Vanishing"


# ------------------------------------------------- preview, and your readings


def _preview(app, client, **data):
    client.post("/library/romanize", data={"preview": "1", "dictionary": "1", **data})
    run_jobs(app)
    return app.state.state.meta(romanize.PREVIEW_KEY)


def _choose(client, plan, key, new, on="1"):
    data = {"plan": plan["id"], "key": key, "new": new, "on": on}
    return client.post("/library/romanize/preview/choose", data=data)


def test_preview_changes_nothing_until_it_is_applied(app, client, env):
    lib = beets_ctx.lib()
    a = _as_is(env, "a", "日常消滅", title="火星人", language="jpn")
    b = _as_is(env, "b", "さよなら")
    plan = _preview(app, client)
    assert lib.get_album(a).album == "日常消滅"
    page = client.get("/library/romanize/preview").text
    assert "Nichijou Shoumetsu" in page and "Kaseinin" in page and "3 of 3 names" in page
    assert "A preview is waiting" in client.get("/library/romanize").text

    keys = {r["was"]: r["key"] for r in romanize.preview_rows(plan)}
    assert "2 of 3" in _choose(client, plan, keys["さよなら"], "Sayonara", on="").text
    _choose(client, plan, keys["火星人"], "Kaseijin")
    page = client.get("/library/romanize/preview").text  # kept when the page is opened again
    assert "2 of 3 names" in page and 'value="Kaseijin"' in page

    r = client.post(
        "/library/romanize/preview/apply",
        data={"plan": plan["id"], "write": "1", "remember": "1"},
        follow_redirects=False,
    )
    job = int(r.headers["location"].rsplit("/", 1)[1])
    run_jobs(app)
    assert app.state.state.job(job)["status"] == "done", app.state.state.job(job)["log"]
    album = lib.get_album(a)
    assert (album.album, album.album_original) == ("Nichijou Shoumetsu", "日常消滅")
    item = album.items()[0]
    assert (item.title, item.title_original) == ("Kaseijin", "火星人")
    assert lib.get_album(b).album == "さよなら" and "album_original" not in lib.get_album(b)
    assert "No preview yet" in client.get("/library/romanize/preview").text
    # The correction is remembered, also inside other names, and undo works as before.
    assert romanize.reading("火星人の歌") == "Kaseijin no Uta"
    client.post(f"/jobs/{job}/undo")
    run_jobs(app)
    assert lib.get_album(a).album == "日常消滅"


def test_a_name_changed_since_the_preview_is_left_alone(app, client, env):
    lib = beets_ctx.lib()
    a = _as_is(env, "a", "日常消滅", title="さよなら", language="jpn")
    plan = _preview(app, client)
    album = lib.get_album(a)
    album.album = "Mine"
    album.store()
    client.post("/library/romanize/preview/apply", data={"plan": plan["id"]})
    run_jobs(app)
    assert lib.get_album(a).album == "Mine"
    assert lib.get_album(a).items()[0].title == "Sayonara"


def test_a_preview_made_again_is_not_applied_unseen(app, client, env):
    lib = beets_ctx.lib()
    a = _as_is(env, "a", "日常消滅", language="jpn")
    first = _preview(app, client)
    client.post("/library/romanize/preview/apply", data={"plan": first["id"]})
    state = app.state.state
    state.set_meta(romanize.PREVIEW_KEY, {**first, "id": 999})  # replaced before it ran
    run_jobs(app)
    assert lib.get_album(a).album == "日常消滅"
    assert "nothing was changed" in state.jobs(1, kind="romanize")[0]["error"]
    r = client.post("/library/romanize/preview/apply", data={"plan": first["id"]})
    assert "Look through it once more" in r.text


def test_the_preview_says_where_names_come_from(app, client, env, monkeypatch):
    fields = {"data_source": "VocaDB", "mb_albumid": "1", "language": "jpn"}
    _as_is(env, "a", "火星人", title="さよなら", **fields)
    roman = SimpleNamespace(album="Martian", artist="Artist a", tracks=[])
    written = SimpleNamespace(album="火星人", artist="Artist a", tracks=[])
    monkeypatch.setattr(romanize, "fetch_pair", lambda s, i: (roman, written))
    plan = _preview(app, client)
    assert [(r["new"], r["how"]) for r in romanize.preview_rows(plan)] == [
        ("Sayonara", "Dictionary"),
        ("Martian", "VocaDB"),
    ]
    page = client.get("/library/romanize/preview?how=VocaDB").text
    assert "Martian" in page and 'value="Sayonara"' not in page


def test_readings_corrected_by_hand_are_remembered(app, client, env):
    a = _as_is(env, "a", "二人称", title="火星人", language="jpn")
    item = beets_ctx.lib().get_album(a).items()[0]
    data = {"album": "Nininshou", f"title-{item.id}": "Kaseinin", "remember": "1"}
    client.post(f"/library/album/{a}/romanize/names", data=data)
    assert app.state.state.meta(romanize.READINGS_KEY) == {"二人称": "Nininshou"}
    assert romanize.reading("二人称") == "Nininshou"
    page = client.get("/library/romanize").text
    assert "Your readings" in page and "Nininshou" in page
    client.post("/library/romanize/readings/remove", data={"written": "二人称"})
    assert romanize.reading("二人称") == "Ni Ninshou"


def test_your_readings_for_words_and_single_kanji(app, client):
    add = "/library/romanize/readings"
    client.post(add, data={"written": "月", "read": "Luna"})
    client.post(add, data={"written": "東方紅", "read": "Touhou Kou"})
    r = client.post(add, data={"written": "Latin", "read": "x"})
    assert "nothing in Japanese" in r.text
    assert romanize.reading("月") == "Luna"
    assert "Luna" not in romanize.reading("月光")  # one kanji is only read so on its own

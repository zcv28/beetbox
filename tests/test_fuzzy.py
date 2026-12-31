"""Searching across alphabets: what is typed, what catalogues call it, how it is shared."""

from __future__ import annotations

import re

import httpx
import pytest
import respx

from beetbox import acquire, catalog, fuzzy, spelling
from beetbox.catalog import Catalog
from beetbox.rank import score

from test_get import offer

YORUSHIKA = "dfc6a151-3792-4695-8fda-f64723eaa788"
ELMA_BAND = "11111111-1111-4111-8111-111111111111"
WHO = {
    "id": YORUSHIKA,
    "name": "ヨルシカ",
    "sort-name": "Yorushika",
    "type": "Group",
    "aliases": [{"name": "Yorushika", "locale": "en", "primary": True, "type": "Artist name"}],
}
TOUSAKU = {
    "id": "5f2bc852-a016-46c6-96f0-69cdf0796988",
    "title": "盗作",
    "primary-type": "Album",
    "first-release-date": "2020-07-29",
    "artist-credit": [{"name": "ヨルシカ", "artist": WHO}],
    "releases": [{"title": "Plagiarism"}, {"title": "Tousaku"}, {"title": "盗作"}],
}
OTHER = {
    "id": "22222222-2222-4222-8222-222222222222",
    "title": "Elma",
    "primary-type": "Album",
    "artist-credit": [{"name": "Elma", "artist": {"id": ELMA_BAND, "name": "Elma"}}],
}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("beetbox.discography.time.sleep", lambda s: None)


def test_names_are_compared_by_sound():
    for a, b in [
        ("tousaku", "盗作"),
        ("tōsaku", "Tousaku"),
        ("ヨルシカ", "Yorushika"),
        ("Молчат Дома", "molchat doma"),
        ("ＹＯＡＳＯＢＩ", "yoasobi"),
        ("bjork", "Björk"),
        ("yurayurateikoku", "ゆらゆら帝国"),
    ]:
        assert fuzzy.close(a, [b]) == 1, (a, b)
    assert fuzzy.close("elma", ["盗作"]) == 0
    assert 0.6 < fuzzy.close("discovery", ["Discovery (Deluxe Edition)"]) < 1


def test_the_artist_is_found_in_the_line():
    assert fuzzy.without("yorushika tousaku", ["ヨルシカ"]) == "tousaku"
    assert fuzzy.without("tousaku yorushika", ["ヨルシカ"]) == "tousaku"
    assert fuzzy.without("yonezu kenshi stray sheep", ["Kenshi Yonezu"]) == "stray sheep"
    assert fuzzy.without("米津玄師BOOTLEG", ["米津玄師"]) == "BOOTLEG"
    assert fuzzy.without("yorushika", ["ヨルシカ"]) == ""
    assert fuzzy.without("yorushika tousaku", ["Elma"]) is None


def test_score_wants_both_the_artist_and_the_title():
    line = "yorushika tousaku"
    assert fuzzy.score(line, ["ヨルシカ"], ["盗作"]) == 1
    assert fuzzy.score(line, ["ヨルシカ"], ["エルマ"]) < 0.4
    titles = ["フライングベスト ~知らないの?~"], ["フライングベスト2"]
    first, second = (
        fuzzy.score("ナナヲアカリ フライングベスト", ["ナナヲアカリ"], t) for t in titles
    )
    assert first > fuzzy.SURE > second
    assert fuzzy.score(line, ["Someone"], ["Tousaku"]) < fuzzy.SURE


def test_readings_in_other_scripts():
    assert spelling.reading("꽃갈피") == "kkotgalpi"
    assert spelling.reading("Группа крови") == "Gruppa krovi"
    assert spelling.reading("Björk") == "" == spelling.reading("Elma")
    assert spelling.plain("Sigur Rós ガ") == "Sigur Ros ガ"
    assert spelling.shortened("Hanataba to Suisou") == "Hanataba to Suiso"


@respx.mock
def test_musicbrainz_finds_an_artist_and_title_typed_in_romaji():
    def answer(request: httpx.Request) -> httpx.Response:
        q = request.url.params["query"]
        if request.url.path.endswith("/artist"):
            assert 'alias:("yorushika"' in q
            return httpx.Response(200, json={"artists": [WHO]})
        if "arid:" in q:
            assert YORUSHIKA in q
            return httpx.Response(200, json={"release-groups": [TOUSAKU]})
        return httpx.Response(200, json={"release-groups": [OTHER]})

    respx.route(host="musicbrainz.org").mock(side_effect=answer)
    found = Catalog(state=None).search("musicbrainz", "releases", "yorushika tousaku")
    assert [r["id"] for r in found] == [TOUSAKU["id"]]
    assert (found[0]["title"], found[0]["original"]) == ("Tousaku", "盗作")
    # Asked for with both spellings of the artist.
    row = catalog.request_row(found[0])
    assert (row["artist"], row["artist_original"]) == ("Yorushika", "ヨルシカ")


@respx.mock
def test_a_fit_at_once_asks_nothing_more_and_a_half_answer_is_not_kept():
    route = respx.route(host="musicbrainz.org", path="/ws/2/release-group").mock(
        return_value=httpx.Response(200, json={"release-groups": [TOUSAKU]})
    )
    artists = respx.route(host="musicbrainz.org", path="/ws/2/artist").mock(
        return_value=httpx.Response(400)
    )
    cat = Catalog(state=None)
    assert cat.search("musicbrainz", "releases", "ヨルシカ 盗作")[0]["title"] == "Tousaku"
    assert route.call_count == 1 and not artists.called
    for n in (2, 3):  # the artist can't be asked for: what was found, and asked again
        assert cat.search("musicbrainz", "releases", "yorushika elma")
        assert route.call_count == n


@respx.mock
def test_vocadb_looks_for_the_title_among_the_artists_albums():
    album = {"id": 9, "name": "Mannequin", "defaultName": "マネキン", "artistString": "DECO*27"}

    def answer(request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        if request.url.path == "/api/artists":
            who = [{"id": 45, "name": "DECO*27"}] if q["query"] == "deco*27" else []
            return httpx.Response(200, json={"items": who})
        hit = q.get("artistId[]") == "45" and q.get("query") == "mannequin"
        return httpx.Response(200, json={"items": [album] if hit else []})

    respx.route(host="vocadb.net").mock(side_effect=answer)
    found = Catalog(state=None).search("vocadb", "releases", "deco*27 mannequin")
    assert [r["title"] for r in found] == ["Mannequin"] and "by" not in found[0]


@respx.mock
def test_copies_are_looked_for_under_every_name():
    respx.route(host="musicbrainz.org").mock(return_value=httpx.Response(200, json=TOUSAKU))
    from beetbox.discography import Client

    names = catalog.other_names(Client(), "musicbrainz", TOUSAKU["id"])
    assert names["artists"][:2] == ["Yorushika", "ヨルシカ"]
    w = {
        "artist": "ヨルシカ",
        "artist_original": "",
        "album": "盗作",
        "album_original": "",
        "tracks": [{"title": "a", "length": 1}] * 3,
        "names": names,
    }
    texts = acquire.queries(w)
    assert texts[:2] == ["ヨルシカ 盗作", "Yorushika Tousaku"] and acquire.spellings(w) == 2
    assert {"Yorushika Tosaku", "Yorushika Plagiarism"} <= set(texts)
    for folder in ("Yorushika - Tosaku", "Yorushika\\Plagiarism (2020)", "ヨルシカ - 盗作"):
        assert score(offer("x", folder), w).confident, folder
    assert not score(offer("x", "Yorushika - Elma"), w).confident


def test_accents_and_cyrillic_are_searched_both_ways():
    w = {"artist": "Björk", "artist_original": "", "album": "Homogenic", "album_original": ""}
    assert acquire.queries(w)[:2] == ["Björk Homogenic", "Bjork Homogenic"]
    w = {"artist": "Кино", "artist_original": "", "album": "Группа крови", "album_original": ""}
    assert acquire.queries(w)[:2] == ["Кино Группа крови", "Kino Gruppa krovi"]
    assert not any(re.search(r"[̀-ͯ]", q) for q in acquire.queries(w))

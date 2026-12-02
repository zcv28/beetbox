"""Releases known by a Japanese name, shared under a romanized one."""

from __future__ import annotations

from beetbox import acquire, spelling
from beetbox.rank import for_search, score
from beetbox.routes.find import other_spellings

from test_get import offer

PI = {
    "artist": "Nanawo Akari",
    "album": "ぴ",
    "artist_original": "ナナヲアカリ",
    "album_original": "",
    "tracks": [{"title": "a", "length": 1}] * 3,
}


def test_short_names_match_whole_words_only():
    assert spelling.in_path("pi", "Music\\Nanawo Akari - pi (2020) [FLAC]")
    assert spelling.in_path("ぴ", "Music\\ナナヲアカリ「ピ」")  # katakana counts as hiragana
    assert not spelling.in_path("pi", "Music\\Nanawo Akari - Spirits")
    assert not spelling.in_path("ぴ", "Music\\ぴあの")
    assert spelling.in_path("Elma", "Music\\YorushikaElma")  # long names anywhere


def test_queries_add_a_reading_when_no_romanized_name_is_known():
    assert acquire.queries(PI)[:3] == ["Nanawo Akari ぴ", "ナナヲアカリ ぴ", "Nanawo Akari Pi"]
    # All three are the release's own name: each is searched before a copy is taken.
    assert acquire.spellings(PI) == 3
    # A romanized name known already: no reading.
    known = {**PI, "album": "Pi", "album_original": "ぴ"}
    assert acquire.queries(known) == ["Nanawo Akari Pi", "ナナヲアカリ ぴ", "Nanawo Akari ぴ"]


def test_rank_finds_the_release_under_its_reading():
    assert score(offer("x", "Nanawo Akari - pi [FLAC]"), PI).confident
    assert score(offer("x", "Nanawo Akari - ぴ"), PI).confident
    assert not score(offer("x", "Nanawo Akari - Pinky"), PI).confident


def test_search_by_hand_suggests_the_other_spellings():
    assert other_spellings("ナナヲアカリ ぴ", None) == ["Nanawoakari pi"]
    assert other_spellings("Some Artist Album", None) == []
    release = {"artist": "Nanawo Akari", "album": "ぴ", "w": None}
    assert other_spellings("Nanawo Akari ぴ", release) == ["Nanawo Akari Pi"]
    found = for_search([offer("a", "Other"), offer("b", "Nanawo Akari - pi")], "ナナヲアカリ ぴ")
    assert found[0]["origin"] == "b"

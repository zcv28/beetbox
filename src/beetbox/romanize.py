"""Romanized names as the main tags, with the original names kept alongside.

Jellyfin and most players only show the main tags, so these get the
romanized album, artist and track names. The names as originally written
are stored in ``album_original``, ``albumartist_original``,
``title_original`` and ``artist_original`` (in the library and as custom
tags in the files), and beetbox shows and searches both.

Romanized names come from the source the album was tagged from:

* VocaDB, UtaiteDB, TouhouDB: the same release asked for in Romaji and in
  Japanese (the beets-vocadb plugin builds both, so artist strings match
  what it normally produces).
* MusicBrainz: the release's Latin-script pseudo-release
  ("transliterated tracklisting"), when someone has added one.

Artist names are romanized on their own as well, for albums from any
source: MusicBrainz keeps artists such as "ヨルシカ" in their own script and
lists "Yorushika" as an English alias. The artist is found by its
MusicBrainz ID, or else by an exact name/alias search that must match
exactly one artist. Lookups are cached in beetbox's state database.

When no romanized name is found nothing changes, unless the library job is asked
for dictionary readings: then album and track names still in Japanese get a machine
reading (cutlet, "Kimi no Shiranai Monogatari"), and artists the romanization another
album already uses for them. Readings can be wrong (names, wordplay), so it is a choice,
and the job can be undone. An album can also be romanized by hand: the album page offers
every name still in its own script with a reading to start from.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from . import beets_ctx
from .history import Snapshot
from .jobs import JobContext, JobQueue

log = logging.getLogger("beetbox.romanize")

ORIGINAL_ALBUM_FIELDS = ("album_original", "albumartist_original")
ORIGINAL_TRACK_FIELDS = ("title_original", "artist_original")
ORIGINAL_FIELDS = ORIGINAL_ALBUM_FIELDS + ORIGINAL_TRACK_FIELDS
VOCADB_SOURCES = {"vocadb", "utaitedb", "touhoudb"}
SUPPORTED = VOCADB_SOURCES | {"musicbrainz"}
LATIN = "Latn"


class RomanizeError(RuntimeError):
    pass


def register_media_fields() -> None:
    """Write the ``*_original`` fields to the files as custom tags."""
    import mediafile
    from beets import library

    for name in ORIGINAL_FIELDS:
        if name not in mediafile.MediaFile.__dict__:
            tag = name.upper()
            mediafile.MediaFile.add_field(
                name,
                mediafile.MediaField(
                    mediafile.MP3DescStorageStyle(tag),
                    mediafile.MP4StorageStyle(f"----:com.apple.iTunes:{tag}"),
                    mediafile.StorageStyle(tag),
                    mediafile.ASFStorageStyle(tag),
                ),
            )
        library.Item._media_fields.add(name)


# --------------------------------------------------------------- lookups


def _plugin(source: str) -> Any:
    from beets import metadata_plugins

    plugin = metadata_plugins.get_metadata_source(source)
    if plugin is None:
        raise RomanizeError(f"the {source} plugin is not enabled")
    return plugin


def _vocadb(plugin: Any, album_id: str, lang: str) -> Any:
    """One VocaDB-style album in the given language, built by the plugin itself."""
    try:
        url = (
            f"{plugin.instance_info.api_url}albums/{album_id}"
            f"?fields=Artists,Discs,Tags,Tracks,WebLinks&songFields={plugin.song_fields}"
            f"&lang={lang}"
        )
        headers = plugin.headers
    except AttributeError as e:  # a beets-vocadb version we don't know
        raise RomanizeError(f"unsupported {plugin.data_source} plugin: {e}") from e
    r = httpx.get(url, headers=headers, timeout=30, follow_redirects=True)
    r.raise_for_status()
    return plugin.album_info(r.json(), search_lang=lang)


def _script(release: dict) -> str:
    return (release.get("text_representation") or {}).get("script") or ""


def _musicbrainz(plugin: Any, album_id: str) -> tuple[Any, Any] | None:
    raw = plugin.mb_api.get_release(album_id)
    rels = [r for r in raw.get("release_relations", []) if r.get("type") == "transl-tracklisting"]
    if raw.get("status") == "Pseudo-Release":
        if _script(raw) != LATIN:
            return None
        official = next((r for r in rels if r.get("direction") == "backward"), None)
        if official is None:
            return None
        return (
            plugin.album_info(raw),
            plugin.album_info(plugin.mb_api.get_release(official["release"]["id"])),
        )
    if _script(raw) == LATIN:
        return None  # already written in Latin script
    pseudo = next(
        (
            r
            for r in rels
            if r.get("direction") == "forward" and _script(r.get("release") or {}) == LATIN
        ),
        None,
    )
    if pseudo is None:
        return None
    return plugin.album_info(plugin.mb_api.get_release(pseudo["release"]["id"])), plugin.album_info(
        raw
    )


def fetch_pair(source: str, album_id: str) -> tuple[Any, Any] | None:
    """(romanized, original) AlbumInfo of one release, or None without romanized names."""
    src = (source or "").lower()
    if not album_id or src not in SUPPORTED:
        return None
    plugin = _plugin(source)
    if src in VOCADB_SOURCES:
        roman = _vocadb(plugin, album_id, "Romaji")
        original = _vocadb(plugin, album_id, "Japanese")
        return roman, original
    return _musicbrainz(plugin, album_id)


# -------------------------------------------------------------- artists

MBID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RETRY_EMPTY = 30 * 86400  # look again for artists without a romanized name after a month


# Letters that read as Latin text: fullwidth forms are folded first (NFKC).
LATIN_LIKE = ("LATIN", "MODIFIER LETTER")
# A Greek letter on its own is a symbol ("against Ω", "μ's"); a word of them is Greek.
GREEK_SYMBOL = re.compile(
    r"(?<![\u0370-\u03ff\u1f00-\u1fff])[\u0370-\u03ff](?![\u0370-\u03ff\u1f00-\u1fff])"
)


def is_latin(text: str) -> bool:
    """True when every letter is a Latin letter (accents and fullwidth forms allowed)."""
    text = GREEK_SYMBOL.sub("", unicodedata.normalize("NFKC", text or ""))
    return all(unicodedata.name(c, "").startswith(LATIN_LIKE) for c in text if c.isalpha())


def latin_name(artist: dict[str, Any]) -> str:
    """The best Latin-script name of a MusicBrainz artist, or ""."""
    name = artist.get("name") or ""
    if name and is_latin(name):
        return name
    aliases = [
        a
        for a in artist.get("aliases") or []
        if a.get("name") and is_latin(a["name"]) and a.get("type") in (None, "Artist name")
    ]
    english = [a for a in aliases if (a.get("locale") or "").startswith("en")]
    for group in (
        [a for a in english if a.get("primary")],
        [a for a in aliases if a.get("primary")],
        english,
    ):
        if group:
            return group[0]["name"]
    sort = artist.get("sort_name") or artist.get("sort-name") or ""
    if not sort or not is_latin(sort):
        return ""
    if artist.get("type") == "Person" and sort.count(", ") == 1:
        last, first = sort.split(", ")
        return f"{first} {last}"
    return sort


def _names(artist: dict[str, Any]) -> set[str]:
    from .artists import norm

    return {norm(artist.get("name") or "")} | {
        norm(a.get("name") or "") for a in artist.get("aliases") or []
    }


class ArtistRomanizer:
    """Romanized artist names from MusicBrainz, cached in the state database."""

    def __init__(self, state: Any | None = None):
        self.state = state
        self._memo: dict[str, str] = {}

    @staticmethod
    def _api() -> Any | None:
        from beets import metadata_plugins

        plugin = metadata_plugins.get_metadata_source("musicbrainz")
        return getattr(plugin, "mb_api", None)

    def resolve(self, name: str, mbid: str | None = "") -> str:
        """Romanized form of ``name``, or "" when it is Latin already or none is known."""
        from .artists import SPLIT, norm

        name = (name or "").strip()
        if not name or is_latin(name):
            return ""
        mbid = (mbid or "").split(";")[0].strip().lower()
        if not MBID.match(mbid):
            mbid = ""
            if SPLIT.search(name):
                return ""  # a joined credit: only whole artists are looked up
        key = f"mbid:{mbid}:{norm(name)}" if mbid else f"name:{norm(name)}"
        if key in self._memo:
            return self._memo[key]
        cached = self.state.artist_romaji(key) if self.state else None
        if cached and (cached[0] or time.time() - cached[1] < RETRY_EMPTY):
            self._memo[key] = cached[0]
            return cached[0]
        api = self._api()
        if api is None:
            return ""
        try:
            value = self._lookup(api, name, mbid)
        except Exception as e:  # noqa: BLE001 - network trouble: try again next time
            log.warning("artist lookup for %s failed: %s", name, e)
            return ""
        self._memo[key] = value
        if self.state:
            self.state.set_artist_romaji(key, value)
        return value

    @staticmethod
    def _lookup(api: Any, name: str, mbid: str) -> str:
        from .artists import norm

        wanted = norm(name)
        if mbid:
            artist = api.get_json(f"{api.api_root}/artist/{mbid}", params={"inc": "aliases"})
            # The ID can belong to only one artist of a joined credit.
            return latin_name(artist) if wanted in _names(artist) else ""
        hits = [a for a in api.search("artist", {"": name}, limit=10) if wanted in _names(a)]
        if len({a["id"] for a in hits}) != 1:
            return ""
        artist = hits[0]
        if "aliases" not in artist:
            artist = api.get_json(
                f"{api.api_root}/artist/{artist['id']}", params={"inc": "aliases"}
            )
        return latin_name(artist)


# ---------------------------------------------------------------- names


def _track_names(info: Any) -> tuple[dict[str, Any], list[Any]]:
    tracks = list(info.tracks or [])
    return {str(t.track_id): t for t in tracks if t.get("track_id")}, tracks


def _match(track: Any, index: int, by_id: dict[str, Any], ordered: list[Any]) -> Any:
    found = by_id.get(str(track.get("track_id") or ""))
    if found is None and index < len(ordered):
        found = ordered[index]
    return found


def _artist_fields(prefix: str, name: str) -> dict[str, Any]:
    """Main artist fields for a romanized name (``artist`` or ``albumartist``)."""
    many = "artists" if prefix == "artist" else "albumartists"
    return {
        prefix: name,
        many: [name],
        f"{prefix}_credit": name,
        f"{many}_credit": [name],
    }


def romanize_release(info: Any, pair: tuple[Any, Any] | None = None) -> bool:
    """Rename a candidate to the release's romanized names before it is applied.

    The original names go into ``*_original`` keys, which beets copies onto
    every track. Returns True when anything changed.
    """
    if pair is None:
        pair = fetch_pair(info.data_source, info.album_id)
    if pair is None:
        return False
    roman, original = pair
    changed = False
    album_extra: dict[str, Any] = {}
    if roman.album and roman.album != original.album:
        info["album"] = roman.album
        album_extra["album_original"] = original.album
        changed = True
    if roman.artist and roman.artist != original.artist:
        info.update(_artist_fields("artist", roman.artist))  # AlbumInfo.artist is the album artist
        album_extra["albumartist_original"] = original.artist
        changed = True
    info.update(album_extra)
    r_ids, r_list = _track_names(roman)
    o_ids, o_list = _track_names(original)
    for i, t in enumerate(info.tracks or []):
        r, o = _match(t, i, r_ids, r_list), _match(t, i, o_ids, o_list)
        if r is None or o is None:
            continue
        if r.title and r.title != o.title:
            t["title"] = r.title
            t["title_original"] = o.title
            changed = True
        if r.artist and r.artist != o.artist:
            t.update(_artist_fields("artist", r.artist))
            t["artist_original"] = o.artist
            changed = True
    _drop_cached(info)
    return changed


def romanize_artists(info: Any, artists: ArtistRomanizer) -> bool:
    """Romanize album and track artists that are still in their own script."""
    changed = False
    if new := artists.resolve(info.artist, info.get("artist_id")):
        info["albumartist_original"] = info.get("albumartist_original") or info.artist
        info.update(_artist_fields("artist", new))
        changed = True
    for t in info.tracks or []:
        if t.get("artist") and (new := artists.resolve(t.artist, t.get("artist_id"))):
            t["artist_original"] = t.get("artist_original") or t.artist
            t.update(_artist_fields("artist", new))
            changed = True
    _drop_cached(info)
    return changed


def romanize_info(
    info: Any, pair: tuple[Any, Any] | None = None, artists: ArtistRomanizer | None = None
) -> bool:
    changed = romanize_release(info, pair)
    if artists is not None:
        changed = romanize_artists(info, artists) or changed
    return changed


def _drop_cached(info: Any) -> None:
    # raw_data / item_data are cached properties: drop stale copies.
    for obj in (info, *(info.tracks or [])):
        vars(obj).pop("raw_data", None)
        vars(obj).pop("item_data", None)


def copy_originals_to_albums(lib: Any | None = None) -> int:
    """Album-level original names live on the tracks after an import: copy them up."""
    lib = lib or beets_ctx.lib()
    with lib.transaction() as tx:
        rows = tx.query(
            "SELECT DISTINCT i.album_id FROM items i JOIN item_attributes f "
            "ON f.entity_id = i.id AND f.key IN ('album_original', 'albumartist_original') "
            "WHERE i.album_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM album_attributes g "
            "WHERE g.entity_id = i.album_id AND g.key = f.key)"
        )
    n = 0
    for (album_id,) in rows:
        album = lib.get_album(album_id)
        items = list(album.items()) if album else []
        if not items:
            continue
        for key in ORIGINAL_ALBUM_FIELDS:
            if items[0].get(key) and key not in album:
                album[key] = items[0][key]
        album.store(inherit=False)
        n += 1
    return n


def originals_query(
    terms: list[str], fields: tuple[str, ...], always: list[str] | None = None
) -> list[str]:
    """Free-text query parts that also match the original names.

    ``["foo"]`` becomes ``foo , album_original:foo , albumartist_original:foo``.
    ``always`` (e.g. ``singleton:true``) is added to every alternative. Queries
    that use fields, ``,`` or sorting are left as they are.
    """
    always = always or []
    if not terms or any(":" in t or "," in t or t.endswith(("+", "-")) for t in terms):
        return terms + always
    out = terms + always
    for f in fields:
        out += [","] + [f"{f}:{t}" for t in terms] + always
    return out


def library_status(lib: Any | None = None) -> dict[str, Any]:
    """Album counts per source, and how many already have original names stored."""
    lib = lib or beets_ctx.lib()
    with lib.transaction() as tx:
        by_source = tx.query(
            "SELECT COALESCE(f.value, ''), COUNT(*) FROM albums a LEFT JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'data_source' GROUP BY 1 ORDER BY 2 DESC"
        )
        done = tx.query(
            "SELECT COUNT(DISTINCT i.album_id) FROM items i JOIN item_attributes f "
            "ON f.entity_id = i.id AND f.key IN (?, ?, ?, ?) WHERE i.album_id IS NOT NULL",
            ORIGINAL_FIELDS,
        )[0][0]
    sources = [
        {"name": s or "unknown", "albums": n, "supported": s.lower() in SUPPORTED}
        for s, n in by_source
    ]
    return {
        "sources": sources,
        "supported": sum(s["albums"] for s in sources if s["supported"]),
        "romanized": done,
    }


# -------------------------------------------------------------- by hand

_reader: Any = None
_reader_lock = threading.Lock()

# Words the dictionary reads another way than people do: 私 is "watakushi" in it.
WORDS = {"私": "watashi", "日本": "nihon"}
# Names it doesn't know, and splits into the wrong words. Mostly Touhou and Vocaloid.
NAMES = {
    "東方": "Touhou",
    "紅魔郷": "Koumakyou",
    "妖々夢": "Youyoumu",
    "永夜抄": "Eiyashou",
    "花映塚": "Kaeizuka",
    "文花帖": "Bunkachou",
    "風神録": "Fuujinroku",
    "地霊殿": "Chireiden",
    "星蓮船": "Seirensen",
    "神霊廟": "Shinreibyou",
    "輝針城": "Kishinjou",
    "紺珠伝": "Kanjuden",
    "天空璋": "Tenkuushou",
    "鬼形獣": "Kikeijuu",
    "虹龍洞": "Kouryuudou",
    "萃夢想": "Suimusou",
    "緋想天": "Hisouten",
    "非想天則": "Hisoutensoku",
    "心綺楼": "Shinkirou",
    "幻想郷": "Gensoukyou",
    "紅魔館": "Koumakan",
    "博麗": "Hakurei",
    "霊夢": "Reimu",
    "霧雨": "Kirisame",
    "魔理沙": "Marisa",
    "初音": "Hatsune",
    "鏡音": "Kagamine",
    "巡音": "Megurine",
}


def _any_of(words: Any) -> re.Pattern[str]:
    return re.compile("(" + "|".join(map(re.escape, sorted(words, key=len, reverse=True))) + ")")


_NAMES = _any_of(NAMES)

# Readings you corrected: used for the whole name, and for the word inside other names.
READINGS_KEY = "readings"
_yours: dict[str, str] = {}
_words = dict(NAMES)
_WORDS_RE = _NAMES


def _folded(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


def use_readings(state: Any) -> dict[str, str]:
    """Take your readings from the state database: at the start, and after each change."""
    global _yours, _words, _WORDS_RE
    from . import spelling

    _yours = dict(state.meta(READINGS_KEY) or {})
    # A single kanji is in too many other words to read it the same way everywhere.
    inside = {k: v for k, v in _yours.items() if len(k) > 1 and JAPANESE.fullmatch(k)}
    _words = {**NAMES, **inside}
    _WORDS_RE = _any_of(_words)
    spelling.reading.cache_clear()
    return _yours


def remember_readings(state: Any, readings: dict[str, str]) -> list[str]:
    """Keep corrected readings. Returns the names that were kept."""
    kept = {
        _folded(k): " ".join(v.split())
        for k, v in readings.items()
        if v.strip() and JAPANESE.search(_folded(k))
    }
    if kept:
        state.edit_meta(READINGS_KEY, lambda m: m.update(kept))
        use_readings(state)
    return list(kept)


def forget_reading(state: Any, written: str) -> None:
    state.edit_meta(READINGS_KEY, lambda m: m.pop(written, None))
    use_readings(state)


# Kana, kanji and their marks: the runs of a name that get a reading.
JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆ヶ]+")
# Kana alone, which only Japanese is written in (without ・ and ー, which others borrow).
KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")
# Japanese punctuation, as Latin titles write it (NFKC folds the fullwidth rest).
JA_PUNCT = str.maketrans(
    {
        "「": ' "',
        "」": '" ',
        "『": ' "',
        "』": '" ',
        "、": ", ",
        "。": ". ",
        "・": " ",
        "〜": "~",
        "～": "~",
        "【": " [",
        "】": "] ",
        "（": " (",
        "）": ") ",
    }
)
# Particles and the like stay lowercase in a title: "Kimi no Shiranai Monogatari".
SMALL_WORDS = {
    "ba", "da", "de", "e", "ga", "he", "ka", "kara", "made", "mo", "na", "nado", "nante",
    "ne", "ni", "no", "o", "sa", "shika", "te", "to", "tte", "wa", "wo", "ya", "yo", "yori",
    "ze", "zo",
}  # fmt: skip


def new_reader() -> Any:
    """A cutlet reader set up for names and lyrics."""
    import cutlet

    reader = cutlet.Cutlet()
    # Plain romaji: its English guesses for katakana are too often wrong.
    reader.use_foreign_spelling = False
    for word, romaji in WORDS.items():
        reader.add_exception(word, romaji)
    return reader


def _romaji(text: str) -> str:
    global _reader
    with _reader_lock:  # pages, jobs and requests all read names
        if _reader is None:
            _reader = new_reader()
        return _reader.romaji(text)


def _title_words(text: str) -> str:
    words: list[str] = []
    for part in _WORDS_RE.split(text):
        if part:
            words += [_words[part]] if part in _words else _romaji(part).split()
    return " ".join(w.lower() if w.lower() in SMALL_WORDS else w[:1].upper() + w[1:] for w in words)


def _spaced(prev: str, run: str) -> str:
    """The space a reading needs after the text before it."""
    if not prev or prev[-1].isspace():
        return ""
    last = prev[-1]
    if last == '"' or last == "~":
        # An opening mark hugs the word after it; a closing one is followed by a space.
        return " " if prev.count(last) % 2 == 0 else ""
    return " " if last.isalnum() or last in ".,!?:;)]}*" else ""


def reading(text: str) -> str:
    """Japanese in a name read in romaji, title-cased; "" if it has none.

    Only the kana and kanji are read: Latin words, numbers and symbols stay as written
    ("Like a 雷火" is "Like a Raika")."""
    # Folded first, so half-width katakana (ﾊﾛｰ) is read too; its half-width marks turn
    # into the usual ones, which are then written the Latin way.
    s = unicodedata.normalize("NFKC", (text or "").translate(JA_PUNCT)).translate(JA_PUNCT)
    if not JAPANESE.search(s):
        return ""
    if mine := _yours.get(_folded(text)):
        return mine
    out, pos = "", 0
    try:
        for m in JAPANESE.finditer(s):
            out += s[pos : m.start()]
            words = _title_words(m.group())
            if not out.strip():
                words = words[:1].upper() + words[1:]
            out += _spaced(out, words) + words
            pos = m.end()
            after = s[pos : pos + 1]
            if after and (after.isalnum() or after in "(["):
                out += " "
    except Exception as e:  # noqa: BLE001 - a name without a reading stays as it is
        log.info("no reading for %r: %s", text, e)
        return ""
    out += s[pos:]
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s+([,.!?:;)\]])", r"\1", out)
    out = re.sub(r"([(\[])\s+", r"\1", out)
    # "Besuto ~Shiranai no?~": a pair of tildes wraps a subtitle.
    out = re.sub(r"(\w)~(\S[^~]*~)", r"\1 ~\2", out).strip()
    return out if out != text else ""


def is_japanese(album: Any, items: list[Any]) -> bool:
    """Are an album's kanji Japanese, not Chinese? What its release says, else whether
    any of its names has kana or a name only Japanese has (東方, 初音)."""
    script, language = (str(album.get(f) or "").lower() for f in ("script", "language"))
    if language == "jpn" or script in ("jpan", "hrkt", "hira", "kana"):
        return True
    if language in ("zho", "chi", "cmn", "yue", "kor") or script in (
        "hans",
        "hant",
        "hani",
        "kore",
    ):
        return False
    pairs = [(album, "album"), (album, "albumartist")]
    pairs += [(i, f) for i in items for f in ("title", "artist")]
    names = [str(o.get(k) or "") for o, f in pairs for k in (f, f"{f}_original")]
    return any(KANA.search(unicodedata.normalize("NFKC", n)) or _NAMES.search(n) for n in names)


def known_romanizations(lib: Any) -> dict[str, str]:
    """Artist names as written, and how the library already romanizes them."""
    with lib.transaction() as tx:
        rows = tx.query(
            "SELECT f.value, a.albumartist FROM albums a JOIN album_attributes f "
            "ON f.entity_id = a.id AND f.key = 'albumartist_original'"
        )
        rows += tx.query(
            "SELECT f.value, i.artist FROM items i JOIN item_attributes f "
            "ON f.entity_id = i.id AND f.key = 'artist_original'"
        )
    return {o: r for o, r in rows if o and r and o != r and is_latin(r)}


def by_hand(album: Any, items: list[Any], lib: Any | None = None) -> list[dict[str, Any]]:
    """The names to romanize by hand: each one still in its own script, or romanized
    before (to correct), with the name as written and a name to start from: the one it
    has, the library's own for the same artist, else a machine reading (``guess``).

    A track artist that is the album's artist is left out: it follows the album artist."""
    known = known_romanizations(lib or beets_ctx.lib())
    rows: list[dict[str, Any]] = []

    def add(key: str, label: str, obj: Any, field: str, artist: bool = False) -> None:
        """(``read`` is the machine reading, for a name whose correction is worth keeping.)"""
        current = str(obj.get(field) or "")
        original = str(obj.get(f"{field}_original") or "")
        if not current or (is_latin(current) and not original):
            return
        written = original or current
        if is_latin(current):
            value, guess = current, False
        elif artist and known.get(written):
            value, guess = known[written], False
        else:
            value, guess = reading(written), True
        rows.append(
            {
                **{"key": key, "label": label, "written": written, "value": value},
                **{"guess": guess, "read": "" if artist else reading(written)},
            }
        )

    add("album", "Album", album, "album")
    add("albumartist", "Album artist", album, "albumartist", artist=True)
    for it in sorted(items, key=lambda i: (i.disc or 0, i.track or 0)):
        add(f"title-{it.id}", f"Track {it.track}", it, "title")
        if it.artist != album.albumartist:
            add(f"artist-{it.id}", f"Track {it.track} artist", it, "artist", artist=True)
    return rows


def corrected(rows: list[dict[str, Any]], form: Any) -> dict[str, str]:
    """The readings corrected on the by-hand page: names that had the machine's reading
    and got another."""
    out = {}
    for r in rows:
        typed = str(form.get(r["key"]) or "").strip()
        if typed and r["read"] and r["value"] == r["read"] and typed != r["read"]:
            out[r["written"]] = typed
    return out


def typed_names(form: Any, album: Any, items: list[Any]) -> dict[str, Any]:
    """The names typed on the by-hand page, as the romanize job takes them."""

    def get(key: str) -> str:
        return str(form.get(key) or "").strip()

    albumartist = get("albumartist")
    names: dict[str, Any] = {"album": get("album"), "albumartist": albumartist, "items": {}}
    for it in items:
        artist = get(f"artist-{it.id}")
        if not artist and it.artist == album.albumartist:
            artist = albumartist  # the album's artist: follows it
        names["items"][str(it.id)] = {"title": get(f"title-{it.id}"), "artist": artist}
    return names


def _typed_plan(album: Any, items: list[Any], names: dict[str, Any]) -> tuple[dict, dict]:
    """Field changes for names typed by hand; the names as written are kept alongside."""

    def change(obj: Any, field: str, new: str, artist_prefix: str = "") -> dict[str, Any]:
        new, current = (new or "").strip(), str(obj.get(field) or "")
        if not new or new == current:
            return {}
        ch = _artist_fields(artist_prefix, new) if artist_prefix else {field: new}
        ch[f"{field}_original"] = obj.get(f"{field}_original") or current
        return ch

    album_changes = {
        **change(album, "album", names.get("album", "")),
        **change(album, "albumartist", names.get("albumartist", ""), "albumartist"),
    }
    typed = names.get("items") or {}
    item_changes: dict[int, dict[str, Any]] = {}
    for it in items:
        t = typed.get(str(it.id)) or {}
        ch = {
            **change(it, "title", t.get("title", "")),
            **change(it, "artist", t.get("artist", ""), "artist"),
        }
        if ch:
            item_changes[it.id] = ch
    return album_changes, item_changes


# ----------------------------------------------------------------- jobs


def _album_plan(album: Any, items: list[Any], pair: tuple[Any, Any]) -> tuple[dict, dict]:
    """Field changes for a library album and its tracks (keyed by item id)."""
    roman, original = pair
    album_changes: dict[str, Any] = {}
    if roman.album and roman.album != original.album:
        album_changes.update(album=roman.album, album_original=original.album)
    if roman.artist and roman.artist != original.artist:
        album_changes.update(_artist_fields("albumartist", roman.artist))
        album_changes["albumartist_original"] = original.artist
    r_ids, r_list = _track_names(roman)
    o_ids, o_list = _track_names(original)
    ordered = sorted(items, key=lambda i: (i.disc or 0, i.track or 0))
    item_changes: dict[int, dict[str, Any]] = {}
    for i, item in enumerate(ordered):
        probe = {"track_id": item.mb_trackid}
        r, o = _match(probe, i, r_ids, r_list), _match(probe, i, o_ids, o_list)
        if r is None or o is None:
            continue
        ch: dict[str, Any] = {}
        if r.title and r.title != o.title:
            ch.update(title=r.title, title_original=o.title)
        if r.artist and r.artist != o.artist:
            ch.update(_artist_fields("artist", r.artist))
            ch["artist_original"] = o.artist
        if ch:
            item_changes[item.id] = ch
    return album_changes, item_changes


def romanized_names(album: Any, items: list[Any]) -> dict[str, dict[str, str]]:
    """The romanized names an album has now, by the name as written: what to put back
    after a command that writes the source's names over them (mbsync)."""
    out: dict[str, dict[str, str]] = {"names": {}, "artists": {}}
    fields = [(album, "album", "names"), (album, "albumartist", "artists")]
    for item in items:
        fields += [(item, "title", "names"), (item, "artist", "artists")]
    for obj, field, group in fields:
        written, now = str(obj.get(f"{field}_original") or ""), str(obj.get(field) or "")
        if written and now and written != now and not is_latin(written) and is_latin(now):
            out[group][written] = now
    return out if out["names"] or out["artists"] else {}


def _fill_plan(
    album: Any,
    items: list[Any],
    album_changes: dict,
    item_changes: dict,
    names: Callable[[str], str],
    artists: Callable[[str], str],
) -> int:
    """Romanize what no source did, with ``names`` for album and track names and ``artists``
    for artists (each returns "" when it has nothing). Returns how many names changed."""
    filled = 0

    def fill(obj: Any, changes: dict, field: str, artist: str = "") -> None:
        nonlocal filled
        current = str(changes.get(field, obj.get(field)) or "")
        if not current or is_latin(current):
            return
        new = artists(current) if artist else names(current)
        if not new or new == current:
            return
        changes.update(_artist_fields(artist, new) if artist else {field: new})
        changes.setdefault(f"{field}_original", obj.get(f"{field}_original") or current)
        filled += 1

    fill(album, album_changes, "album")
    fill(album, album_changes, "albumartist", "albumartist")
    for item in items:
        ch = item_changes.setdefault(item.id, {})
        fill(item, ch, "title")
        fill(item, ch, "artist", "artist")
    return filled


def _left(album: Any, items: list[Any], album_changes: dict, item_changes: dict) -> list[str]:
    """The names still not in Latin letters once the planned changes are made."""
    names = [album_changes.get(f, album.get(f)) for f in ("album", "albumartist")]
    for item in items:
        ch = item_changes.get(item.id) or {}
        names += [ch.get(f, item.get(f)) for f in ("title", "artist")]
    return list(dict.fromkeys(str(n) for n in names if n and not is_latin(str(n))))


def _left_note(left: list[str]) -> str:
    n = len(left)
    if not n:
        return "no names left to romanize"
    return f'{n} name{"s" if n != 1 else ""} still not in Latin letters, like "{left[0]}"'


def _changed_note(item_changes: dict) -> str:
    """Which track names change, as a log line says it."""
    titles = sum(1 for ch in item_changes.values() if "title" in ch)
    artists = sum(1 for ch in item_changes.values() if "artist" in ch)
    parts = [f"{titles} track title{'s' if titles != 1 else ''}"] if titles else []
    parts += [f"{artists} track artist{'s' if artists != 1 else ''}"] if artists else []
    return f" ({', '.join(parts)})" if parts else ""


def _resolve_artists(
    album: Any, items: list[Any], album_changes: dict, item_changes: dict, artists: Any
) -> None:
    """Romanize the artists a release left in their own script (or of any other source)."""
    current = album_changes.get("albumartist", album.albumartist)
    if new := artists.resolve(current, album.mb_albumartistid):
        album_changes.update(_artist_fields("albumartist", new))
        album_changes.setdefault(
            "albumartist_original", album.get("albumartist_original") or current
        )
    for item in items:
        ch = item_changes.setdefault(item.id, {})
        current = ch.get("artist", item.artist)
        if new := artists.resolve(current, item.mb_artistid):
            ch.update(_artist_fields("artist", new))
            ch.setdefault("artist_original", item.get("artist_original") or current)


def _final_albumartist(
    name: str, original: str, settings: Any, aliases: dict[str, str], lib: Any
) -> str:
    """Apply the primary-artist and alias rules to a romanized album artist."""
    from . import artists

    known = artists.known_artists(lib, aliases)
    if settings.primary_artist and (primary := artists.primary_of(name, None, known)):
        name = primary
    return aliases.get(name.casefold()) or aliases.get(original.casefold()) or name


# -------------------------------------------------------------- preview
# What the job would change, to look through first. The plan is kept as it was made, and
# what is applied is that plan, without what you unticked and with what you corrected.

PREVIEW_KEY = "romanize_preview"
CHOICES_KEY = "romanize_choices"
FIELDS = (("album", ""), ("title", ""), ("albumartist", "albumartist"), ("artist", "artist"))


def change_key(field: str, was: str, new: str) -> str:
    """The same name changing the same way is one row, wherever it is."""
    return "\t".join(("artist" if "artist" in field else "name", was, new))


def _who(before: dict, after: dict, label: str, how: dict[str, str]) -> None:
    """Note in ``how`` which fields a step of the plan (``label``) has just changed."""
    for field, _ in FIELDS:
        if field in after and after.get(field) != before.get(field):
            how[field] = label


def _planned_change(obj: Any, changes: dict, how: dict[str, str]) -> dict[str, Any]:
    was = {f: str(obj.get(f) or "") for f, _ in FIELDS if f in changes}
    return {"set": changes, "was": was, "how": {f: how.get(f, "") for f in was}}


def preview_rows(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The names that would change, dictionary readings first (the likeliest to be wrong)."""
    rows: dict[str, dict[str, Any]] = {}
    for a in plan["albums"]:
        for change in (a["album"], *a["items"].values()):
            for field, was in change["was"].items():
                new = change["set"][field]
                key = change_key(field, was, new)
                row = rows.setdefault(
                    key,
                    {
                        **{"key": key, "was": was, "new": new, "how": change["how"][field]},
                        **{"artist": "artist" in field, "albums": {}},
                    },
                )
                row["albums"][a["id"]] = a["name"]
    out = list(rows.values())
    out.sort(key=lambda r: (r["how"] != DICTIONARY, r["artist"], r["was"]))
    return out


def _reviewed(obj: Any, change: dict, skip: set[str], edits: dict[str, str]) -> dict[str, Any]:
    """What of a planned change to apply. A name that isn't what it was is left alone."""
    out = dict(change["set"])
    for field, prefix in FIELDS:
        if field not in change["was"]:
            continue
        was, new = change["was"][field], change["set"][field]
        key = change_key(field, was, new)
        if key in skip or str(obj.get(field) or "") != was:
            for k in (*(_artist_fields(prefix, "") if prefix else (field,)), f"{field}_original"):
                out.pop(k, None)
        elif edit := edits.get(key):
            out.update(_artist_fields(prefix, edit) if prefix else {field: edit})
    return out


DICTIONARY, YOUR_LIBRARY = "Dictionary", "Your library"


def register_jobs(jobs: JobQueue, settings: Any) -> None:
    @jobs.register("romanize-preview", lane="net")
    @jobs.register("romanize")
    def romanize(ctx: JobContext) -> None:
        from .artists import ArtistImages, prune_dirs

        lib = beets_ctx.lib()
        write, move = bool(ctx.params.get("write")), bool(ctx.params.get("move"))
        only_new = bool(ctx.params.get("only_new"))
        dictionary = bool(ctx.params.get("dictionary"))
        keep = ctx.params.get("keep") or {}
        kept_names, kept_artists = keep.get("names") or {}, keep.get("artists") or {}
        known = known_romanizations(lib) if dictionary else {}
        aliases = ctx.state.artist_aliases()
        root = Path(os.fsdecode(lib.directory))
        snap = Snapshot(ctx, "Romanize names")
        ids = ctx.params.get("album_ids")
        preview = bool(ctx.params.get("preview"))
        plans: list[dict[str, Any]] = []
        planned: dict[int, dict[str, Any]] = {}
        if chosen := ctx.params.get("planned"):
            plan_ = ctx.state.meta(PREVIEW_KEY) or {}
            if plan_.get("id") != chosen:
                raise RomanizeError("the preview was made again since: nothing was changed")
            planned = {a["id"]: a for a in plan_["albums"]}
            ids = list(planned) or [-1]
            skip, edits = set(ctx.params.get("skip") or []), ctx.params.get("edits") or {}
        albums = [lib.get_album(int(i)) for i in ids] if ids else list(lib.albums())
        artists = ArtistRomanizer(ctx.state)
        done = latin = unchanged = failed = read = unsure = 0
        old_dirs: set[Path] = set()
        images = ArtistImages(settings.artist_image_names)
        for album in albums:
            if album is None:
                continue
            source = str(album.get("data_source") or "")
            name = f"{album.albumartist} - {album.album}"
            items = list(album.items())
            names = [album.album, album.albumartist]
            names += [n for i in items for n in (i.title, i.artist)]
            if only_new and all(is_latin(n) for n in names):
                latin += 1
                continue
            typed = (ctx.params.get("names") or {}) if ids and len(ids) == 1 else {}
            how: dict[Any, dict[str, str]] = {o: {} for o in ("album", *(i.id for i in items))}
            if planned:
                mine = planned[album.id]
                album_changes = _reviewed(album, mine["album"], skip, edits)
                item_changes = {
                    i.id: _reviewed(i, mine["items"][str(i.id)], skip, edits)
                    for i in items
                    if str(i.id) in mine["items"]
                }
            elif typed:
                album_changes, item_changes = _typed_plan(album, items, typed)
            else:
                pair, answered = None, True
                if source.lower() in SUPPORTED and album.mb_albumid:
                    try:
                        pair = fetch_pair(source, album.mb_albumid)
                    except Exception as e:  # noqa: BLE001 - one album must not stop the job
                        failed += 1
                        answered = False
                        ctx.log(f"{name}: {source} lookup failed ({type(e).__name__}: {e})")
                album_changes, item_changes = _album_plan(album, items, pair) if pair else ({}, {})
                plan = (album, items, album_changes, item_changes)
                before_ = ({}, {})

                def step(
                    label: str, how=how, album_changes=album_changes, item_changes=item_changes
                ) -> None:
                    nonlocal before_
                    _who(before_[0], album_changes, label, how["album"])
                    for iid, ch in item_changes.items():
                        _who(before_[1].get(iid) or {}, ch, label, how[iid])
                    before_ = (dict(album_changes), {i: dict(c) for i, c in item_changes.items()})

                step(source)
                if keep:
                    _fill_plan(
                        *plan, lambda n: kept_names.get(n, ""), lambda n: kept_artists.get(n, "")
                    )
                _resolve_artists(*plan, artists)
                step("MusicBrainz")
                # Not when the source didn't answer: it may have better names, and once
                # they are all in Latin letters the album isn't looked up again.
                if dictionary and answered:
                    japanese = is_japanese(album, items)

                    def read_name(n: str, japanese: bool = japanese) -> str:
                        kana = KANA.search(unicodedata.normalize("NFKC", n))
                        return reading(n) if japanese or kana else ""

                    read += _fill_plan(*plan, read_name, lambda n: known.get(n, ""))
                    step(DICTIONARY)
                    for h in how.values():  # an artist's name comes from another album
                        for f in ("albumartist", "artist"):
                            if h.get(f) == DICTIONARY:
                                h[f] = YOUR_LIBRARY
                    if not japanese and any(
                        JAPANESE.search(n) for n in _left(album, items, album_changes, item_changes)
                    ):
                        unsure += 1
                        ctx.log(f"{name}: may be Chinese, so its kanji were not read")
            if "albumartist" in album_changes and not planned:
                final = _final_albumartist(
                    album_changes["albumartist"],
                    album_changes.get("albumartist_original", ""),
                    settings,
                    aliases,
                    lib,
                )
                album_changes.update(_artist_fields("albumartist", final))
            album_changes = {k: v for k, v in album_changes.items() if album.get(k) != v}
            item_changes = {
                iid: {k: v for k, v in ch.items() if lib.get_item(iid).get(k) != v}
                for iid, ch in item_changes.items()
            }
            if not album_changes and not any(item_changes.values()):
                if all(is_latin(n) for n in names):
                    latin += 1
                    ctx.log(f"{name}: already romanized")
                elif typed:
                    unchanged += 1
                    ctx.log(f"{name}: the names typed are the ones it has")
                elif planned:
                    unchanged += 1
                    ctx.log(f"{name}: nothing left to change")
                else:
                    unchanged += 1
                    ctx.log(f"{name}: nothing romanized; {_left_note(_left(album, items, {}, {}))}")
                continue
            if preview:
                plans.append(
                    {
                        "id": album.id,
                        "name": name,
                        "album": _planned_change(album, album_changes, how["album"]),
                        "items": {
                            str(i.id): _planned_change(i, item_changes[i.id], how[i.id])
                            for i in items
                            if item_changes.get(i.id)
                        },
                    }
                )
                continue
            before = {i.id: i.filepath.parent.parent for i in items}
            if move:
                for folder in set(before.values()):
                    images.remember(folder)
            for item in items:
                old_dirs.update({item.filepath.parent, item.filepath.parent.parent})
            left = _left(album, items, album_changes, item_changes)
            ctx.log(
                f"{name} -> {album_changes.get('albumartist', album.albumartist)} - "
                f"{album_changes.get('album', album.album)}{_changed_note(item_changes)}"
                + (f"; {_left_note(left)}" if left else "")
            )
            snap.capture_album(album, album_changes)
            for item in items:
                snap.capture(item, item_changes.get(item.id) or {})
            snap.save(write, move)
            album.update(album_changes)
            album.store()
            for item in items:
                ch = item_changes.get(item.id) or {}
                item.load()
                item.update(ch)
                item.store()
            album.try_sync(write=write, move=move)
            for item in album.items():
                if item.id in before:
                    images.moved(before[item.id], item.filepath.parent.parent)
            done += 1
        if preview:
            plan_ = {"id": ctx.job_id, "at": time.time(), "albums": plans, "failed": failed}
            ctx.state.set_meta(CHOICES_KEY, {})
            ctx.state.set_meta(PREVIEW_KEY, plan_)
            ctx.log(f"{len(plans)} album(s) would change. Nothing was changed yet.")
            return
        if planned:
            ctx.state.set_meta(PREVIEW_KEY, None)
        if move:
            images.restore(ctx.log)
            for d in prune_dirs(old_dirs, root, settings.artist_image_names):
                ctx.log(f"removed empty folder {d}")
        ctx.log(
            f"Romanized {done} album(s); {unchanged} still have names nobody has romanized, "
            f"{latin} were in Latin script already"
            + (f", {failed} lookup(s) failed" if failed else "")
            + (f"; {read} name(s) read from the dictionary" if dictionary else "")
        )
        if unsure:
            ctx.log(
                f"{unsure} album(s) have names in kanji that may be Chinese. If one is Japanese, "
                "romanize it by hand (album page › More actions › Romanize by hand)."
            )
        if unchanged and not dictionary and not ctx.params.get("names") and not planned:
            ctx.log(
                "No source romanizes those names: run it again with dictionary readings, "
                "or romanize an album by hand (album page › More actions › Romanize by hand)."
            )

"""Settings tuned while using the app: the Settings page's fields.

Each one is a field of Settings with an environment variable. One that is set wins and
its field shows locked, so the compose file stays the source of truth for what it pins;
the rest are kept in the state database, and so in the backups. Changes apply at once: the
app reads the same Settings object everywhere.

Sign-in, paths, ports, API keys and tokens are not here: they are needed before anyone
signs in, or would widen who gets in.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .settings import LYRICS_ROMAJI, Settings
from .state import State

log = logging.getLogger("beetbox.settings")

META_KEY = "settings"


@dataclass(frozen=True)
class Knob:
    name: str  # the Settings field
    env: str
    label: str
    hint: str = ""
    kind: str = "bool"  # bool, int, text, choice, order
    unit: str = ""
    low: int = 0
    high: int = 100000
    choices: tuple[tuple[str, str], ...] = ()

    def clean(self, raw: Any) -> Any:
        """A value as this field takes it; ValueError says what is wrong with it."""
        if self.kind == "bool":
            return bool(raw)
        if self.kind == "int":
            try:
                n = int(str(raw).strip())
            except ValueError:
                raise ValueError("Enter a whole number") from None
            if not self.low <= n <= self.high:
                raise ValueError(f"Enter a number from {self.low} to {self.high}")
            return n
        if self.kind == "choice":
            if str(raw) not in dict(self.choices):
                raise ValueError("Pick one of the choices")
            return str(raw)
        if self.kind == "order":
            known = dict(self.choices)
            return list(dict.fromkeys(str(x) for x in raw if str(x) in known))
        return str(raw).strip()[:200]


COVERS = (
    ("coverartarchive", "Cover Art Archive"),
    ("fanarttv", "fanart.tv"),
    ("theaudiodb", "TheAudioDB"),
    ("deezer", "Deezer"),
    ("itunes", "iTunes"),
    ("discogs", "Discogs"),
    ("vocadb", "VocaDB"),
    ("touhoudb", "TouhouDB"),
    ("utaitedb", "UtaiteDB"),
)
PICTURES = (
    ("fanarttv", "fanart.tv"),
    ("wikidata", "Wikidata"),
    ("theaudiodb", "TheAudioDB"),
    ("deezer", "Deezer"),
    ("discogs", "Discogs"),
    ("vocadb", "VocaDB"),
    ("touhoudb", "TouhouDB"),
    ("utaitedb", "UtaiteDB"),
)
ROMAJI = dict(
    below="Under each line", inline="After each line", only="Romaji only", off="No romaji"
)

GROUPS: tuple[tuple[str, str, tuple[Knob, ...]], ...] = (
    (
        "Inbox and import",
        "What happens to folders that appear in the inbox.",
        (
            Knob(
                "auto_preview",
                "BEETBOX_AUTO_PREVIEW",
                "Look up new folders on their own",
                "Folders asked for in Get are always looked up.",
            ),
            Knob(
                "debounce",
                "BEETBOX_DEBOUNCE",
                "Wait before looking a folder up",
                "How long its files must stay unchanged first.",
                "int",
                "seconds",
                high=86400,
            ),
            Knob(
                "auto_import",
                "BEETBOX_AUTO_IMPORT",
                "Import on its own from",
                "When every match is at least this sure. 0: never.",
                "int",
                "% match",
                high=100,
            ),
            Knob(
                "delete_after_import",
                "BEETBOX_DELETE_AFTER_IMPORT",
                "Delete the folder once imported",
                "A folder with something that wasn't imported is kept.",
            ),
            Knob(
                "primary_artist",
                "BEETBOX_PRIMARY_ARTIST",
                "Keep only the main album artist",
                "“A feat. B” is filed under A. Track artists keep the full credit.",
            ),
            Knob(
                "romanize",
                "BEETBOX_ROMANIZE",
                "Romanize names",
                "Japanese names in romaji where the source has them, the originals kept alongside.",
            ),
        ),
    ),
    (
        "Getting music",
        "Albums you ask for, and suggestions.",
        (
            Knob(
                "get_auto_import",
                "BEETBOX_GET_AUTO_IMPORT",
                "Import on its own from",
                "For albums asked for in Get. 0: always wait for review.",
                "int",
                "% match",
                high=100,
            ),
            Knob(
                "stall_minutes",
                "BEETBOX_STALL_MINUTES",
                "Give up on a stalled download after",
                "Another uploader is tried then. 0: never.",
                "int",
                "minutes",
                high=10080,
            ),
            Knob(
                "keep_looking",
                "BEETBOX_KEEP_LOOKING",
                "Keep looking for what isn't found",
                "Searches again by itself: every day for a week, then every week.",
            ),
            Knob(
                "follow_hours",
                "BEETBOX_FOLLOW_HOURS",
                "Check who you follow every",
                "For new releases. 0: only when you press Check now.",
                "int",
                "hours",
                high=720,
            ),
            Knob(
                "listenbrainz_user",
                "LISTENBRAINZ_USER",
                "ListenBrainz user",
                "Whose suggestions and new releases Discover shows.",
                "text",
            ),
        ),
    ),
    (
        "Covers and pictures",
        "Where they are looked for, in order.",
        (
            Knob(
                "cover_sources",
                "BEETBOX_COVER_SOURCES",
                "Album covers from",
                kind="order",
                choices=COVERS,
            ),
            Knob(
                "artist_sources",
                "BEETBOX_ARTIST_SOURCES",
                "Artist pictures from",
                kind="order",
                choices=PICTURES,
            ),
            Knob(
                "min_cover_px",
                "BEETBOX_MIN_COVER_PX",
                "Low resolution below",
                "Smaller covers are listed under Covers.",
                "int",
                "pixels",
                high=10000,
            ),
            Knob(
                "artwork_overwrite",
                "BEETBOX_ARTWORK_OVERWRITE",
                "Replace existing covers and pictures",
                "When fetching them for many albums or artists at once.",
            ),
        ),
    ),
    (
        "Better copies",
        "What Insights › Upgrades lists.",
        (
            Knob(
                "auto_upgrade",
                "BEETBOX_AUTO_UPGRADE",
                "Get better copies on its own",
                "Damaged ones first, then the most played. 0: only the ones you pick.",
                "int",
                "albums a day",
                high=50,
            ),
            Knob(
                "health_days",
                "BEETBOX_HEALTH_DAYS",
                "Check every file for damage",
                "Slowly, in the background, again after this many days. 0: never.",
                "int",
                "days",
                high=3650,
            ),
        ),
    ),
    (
        "Lyrics and listening",
        "",
        (
            Knob(
                "lyrics_romaji",
                "BEETBOX_LYRICS_ROMAJI",
                "Romaji in Japanese lyrics",
                kind="choice",
                choices=tuple((k, ROMAJI[k]) for k in LYRICS_ROMAJI),
            ),
            Knob(
                "jellyfin_user",
                "JELLYFIN_USER",
                "Jellyfin user",
                "Whose play counts. Empty: the only user, or the first administrator.",
                "text",
            ),
        ),
    ),
    (
        "Notifications",
        "Where they go is further down.",
        (
            Knob(
                "notify_needs",
                "BEETBOX_NOTIFY_NEEDS",
                "Something needs you",
                "A folder to review, a copy to pick, a failure. Each is told once.",
            ),
            Knob(
                "notify_arrivals",
                "BEETBOX_NOTIFY_ARRIVALS",
                "A new release you follow arrived",
            ),
            Knob(
                "digest_hour",
                "BEETBOX_DIGEST_HOUR",
                "Summary of the day",
                "What came in and what needs you. None on a day without either.",
                "choice",
                choices=(("off", "Never"), *((str(h), f"At {h:02d}:00") for h in range(24))),
            ),
        ),
    ),
    (
        "Backups",
        "Copies of the library database and beetbox's own state.",
        (
            Knob(
                "backup_hours",
                "BEETBOX_BACKUP_HOURS",
                "Take one every",
                "0: none.",
                "int",
                "hours",
                high=8760,
            ),
            Knob("backup_keep", "BEETBOX_BACKUP_KEEP", "Keep", "", "int", "copies", 1, 1000),
        ),
    ),
)
KNOBS = {k.name: k for _, _, knobs in GROUPS for k in knobs}


class Knobs:
    def __init__(self, settings: Settings, state: State):
        self.settings = settings
        self.state = state
        # What each is without a choice made here: the environment's value, or the default.
        self.defaults = {name: getattr(settings, name) for name in KNOBS}
        self.on_change: list[Callable[[], None]] = []
        self.load()

    @staticmethod
    def locked(knob: Knob) -> bool:
        return bool(os.environ.get(knob.env, "").strip())

    def load(self) -> None:
        stored = self.state.meta(META_KEY) or {}
        for name, knob in KNOBS.items():
            value = self.defaults[name]
            if name in stored and not self.locked(knob):
                try:
                    value = knob.clean(stored[name])
                except ValueError as e:
                    log.warning("ignoring the stored %s (%r): %s", name, stored[name], e)
            setattr(self.settings, name, value)
        for changed in self.on_change:
            changed()

    def save(self, form: Any) -> dict[str, str]:
        """Take the page's fields. Returns what is wrong, by field: nothing is saved then."""
        values, errors = {}, {}
        for name, knob in KNOBS.items():
            if self.locked(knob):
                continue
            raw = form.getlist(name) if knob.kind == "order" else form.get(name, "")
            try:
                values[name] = knob.clean(raw)
            except ValueError as e:
                errors[name] = str(e)
        if errors:
            return errors
        # Only what differs, so a default that improves later is picked up.
        stored = {k: v for k, v in values.items() if v != self.defaults[k]}

        def keep(now: dict[str, Any]) -> None:
            for name in values:  # a locked field's earlier choice stays, for when it isn't
                now.pop(name, None)
            now.update(stored)

        self.state.edit_meta(META_KEY, keep)
        self.load()
        return {}

    def set(self, name: str, value: Any) -> bool:
        """Change one setting from another page. False when the environment pins it."""
        knob = KNOBS[name]
        if self.locked(knob):
            return False
        value = knob.clean(value)
        self.state.edit_meta(META_KEY, lambda m: m.update({name: value}))
        self.load()
        return True

    def view(self, form: Any = None, errors: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """The page's groups, with each field's value (what was typed, after an error)."""
        errors = errors or {}

        def field(k: Knob) -> dict[str, Any]:
            value = getattr(self.settings, k.name)
            if form is not None and not self.locked(k):
                value = form.getlist(k.name) if k.kind == "order" else form.get(k.name, "")
            row = {
                "knob": k,
                "value": value,
                "locked": self.locked(k),
                "error": errors.get(k.name, ""),
                "default": self.defaults[k.name],
            }
            if k.kind == "order":
                # The ones in use first, in their order, then the rest.
                labels = dict(k.choices)
                names = [n for n in value if n in labels]
                row["items"] = [(n, labels[n], True) for n in names]
                row["items"] += [(n, text, False) for n, text in k.choices if n not in names]
            return row

        return [
            {"title": title, "about": about, "fields": [field(k) for k in knobs]}
            for title, about, knobs in GROUPS
        ]

"""Environment-driven settings. Everything is configured through env vars."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


class SettingsError(RuntimeError):
    pass


LEGACY_PREFIX = "BEETSUI_"  # the env prefix from when the app was called beets-ui


def adopt_legacy_env() -> list[str]:
    """Read each old ``BEETSUI_*`` variable as its ``BEETBOX_*`` name, unless that is set.

    Returns the old names it used, so startup can say they should be renamed.
    """
    used = []
    for name, value in list(os.environ.items()):
        if name.startswith(LEGACY_PREFIX):
            new = "BEETBOX_" + name[len(LEGACY_PREFIX) :]
            if new not in os.environ:
                os.environ[new] = value
                used.append(name)
    return sorted(used)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise SettingsError(f"{name} must be an integer, got {raw!r}") from e


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [p.strip() for p in raw.split(",") if p.strip()]


LYRICS_ROMAJI = ("below", "inline", "only", "off")


DEFAULT_COVER_SOURCES = (
    "coverartarchive,fanarttv,theaudiodb,deezer,itunes,discogs,vocadb,touhoudb,utaitedb"
)
DEFAULT_ARTIST_SOURCES = "fanarttv,wikidata,theaudiodb,deezer,discogs,vocadb,touhoudb,utaitedb"


@dataclass
class Settings:
    inbox: Path
    data_dir: Path
    beetsdir: Path
    auto_preview: bool
    scan_interval: int
    debounce: int
    delete_after_import: bool
    primary_artist: bool

    password: str
    secret_key: str
    ldap_enabled: bool
    ldap_url: str
    ldap_bind_dn: str
    ldap_bind_password: str
    ldap_base_dn: str
    ldap_user_filter: str
    ldap_start_tls: bool

    slskd_url: str
    slskd_api_key: str

    cover_sources: list[str] = field(default_factory=list)
    artist_sources: list[str] = field(default_factory=list)
    artwork_overwrite: bool = False
    min_cover_px: int = 500
    artist_image_names: list[str] = field(default_factory=lambda: ["folder.jpg"])
    fanarttv_api_key: str = ""
    theaudiodb_api_key: str = "2"
    discogs_token: str = ""
    auto_import: int = 0
    get_auto_import: int = 90
    # Minutes a download may go without progress before another uploader is tried (0: never).
    stall_minutes: int = 15
    # Search again now and then for what nobody shares at the moment.
    keep_looking: bool = True
    # Hours between checks for new releases by who you follow (0: only when asked).
    follow_hours: int = 24
    # Better copies asked for by itself, a day (0: none).
    auto_upgrade: int = 0
    # Days after which each file of the library is checked again (0: never checked).
    health_days: int = 0
    romanize: bool = False
    jellyfin_url: str = ""
    jellyfin_api_key: str = ""
    jellyfin_user: str = ""
    # ListenBrainz user whose recommendations and fresh releases Discover shows.
    listenbrainz_user: str = ""
    lyrics_romaji: str = "below"
    # Hours between copies of library.db and state.db (0: none), and how many to keep.
    backup_hours: int = 24
    backup_keep: int = 7
    # Who may use beetbox: members of any of these groups (empty: anyone who signs in).
    admin_groups: list[str] = field(default_factory=lambda: ["beetbox_admins"])
    # Proxies (hostnames, IPs or networks) whose sign-in headers are trusted.
    trusted_proxies: list[str] = field(default_factory=list)
    trusted_user_header: str = "X-authentik-username"
    trusted_groups_header: str = "X-authentik-groups"
    # Where Log out goes for people signed in by the proxy (its own sign-out).
    logout_url: str = ""
    # Notifications (notify.py). The addresses are secrets; what is told is on the page.
    ntfy_url: str = ""
    ntfy_token: str = ""
    discord_webhook: str = ""
    public_url: str = ""
    notify_needs: bool = True
    notify_arrivals: bool = True
    digest_hour: str = "20"  # or "off"

    @property
    def slskd_enabled(self) -> bool:
        return bool(self.slskd_url and self.slskd_api_key)

    @property
    def jellyfin_enabled(self) -> bool:
        return bool(self.jellyfin_url and self.jellyfin_api_key)

    @property
    def state_db(self) -> Path:
        return self.data_dir / "state.db"

    @classmethod
    def from_env(cls) -> Settings:
        adopt_legacy_env()
        data_dir = Path(_str("BEETBOX_DATA", "/config/beetbox"))
        s = cls(
            inbox=Path(_str("BEETBOX_INBOX", "/inbox")),
            data_dir=data_dir,
            beetsdir=Path(_str("BEETSDIR", "/config/beets")),
            auto_preview=_bool("BEETBOX_AUTO_PREVIEW", True),
            scan_interval=max(5, _int("BEETBOX_SCAN_INTERVAL", 30)),
            debounce=max(0, _int("BEETBOX_DEBOUNCE", 30)),
            delete_after_import=_bool("BEETBOX_DELETE_AFTER_IMPORT", False),
            primary_artist=_bool("BEETBOX_PRIMARY_ARTIST", False),
            password=os.environ.get("BEETBOX_PASSWORD", ""),
            secret_key=_str("BEETBOX_SECRET_KEY"),
            ldap_enabled=_bool("BEETBOX_LDAP_ENABLED", False),
            ldap_url=_str("LDAP_URL"),
            ldap_bind_dn=_str("LDAP_BIND_DN"),
            ldap_bind_password=os.environ.get("LDAP_BIND_PASSWORD", ""),
            ldap_base_dn=_str("LDAP_BASE_DN"),
            ldap_user_filter=_str("LDAP_USER_FILTER", "(uid={username})"),
            ldap_start_tls=_bool("LDAP_START_TLS", False),
            slskd_url=_str("SLSKD_URL").rstrip("/"),
            slskd_api_key=_str("SLSKD_API_KEY"),
            cover_sources=_list("BEETBOX_COVER_SOURCES", DEFAULT_COVER_SOURCES),
            artist_sources=_list("BEETBOX_ARTIST_SOURCES", DEFAULT_ARTIST_SOURCES),
            artwork_overwrite=_bool("BEETBOX_ARTWORK_OVERWRITE", False),
            min_cover_px=_int("BEETBOX_MIN_COVER_PX", 500),
            artist_image_names=_list("BEETBOX_ARTIST_IMAGE_NAME", "folder.jpg"),
            fanarttv_api_key=_str("FANARTTV_API_KEY"),
            theaudiodb_api_key=_str("THEAUDIODB_API_KEY", "2") or "2",
            discogs_token=_str("DISCOGS_TOKEN"),
            auto_import=min(100, max(0, _int("BEETBOX_AUTO_IMPORT", 0))),
            get_auto_import=min(100, max(0, _int("BEETBOX_GET_AUTO_IMPORT", 90))),
            stall_minutes=max(0, _int("BEETBOX_STALL_MINUTES", 15)),
            keep_looking=_bool("BEETBOX_KEEP_LOOKING", True),
            follow_hours=_int("BEETBOX_FOLLOW_HOURS", 24),
            auto_upgrade=_int("BEETBOX_AUTO_UPGRADE", 0),
            health_days=_int("BEETBOX_HEALTH_DAYS", 0),
            romanize=_bool("BEETBOX_ROMANIZE", False),
            jellyfin_url=_str("JELLYFIN_URL").rstrip("/"),
            jellyfin_api_key=_str("JELLYFIN_API_KEY"),
            jellyfin_user=_str("JELLYFIN_USER"),
            listenbrainz_user=_str("LISTENBRAINZ_USER"),
            lyrics_romaji=_str("BEETBOX_LYRICS_ROMAJI", "below").lower() or "below",
            backup_hours=max(0, _int("BEETBOX_BACKUP_HOURS", 24)),
            backup_keep=max(1, _int("BEETBOX_BACKUP_KEEP", 7)),
            admin_groups=_list("BEETBOX_ADMIN_GROUPS", "beetbox_admins"),
            trusted_proxies=_list("BEETBOX_TRUSTED_PROXIES", ""),
            trusted_user_header=_str("BEETBOX_TRUSTED_USER_HEADER", "X-authentik-username"),
            trusted_groups_header=_str("BEETBOX_TRUSTED_GROUPS_HEADER", "X-authentik-groups"),
            logout_url=_str("BEETBOX_LOGOUT_URL"),
            ntfy_url=_str("BEETBOX_NTFY_URL"),
            ntfy_token=_str("BEETBOX_NTFY_TOKEN"),
            discord_webhook=_str("BEETBOX_DISCORD_WEBHOOK"),
            public_url=_str("BEETBOX_PUBLIC_URL").rstrip("/"),
            notify_needs=_bool("BEETBOX_NOTIFY_NEEDS", True),
            notify_arrivals=_bool("BEETBOX_NOTIFY_ARRIVALS", True),
            digest_hour=_str("BEETBOX_DIGEST_HOUR") or "20",
        )
        s.validate()
        return s

    def validate(self) -> None:
        if self.lyrics_romaji not in LYRICS_ROMAJI:
            raise SettingsError(
                f"BEETBOX_LYRICS_ROMAJI must be one of {', '.join(LYRICS_ROMAJI)}, "
                f"got {self.lyrics_romaji!r}"
            )
        if self.ldap_enabled:
            missing = [
                n
                for n, v in (("LDAP_URL", self.ldap_url), ("LDAP_BASE_DN", self.ldap_base_dn))
                if not v
            ]
            if missing:
                raise SettingsError(f"LDAP is enabled but {', '.join(missing)} is not set")
            if "{username}" not in self.ldap_user_filter:
                raise SettingsError("LDAP_USER_FILTER must contain '{username}'")
        elif not self.password and not self.trusted_proxies:
            raise SettingsError(
                "BEETBOX_PASSWORD must be set (or enable LDAP with BEETBOX_LDAP_ENABLED=true, "
                "or sign in through a proxy with BEETBOX_TRUSTED_PROXIES)"
            )

    def ensure_secret_key(self) -> str:
        """Return the session secret, generating and persisting one if needed."""
        if self.secret_key:
            return self.secret_key
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.data_dir / "secret_key"
        if path.exists():
            self.secret_key = path.read_text().strip()
        else:
            self.secret_key = secrets.token_urlsafe(48)
            path.write_text(self.secret_key)
            path.chmod(0o600)
        return self.secret_key

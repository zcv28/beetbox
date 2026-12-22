"""Application factory and entry point."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import (
    __version__,
    backup,
    beets_ctx,
    discography,
    discover,
    history,
    listening,
    lyrics,
    restart,
    romanize,
    sources,
    upgrades,
)
from . import artists as artists_svc
from .acquire import Acquirer
from .artist_pictures import ArtistPictures
from .artwork.service import Artwork
from .auth import NOT_IN_GROUP, PEER, RateLimiter, TrustedProxies, proxy_user
from .backup import Backups, library_path
from .catalog import Catalog
from .console import Console
from .follow import Following
from .health import Health
from .inbox import Inbox
from .jobs import JobQueue
from .knobs import Knobs
from .library import register_jobs
from .notify import EVERY, Notifier, needs
from .release_covers import ReleaseCovers
from .schedule import Scheduler
from .settings import Settings, adopt_legacy_env
from .state import State
from .web import HERE

log = logging.getLogger("beetbox")

PUBLIC_PREFIXES = ("/login", "/static/", "/healthz")


class RecordPeer:
    """Keep the address the connection really came from, before proxy headers replace it.

    Sign-in headers are only believed from a trusted proxy, so this must be the socket's
    peer, not the ``X-Forwarded-For`` that any client can send.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and scope.get("client"):
            scope[PEER] = scope["client"][0]
        await self.app(scope, receive, send)


def create_served_app():
    """The app as uvicorn serves it: real peer recorded, then forwarded headers applied."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    return RecordPeer(ProxyHeadersMiddleware(create_app(), trusted_hosts="*"))


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # Cookies are SameSite=Lax; additionally reject cross-origin form posts.
            origin = request.headers.get("origin")
            if origin and origin != "null":
                host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
                if urlsplit(origin).netloc != host.split(",")[0].strip():
                    return PlainTextResponse("cross-origin request rejected", status_code=403)
        settings = request.app.state.settings
        peer = request.scope.get(PEER) or (request.client.host if request.client else None)
        signed = proxy_user(settings, request.app.state.trusted_proxies, peer, request.headers)
        if signed:
            name, ok = signed
            if not ok:
                return PlainTextResponse(f"Signed in as {name}. {NOT_IN_GROUP}", status_code=403)
            if request.session.get("user") != name:
                request.session.clear()
                request.session["user"] = name
                request.session["proxy"] = True
        if path.startswith(PUBLIC_PREFIXES) or request.session.get("user"):
            return await call_next(request)
        if request.headers.get("hx-request"):
            resp = PlainTextResponse("login required", status_code=401)
            resp.headers["HX-Redirect"] = "/login"
            return resp
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


def create_app(settings: Settings | None = None, background: bool = True) -> FastAPI:
    # It logs every address it asks, and some hold a key (a webhook's, fanart.tv's).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lib = beets_ctx.init(settings.beetsdir)

    state = State(settings.state_db)
    # The Settings page's choices, before anything reads the settings.
    knobs = Knobs(settings, state)
    backups = Backups(
        settings.data_dir / "backups",
        {"library.db": library_path(lib), "state.db": settings.state_db},
        settings.backup_hours,
        settings.backup_keep,
    )
    knobs.on_change.append(lambda: backups.configure(settings.backup_hours, settings.backup_keep))
    jobs = JobQueue(state)
    inbox = Inbox(settings, state, jobs)
    console = Console(jobs, str(settings.beetsdir))
    artwork = Artwork(settings, jobs)
    register_jobs(jobs)
    artists_svc.register_jobs(jobs, settings.artist_image_names)
    history.register_jobs(jobs, settings.artist_image_names)
    romanize.register_jobs(jobs, settings)
    romanize.use_readings(state)
    discography.register_jobs(jobs)
    listening.register_jobs(jobs, settings)
    discover.register_jobs(jobs, settings)
    lyrics.register_jobs(jobs, settings)

    source = sources.build(settings)
    source_watch = sources.Watcher(source) if source else None
    acquirer = Acquirer.build(state, inbox, settings, source, source_watch) if source else None
    if acquirer:

        def retune() -> None:
            acquirer.stall_after = settings.stall_minutes * 60
            acquirer.keep_looking = settings.keep_looking

        knobs.on_change.append(retune)
    following = Following(state, jobs)
    if acquirer:
        following.can_get = lambda: True
        following.on_asked = acquirer.wake
    scheduler = Scheduler(state)
    scheduler.add("follow", lambda: settings.follow_hours * 3600, following.check)
    health = Health(settings, state)
    health.busy = lambda: bool(jobs.running())
    knobs.on_change.append(health.wake)

    def upgrade_some() -> None:
        if upgrades.run_automatic(beets_ctx.lib(), state, settings.auto_upgrade) and acquirer:
            acquirer.wake()

    if acquirer:
        scheduler.add("upgrades", lambda: 86400 if settings.auto_upgrade else 0, upgrade_some)
    notifier = Notifier(settings, state)
    scheduler.add("notify", lambda: EVERY, notifier.tick)
    release_covers = ReleaseCovers(settings.data_dir / "release-covers")
    if source:
        # The inbox waits for a folder's download to finish before it looks it up.
        inbox.in_flight = lambda: sources.folders_in_flight(state, source_watch)

    def cover_from_release(album, release_source: str, release_id: str) -> str:
        """Give an album imported without a cover its release's own."""
        st = artwork.cover_status(album)
        if st["has"] or st["embedded"]:
            return ""
        url = release_covers.full_url(release_source, release_id)
        if not url:
            return ""
        artwork.save_album_cover(album, artwork.download(url))
        return f"Cover for {album.album}: the release's own"

    inbox.cover_from_release = cover_from_release

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            jobs.start()
            backups.start()
            inbox.start_watcher()
            if source_watch:
                source_watch.start()
            if acquirer:
                acquirer.start()
            scheduler.start()
            health.start()
        yield
        if background:
            scheduler.stop()
            health.stop()
            if acquirer:
                acquirer.stop()
            if source_watch:
                source_watch.stop()
            inbox.stop_watcher()
            backups.stop()
            jobs.stop()

    app = FastAPI(
        title="beetbox",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.state = state
    app.state.knobs = knobs
    app.state.backups = backups
    app.state.jobs = jobs
    app.state.inbox = inbox
    app.state.console = console
    app.state.artwork = artwork
    app.state.source = source
    app.state.source_watch = source_watch
    app.state.acquirer = acquirer
    app.state.following = following
    app.state.health = health
    app.state.notifier = notifier
    notifier.collect = lambda: needs(app)
    app.state.scheduler = scheduler
    app.state.limiter = RateLimiter()
    app.state.trusted_proxies = TrustedProxies(settings.trusted_proxies)
    app.state.release_covers = release_covers
    app.state.artist_pictures = ArtistPictures(settings.data_dir / "artist-pictures", artwork)
    app.state.catalog = Catalog(state)

    # Order matters: the session middleware must wrap the auth middleware.
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.ensure_secret_key(),
        session_cookie="beetbox_session",
        max_age=30 * 24 * 3600,
        same_site="lax",
        https_only=os.environ.get("BEETBOX_SECURE_COOKIES", "").lower() in ("1", "true", "yes"),
    )
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    from .routes import artwork as r_artwork
    from .routes import auth as r_auth
    from .routes import catalog as r_catalog
    from .routes import console as r_console
    from .routes import events as r_events
    from .routes import find as r_find
    from .routes import follow as r_follow
    from .routes import get as r_get
    from .routes import home as r_home
    from .routes import inbox as r_inbox
    from .routes import insights as r_insights
    from .routes import jobs as r_jobs
    from .routes import library as r_library
    from .routes import settings as r_settings
    from .routes import wanted as r_wanted

    for r in (
        r_auth,
        r_inbox,
        r_library,
        r_console,
        r_jobs,
        r_catalog,
        r_follow,
        r_find,
        r_get,
        r_artwork,
        r_insights,
        r_events,
        r_wanted,
        r_home,
        r_settings,
    ):
        app.include_router(r.router)
    app.include_router(r_artwork.pages)
    app.include_router(r_find.legacy)
    app.include_router(r_get.legacy)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        if not jobs.alive():
            return JSONResponse({"ok": False, "error": "a job worker has stopped"}, 503)
        return {"ok": True, "version": __version__}

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        # Served from the root so it may control every page; it only shows notifications.
        return FileResponse(
            HERE / "static" / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    return app


def run() -> None:
    import uvicorn

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    legacy = adopt_legacy_env()
    if legacy:
        logging.getLogger("beetbox").warning(
            "Old setting names still work but will be dropped; rename %s to BEETBOX_*",
            ", ".join(legacy),
        )
    # Before anything opens the databases.
    backup.apply_pending(Settings.from_env().data_dir)
    port = int(os.environ.get("BEETBOX_PORT", "8337"))
    config = uvicorn.Config(
        "beetbox.main:create_served_app",
        factory=True,
        host=os.environ.get("BEETBOX_HOST", "0.0.0.0"),
        port=port,
        workers=1,
        proxy_headers=False,  # applied inside create_served_app, after RecordPeer
        log_level="info",
        # Open live-update streams would otherwise hold a restart up.
        timeout_graceful_shutdown=3,
    )
    restart.server = uvicorn.Server(config)
    restart.server.run()
    restart.follow_up()
    if not restart.server.started:
        sys.exit(3)  # as uvicorn.run does when the app can't start


if __name__ == "__main__":
    run()

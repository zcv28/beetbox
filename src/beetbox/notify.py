"""Notifications: a message when something needs you or a followed release arrives, and
a summary once a day. They go to ntfy, Discord and the browsers that asked for them.

A check every minute compares what needs you with what you were told already, so each
thing is told once, several at once make one message, and what sorts itself out within a
minute or two is never told. A message a service doesn't take is tried again for a day.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from . import beets_ctx, follow, webpush
from .settings import Settings
from .state import State

log = logging.getLogger("beetbox.notify")

META_KEY = "notify"
SUBS_KEY = "push_subscriptions"
EVERY = 50  # the scheduler's minute, with some slack
SETTLE = 90  # seconds something must need you before you are told
SOURCE_SETTLE = 900  # the download source is often away for a moment
GIVE_UP = 86400
MAX_LINES = 8
NTFY, DISCORD, PUSH = "ntfy", "discord", "push"


def needs(app: Any) -> list[dict[str, Any]]:
    """What needs you, one by one: {"key", "title", "detail", "path"}."""
    from .routes.inbox import REVIEW, folders
    from .sources import coming

    out: list[dict[str, Any]] = []

    def add(key: str, title: str, detail: str, path: str, settle: float = SETTLE) -> None:
        out.append({"key": key, "title": title, "detail": detail, "path": path, "settle": settle})

    state = app.state.state
    watch = getattr(app.state, "source_watch", None)
    if watch and not watch.status.get("connected"):
        label = getattr(app.state.source, "label", "The download source")
        text = "Get can't search or download until it's back"
        add("source", f"{label} is not connected", text, "/get/coming", SOURCE_SETTLE)
    for f in folders(app):
        if f["shown"] in REVIEW:
            path = f"/inbox/folder?f={quote(f['path'], safe='')}"
            add(f"folder:{f['path']}", f"To review: {f['path']}", "Waiting in the inbox", path)
    for it in coming(app):
        if it["group"] != "needs":
            continue
        w = it.get("w")
        if it["kind"] == "request" and w:
            if w["quiet"]:
                continue  # told before: it was only searched for again
            verb = "Pick a copy of" if w["status"] == "choosing" else "Couldn't get"
            key = f"request:{w['id']}:{w['status']}"
            add(key, f"{verb} {w['album']}", it["reason"], f"/wanted/{w['id']}")
        else:
            add(
                f"download:{it['key']}",
                f"Download stopped: {it['title']}",
                it["reason"],
                "/get/coming",
            )
    for r in follow.news(state):
        key = f"follow:{r['follow_id']}:{r['release_id']}"
        text = f"By {r['artist']}. {r['note']}".rstrip()
        add(key, f"New release: {r['title']}", text, "/get/following")
    for j in state.jobs(30, dismissed=False):
        if (
            j["status"] == "failed"
            and j["kind"] != "preview"
            and (j["finished_at"] or 0) > time.time() - 86400
        ):
            text = (j["error"] or "")[:140]
            add(f"job:{j['id']}", f"Job failed: {j['title']}", text, f"/jobs/{j['id']}")
    return out


def message(items: list[dict[str, Any]], many: str, path: str) -> dict[str, str]:
    """One thing as it is; several as a list under ``many`` ("{n} things need you")."""
    if len(items) == 1:
        it = items[0]
        return {"title": it["title"], "body": it["detail"], "path": it["path"]}
    lines = [it["title"] for it in items[:MAX_LINES]]
    if len(items) > MAX_LINES:
        lines.append(f"and {len(items) - MAX_LINES} more")
    return {"title": many.format(n=len(items)), "body": "\n".join(lines), "path": path}


class Notifier:
    def __init__(self, settings: Settings, state: State, http: httpx.Client | None = None):
        self.settings = settings
        self.state = state
        self.keys = webpush.Keys(settings.data_dir / "push_key.pem")
        self.http = http or httpx.Client(timeout=httpx.Timeout(10, connect=4))
        self.collect: Callable[[], list[dict[str, Any]]] = lambda: []
        # The check and "Send a test" must not deliver the same waiting message twice.
        self._sending = threading.Lock()

    # ------------------------------------------------------------- browsers

    def subscriptions(self) -> dict[str, dict[str, Any]]:
        return self.state.meta(SUBS_KEY) or {}

    def subscribe(self, sub: dict[str, Any], label: str) -> None:
        kept = {
            "endpoint": sub["endpoint"],
            "keys": {k: sub["keys"][k] for k in ("p256dh", "auth")},
            "label": label,
            "added": time.time(),
        }
        self.state.edit_meta(SUBS_KEY, lambda m: m.update({sub["endpoint"]: kept}))

    def unsubscribe(self, endpoint: str) -> None:
        self.state.edit_meta(SUBS_KEY, lambda m: m.pop(endpoint, None))

    # -------------------------------------------------------------- sending

    def channels(self) -> list[str]:
        """Where a message goes: "ntfy", "discord", and "push:<endpoint>" per browser."""
        out = []
        if self.settings.ntfy_url:
            out.append(NTFY)
        if self.settings.discord_webhook:
            out.append(DISCORD)
        return out + [f"{PUSH}:{e}" for e in self.subscriptions()]

    def errors(self) -> dict[str, str]:
        return (self.state.meta(META_KEY) or {}).get("errors") or {}

    def _link(self, path: str) -> str:
        """Its address from outside, when that is known."""
        return self.settings.public_url + path if self.settings.public_url else ""

    def _deliver(self, channel: str, msg: dict[str, str]) -> None:
        title, body, link = msg["title"][:250], msg["body"], self._link(msg["path"])
        if channel == NTFY:
            # As JSON to the server's root: titles in Japanese don't fit in headers.
            parts = urlsplit(self.settings.ntfy_url)
            root, _, topic = parts.path.rstrip("/").rpartition("/")
            data = {"topic": topic, "title": title, "message": body[:3000] or title}
            if link:
                data["click"] = link
            token = self.settings.ntfy_token
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            url = urlunsplit((parts.scheme, parts.netloc, root + "/", "", ""))
            self.http.post(url, json=data, headers=headers).raise_for_status()
        elif channel == DISCORD:
            # Its markup is escaped: an album may be called *Luna*.
            text = re.sub(r"([\\*_~`|>\[\]#])", r"\\\1", body[:3000])
            embed = {"title": title, "description": text}
            if link:
                embed["url"] = link
            data = {"embeds": [embed], "allowed_mentions": {"parse": []}}
            self.http.post(self.settings.discord_webhook, json=data).raise_for_status()
        else:
            endpoint = channel.partition(":")[2]
            sub = self.subscriptions().get(endpoint)
            if sub:
                push = {"title": title, "body": body, "url": msg["path"]}
                try:
                    webpush.send(self.http, self.keys, sub, push)
                except webpush.Gone:
                    self.unsubscribe(endpoint)

    def send(self, msg: dict[str, str]) -> None:
        """Queue a message for every channel, and try them at once."""
        channels = self.channels()
        if channels:
            entry = {**msg, "to": channels, "at": time.time()}
            self.state.edit_meta(META_KEY, lambda m: m.setdefault("outbox", []).append(entry))
            self.flush()

    def flush(self) -> None:
        """Send what waits. A channel that doesn't answer keeps its messages for a day."""
        with self._sending:
            now, down = time.time(), {}
            for entry in list((self.state.meta(META_KEY) or {}).get("outbox") or []):
                left, errors = [], {}
                for channel in entry["to"]:
                    error = down.get(channel, "")
                    if error:  # it didn't take an earlier one just now: not again for each
                        left.append(channel)
                    elif channel in self.channels():
                        try:
                            self._deliver(channel, entry)
                        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
                            error = down[channel] = _why(e)
                            left.append(channel)
                            # Not the exception: it holds the address, which is a secret.
                            log.warning("notification to %s: %s", channel.partition(":")[0], error)
                    errors[channel] = error
                keep = {**entry, "to": left} if left and now - entry["at"] < GIVE_UP else None

                def done(m: dict, entry=entry, keep=keep, errors=errors) -> None:
                    box = [keep if x == entry else x for x in m.get("outbox") or []]
                    m["outbox"] = [x for x in box if x]
                    said = {**(m.get("errors") or {}), **errors}
                    m["errors"] = {c: e for c, e in said.items() if e}

                self.state.edit_meta(META_KEY, done)

    # ------------------------------------------------------------- checking

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        stored = self.state.meta(META_KEY) or {}
        if not self.channels():
            # Start afresh once there is somewhere to send to, rather than with old news.
            if stored.get("since"):
                self.state.set_meta(META_KEY, {})
            return
        self.flush()
        if not stored.get("since"):
            fresh = {
                "since": now,
                "arrived": now,
                "digest": dt.date.fromtimestamp(now).isoformat(),
                "digest_from": now,
                "seen": {it["key"]: {"at": now, "told": True} for it in self.collect()},
            }
            self.state.edit_meta(META_KEY, lambda m: m.update(fresh))
            return
        items = self.collect()
        self._tell_needs(items, stored.get("seen") or {}, now)
        self._tell_arrived(float(stored.get("arrived") or now))
        self._tell_day(items, stored, now)

    def _tell_needs(self, items: list[dict], seen: dict[str, dict], now: float) -> None:
        kept, tell = {}, []
        for it in items:
            entry = dict(seen.get(it["key"]) or {"at": now, "told": False})
            if not entry["told"] and now - entry["at"] >= it["settle"]:
                entry["told"] = True
                tell.append(it)
            kept[it["key"]] = entry
        # Noted before sending: rather once too few than every minute.
        self.state.edit_meta(META_KEY, lambda m: m.update(seen=kept))
        if tell and self.settings.notify_needs:
            self.send(message(tell, "{n} things need you", "/"))

    def _tell_arrived(self, after: float) -> None:
        done = [
            w
            for w in self.state.wanted_list(("done",))
            if (w["via"] or "").startswith("follow:") and w["updated_at"] > after
        ]
        if not done:
            return
        last = max(w["updated_at"] for w in done)
        self.state.edit_meta(META_KEY, lambda m: m.update(arrived=last))
        if self.settings.notify_arrivals:
            items = [
                {
                    "title": f"Arrived: {w['album']}",
                    "detail": f"By {w['artist']}. It's in your library",
                    "path": f"/wanted/{w['id']}",
                }
                for w in done
            ]
            self.send(message(items, "{n} new releases arrived", "/library"))

    def _tell_day(self, items: list[dict], stored: dict[str, Any], now: float) -> None:
        hour = self.settings.digest_hour
        then = dt.datetime.fromtimestamp(now)
        today = then.date().isoformat()
        if not hour.isdigit() or then.hour < int(hour) or stored.get("digest") == today:
            return
        since = float(stored.get("digest_from") or now - 86400)
        self.state.edit_meta(META_KEY, lambda m: m.update(digest=today, digest_from=now))
        msg = self.summary(items, since)
        if msg:
            self.send(msg)

    def summary(self, items: list[dict], since: float) -> dict[str, str] | None:
        """The day in a few lines, or None when there is nothing to say."""
        with beets_ctx.lib().transaction() as tx:
            rows = tx.query(
                "SELECT albumartist, album FROM albums WHERE added > ? ORDER BY added", (since,)
            )
        lines = []
        if rows:
            lines.append(f"{len(rows)} album{'s' if len(rows) != 1 else ''} came in:")
            lines += [f"{r[0]} – {r[1]}" for r in rows[:MAX_LINES]]
            if len(rows) > MAX_LINES:
                lines.append(f"and {len(rows) - MAX_LINES} more")
        if items:
            lines.append(
                f"{len(items)} thing{'s' if len(items) != 1 else ''} need{'s' if len(items) == 1 else ''} you"
            )
        if not lines:
            return None
        looking = len(self.state.wanted_list(("looking",)))
        if looking:
            lines.append(f"Still looking for {looking}")
        return {"title": "Today in beetbox", "body": "\n".join(lines), "path": "/"}


def _why(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code in (401, 403):
            return f"it refused the message ({code}): check the token or address"
        return f"it answered {code}"
    if isinstance(e, httpx.TimeoutException):
        return "it didn't answer in time"
    return "it can't be reached" if isinstance(e, httpx.TransportError) else "the address is wrong"


def device(agent: str) -> str:
    """A browser in words, from what it calls itself: "Firefox on Android"."""
    apps = (("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("Chrome", "Chrome"))
    systems = (
        *(("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows")),
        *(("Mac OS", "Mac"), ("Linux", "Linux")),
    )
    app = next(
        (name for mark, name in apps if mark in agent), "Safari" if "Safari" in agent else ""
    )
    system = next((name for mark, name in systems if mark in agent), "")
    return " on ".join(x for x in (app or "A browser", system) if x)

"""Settings: what is tuned while using the app (see knobs.py), and where notifications go."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import Response

from .. import backup, restart, webpush
from ..notify import DISCORD, NTFY, PUSH, device
from ..web import flash, redirect, render

router = APIRouter(prefix="/settings")


def _page(request: Request, **kw):
    st = request.app.state
    errors = st.notifier.errors()
    subs = sorted(st.notifier.subscriptions().values(), key=lambda s: s["added"])
    return render(
        request,
        "settings.html",
        nav="settings",
        groups=st.knobs.view(**kw),
        push_key=st.notifier.keys.public,
        browsers=[{**s, "error": errors.get(f"{PUSH}:{s['endpoint']}", "")} for s in subs],
        services=[
            {
                "name": "ntfy",
                "on": bool(st.settings.ntfy_url),
                "env": "BEETBOX_NTFY_URL",
                "error": errors.get(NTFY, ""),
            },
            {
                "name": "Discord",
                "on": bool(st.settings.discord_webhook),
                "env": "BEETBOX_DISCORD_WEBHOOK",
                "error": errors.get(DISCORD, ""),
            },
        ],
    )


@router.get("")
def page(request: Request):
    return _page(request)


@router.post("")
async def save(request: Request):
    form = await request.form()
    errors = request.app.state.knobs.save(form)
    if errors:
        return _page(request, form=form, errors=errors)
    flash(request, "Settings saved. They apply from now on.", "ok")
    return redirect("/settings")


@router.post("/push")
async def push_on(request: Request):
    """A browser's subscription, as it gives it."""
    try:
        sub = await request.json()
    except ValueError as e:
        raise HTTPException(400, "not a subscription") from e
    if not webpush.valid(sub):
        raise HTTPException(400, "not a subscription")
    label = device(request.headers.get("user-agent", ""))
    request.app.state.notifier.subscribe(sub, label)
    flash(request, f"Notifications are on in {label}. Send a test to see one.", "ok")
    return Response(status_code=204)


@router.post("/push/remove")
def push_off(request: Request, endpoint: str = Form(...)):
    request.app.state.notifier.unsubscribe(endpoint)
    flash(request, "That browser gets no more notifications.", "ok")
    return redirect("/settings#h-where")


# ----------------------------------------------------------------- backups


@router.get("/backups")
def backups_page(request: Request):
    st = request.app.state
    copies = [
        {"name": path.name, "at": at.timestamp(), **backup.about(path)}
        for at, path in reversed(st.backups.copies())
    ]
    return render(
        request,
        "backups.html",
        nav="settings",
        copies=copies,
        last=backup.last_restore(st.settings.data_dir),
        hours=st.settings.backup_hours,
        busy=_working(request),
    )


def _working(request: Request) -> bool:
    jobs = request.app.state.jobs
    return bool(jobs.running() or jobs.pending())


@router.post("/backups/now")
def backup_now(request: Request):
    try:
        request.app.state.backups.run_once()
    except (OSError, sqlite3.Error) as e:
        flash(request, f"No copy was made: {e}.", "warn")
    else:
        flash(request, "Copy made.", "ok")
    return redirect("/settings/backups")


@router.post("/backups/restore")
def backup_restore(request: Request, name: str = Form(...)):
    st = request.app.state
    if name not in {path.name for _, path in st.backups.copies()}:
        raise HTTPException(404, "backup not found")
    if _working(request):
        flash(request, "Jobs are still running. Wait until they are done, then try again.", "warn")
        return redirect("/settings/backups")
    backup.ask_restore(st.settings.data_dir, st.backups, name)
    if not restart.request():
        flash(request, "Restart beetbox to finish: the copy is put back as it starts.", "warn")
        return redirect("/settings/backups")
    return render(request, "restarting.html", nav="settings")


@router.post("/notify-test")
def notify_test(request: Request):
    notifier = request.app.state.notifier
    channels = notifier.channels()
    if not channels:
        flash(request, "There is nowhere to send a test to yet.", "warn")
        return redirect("/settings#h-where")
    text = "This is how a message from beetbox looks."
    notifier.send({"title": "Test from beetbox", "body": text, "path": "/settings"})
    failed = [c for c in channels if notifier.errors().get(c)]
    if failed:
        flash(request, "The test didn't reach everything: see Where notifications go.", "warn")
    else:
        flash(request, "Test sent.", "ok")
    return redirect("/settings#h-where")

from __future__ import annotations

from fastapi import APIRouter, Form, Request

from ..auth import PEER, AuthError, attempt_keys, authenticate
from ..web import redirect, render

router = APIRouter()


def _safe_next(url: str | None) -> str:
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return "/"
    return url


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    if request.session.get("user"):
        return redirect(_safe_next(next))
    s = request.app.state.settings
    return render(request, "login.html", next=_safe_next(next), ldap=s.ldap_enabled, error=None)


@router.post("/login")
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
):
    s = request.app.state.settings
    limiter = request.app.state.limiter
    peer = request.scope.get(PEER) or (request.client.host if request.client else None)
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    keys = attempt_keys(request.app.state.trusted_proxies, peer, forwarded)
    error = None
    if any(limiter.blocked(key, limit) for key, limit in keys):
        error = "Too many failed attempts, try again in a few minutes."
    else:
        try:
            who = authenticate(s, username, password)
        except AuthError as e:
            who, error = None, str(e)
        if who:
            limiter.reset(keys[0][0])
            request.session.clear()
            request.session["user"] = who
            return redirect(_safe_next(next))
        for key, _ in keys:
            limiter.fail(key)
        error = error or "Invalid credentials."
    return render(
        request,
        "login.html",
        status_code=401,
        next=_safe_next(next),
        ldap=s.ldap_enabled,
        error=error,
        username=username,
    )


@router.post("/logout")
def logout(request: Request):
    by_proxy = request.session.get("proxy")
    request.session.clear()
    # Signed in by the proxy: /login would sign straight back in, so sign out there.
    url = request.app.state.settings.logout_url
    return redirect(url if by_proxy and url else "/login")

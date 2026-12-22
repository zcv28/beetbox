"""Notifications: told once, together, by ntfy, Discord and browser push."""

# ruff: noqa: F811

from __future__ import annotations

import base64
import datetime as dt
import json
import logging

import httpx
import pytest
import respx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from beetbox import notify, webpush
from beetbox.notify import Notifier

from test_get import app, client, engine, want  # noqa: F401

NTFY = "https://ntfy.example/music"
HOOK = "https://discord.example/api/webhooks/1/hush"
PUSH = "https://push.example/send/abc"
NOON = dt.datetime.combine(dt.date.today(), dt.time(12)).timestamp()


def item(key, title="Pick a copy of Elma", settle=notify.SETTLE):
    return {"key": key, "title": title, "detail": "Two copies", "path": "/x", "settle": settle}


@pytest.fixture
def note(app):
    """A notifier whose needs are ``n.items`` and whose messages end up in ``n.sent``."""
    app.state.settings.ntfy_url = NTFY
    app.state.settings.digest_hour = "off"
    n = Notifier(app.state.settings, app.state.state)
    n.items, n.sent = [], []
    n.collect = lambda: n.items
    n._deliver = lambda channel, msg: n.sent.append((msg["title"], msg["body"]))
    return n


def test_each_thing_is_told_once_and_only_if_it_lasts(note):
    note.items = [item("old")]
    note.tick(NOON)  # there before notifications were: not news
    note.items = [item("old"), item("a", "A"), item("gone", "Gone")]
    note.tick(NOON + 60)
    assert note.sent == []
    note.items = [item("old"), item("a", "A")]
    for t in (160, 220, 280):
        note.tick(NOON + t)
    assert note.sent == [("A", "Two copies")]
    note.items = []
    note.tick(NOON + 340)
    note.items = [item("a", "A")]  # it needs you again
    note.tick(NOON + 400)
    note.tick(NOON + 500)
    assert len(note.sent) == 2


def test_several_at_once_are_one_message(note):
    note.tick(NOON)
    note.items = [item(f"k{i}", f"Thing {i}") for i in range(10)]
    note.tick(NOON + 60)
    note.tick(NOON + 160)
    ((title, body),) = note.sent
    assert title == "10 things need you"
    assert body.splitlines()[0] == "Thing 0" and body.splitlines()[-1] == "and 2 more"


def test_what_you_turned_off_is_not_told(note):
    note.settings.notify_needs = False
    note.tick(NOON)
    note.items = [item("a")]
    note.tick(NOON + 60)
    note.tick(NOON + 200)
    note.settings.notify_needs = True  # and is not told late either
    note.tick(NOON + 300)
    assert note.sent == []


def test_a_followed_release_that_arrived(app, note):
    st = app.state.state
    note.tick()
    mine = want(st, album="Asked", release_id="1")
    new = want(st, album="Brand New", release_id="2")
    st.update_wanted(new, via="follow:1")
    for wid in (mine, new):
        st.update_wanted(wid, status="done")
    note.tick()
    note.tick()
    assert note.sent == [("Arrived: Brand New", "By Test Artist. It's in your library")]


def test_the_summary_comes_once_a_day_and_only_with_something_to_say(note):
    note.settings.digest_hour = "20"
    note.tick(NOON)
    day, eight = 86400, 8 * 3600
    note.tick(NOON + day)
    note.tick(NOON + day + eight)  # nothing happened
    assert note.sent == []
    note.items = [item("a"), item("b")]
    note.settings.notify_needs = False
    note.tick(NOON + 2 * day)
    assert note.sent == []
    note.tick(NOON + 2 * day + eight)
    note.tick(NOON + 2 * day + eight + 60)
    assert note.sent == [("Today in beetbox", "2 things need you")]


def test_needs_are_read_from_the_app_and_quiet_retries_left_out(app, engine):
    st = app.state.state
    st.update_wanted(want(st, album="Lost", release_id="1"), status="failed")
    st.update_wanted(want(st, album="Told", release_id="2"), status="choosing", quiet=1)
    st.update_wanted(want(st, album="Later", release_id="3"), status="looking")
    titles = [n["title"] for n in notify.needs(app)]
    assert "Couldn't get Lost" in titles and len(titles) == 1


def real(app, **settings):
    for k, v in settings.items():
        setattr(app.state.settings, k, v)
    return Notifier(app.state.settings, app.state.state)


MSG = {"title": "東方紅魔郷", "body": "*Luna* [x]", "path": "/wanted/1"}


@respx.mock
def test_ntfy_and_discord_messages(app):
    ntfy = respx.post("https://ntfy.example/").respond(200)
    hook = respx.post(HOOK).respond(204)
    real(
        app,
        ntfy_url=NTFY,
        ntfy_token="tk",
        discord_webhook=HOOK,
        public_url="https://box.example",
    ).send(MSG)
    r = ntfy.calls[0].request
    assert r.headers["authorization"] == "Bearer tk"
    assert json.loads(r.content) == {
        **{"topic": "music", "title": "東方紅魔郷", "message": "*Luna* [x]"},
        "click": "https://box.example/wanted/1",
    }
    data = json.loads(hook.calls[0].request.content)
    assert data["embeds"][0]["description"] == r"\*Luna\* \[x\]"
    assert data["allowed_mentions"] == {"parse": []}


@respx.mock
def test_a_service_that_is_down_gets_it_later_and_its_address_is_not_logged(app, client, caplog):
    caplog.set_level(logging.INFO)
    hook = respx.post(HOOK).mock(side_effect=httpx.ConnectError("x"))
    ntfy = respx.post("https://ntfy.example/").respond(200)
    n = real(app, ntfy_url=NTFY, discord_webhook=HOOK)
    n.send(MSG)
    n.send({**MSG, "title": "Second"})
    assert n.errors() == {"discord": "it can't be reached"}
    assert "it can&#39;t be reached" in client.get("/settings").text
    hook.mock(return_value=httpx.Response(204), side_effect=None)
    n.flush()
    n.flush()
    assert not n.errors() and not app.state.state.meta("notify")["outbox"]
    assert ntfy.call_count == 2  # what arrived isn't sent again
    assert [json.loads(c.request.content)["embeds"][0]["title"] for c in hook.calls][-2:] == [
        "東方紅魔郷",
        "Second",
    ]
    assert "hush" not in caplog.text


# ---------------------------------------------------------------- web push


def test_encryption_matches_the_standards_example():
    """RFC 8291, appendix A."""
    d = int.from_bytes(webpush.unb64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big")
    out = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "BTBZMqHH6r4Tts7J_aSIgg",
        ec.derive_private_key(d, webpush.CURVE),
        webpush.unb64("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert webpush.b64(out) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
        "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def subscription():
    key = ec.generate_private_key(webpush.CURVE)
    p256dh = webpush.b64(webpush._point(key.public_key()))
    return {"endpoint": PUSH, "keys": {"p256dh": p256dh, "auth": webpush.b64(b"0" * 16)}}


@respx.mock
def test_a_browser_turned_on_gets_messages_until_it_is_turned_off(app, client):
    sub = subscription()
    agent = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/140.0"}
    assert client.post("/settings/push", json=sub, headers=agent).status_code == 204
    assert "Firefox on Linux" in client.get("/settings").text
    route = respx.post(PUSH).respond(201)
    client.post("/settings/notify-test")
    r = route.calls[0].request
    assert r.headers["content-encoding"] == "aes128gcm" and b"beetbox" not in r.content
    # Signed with the key the browser was given, for that push service only.
    token, _, key = r.headers["authorization"].removeprefix("vapid t=").partition(", k=")
    head, claims, sig = token.split(".")
    assert json.loads(webpush.unb64(claims))["aud"] == "https://push.example"
    raw = webpush.unb64(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    public = ec.EllipticCurvePublicKey.from_encoded_point(webpush.CURVE, webpush.unb64(key))
    public.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    with pytest.raises(InvalidSignature):
        public.verify(der, b"other", ec.ECDSA(hashes.SHA256()))
    assert app.state.notifier.keys.path.stat().st_mode & 0o077 == 0
    # The push service says that browser is gone: it is forgotten.
    route.respond(410)
    client.post("/settings/notify-test")
    assert app.state.notifier.subscriptions() == {}


def test_only_real_subscriptions_are_taken(app, client):
    good = subscription()
    for bad in (
        {},
        [],
        {**good, "endpoint": "http://push.example/x"},
        {**good, "keys": {**good["keys"], "p256dh": base64.b64encode(b"no").decode()}},
        {**good, "keys": {**good["keys"], "auth": "AA"}},
    ):
        assert client.post("/settings/push", json=bad).status_code == 400
    assert app.state.notifier.subscriptions() == {}


def test_a_long_message_is_cut_to_what_push_services_take():
    data = webpush._payload({"title": "x", "body": "東" * 5000, "url": "/"})
    assert len(data) <= webpush.MAX_BYTES and json.loads(data)["body"].endswith("…")


def test_devices_in_words():
    ua = "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/143.0 Mobile Safari/537.36"
    assert notify.device(ua) == "Chrome on Android"
    assert notify.device("Mozilla/5.0 (iPhone; CPU) Version/26 Safari/604") == "Safari on iPhone"
    assert notify.device("") == "A browser"

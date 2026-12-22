"""The Settings page: what is changed there applies at once, and the environment wins."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from beetbox.knobs import KNOBS
from beetbox.settings import Settings

ROOT = Path(__file__).parent.parent


def start():
    from beetbox.main import create_app

    app = create_app(Settings.from_env(), background=False)
    c = TestClient(app)
    c.post("/login", data={"password": "secret"})
    return app, c


def form(app, **changes):
    """The page's form as the browser sends it, with some fields changed."""
    s, data = app.state.settings, {}
    for name, k in KNOBS.items():
        value = changes.get(name, getattr(s, name))
        if k.kind == "bool":
            if value:
                data[name] = "1"
        else:
            data[name] = value
    return data


@pytest.fixture
def app_client(env):
    return start()


def test_changes_apply_at_once_and_after_a_restart(app_client):
    app, c = app_client
    changes = dict(
        romanize=True, auto_import="95", cover_sources=["itunes", "deezer"], backup_hours="6"
    )
    page = c.post("/settings", data=form(app, **changes)).text
    assert "Settings saved" in page
    for a in (app, start()[0]):
        s = a.state.settings
        assert (s.romanize, s.auto_import, s.cover_sources) == (True, 95, ["itunes", "deezer"])
        assert [x.name for x in a.state.artwork.enabled("album")] == ["itunes", "deezer"]
        assert a.state.backups.interval == timedelta(hours=6)
    # Back to the default: nothing is kept for it.
    c.post("/settings", data=form(app, romanize=False, auto_import="0"))
    assert app.state.settings.romanize is False
    assert set(app.state.state.meta("settings")) == {"cover_sources", "backup_hours"}


def test_the_environment_wins_and_its_field_is_locked(app_client, monkeypatch):
    app, c = app_client
    c.post("/settings", data=form(app, auto_import="95"))
    monkeypatch.setenv("BEETBOX_AUTO_IMPORT", "80")
    app, c = start()
    assert app.state.settings.auto_import == 80
    c.post("/settings", data=form(app, auto_import="10"))
    assert app.state.settings.auto_import == 80
    page = c.get("/settings").text
    field = re.search(r"<input[^>]*name=\"auto_import\"[^>]*>", page).group()
    assert "disabled" in field and "BEETBOX_AUTO_IMPORT" in page
    # The choice made before is not lost by saving while it is locked... but it is not used.
    monkeypatch.delenv("BEETBOX_AUTO_IMPORT")
    assert start()[0].state.settings.auto_import == 95


def test_a_wrong_value_saves_nothing_and_says_so(app_client):
    app, c = app_client
    page = c.post("/settings", data=form(app, romanize=True, auto_import="250")).text
    assert "Nothing was saved" in page and "Enter a number from 0 to 100" in page
    assert 'value="250"' in page  # what was typed is still there to correct
    assert app.state.settings.romanize is False


def test_a_stored_value_that_no_longer_fits_is_ignored(app_client):
    app, _ = app_client
    app.state.state.set_meta("settings", {"auto_import": "lots", "gone": 1, "stall_minutes": 5})
    app.state.knobs.load()
    assert (app.state.settings.auto_import, app.state.settings.stall_minutes) == (0, 5)


def test_every_setting_is_documented_with_its_mark():
    docs = (ROOT / "docs" / "configuration.md").read_text()
    for k in KNOBS.values():
        assert f"`{k.env}` ⚙" in docs, k.env


def test_no_key_or_sign_in_setting_is_on_the_page():
    for k in KNOBS.values():
        assert not re.search(r"KEY|TOKEN|PASSWORD|LDAP|PROX|GROUPS|SECRET|COOKIE|WEBHOOK", k.env)

"""What nobody shares now is searched for again later, without you."""

from __future__ import annotations

import time

import pytest

from beetbox import acquire

from test_get import app, client, engine, offer, transfer, want  # noqa: F401


def run(acq, n=8):
    for _ in range(n):
        acq.tick()


def due(state, wid):
    """As if the time to look again had come."""
    state.update_wanted(wid, next_try=time.time() - 1)


def test_found_when_someone_shares_it_later(app, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = want(st)
    run(acq)
    w = st.wanted(wid)
    assert w["status"] == "looking"
    assert 86400 < w["next_try"] - time.time() < 2 * 86400
    n = len(src.searched)
    run(acq)  # not before its time
    assert len(src.searched) == n
    due(st, wid)
    src.offered = [offer("alice", "Test Artist - Test Album")]
    run(acq, 4)
    w = st.wanted(wid)
    assert w["status"] == "downloading" and w["origin"] == "alice"


def test_daily_at_first_then_weekly(app, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = want(st)
    run(acq)
    waits = []
    for _ in range(9):
        waits.append(round((st.wanted(wid)["next_try"] - time.time()) / 86400))
        due(st, wid)
        run(acq, 5)
        assert st.wanted(wid)["status"] == "looking"
    assert waits == [1] * 7 + [7] * 2


def test_your_own_requests_go_first_and_one_at_a_time(app, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    old = [want(st, album=f"Old {i}", release_id=f"o{i}", status="looking") for i in range(3)]
    for wid in old:
        due(st, wid)
    new = want(st)
    src.running = True
    acq.tick()
    assert [st.wanted(i)["status"] for i in (new, *old)] == ["searching"] + ["looking"] * 3
    st.delete_wanted(new)
    acq.tick()
    acq.tick()
    assert sorted(st.wanted(i)["status"] for i in old) == ["looking", "looking", "searching"]


def test_an_uploader_that_stalled_gets_another_chance_but_not_one_you_skipped(app, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    good, no = offer("alice", "Test Artist - Test Album"), offer("bob", "Test Artist - Test Album")
    wid = want(st)
    src.offered = [no]
    run(acq, 3)
    src.rows = [transfer(no, "downloading")]
    acq.skip(st.wanted(wid))  # you turned bob's down
    src.offered = [good]
    run(acq, 3)
    src.rows = [transfer(good, "failed")]
    run(acq)
    w = st.wanted(wid)
    assert w["status"] == "choosing" and w["next_try"]
    due(st, wid)
    src.offered, src.rows = [good, no], []
    run(acq, 4)
    w = st.wanted(wid)
    assert w["status"] == "downloading" and w["origin"] == "alice"


def test_a_pick_that_still_waits_is_not_announced_again(app, client, engine):  # noqa: F811
    acq, src = engine
    st = app.state.state
    wid = want(st)
    src.offered = [offer("bob", "Test Album", tracks=2)]
    since = time.time()
    run(acq)
    assert "Pick a copy of" in client.get("/jobs/pill", params={"since": since}).text
    due(st, wid)
    since = time.time()
    run(acq)
    w = st.wanted(wid)
    assert w["status"] == "choosing" and w["retries"] == 1 and w["offers"]
    assert "Pick a copy of" not in client.get("/jobs/pill", params={"since": since}).text


def test_a_folder_you_deleted_is_not_looked_for_again(app):  # noqa: F811
    st = app.state.state
    wid = want(st, status="review")
    acquire.inbox_gone(st, st.wanted(wid))
    w = st.wanted(wid)
    assert w["status"] == "failed" and not w["next_try"]


def test_turned_off_it_stops_until_you_ask(app, engine):  # noqa: F811
    acq, _ = engine
    st = app.state.state
    wid = want(st)
    run(acq)
    acq.keep_looking = False
    acq.tick()
    assert st.wanted(wid)["status"] == "failed"
    other = want(st, album="B", release_id="b")
    run(acq)
    assert st.wanted(other)["status"] == "failed" and not st.wanted(other)["next_try"]


@pytest.mark.parametrize("path", ["/get/coming", "/", "/wanted/{id}"])
def test_pages_say_it_is_still_looking(app, client, engine, path):  # noqa: F811
    acq, _ = engine
    st = app.state.state
    wid = want(st)
    run(acq)
    page = client.get(path.format(id=wid)).text
    assert "till looking" in page or "searches again by itself" in page
    assert "needs you" not in page.lower().replace("nothing needs you", "") or path == "/"


def test_search_now_and_cancel_work_while_it_waits(app, client, engine):  # noqa: F811
    acq, _ = engine
    st = app.state.state
    wid = want(st)
    run(acq)
    client.post(f"/wanted/{wid}/retry")
    w = st.wanted(wid)
    assert w["status"] == "queued" and w["next_try"] is None
    run(acq)
    client.post(f"/wanted/{wid}/cancel")
    assert st.wanted(wid)["status"] == "cancelled"

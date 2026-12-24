"""Cancelling a run that is in progress. The slow steps are replaced by functions that wait, so no browser opens."""

import threading

import pytest

from app.agents import nodes
from app.database.database import init_db
from app.services import cancellation, runner, sessions
from app.store import catalog
from app.tools.search_tool import public_product

QUERY = "wireless headphones under 5000 with ANC"


@pytest.fixture(autouse=True)
def _db():
    init_db()


class Pause:
    """Stops a worker thread at a known point until the test lets it continue."""

    def __init__(self):
        self.reached, self.go = threading.Event(), threading.Event()

    def __call__(self):
        self.reached.set()
        assert self.go.wait(20)


def _in_thread(fn, *args) -> threading.Thread:
    t = threading.Thread(target=fn, args=args, daemon=True)
    t.start()
    return t


def _finish(pause: Pause, thread: threading.Thread) -> None:
    pause.go.set()
    thread.join(20)
    assert not thread.is_alive()


def _waiting_session() -> str:
    sid = sessions.create_session(QUERY)
    runner.start_run(sid, QUERY)
    assert sessions.session_view(sid)["status"] == "waiting_for_approval"
    return sid


def _result(ok: bool, code: str) -> dict:
    return {
        "ok": ok,
        "code": code,
        "message": code,
        "observed_price": None,
        "browser_state": {},
        "cart_state": {"items": [{"name": "x"}]} if ok else {},
    }


def test_cancel_during_research_stops_the_run(monkeypatch):
    pause = Pause()

    def slow_research(*_a, **_k):
        pause()
        return [public_product(catalog.get_product("hp-001"))]

    monkeypatch.setattr(nodes.research, "research", slow_research)
    sid = sessions.create_session(QUERY)
    worker = _in_thread(runner.start_run, sid, QUERY)
    assert pause.reached.wait(20)
    runner.cancel(sid)
    assert sessions.session_view(sid)["status"] == "cancelled"
    _finish(pause, worker)
    view = sessions.session_view(sid)
    assert view["status"] == "cancelled" and not view["recommendation"]


def test_cancel_before_the_click_prevents_it(monkeypatch):
    pause, clicked = Pause(), []

    def shop(*_a, **_k):
        pause()
        cancellation.commit()
        clicked.append(True)
        return _result(True, "added")

    sid = _waiting_session()
    monkeypatch.setattr(nodes.shopping, "execute_shopping", shop)
    worker = _in_thread(runner.resume_run, sid, {"approved": True})
    assert pause.reached.wait(20)
    runner.cancel(sid)
    _finish(pause, worker)
    assert not clicked and sessions.session_view(sid)["status"] == "cancelled"


@pytest.mark.parametrize("ok, code, status", [(True, "added", "completed"), (False, "playwright_error", "cancelled")])
def test_cancel_after_the_click_reports_what_really_happened(monkeypatch, ok, code, status):
    pause = Pause()

    def shop(*_a, **_k):
        cancellation.commit()
        pause()
        return _result(ok, code)

    sid = _waiting_session()
    monkeypatch.setattr(nodes.shopping, "execute_shopping", shop)
    worker = _in_thread(runner.resume_run, sid, {"approved": True})
    assert pause.reached.wait(20)
    runner.cancel(sid)
    assert sessions.session_view(sid)["status"] == "executing"  # not claimed as cancelled
    _finish(pause, worker)
    view = sessions.session_view(sid)
    assert view["status"] == status
    assert ok or view["error"] == cancellation.MAYBE_IN_CART


def test_cancel_before_the_worker_starts():
    sid = sessions.create_session(QUERY)
    runner.cancel(sid)
    runner.start_run(sid, QUERY)
    assert sessions.session_view(sid)["status"] == "cancelled"


def test_a_cancelled_run_does_not_disturb_the_next_one():
    sid = sessions.create_session(QUERY)
    with cancellation.run(sid):
        assert cancellation.request(sid) == "cancelled"
        with pytest.raises(cancellation.RunCancelled):
            sessions.update_session(sid, status="running")
        with cancellation.run(sid):
            sessions.update_session(sid, status="running")
    assert sessions.session_view(sid)["status"] == "running"
    assert cancellation.request(sid) is None

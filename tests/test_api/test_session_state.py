"""Session status transitions that must hold across restarts and simultaneous requests (no browser needed)."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from app.database.database import init_db
from app.services import runner, sessions


@pytest.fixture(autouse=True)
def _db():
    init_db()


def _session(status: str) -> str:
    sid = sessions.create_session("laptop under 50k")
    sessions.update_session(sid, status=status)
    return sid


@pytest.mark.parametrize("status", ["started", "running", "executing", "waiting_for_user"])
def test_restart_fails_sessions_whose_worker_is_gone(status):
    sid = _session(status)
    sessions.fail_interrupted()
    view = sessions.session_view(sid)
    assert view["status"] == "failed" and view["error"]


@pytest.mark.parametrize("status", ["waiting_for_approval", "price_changed", "completed", "cancelled"])
def test_restart_keeps_checkpointed_and_finished_sessions(status):
    sid = _session(status)
    sessions.fail_interrupted()
    assert sessions.session_view(sid)["status"] == status


def _claim(sid: str) -> bool:
    return sessions.claim_status(sid, runner.WAITING_STATUSES, status="executing", current_step="shopping")


def test_only_one_simultaneous_approval_wins():
    sid = _session("waiting_for_approval")
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: _claim(sid), range(8)))
    assert results.count(True) == 1
    assert sessions.session_view(sid)["status"] == "executing"


def test_claim_needs_an_expected_status():
    sid = _session("cancelled")
    assert _claim(sid) is False
    assert sessions.session_view(sid)["status"] == "cancelled"

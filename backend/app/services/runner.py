"""Runs the LangGraph workflow for a session (called from FastAPI background tasks / worker threads)."""

from collections.abc import Callable

from langgraph.types import Command

from app.agents.graph import get_graph
from app.services import cancellation, handoff, sessions
from app.utils.logging import get_logger

log = get_logger("runner")

WAITING_STATUSES = ("waiting_for_approval", "price_changed")


def _config(session_id: str) -> dict:
    """LangGraph thread id for the session's current run."""
    run = sessions.get_state_value(session_id, "run", 1)
    return {"configurable": {"thread_id": f"{session_id}:{run}"}, "recursion_limit": 60}


def _run(session_id: str, work: Callable[[], None]) -> None:
    """Execute graph work, recording failures and honouring cancellation."""
    try:
        with cancellation.run(session_id):
            view = sessions.session_view(session_id)
            if view and view["status"] == "cancelled":  # cancelled before this worker got going
                return
            try:
                work()
            except cancellation.RunCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("Agent run failed for %s", session_id)
                message = f"Something went wrong while running the agent: {exc.__class__.__name__}: {exc}"
                sessions.update_session(session_id, status="failed", current_step="failed", error=message)
                sessions.emit_event(session_id, "error", message, "error")
    except cancellation.RunCancelled:  # `cancel` already recorded the status
        log.info("Run stopped by the user for %s", session_id)


def start_run(session_id: str, query: str, requirements: dict | None = None, refinement: str | None = None) -> None:
    """Begin (or restart, for replanning) the workflow. A fresh checkpoint thread is used for each run."""

    def work() -> None:
        run = sessions.get_state_value(session_id, "run", 0) + 1
        sessions.update_session(session_id, status="running", current_step="start", run=run, error=None, near_misses=[])
        graph_input = {
            "session_id": session_id,
            "user_query": query,
            "requirements": requirements or {},
            "refinement": refinement,
        }
        get_graph().invoke(graph_input, _config(session_id))

    _run(session_id, work)


def resume_run(session_id: str, value: dict) -> None:
    """Continue a paused graph with the user's answer."""
    _run(session_id, lambda: get_graph().invoke(Command(resume=value), _config(session_id)))


def _mark_cancelled(session_id: str) -> bool:
    """Move an active session to cancelled. False if it had already finished."""
    return sessions.claim_status(
        session_id,
        ("started", "running", "executing", "waiting_for_user", *WAITING_STATUSES),
        status="cancelled",
        current_step="cancelled",
    )


def cancel(session_id: str) -> None:
    """Cancel a session, whether it is paused or working."""
    if handoff.abort(session_id):  # the agent is waiting for the user; it stops and the graph ends
        return
    # Paused at a human checkpoint: resume the graph with a refusal.
    # Claiming it first keeps a simultaneous approval out.
    if sessions.claim_status(session_id, WAITING_STATUSES, status="running", current_step="cancelling"):
        resume_run(session_id, {"approved": False})
        return

    outcome = cancellation.request(session_id)
    if outcome == "too_late":
        sessions.emit_event(
            session_id,
            "approval",
            "Too late to cancel: Add to Cart was already being pressed. Checking your cart",
            "error",
        )
        return
    marked = _mark_cancelled(session_id)
    if outcome is None and cancellation.request(session_id):  # the run started while we were looking
        marked = _mark_cancelled(session_id) or marked
    if marked:
        warning = cancellation.MAYBE_IN_CART if outcome == "cancelled_after_click" else None
        sessions.update_session(session_id, error=warning)
        sessions.emit_event(session_id, "approval", warning or "Cancelled. Nothing was added to your cart", "error")

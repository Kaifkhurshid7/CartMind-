"""Session endpoints: start, read, approve, continue and cancel."""

import asyncio
import json

from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.schemas.shopping import ApproveRequest, SessionOut, StartRequest, StartResponse, StatusResponse
from app.services import handoff, runner, sessions

router = APIRouter(prefix="/api/shopping", tags=["shopping"])


def _view(session_id: str) -> dict:
    """The session as the UI sees it, or 404."""
    view = sessions.session_view(session_id)
    if view is None:
        raise HTTPException(404, "Session not found")
    return view


@router.post("/start", response_model=StartResponse)
def start(req: StartRequest, background: BackgroundTasks):
    """Create a session and run the agent in the background."""
    session_id = sessions.create_session(req.query.strip())
    sessions.append_message(session_id, "user", req.query.strip())
    background.add_task(runner.start_run, session_id, req.query.strip())
    return StartResponse(session_id=session_id, status="started")


@router.get("/sessions")
def history():
    """Recent sessions, newest first."""
    return sessions.list_sessions()


@router.get("/{session_id}", response_model=SessionOut)
def get_session(session_id: str):
    """Everything about one session."""
    return _view(session_id)


@router.get("/{session_id}/status", response_model=StatusResponse)
def status(session_id: str):
    """Status and current step only."""
    v = _view(session_id)
    return StatusResponse(session_id=session_id, status=v["status"], current_step=v["current_step"], error=v["error"])


@router.get("/{session_id}/recommendations")
def recommendations(session_id: str):
    """The recommendation, alternatives and comparison."""
    v = _view(session_id)
    rec = v["recommendation"]
    return {
        "status": v["status"],
        "requirements": v["requirements"],
        "recommendation": rec,
        "alternatives": rec.get("alternatives", []) if rec else [],
        "products": v["shortlisted_products"],
        "comparison": v["comparison"],
        "near_misses": v.get("near_misses", []),
    }


@router.get("/{session_id}/events")
async def events(session_id: str):
    """Server-Sent Events: replays the agent activity log, then streams new events and status changes."""
    _view(session_id)

    async def stream():
        last_id, last_status = 0, None
        idle = 0
        while True:
            new = await run_in_threadpool(sessions.list_events, session_id, last_id)
            for e in new:
                last_id = e["id"]
                yield f"event: activity\ndata: {json.dumps(e)}\n\n"
            view = await run_in_threadpool(sessions.session_view, session_id)
            snapshot = (view["status"], view["current_step"]) if view else None
            if snapshot != last_status:
                last_status = snapshot
                if view:
                    data = {"status": view["status"], "current_step": view["current_step"]}
                    yield f"event: status\ndata: {json.dumps(data)}\n\n"
            idle = 0 if new else idle + 1
            if idle and idle % 30 == 0:
                yield ": keepalive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@router.post("/{session_id}/approve")
def approve(session_id: str, req: ApproveRequest, background: BackgroundTasks):
    """Answer a pending approval or price change."""
    v = _view(session_id)
    if v["status"] not in runner.WAITING_STATUSES:
        raise HTTPException(409, f"Nothing is waiting for approval (status: {v['status']})")
    if not req.approved:
        background.add_task(runner.cancel, session_id)
        return {"session_id": session_id, "status": "cancelling"}
    # Check and flip the status in one statement so two simultaneous approvals can't both resume the graph.
    if not sessions.claim_status(session_id, runner.WAITING_STATUSES, status="executing", current_step="shopping"):
        raise HTTPException(409, "This approval has already been handled.")
    background.add_task(
        runner.resume_run,
        session_id,
        {"approved": True, "product_id": req.product_id, "accept_price_change": req.accept_price_change},
    )
    return {"session_id": session_id, "status": "executing"}


@router.post("/{session_id}/execute")
def execute(session_id: str, background: BackgroundTasks):
    """Start Playwright execution for the current recommendation (same gate as /approve)."""
    v = _view(session_id)
    if v["status"] != "waiting_for_approval":
        raise HTTPException(409, f"Cannot execute from status: {v['status']}. Approval is required first.")
    return approve(session_id, ApproveRequest(approved=True), background)


@router.post("/{session_id}/continue")
def continue_after_user_action(session_id: str):
    """The user finished the manual step (signing in, solving a robot check) in the browser window."""
    _view(session_id)
    if not handoff.resume(session_id):
        raise HTTPException(409, "The agent is not waiting for you.")
    return {"session_id": session_id, "status": "running"}


@router.post("/{session_id}/cancel")
def cancel(session_id: str, background: BackgroundTasks):
    """Stop a session at any stage."""
    v = _view(session_id)
    if v["status"] in sessions.TERMINAL_STATUSES:
        return {"session_id": session_id, "status": v["status"]}
    background.add_task(runner.cancel, session_id)
    return {"session_id": session_id, "status": "cancelling"}

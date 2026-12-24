"""Persistence helpers shared by the API and the agent nodes (sessions, products, events)."""

from datetime import datetime
from typing import Any

from sqlalchemy import select, update

from app.database.database import SessionLocal
from app.database.models import AgentEvent, Product, ShoppingSession
from app.services.cancellation import guarded
from app.utils.helpers import new_session_id

# Statuses that mean the agent is not going to do anything further without the user.
TERMINAL_STATUSES = {"completed", "cancelled", "failed", "no_results", "needs_clarification"}


def create_session(query: str) -> str:
    """Insert a new session and return its id."""
    session_id = new_session_id()
    with SessionLocal() as db:
        db.add(ShoppingSession(id=session_id, user_query=query, state={"run": 0, "messages": []}))
        db.commit()
    return session_id


def fail_interrupted() -> int:
    """Mark runs that were in flight when the server stopped as failed (their worker thread no longer exists).

    `waiting_for_user` counts as in flight: a hand-off blocks a worker thread, so nothing is left to continue.
    Approval pauses are different; they live in the graph checkpoint and can still be answered.
    """
    in_flight = ("started", "running", "executing", "waiting_for_user")
    count = 0
    with SessionLocal() as db:
        for row in db.scalars(select(ShoppingSession).where(ShoppingSession.status.in_(in_flight))).all():
            row.status = "failed"
            row.current_step = "interrupted"
            row.state = {
                **(row.state or {}),
                "error": "The server restarted while this search was running. Please start it again.",
            }
            count += 1
        db.commit()
    return count


def session_exists(session_id: str) -> bool:
    """Whether the id is known."""
    with SessionLocal() as db:
        return db.get(ShoppingSession, session_id) is not None


@guarded
def update_session(
    session_id: str,
    *,
    status: str | None = None,
    current_step: str | None = None,
    requirements: dict | None = None,
    **state_fields: Any,
) -> None:
    """Change columns and merge `state_fields` into the state blob."""
    with SessionLocal() as db:
        row = db.get(ShoppingSession, session_id)
        if row is None:
            return
        if status is not None:
            row.status = status
        if current_step is not None:
            row.current_step = current_step
        if requirements is not None:
            row.requirements = requirements
        if state_fields:
            row.state = {**(row.state or {}), **state_fields}
        db.commit()


def claim_status(session_id: str, expected: tuple[str, ...], *, status: str, current_step: str) -> bool:
    """Atomically move a session out of one of the `expected` statuses. False if another request got there first."""
    with SessionLocal() as db:
        result = db.execute(
            update(ShoppingSession)
            .where(ShoppingSession.id == session_id, ShoppingSession.status.in_(expected))
            .values(status=status, current_step=current_step)
        )
        db.commit()
        return result.rowcount == 1


def get_state_value(session_id: str, key: str, default: Any = None) -> Any:
    """One entry from the state blob."""
    with SessionLocal() as db:
        row = db.get(ShoppingSession, session_id)
        return (row.state or {}).get(key, default) if row else default


@guarded
def append_message(session_id: str, role: str, content: str, meta: dict | None = None) -> None:
    """Add a chat message."""
    with SessionLocal() as db:
        row = db.get(ShoppingSession, session_id)
        if row is None:
            return
        messages = list((row.state or {}).get("messages", []))
        message = {"role": role, "content": content, "timestamp": datetime.utcnow().isoformat() + "Z"}
        if meta:
            message["meta"] = meta
        messages.append(message)
        row.state = {**(row.state or {}), "messages": messages}
        db.commit()


@guarded
def emit_event(session_id: str, step: str, message: str, status: str = "done") -> None:
    """Add an activity log entry."""
    with SessionLocal() as db:
        db.add(AgentEvent(session_id=session_id, step=step, message=message, status=status))
        db.commit()


def list_events(session_id: str, after_id: int = 0) -> list[dict]:
    """Activity entries newer than `after_id`."""
    with SessionLocal() as db:
        rows = db.scalars(
            select(AgentEvent)
            .where(AgentEvent.session_id == session_id, AgentEvent.id > after_id)
            .order_by(AgentEvent.id)
        ).all()
        return [
            {
                "id": r.id,
                "session_id": r.session_id,
                "step": r.step,
                "message": r.message,
                "status": r.status,
                "timestamp": r.timestamp.isoformat(),
            }
            for r in rows
        ]


@guarded
def save_products(session_id: str, products: list[dict], shortlisted_ids: set[str] | None = None) -> None:
    """Store the candidates found."""
    shortlisted_ids = shortlisted_ids or set()
    with SessionLocal() as db:
        for p in products:
            db.add(
                Product(
                    id=p["id"],
                    session_id=session_id,
                    name=p["name"],
                    price=p["price"],
                    url=p.get("url", ""),
                    specifications=p.get("specs", {}),
                    rating=p.get("rating", 0.0),
                    review_count=p.get("review_count", 0),
                    source=p.get("source", ""),
                    shortlisted=1 if p["id"] in shortlisted_ids else 0,
                )
            )
        db.commit()


@guarded
def clear_products(session_id: str) -> None:
    """Delete the session's stored candidates."""
    with SessionLocal() as db:
        for row in db.scalars(select(Product).where(Product.session_id == session_id)).all():
            db.delete(row)
        db.commit()


def session_view(session_id: str) -> dict | None:
    """The session as returned by the API, or None."""
    with SessionLocal() as db:
        row = db.get(ShoppingSession, session_id)
        if row is None:
            return None
        s = row.state or {}
        return {
            "id": row.id,
            "query": row.user_query,
            "status": row.status,
            "current_step": row.current_step,
            "requirements": row.requirements or {},
            "search_count": s.get("search_count", 0),
            "shortlisted_products": s.get("shortlisted_products", []),
            "comparison": s.get("comparison", {}),
            "review_analysis": s.get("review_analysis", {}),
            "recommendation": s.get("recommendation", {}),
            "cart_state": s.get("cart_state", {}),
            "browser_state": s.get("browser_state", {}),
            "near_misses": s.get("near_misses", []),
            "price_change": s.get("price_change") if row.status == "price_changed" else None,
            "user_prompt": s.get("user_prompt") if row.status == "waiting_for_user" else None,
            "messages": s.get("messages", []),
            "error": s.get("error"),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }


def list_sessions(limit: int = 50) -> list[dict]:
    """Summaries for the history page."""
    with SessionLocal() as db:
        rows = db.scalars(select(ShoppingSession).order_by(ShoppingSession.created_at.desc()).limit(limit)).all()
        out = []
        for r in rows:
            rec = (r.state or {}).get("recommendation", {}) or {}
            product = rec.get("product") or {}
            out.append(
                {
                    "id": r.id,
                    "query": r.user_query,
                    "status": r.status,
                    "current_step": r.current_step,
                    "product_name": product.get("name"),
                    "price": product.get("price"),
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
            )
        return out

"""Agent event schema."""

from pydantic import BaseModel


class AgentEventOut(BaseModel):
    """One activity log entry."""

    id: int
    session_id: str
    step: str
    message: str
    status: str
    timestamp: str

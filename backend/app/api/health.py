"""Health endpoint."""

from fastapi import APIRouter

from app.config import get_settings
from app.llm.gemini import get_llm

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
def health():
    """Readiness, mode and LLM status for the UI."""
    llm = get_llm()
    settings = get_settings()
    return {
        "status": "ok",
        "llm_configured": llm.available,
        "gemini_keys": len(llm.keys),
        "llm_model": settings.gemini_model if llm.keys.available else ("groq" if settings.groq_api_key else None),
        "shopping_mode": settings.shopping_mode,
        "agent_ready": settings.shopping_mode == "agent" and llm.available and llm.last_error is None,
        "llm_error": llm.last_error,
        "llm_slots": llm.slot_status() if llm.available else [],
        "site": {"agent": "Web: Google, Amazon, Flipkart", "live": "Amazon.in"}.get(
            settings.shopping_mode, "Demo store"
        ),
    }

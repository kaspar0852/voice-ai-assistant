import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

KnowledgePrefetch = Callable[[str], Awaitable[str | None]]

_SCHEDULING_RE = re.compile(
    r"\b(book|booking|schedule|scheduling|appointment|appointments|available|availability|open|slot|slots|"
    r"reschedule|cancel|tomorrow|today|monday|tuesday|wednesday|thursday|friday|saturday)\b"
    r"|\b\d{1,2}(:\d{2})?\s*(am|pm|a\.m\.|p\.m\.)",
    re.IGNORECASE,
)
_CLINIC_FACT_RE = re.compile(
    r"\b(price|prices|cost|costs|how much|fee|fees|insurance|insured|cover|covered|coverage|accept|accepted|"
    r"parking|park|address|where|located|location|policy|policies|aftercare|prerequisite|prerequisites|"
    r"involve|involves|exam|payment|pay|hours|wheelchair|late)\b",
    re.IGNORECASE,
)


def should_prefetch(message: str) -> bool:
    """False only for clearly scheduling-only messages; a wrong skip just falls back to the lookup tool."""
    return not (_SCHEDULING_RE.search(message) and not _CLINIC_FACT_RE.search(message))


def build_knowledge_prefetch(
    knowledge_service: Any,
    timeout_seconds: float = 1.5,
    top_k: int = 3,
) -> KnowledgePrefetch:
    """Return a callable that fetches wrapped clinic excerpts for a patient message.

    It returns None when nothing relevant is found or the knowledge base is not
    indexed yet, and raises on timeout or retrieval failure so callers can record it.
    """

    async def prefetch(message: str) -> str | None:
        if not knowledge_service.is_indexed:
            return None
        result = await asyncio.wait_for(
            knowledge_service.search(query=message, top_k=top_k),
            timeout=timeout_seconds,
        )
        if not result.get("found"):
            return None
        excerpts = [item["content"] for item in result["results"]]
        return "\n".join(excerpts) if excerpts else None

    return prefetch

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.services import call_log
from app.services.tenant_context import get_current_tenant_id

logger = logging.getLogger("front_desk.claims")

LEDGER_LIMIT = 2000
EVIDENCE_FOR_CLAIM = {
    "booked": {"booked", "rescheduled"},
    "cancelled": {"cancelled", "rescheduled"},
    "moved": {"rescheduled"},
}
_VISIT = r"(?:appointment|booking|reservation|visit|cleaning|checkup|whitening|filling)"
_DONE = r"(?:(?:now|all|officially|successfully|already)\s+){0,2}"
_HAS_BEEN = rf"(?:is|'s|has been|was)\s+{_DONE}"
_I_HAVE = rf"\b(?:i|we)(?:'ve| have)?\s+{_DONE}(?:(?:just|gone ahead and)\s+)?"
CLAIM_PATTERNS = {
    "booked": re.compile(
        rf"\byou(?:'re| are)\s+{_DONE}(?:set|booked|confirmed|scheduled|reserved)\b"
        rf"|{_I_HAVE}(?:booked|scheduled|reserved|confirmed)\b"
        rf"|\b(?:your|the)\b[^,]{{0,60}}?\b{_VISIT}\b[^,]{{0,60}}?\b{_HAS_BEEN}(?:booked|confirmed|scheduled|reserved|set)\b"
        r"|\b(?:booked you|got you (?:down|booked|scheduled|in for)|consider it (?:booked|done))\b"
        rf"|\b{_VISIT} (?:booked|confirmed)\b",
        re.IGNORECASE,
    ),
    "cancelled": re.compile(
        rf"{_I_HAVE}cancell?ed\b"
        rf"|\b(?:your|the|that)\b[^,]{{0,60}}?\b{_HAS_BEEN}cancell?ed\b"
        r"|\b(?:that's|it's)\s+(?:now\s+)?cancell?ed\b",
        re.IGNORECASE,
    ),
    "moved": re.compile(
        rf"{_I_HAVE}(?:moved|rescheduled)\b"
        rf"|\b(?:your|the|that)\b[^,]{{0,60}}?\b{_HAS_BEEN}(?:moved|rescheduled)\b"
        rf"|\byou(?:'re| are)\s+{_DONE}(?:moved|rescheduled)\b",
        re.IGNORECASE,
    ),
}
_NOT_DONE_YET = re.compile(
    r"\b(?:not|no|nothing|never|if|once|when|until|before|after|unless|whether|would|could|should|shall|can|may|might|"
    r"will|want|like|need|going to|to get|to confirm|check)\b|n't\b|'ll\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(r"[.!?;:\n]+|,\s+(?:and|but|so)\s+|\s+(?:but|so that)\s+")
_WORD_END = re.compile(r"[\s.!?,;:]")

_ledger: dict[tuple[str, str], set[str]] = {}


def record_result(result: dict[str, Any]) -> None:
    conversation_id = call_log.current_conversation_id()
    done = {name for name in ("booked", "cancelled", "rescheduled") if result.get(name)}
    if conversation_id is None or not done:
        return
    key = (get_current_tenant_id(), conversation_id)
    if key not in _ledger and len(_ledger) >= LEDGER_LIMIT:
        _ledger.pop(next(iter(_ledger)))
    _ledger.setdefault(key, set()).update(done)


def claims_in(text: str) -> set[str]:
    found: set[str] = set()
    for clause in _CLAUSE_BREAK.split(text.replace("’", "'")):
        for kind, pattern in CLAIM_PATTERNS.items():
            match = pattern.search(clause)
            if match and not _NOT_DONE_YET.search(clause[: match.end()]):
                found.add(kind)
    return found


async def unverified_claims(text: str, conversation_id: str, tenant_id: str | None = None) -> set[str]:
    claims = claims_in(text)
    if not claims:
        return set()
    tenant = tenant_id or get_current_tenant_id()
    done = set(_ledger.get((tenant, conversation_id), set()))
    done |= await call_log.recorded_outcomes(tenant, conversation_id)
    unverified = {kind for kind in claims if not done & EVIDENCE_FOR_CLAIM[kind]}
    if unverified:
        logger.warning(json.dumps({"event": "unverified_claim", "claims": sorted(unverified)}))
    return unverified


def complete_words(text: str) -> str:
    ends = [match.end() for match in _WORD_END.finditer(text)]
    return text[: ends[-1]] if ends else ""

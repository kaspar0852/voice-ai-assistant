from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import re
from types import SimpleNamespace
from typing import Any

from app.agents.agent import approved_action_reply, classify_confirmation_reply
from app.services.conversation_store import PendingAction
from app.services import call_log, claim_guard
from app.services.tenant_context import tenant_scope
from app.tools.registry import execute_validated_tool


DECLINING_FIRST_WORDS = frozenset({"no", "nope", "stop", "cancel"})


@dataclass(frozen=True)
class GateOutcome:
    kind: str
    note_for_voice: str
    tool_name: str | None = None


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class ActionGate:
    """Server-side confirmation gate: a staged write runs only after the caller's own words or the Confirm button approve it."""

    def __init__(self, agent: Any, conversation_id: str, tenant_id: str) -> None:
        self._agent = agent
        self._store = agent.store
        self._conversation_id = conversation_id
        self._tenant_id = tenant_id
        self._lock = asyncio.Lock()
        self._completed: dict[str, str] = {}

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def conversation_id(self) -> str:
        return self._conversation_id

    async def pending(self) -> PendingAction | None:
        with tenant_scope(self._tenant_id):
            return await _resolve(self._store.get_pending_action(self._conversation_id))

    async def pending_public(self) -> dict[str, Any] | None:
        action = await self.pending()
        return action.to_public_dict() if action else None

    async def run_backend_call(self, name: str, arguments: str) -> tuple[str, bool]:
        call = SimpleNamespace(name=name, arguments=arguments)
        call_log.bind(self._conversation_id, "live")
        with tenant_scope(self._tenant_id):
            outputs, executed, _ = await self._agent.run_tool_calls(self._conversation_id, [call])
        output = outputs[0]
        key = self._fingerprint(name, arguments)
        if key in self._completed:
            return self._completed[key], False
        return output, executed > 0

    @staticmethod
    def _fingerprint(name: str, arguments: str) -> str:
        try:
            canonical = json.dumps(json.loads(arguments), sort_keys=True)
        except (TypeError, ValueError):
            canonical = arguments
        return f"{name}:{canonical}"

    async def resolve(self, approved: bool) -> GateOutcome | None:
        async with self._lock:
            call_log.bind(self._conversation_id, "live")
            with tenant_scope(self._tenant_id):
                pending = await _resolve(self._store.get_pending_action(self._conversation_id))
                if pending is None:
                    return None
                await _resolve(self._store.set_pending_action(self._conversation_id, None))
                if not approved:
                    return GateOutcome(
                        "declined",
                        "The caller declined. Nothing was changed. Acknowledge briefly and ask what else you can help with.",
                        pending.tool_name,
                    )
                output = await execute_validated_tool(pending.tool_name, pending.arguments)
            self._completed[self._fingerprint(pending.tool_name, json.dumps(pending.arguments))] = output
            reply = approved_action_reply(pending.tool_name, output)
            return GateOutcome(
                "executed",
                f"The system verified the caller's approval and finished the request. Tell the caller this now, in your own warm words, keeping every detail: {reply}",
                pending.tool_name,
            )

    async def check_spoken(self, spoken: str) -> GateOutcome | None:
        if not await claim_guard.unverified_claims(spoken, self._conversation_id, self._tenant_id):
            return None
        return GateOutcome(
            "false_claim",
            "Correction: you just told the caller something was booked, cancelled or moved, but the system has not done it. "
            "Tell the caller now that nothing has changed yet, then ask if they want you to go ahead.",
        )

    async def hear_caller(self, utterance: str) -> GateOutcome | None:
        if await self.pending() is None:
            return None
        words = re.sub(r"[^a-z' ]+", " ", utterance.lower()).split()
        verdict = classify_confirmation_reply(" ".join(words))
        if verdict != "approve" and words and words[0] in DECLINING_FIRST_WORDS:
            verdict = "reject"
        if verdict == "approve":
            return await self.resolve(True)
        if verdict == "reject":
            return await self.resolve(False)
        async with self._lock:
            with tenant_scope(self._tenant_id):
                await _resolve(self._store.set_pending_action(self._conversation_id, None))
        return GateOutcome(
            "unclear",
            "The caller's reply was not a clear yes or no, so nothing was changed. Ask what they would like to do.",
        )

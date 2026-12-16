import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator
from uuid import uuid4

from app.services.tenant_context import get_current_tenant_id


@dataclass(frozen=True)
class PendingAction:
    """A validated state-mutating tool call awaiting explicit user approval."""

    action_id: str
    tool_name: str
    arguments: dict[str, Any]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
        }


class ConversationStore:
    """In-memory conversation history and workflow state with per-tenant & per-CID locking."""

    def __init__(self) -> None:
        self._histories: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._pending_actions: dict[tuple[str, str], PendingAction | None] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    @staticmethod
    def _key(conversation_id: str, tenant_id: str | None = None) -> tuple[str, str]:
        return (tenant_id or get_current_tenant_id(), conversation_id)

    def ensure_conversation(
        self,
        conversation_id: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """Return an existing conversation ID or allocate a new one."""
        cid = conversation_id or str(uuid4())
        key = self._key(cid, tenant_id)
        if key not in self._histories:
            self._histories[key] = []
        if key not in self._pending_actions:
            self._pending_actions[key] = None
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return cid

    @asynccontextmanager
    async def lock(
        self,
        conversation_id: str,
        tenant_id: str | None = None,
    ) -> AsyncIterator[None]:
        """Serialize concurrent turns for the same tenant and conversation."""
        cid = self.ensure_conversation(conversation_id, tenant_id=tenant_id)
        key = self._key(cid, tenant_id)
        async with self._locks[key]:
            yield

    def get_history(
        self,
        conversation_id: str,
        tenant_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return a shallow copy of the conversation's input items."""
        return list(self._histories.get(self._key(conversation_id, tenant_id), []))

    def set_history(
        self,
        conversation_id: str,
        items: list[dict[str, Any]],
        tenant_id: str | None = None,
    ) -> None:
        """Replace the stored history for a conversation."""
        self.ensure_conversation(conversation_id, tenant_id=tenant_id)
        self._histories[self._key(conversation_id, tenant_id)] = list(items)

    def get_pending_action(
        self,
        conversation_id: str,
        tenant_id: str | None = None,
    ) -> PendingAction | None:
        """Return the staged PendingAction awaiting confirmation, if any."""
        return self._pending_actions.get(self._key(conversation_id, tenant_id))

    def set_pending_action(
        self,
        conversation_id: str,
        action: PendingAction | None,
        tenant_id: str | None = None,
    ) -> None:
        """Stage or clear the PendingAction for a conversation."""
        self.ensure_conversation(conversation_id, tenant_id=tenant_id)
        self._pending_actions[self._key(conversation_id, tenant_id)] = action

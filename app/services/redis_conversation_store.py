from contextlib import asynccontextmanager
import json
from typing import Any, AsyncIterator
from uuid import uuid4

from app.services.conversation_store import PendingAction
from app.services.tenant_context import get_current_tenant_id


class RedisConversationStore:
    """Redis-backed conversation history, PendingAction TTL, and distributed lock."""

    def __init__(
        self,
        redis_client: Any,
        history_ttl_seconds: int = 86_400,
        pending_ttl_seconds: int = 300,
        lock_ttl_seconds: int = 30,
    ) -> None:
        self._redis = redis_client
        self._history_ttl = history_ttl_seconds
        self._pending_ttl = pending_ttl_seconds
        self._lock_ttl = lock_ttl_seconds

    @staticmethod
    def ensure_conversation(
        conversation_id: str | None = None,
        tenant_id: str | None = None,
    ) -> str:
        """Return an existing conversation ID or allocate a new one."""
        return conversation_id or str(uuid4())

    @staticmethod
    def _prefix(conversation_id: str, tenant_id: str | None = None) -> str:
        tid = tenant_id or get_current_tenant_id()
        return f"afd:{tid}:conv:{conversation_id}"

    async def get_history(
        self, conversation_id: str, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        raw = await self._redis.get(f"{self._prefix(conversation_id, tenant_id)}:history")
        if not raw:
            return []
        return list(json.loads(raw))

    async def set_history(
        self,
        conversation_id: str,
        items: list[dict[str, Any]],
        tenant_id: str | None = None,
    ) -> None:
        key = f"{self._prefix(conversation_id, tenant_id)}:history"
        await self._redis.set(key, json.dumps(items), ex=self._history_ttl)

    async def get_pending_action(
        self, conversation_id: str, tenant_id: str | None = None
    ) -> PendingAction | None:
        raw = await self._redis.get(f"{self._prefix(conversation_id, tenant_id)}:pending")
        if not raw:
            return None
        data = json.loads(raw)
        return PendingAction(
            action_id=data["action_id"],
            tool_name=data["tool_name"],
            arguments=data["arguments"],
        )

    async def set_pending_action(
        self,
        conversation_id: str,
        action: PendingAction | None,
        tenant_id: str | None = None,
    ) -> None:
        key = f"{self._prefix(conversation_id, tenant_id)}:pending"
        if action is None:
            await self._redis.delete(key)
            return
        payload = json.dumps(action.to_public_dict())
        await self._redis.set(key, payload, ex=self._pending_ttl)

    @asynccontextmanager
    async def lock(
        self, conversation_id: str, tenant_id: str | None = None
    ) -> AsyncIterator[None]:
        key = f"{self._prefix(conversation_id, tenant_id)}:lock"
        token = uuid4().hex
        acquired = await self._redis.set(key, token, nx=True, ex=self._lock_ttl)
        if not acquired:
            raise RuntimeError(f"Conversation lock busy for {conversation_id}")
        try:
            yield
        finally:
            current = await self._redis.get(key)
            if current == token or (isinstance(current, bytes) and current.decode() == token):
                await self._redis.delete(key)

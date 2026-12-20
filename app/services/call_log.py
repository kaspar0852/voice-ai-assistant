from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.tenant_context import get_current_tenant_id

logger = logging.getLogger("front_desk.calls")

MAX_TEXT_CHARS = 2000
MEMORY_CONVERSATION_LIMIT = 500
OUTCOME_ORDER = ("booked", "rescheduled", "cancelled", "callback")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS conversations (
        tenant_id TEXT NOT NULL,
        id TEXT NOT NULL,
        channel TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        turns INT NOT NULL DEFAULT 0,
        outcomes TEXT[] NOT NULL DEFAULT '{}',
        PRIMARY KEY (tenant_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS conversation_messages (
        id BIGSERIAL PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        role TEXT NOT NULL,
        text TEXT NOT NULL,
        at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_conversations_recent ON conversations (tenant_id, last_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_conversation ON conversation_messages (tenant_id, conversation_id, id)",
)

_scope: ContextVar[tuple[str, str] | None] = ContextVar("call_log_scope", default=None)


def bind(conversation_id: str, channel: str) -> None:
    _scope.set((conversation_id, channel))


TEST_CONVERSATION_PREFIX = "test-"


def is_test_conversation(conversation_id: str | None) -> bool:
    return bool(conversation_id) and conversation_id.startswith(TEST_CONVERSATION_PREFIX)


def current_conversation_id() -> str | None:
    scope = _scope.get()
    return scope[0] if scope else None


async def recorded_outcomes(tenant_id: str, conversation_id: str) -> set[str]:
    try:
        row = await call_log.get(tenant_id, conversation_id)
    except Exception as exc:
        logger.warning(json.dumps({"event": "call_log_failed", "error": type(exc).__name__}))
        return set()
    return set(row["outcomes"]) if row else set()


def outcome_for(tool: str, result: dict[str, Any]) -> str | None:
    if tool == "book_appointment" and result.get("booked") and not result.get("idempotent_replay"):
        return "booked"
    if tool == "reschedule_appointment" and result.get("rescheduled"):
        return "rescheduled"
    if tool == "cancel_appointment" and result.get("cancelled") and not result.get("idempotent_replay"):
        return "cancelled"
    if tool == "request_callback" and result.get("saved") and not result.get("already_requested"):
        return "callback"
    return None


def _clip(text: str) -> str:
    return " ".join(text.split())[:MAX_TEXT_CHARS]


def _public(row: dict[str, Any]) -> dict[str, Any]:
    started, last = row["started_at"], row["last_at"]
    return {
        "id": row["id"], "channel": row["channel"], "turns": row["turns"], "outcomes": list(row["outcomes"]),
        "started_at": started.isoformat(), "last_at": last.isoformat(),
        "duration_seconds": max(0, int((last - started).total_seconds())),
    }


class MemoryCallLog:
    def __init__(self, store_text: bool = True) -> None:
        self.store_text = store_text
        self._conversations: dict[tuple[str, str], dict[str, Any]] = {}
        self._messages: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def _touch(self, tenant_id: str, conversation_id: str, channel: str) -> dict[str, Any]:
        key = (tenant_id, conversation_id)
        now = datetime.now(timezone.utc)
        row = self._conversations.get(key)
        if row is None:
            if len(self._conversations) >= MEMORY_CONVERSATION_LIMIT:
                oldest = min(self._conversations, key=lambda k: self._conversations[k]["last_at"])
                self._conversations.pop(oldest)
                self._messages.pop(oldest, None)
            row = {"id": conversation_id, "channel": channel, "started_at": now, "last_at": now, "turns": 0, "outcomes": []}
            self._conversations[key] = row
        row["last_at"] = now
        return row

    async def add_message(self, tenant_id: str, conversation_id: str, channel: str, role: str, text: str) -> None:
        row = self._touch(tenant_id, conversation_id, channel)
        if role == "user":
            row["turns"] += 1
        if self.store_text and text:
            self._messages.setdefault((tenant_id, conversation_id), []).append(
                {"role": role, "text": _clip(text), "at": datetime.now(timezone.utc).isoformat()}
            )

    async def add_outcome(self, tenant_id: str, conversation_id: str, channel: str, outcome: str) -> None:
        row = self._touch(tenant_id, conversation_id, channel)
        if outcome not in row["outcomes"]:
            row["outcomes"].append(outcome)

    async def list(self, tenant_id: str, limit: int = 50, offset: int = 0, outcome: str | None = None,
                   channel: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        rows = [r for (t, _), r in self._conversations.items() if t == tenant_id]
        if outcome == "none":
            rows = [r for r in rows if not r["outcomes"]]
        elif outcome:
            rows = [r for r in rows if outcome in r["outcomes"]]
        if channel:
            rows = [r for r in rows if r["channel"] == channel]
        if query:
            needle = query.lower()
            rows = [r for r in rows if any(needle in m["text"].lower() for m in self._messages.get((tenant_id, r["id"]), []))]
        rows.sort(key=lambda r: r["last_at"], reverse=True)
        return [_public(r) for r in rows[offset: offset + limit]]

    async def get(self, tenant_id: str, conversation_id: str) -> dict[str, Any] | None:
        row = self._conversations.get((tenant_id, conversation_id))
        if row is None:
            return None
        return {**_public(row), "messages": list(self._messages.get((tenant_id, conversation_id), []))}

    async def delete(self, tenant_id: str, conversation_id: str) -> bool:
        self._messages.pop((tenant_id, conversation_id), None)
        return self._conversations.pop((tenant_id, conversation_id), None) is not None

    async def purge(self, older_than_days: int) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)
        stale = [k for k, r in self._conversations.items() if r["last_at"] < cutoff]
        for key in stale:
            self._conversations.pop(key)
            self._messages.pop(key, None)
        return len(stale)

    async def stats(self, tenant_id: str, days: int) -> dict[str, Any]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        rows = [r for (t, _), r in self._conversations.items() if t == tenant_id and r["last_at"] >= cutoff]
        return _summarize(rows)


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    outcomes = {name: sum(1 for r in rows if name in r["outcomes"]) for name in OUTCOME_ORDER}
    durations = [max(0, (r["last_at"] - r["started_at"]).total_seconds()) for r in rows]
    channels: dict[str, int] = {}
    for row in rows:
        channels[row["channel"]] = channels.get(row["channel"], 0) + 1
    return {
        "conversations": len(rows), "channels": channels, "outcomes": outcomes,
        "no_action": sum(1 for r in rows if not r["outcomes"]),
        "average_seconds": round(sum(durations) / len(durations)) if durations else 0,
    }


class PostgresCallLog:
    def __init__(self, pool: Any, store_text: bool = True) -> None:
        self._pool = pool
        self.store_text = store_text

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as conn:
            for statement in SCHEMA:
                await conn.execute(statement)

    async def _touch(self, conn: Any, tenant_id: str, conversation_id: str, channel: str, turn: int) -> None:
        await conn.execute(
            "INSERT INTO conversations (tenant_id, id, channel, turns) VALUES ($1,$2,$3,$4)"
            " ON CONFLICT (tenant_id, id) DO UPDATE SET last_at = NOW(), turns = conversations.turns + $4",
            tenant_id, conversation_id, channel, turn,
        )

    async def add_message(self, tenant_id: str, conversation_id: str, channel: str, role: str, text: str) -> None:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await self._touch(conn, tenant_id, conversation_id, channel, 1 if role == "user" else 0)
                if self.store_text and text:
                    await conn.execute(
                        "INSERT INTO conversation_messages (tenant_id, conversation_id, role, text) VALUES ($1,$2,$3,$4)",
                        tenant_id, conversation_id, role, _clip(text),
                    )

    async def add_outcome(self, tenant_id: str, conversation_id: str, channel: str, outcome: str) -> None:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await self._touch(conn, tenant_id, conversation_id, channel, 0)
                await conn.execute(
                    "UPDATE conversations SET outcomes = CASE WHEN $3 = ANY(outcomes) THEN outcomes ELSE array_append(outcomes, $3) END"
                    " WHERE tenant_id=$1 AND id=$2", tenant_id, conversation_id, outcome,
                )

    async def list(self, tenant_id: str, limit: int = 50, offset: int = 0, outcome: str | None = None,
                   channel: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        clauses, args = ["c.tenant_id = $1"], [tenant_id]
        if outcome == "none":
            clauses.append("cardinality(c.outcomes) = 0")
        elif outcome:
            args.append(outcome)
            clauses.append(f"${len(args)} = ANY(c.outcomes)")
        if channel:
            args.append(channel)
            clauses.append(f"c.channel = ${len(args)}")
        if query:
            args.append(f"%{query.lower()}%")
            clauses.append(f"EXISTS (SELECT 1 FROM conversation_messages m WHERE m.tenant_id = c.tenant_id AND m.conversation_id = c.id AND lower(m.text) LIKE ${len(args)})")
        args.extend([limit, offset])
        sql = (f"SELECT c.* FROM conversations c WHERE {' AND '.join(clauses)} "
               f"ORDER BY c.last_at DESC LIMIT ${len(args) - 1} OFFSET ${len(args)}")
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [_public(dict(r)) for r in rows]

    async def get(self, tenant_id: str, conversation_id: str) -> dict[str, Any] | None:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM conversations WHERE tenant_id=$1 AND id=$2", tenant_id, conversation_id)
            if row is None:
                return None
            messages = await conn.fetch(
                "SELECT role, text, at FROM conversation_messages WHERE tenant_id=$1 AND conversation_id=$2 ORDER BY id",
                tenant_id, conversation_id,
            )
        return {**_public(dict(row)), "messages": [{"role": m["role"], "text": m["text"], "at": m["at"].isoformat()} for m in messages]}

    async def delete(self, tenant_id: str, conversation_id: str) -> bool:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM conversation_messages WHERE tenant_id=$1 AND conversation_id=$2", tenant_id, conversation_id)
                result = await conn.execute("DELETE FROM conversations WHERE tenant_id=$1 AND id=$2", tenant_id, conversation_id)
        return result.endswith(" 1")

    async def purge(self, older_than_days: int) -> int:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM conversation_messages WHERE (tenant_id, conversation_id) IN"
                    " (SELECT tenant_id, id FROM conversations WHERE last_at < NOW() - make_interval(days => $1))", older_than_days,
                )
                result = await conn.execute("DELETE FROM conversations WHERE last_at < NOW() - make_interval(days => $1)", older_than_days)
        return int(result.split()[-1])

    async def stats(self, tenant_id: str, days: int) -> dict[str, Any]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM conversations WHERE tenant_id=$1 AND last_at >= NOW() - make_interval(days => $2)", tenant_id, days
            )
        return _summarize([dict(r) for r in rows])


call_log: Any = MemoryCallLog()


def configure_call_log(store: Any) -> Any:
    global call_log
    previous = call_log
    call_log = store
    return previous


async def record_message(conversation_id: str, channel: str, role: str, text: str, tenant_id: str | None = None) -> None:
    if is_test_conversation(conversation_id):
        return
    try:
        await call_log.add_message(tenant_id or get_current_tenant_id(), conversation_id, channel, role, text)
    except Exception as exc:
        logger.warning(json.dumps({"event": "call_log_failed", "error": type(exc).__name__}))


async def note_tool_result(tool: str, result: dict[str, Any]) -> None:
    scope = _scope.get()
    outcome = outcome_for(tool, result)
    if scope is None or outcome is None or is_test_conversation(scope[0]):
        return
    try:
        await call_log.add_outcome(get_current_tenant_id(), scope[0], scope[1], outcome)
    except Exception as exc:
        logger.warning(json.dumps({"event": "call_log_failed", "error": type(exc).__name__}))


async def run_retention_loop(interval_seconds: float, retention_days: int) -> None:
    import asyncio

    while True:
        try:
            removed = await call_log.purge(retention_days)
            if removed:
                logger.info(json.dumps({"event": "call_log_purged", "conversations": removed}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "call_log_purge_failed", "error": type(exc).__name__}))
        await asyncio.sleep(interval_seconds)

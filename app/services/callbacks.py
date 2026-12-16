from __future__ import annotations

import hashlib
from typing import Any

from app.services.tenant_context import get_current_tenant_id

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS callback_requests (
        id BIGSERIAL PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        patient_name TEXT NOT NULL,
        patient_phone TEXT NOT NULL,
        reason TEXT NOT NULL,
        urgent BOOLEAN NOT NULL DEFAULT FALSE,
        source TEXT NOT NULL DEFAULT 'agent',
        booking_id TEXT,
        dedupe_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        done_at TIMESTAMPTZ
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_callbacks_open_dedupe ON callback_requests (tenant_id, dedupe_key) WHERE status = 'open'",
    "CREATE INDEX IF NOT EXISTS idx_callbacks_tenant_status ON callback_requests (tenant_id, status)",
)


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def dedupe_key(patient_phone: str, reason: str, booking_id: str | None) -> str:
    text = f"{_digits(patient_phone)}|{' '.join(reason.lower().split())}|{booking_id or ''}"
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "callback_id": row["id"], "patient_name": row["patient_name"], "patient_phone": row["patient_phone"],
        "reason": row["reason"], "urgent": row["urgent"], "source": row["source"], "booking_id": row["booking_id"],
        "status": row["status"], "created_at": row["created_at"].isoformat() if hasattr(row["created_at"], "isoformat") else row["created_at"],
    }


class MemoryCallbackStore:
    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []

    async def create(
        self, tenant_id: str, patient_name: str, patient_phone: str, reason: str,
        urgent: bool = False, source: str = "agent", booking_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        key = dedupe_key(patient_phone, reason, booking_id)
        for row in self._rows:
            if row["tenant_id"] == tenant_id and row["dedupe_key"] == key and row["status"] == "open":
                return _public(row), False
        row = {
            "id": len(self._rows) + 1, "tenant_id": tenant_id, "patient_name": patient_name, "patient_phone": patient_phone,
            "reason": reason, "urgent": urgent, "source": source, "booking_id": booking_id, "dedupe_key": key,
            "status": "open", "created_at": "now",
        }
        self._rows.append(row)
        return _public(row), True

    async def list_open(self, tenant_id: str) -> list[dict[str, Any]]:
        rows = [r for r in self._rows if r["tenant_id"] == tenant_id and r["status"] == "open"]
        return [_public(r) for r in sorted(rows, key=lambda r: (not r["urgent"], r["id"]))]

    async def mark_done(self, tenant_id: str, callback_id: int) -> bool:
        for row in self._rows:
            if row["tenant_id"] == tenant_id and row["id"] == callback_id and row["status"] == "open":
                row["status"] = "done"
                return True
        return False


class PostgresCallbackStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def ensure_schema(self) -> None:
        async with self._pool.acquire() as conn:
            for statement in SCHEMA:
                await conn.execute(statement)

    async def create(
        self, tenant_id: str, patient_name: str, patient_phone: str, reason: str,
        urgent: bool = False, source: str = "agent", booking_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        key = dedupe_key(patient_phone, reason, booking_id)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO callback_requests (tenant_id, patient_name, patient_phone, reason, urgent, source, booking_id, dedupe_key)"
                " VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (tenant_id, dedupe_key) WHERE status = 'open' DO NOTHING RETURNING *",
                tenant_id, patient_name, patient_phone, reason, urgent, source, booking_id, key,
            )
            if row is not None:
                return _public(dict(row)), True
            existing = await conn.fetchrow(
                "SELECT * FROM callback_requests WHERE tenant_id=$1 AND dedupe_key=$2 AND status='open'", tenant_id, key
            )
        return _public(dict(existing)), False

    async def list_open(self, tenant_id: str) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM callback_requests WHERE tenant_id=$1 AND status='open' ORDER BY urgent DESC, id", tenant_id
            )
        return [_public(dict(row)) for row in rows]

    async def mark_done(self, tenant_id: str, callback_id: int) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE callback_requests SET status='done', done_at=NOW() WHERE tenant_id=$1 AND id=$2 AND status='open'",
                tenant_id, callback_id,
            )
        return result.endswith(" 1")


callback_store: Any = MemoryCallbackStore()


def configure_callback_store(store: Any) -> Any:
    global callback_store
    previous = callback_store
    callback_store = store
    return previous


async def request_callback(patient_name: str, patient_phone: str, reason: str, urgent: bool = False) -> dict[str, Any]:
    record, created = await callback_store.create(get_current_tenant_id(), patient_name, patient_phone, reason, urgent)
    return {
        "saved": True,
        "callback_id": record["callback_id"],
        "already_requested": not created,
        "message": "Saved. You may now tell the patient the front desk will call them.",
    }

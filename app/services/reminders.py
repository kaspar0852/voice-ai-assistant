from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Protocol

import httpx
import phonenumbers

from app.services.clinic_profile import ProfileUnavailable, current_profile
from app.services.tenant_context import tenant_scope

logger = logging.getLogger("front_desk.reminders")

MAX_ATTEMPTS = 3
CLAIM_TIMEOUT_MINUTES = 10
MIN_NOTICE_HOURS = 1

MIGRATION = (
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reminder_claimed_at TIMESTAMPTZ",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reminder_attempts INT NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS outbound_messages (
        id BIGSERIAL PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        booking_id TEXT,
        to_phone TEXT NOT NULL,
        body TEXT NOT NULL,
        delivery TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_outbound_tenant ON outbound_messages (tenant_id, id DESC)",
)

DUE_QUERY = f"""
UPDATE appointments SET reminder_claimed_at = NOW()
WHERE id IN (
    SELECT id FROM appointments
    WHERE tenant_id = $4 AND status = 'confirmed' AND reminder_sent_at IS NULL AND reminder_attempts < {MAX_ATTEMPTS}
      AND (reminder_claimed_at IS NULL OR reminder_claimed_at < NOW() - INTERVAL '{CLAIM_TIMEOUT_MINUTES} minutes')
      AND ((appt_date + appt_time::time) AT TIME ZONE $1) BETWEEN NOW() + INTERVAL '{MIN_NOTICE_HOURS} hours' AND NOW() + make_interval(hours => $2)
      AND created_at < NOW() - INTERVAL '{MIN_NOTICE_HOURS} hours'
    ORDER BY appt_date, appt_time LIMIT $3 FOR UPDATE SKIP LOCKED
) RETURNING *
"""


class ReminderSender(Protocol):
    delivery: str

    async def send(self, to_phone: str, body: str) -> None: ...


class OutboxSender:
    delivery = "queued_for_staff"

    async def send(self, to_phone: str, body: str) -> None:
        return None


class TwilioSender:
    delivery = "sent_by_twilio"

    def __init__(self, account_sid: str, auth_token: str, from_number: str, region: str, http: httpx.AsyncClient | None = None) -> None:
        self._sid, self._token, self._from, self._region = account_sid, auth_token, from_number, region
        self._http = http or httpx.AsyncClient(timeout=10.0)

    async def send(self, to_phone: str, body: str) -> None:
        number = phonenumbers.parse(to_phone, self._region)
        response = await self._http.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{self._sid}/Messages.json",
            auth=(self._sid, self._token),
            data={"To": phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164), "From": self._from, "Body": body},
        )
        response.raise_for_status()


def reminder_text(clinic_name: str, patient_name: str, service: str, when: datetime) -> str:
    hour, minute = when.hour, when.minute
    clock = f"{hour % 12 or 12}{'' if minute == 0 else f':{minute:02d}'} {'AM' if hour < 12 else 'PM'}"
    first_name = patient_name.split()[0] if patient_name.split() else "there"
    return (
        f"Hi {first_name}, a reminder of your {service.replace('_', ' ')} at {clinic_name} on "
        f"{when.strftime('%A, %B')} {when.day} at {clock}. Need to change it? Call us."
    )


async def ensure_schema(pool: Any) -> None:
    async with pool.acquire() as conn:
        for statement in MIGRATION:
            await conn.execute(statement)


class ReminderService:
    def __init__(self, pool: Any, sender: ReminderSender, clinic_name: str, timezone: str, lead_hours: float = 24.0) -> None:
        self._pool, self._sender, self._clinic, self._timezone, self._lead = pool, sender, clinic_name, timezone, lead_hours

    async def _claim_due(self, limit: int) -> list[tuple[Any, str]]:
        async with self._pool.acquire() as conn:
            tenants = await conn.fetch(
                "SELECT DISTINCT tenant_id FROM appointments WHERE status='confirmed' AND reminder_sent_at IS NULL"
                " AND appt_date BETWEEN CURRENT_DATE - 1 AND CURRENT_DATE + 9"
            )
        claimed: list[tuple[Any, str]] = []
        for tenant in tenants:
            if len(claimed) >= limit:
                break
            with tenant_scope(tenant["tenant_id"]):
                try:
                    profile = await current_profile()
                except ProfileUnavailable:
                    continue
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    DUE_QUERY, profile.timezone or self._timezone, self._lead, limit - len(claimed), tenant["tenant_id"]
                )
            claimed += [(row, profile.clinic_name or self._clinic) for row in rows]
        return claimed

    async def run_once(self, limit: int = 20) -> dict[str, int]:
        rows = await self._claim_due(limit)
        outcome = {"sent": 0, "failed": 0}
        for row, clinic_name in rows:
            when = datetime.strptime(f"{row['appt_date'].isoformat()} {row['appt_time']}", "%Y-%m-%d %H:%M")
            body = reminder_text(clinic_name, row["patient_name"], row["service"], when)
            try:
                await self._sender.send(row["patient_phone"], body)
            except Exception as exc:
                logger.warning(json.dumps({"event": "reminder_failed", "booking_id": row["booking_id"], "error": type(exc).__name__}))
                async with self._pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE appointments SET reminder_attempts = reminder_attempts + 1, reminder_claimed_at = NULL WHERE id = $1", row["id"]
                    )
                outcome["failed"] += 1
                continue
            async with self._pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("UPDATE appointments SET reminder_sent_at = NOW() WHERE id = $1", row["id"])
                    await conn.execute(
                        "INSERT INTO outbound_messages (tenant_id, kind, booking_id, to_phone, body, delivery) VALUES ($1,'reminder',$2,$3,$4,$5)",
                        row["tenant_id"], row["booking_id"], row["patient_phone"], body, self._sender.delivery,
                    )
            outcome["sent"] += 1
        return outcome

    async def recent_messages(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, kind, booking_id, to_phone, body, delivery, created_at FROM outbound_messages WHERE tenant_id=$1 ORDER BY id DESC LIMIT $2",
                tenant_id, limit,
            )
        return [{**dict(row), "created_at": row["created_at"].isoformat()} for row in rows]


async def run_reminder_loop(service: ReminderService, interval_seconds: float) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            outcome = await service.run_once()
            if outcome["sent"] or outcome["failed"]:
                logger.info(json.dumps({"event": "reminders", **outcome}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "reminder_loop_error", "error": type(exc).__name__}))

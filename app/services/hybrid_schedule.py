from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
from datetime import date as dt_date
import json
import logging
from typing import Any

import asyncpg

from app.services.calendar_schedule import GoogleCalendarScheduleStore, identifiers
from app.services.clinic_profile import ProfileUnavailable, current_profile, overlaps, to_minutes
from app.services.google_calendar import CalendarUnavailable
from app.tools.appointment_tools import DAY_LOCK, NO_SLOT_MATCH, busy_intervals, day_lock_key, staff_row
from app.services.tenant_context import get_current_tenant_id, tenant_scope

logger = logging.getLogger("front_desk.schedule")

MIGRATION = (
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS duration_minutes INT NOT NULL DEFAULT 60",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS sync_status TEXT NOT NULL DEFAULT 'synced'",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS google_event_id TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS sync_attempts INT NOT NULL DEFAULT 0",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS last_sync_error TEXT",
    "ALTER TABLE appointments ADD COLUMN IF NOT EXISTS synced_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS idx_appointments_sync ON appointments (sync_status) WHERE sync_status <> 'synced'",
)
UNVERIFIED_NOTE = "The calendar could not be reached, so this answer uses only the clinic's saved bookings."


async def ensure_schema(pool: Any) -> None:
    async with pool.acquire() as conn:
        for statement in MIGRATION:
            await conn.execute(statement)


def _public(row: Any) -> dict[str, str]:
    return {
        "booking_id": row["booking_id"], "date": row["appt_date"].isoformat(), "time": row["appt_time"],
        "service": row["service"], "patient_name": row["patient_name"], "patient_phone": row["patient_phone"],
        "duration_minutes": row["duration_minutes"],
    }


class HybridScheduleStore:
    """Saved bookings are the source of truth for slots; Google Calendar is a mirror that catches up when it is reachable."""

    def __init__(self, pool: Any, calendar: GoogleCalendarScheduleStore, callbacks: Any = None) -> None:
        self._pool = pool
        self._calendar = calendar
        self._callbacks = callbacks

    async def _local_busy(self, conn: Any, tenant_id: str, day: dt_date) -> list[tuple[int, int]]:
        rows = await conn.fetch(
            "SELECT appt_time, duration_minutes FROM appointments WHERE tenant_id=$1 AND appt_date=$2 AND status='confirmed'",
            tenant_id, day,
        )
        return busy_intervals((row["appt_time"], row["duration_minutes"]) for row in rows)

    async def check_availability(self, date: str, time: str, service: str) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        profile = await current_profile()
        async with self._pool.acquire() as conn:
            busy = await self._local_busy(conn, tenant_id, dt_date.fromisoformat(date))
        verified = True
        try:
            busy += await self._calendar.busy_times(date)
        except CalendarUnavailable:
            verified = False
        available, alternatives, reason = profile.evaluate(date, time, busy)
        result: dict[str, Any] = {"available": available, "date": date, "time": time, "service": service,
                                  "alternatives": alternatives, "reason": reason, "calendar_checked": verified}
        if not verified:
            result["note"] = UNVERIFIED_NOTE
        return result

    async def book_appointment(
        self, date: str, time: str, service: str, patient_name: str, patient_phone: str,
        restore_minutes: int | None = None,
    ) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        profile = await current_profile()
        minutes = restore_minutes or profile.slot_minutes
        day = dt_date.fromisoformat(date)
        event_id, booking_id = identifiers(tenant_id, date, time, service, patient_phone)
        record = {"booking_id": booking_id, "date": date, "time": time, "service": service,
                  "patient_name": patient_name, "patient_phone": patient_phone, "duration_minutes": minutes}
        taken = "Requested slot is already booked."

        def refusal(busy: list[tuple[int, int]]) -> dict[str, Any] | None:
            if restore_minutes is None:
                available, alternatives, reason = profile.evaluate(date, time, busy)
                return None if available else {"booked": False, "error": reason, "alternatives": alternatives}
            if overlaps(to_minutes(time), minutes, busy):
                return {"booked": False, "error": taken, "alternatives": profile.open_slots(date, busy)}
            return None

        async with self._pool.acquire() as conn:
            existing = await conn.fetchrow("SELECT * FROM appointments WHERE tenant_id=$1 AND booking_id=$2", tenant_id, booking_id)
            if existing is not None and existing["status"] == "confirmed":
                return {"booked": True, "idempotent_replay": True, **record, **self._sync_flags(existing["sync_status"])}
            refused = refusal(await self._local_busy(conn, tenant_id, day))
            if refused:
                return refused
            verified = True
            try:
                if await self._calendar.slot_taken_by_other(date, time, event_id, minutes):
                    busy = await self._local_busy(conn, tenant_id, day) + await self._calendar.busy_times(date, fresh=True)
                    return {"booked": False, "error": taken,
                            "alternatives": [slot for slot in profile.open_slots(date, busy) if slot != time]}
            except CalendarUnavailable:
                verified = False
            try:
                async with conn.transaction():
                    await conn.execute(DAY_LOCK, day_lock_key(tenant_id, date))
                    refused = refusal(await self._local_busy(conn, tenant_id, day))
                    if refused:
                        return refused
                    if existing is None:
                        await conn.execute(
                            "INSERT INTO appointments (tenant_id, booking_id, appt_date, appt_time, service, patient_name, patient_phone, status, sync_status, duration_minutes)"
                            " VALUES ($1,$2,$3,$4,$5,$6,$7,'confirmed','pending_sync',$8)",
                            tenant_id, booking_id, day, time, service, patient_name, patient_phone, minutes,
                        )
                    else:
                        await conn.execute(
                            "UPDATE appointments SET status='confirmed', sync_status='pending_sync', patient_name=$3, duration_minutes=$4,"
                            " sync_attempts=0, last_sync_error=NULL WHERE tenant_id=$1 AND booking_id=$2",
                            tenant_id, booking_id, patient_name, minutes,
                        )
            except asyncpg.UniqueViolationError:
                busy = await self._local_busy(conn, tenant_id, day)
                return {"booked": False, "error": taken, "alternatives": profile.open_slots(date, busy)}
            status = "pending_sync"
            if verified:
                try:
                    await self._calendar.write_event(tenant_id, record)
                    status = "synced"
                    await conn.execute(
                        "UPDATE appointments SET sync_status='synced', google_event_id=$3, synced_at=NOW() WHERE tenant_id=$1 AND booking_id=$2",
                        tenant_id, booking_id, event_id,
                    )
                except CalendarUnavailable as exc:
                    await self._note_failure(conn, tenant_id, booking_id, exc)
            return {"booked": True, "idempotent_replay": False, **record, **self._sync_flags(status)}

    @staticmethod
    def _sync_flags(sync_status: str) -> dict[str, Any]:
        pending = sync_status in ("pending_sync", "conflict")
        return {"calendar_confirmed": not pending, "pending_calendar_confirmation": pending}

    @staticmethod
    async def _note_failure(conn: Any, tenant_id: str, booking_id: str, exc: Exception) -> None:
        await conn.execute(
            "UPDATE appointments SET sync_attempts=sync_attempts+1, last_sync_error=$3 WHERE tenant_id=$1 AND booking_id=$2",
            tenant_id, booking_id, str(exc)[:200],
        )

    async def cancel_appointment(
        self, booking_id: str | None = None, patient_phone: str = "", date: str | None = None, time: str | None = None
    ) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        digits = lambda value: "".join(ch for ch in value if ch.isdigit())
        async with self._pool.acquire() as conn:
            if booking_id is None:
                rows = await conn.fetch(
                    "SELECT * FROM appointments WHERE tenant_id=$1 AND appt_date=$2 AND appt_time=$3 ORDER BY status='confirmed' DESC, id DESC",
                    tenant_id, dt_date.fromisoformat(str(date)), time,
                )
                row = next((r for r in rows if digits(r["patient_phone"]) == digits(patient_phone)), None)
                if row is None:
                    return {"cancelled": False, "error": NO_SLOT_MATCH}
                booking_id = row["booking_id"]
            else:
                row = await conn.fetchrow("SELECT * FROM appointments WHERE tenant_id=$1 AND booking_id=$2", tenant_id, booking_id)
                if row is None:
                    return {"cancelled": False, "error": f"No active booking found with ID '{booking_id}'."}
                if digits(row["patient_phone"]) != digits(patient_phone):
                    return {"cancelled": False, "error": "Phone number does not match the booking on file."}
            record = _public(row)
            if row["status"] == "cancelled":
                return {"cancelled": True, "idempotent_replay": True, **record}
            needs_calendar = row["google_event_id"] is not None
            await conn.execute(
                "UPDATE appointments SET status='cancelled', sync_status=$3 WHERE tenant_id=$1 AND booking_id=$2",
                tenant_id, booking_id, "pending_cancel" if needs_calendar else "synced",
            )
            if needs_calendar:
                try:
                    await self._calendar.remove_event(row["google_event_id"])
                    await conn.execute("UPDATE appointments SET sync_status='synced', synced_at=NOW() WHERE tenant_id=$1 AND booking_id=$2", tenant_id, booking_id)
                except CalendarUnavailable as exc:
                    await self._note_failure(conn, tenant_id, booking_id, exc)
            return {"cancelled": True, "idempotent_replay": False, **record}

    async def sync_pending(self, limit: int = 20) -> dict[str, int]:
        outcomes: Counter[str] = Counter()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM appointments WHERE sync_status IN ('pending_sync','pending_cancel') ORDER BY id LIMIT $1", limit
            )
            for row in rows:
                tenant_id, booking_id, date = row["tenant_id"], row["booking_id"], row["appt_date"].isoformat()
                event_id = row["google_event_id"] or identifiers(tenant_id, date, row["appt_time"], row["service"], row["patient_phone"])[0]
                try:
                    with tenant_scope(tenant_id):
                        if row["sync_status"] == "pending_cancel":
                            await self._calendar.remove_event(event_id)
                            new_status = "synced"
                        elif row["status"] == "cancelled":
                            new_status = "synced"
                        elif await self._calendar.slot_taken_by_other(date, row["appt_time"], event_id, row["duration_minutes"]):
                            new_status = "conflict"
                        else:
                            await self._calendar.write_event(tenant_id, _public(row))
                            new_status = "synced"
                except CalendarUnavailable as exc:
                    await self._note_failure(conn, tenant_id, booking_id, exc)
                    outcomes["still_down"] += 1
                    break
                except ProfileUnavailable:
                    outcomes["settings_unavailable"] += 1
                    continue
                await conn.execute(
                    "UPDATE appointments SET sync_status=$4, google_event_id=$5, synced_at=NOW(), last_sync_error=$6"
                    " WHERE tenant_id=$1 AND booking_id=$2 AND sync_status=$3",
                    tenant_id, booking_id, row["sync_status"], new_status,
                    event_id if new_status == "synced" and row["sync_status"] == "pending_sync" and row["status"] == "confirmed" else row["google_event_id"],
                    "slot already occupied in the calendar" if new_status == "conflict" else None,
                )
                if new_status == "conflict" and self._callbacks is not None:
                    await self._callbacks.create(
                        tenant_id, row["patient_name"], row["patient_phone"],
                        f"Reserved {row['service']} on {date} at {row['appt_time']} clashed with an event in the calendar. "
                        "Call to confirm another time.",
                        urgent=True, source="sync_conflict", booking_id=booking_id,
                    )
                outcomes[new_status] += 1
        return dict(outcomes)

    async def list_appointments(
        self, date_from: str, date_to: str, query: str | None = None,
        booking_id: str | None = None, include_cancelled: bool = False, limit: int = 300,
    ) -> list[dict[str, Any]]:
        tenant_id = get_current_tenant_id()
        clauses, args = ["tenant_id=$1", "appt_date BETWEEN $2 AND $3"], [tenant_id, dt_date.fromisoformat(date_from), dt_date.fromisoformat(date_to)]
        if not include_cancelled:
            clauses.append("status='confirmed'")
        if booking_id:
            args.append(booking_id)
            clauses.append(f"booking_id=${len(args)}")
        if query:
            args.append(f"%{query.lower()}%")
            clauses.append(f"(lower(patient_name) LIKE ${len(args)} OR patient_phone LIKE ${len(args)} OR lower(booking_id) LIKE ${len(args)})")
        args.append(limit)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM appointments WHERE {' AND '.join(clauses)} ORDER BY appt_date, appt_time LIMIT ${len(args)}", *args
            )
        return [staff_row(row) for row in rows]

    async def sync_report(self, tenant_id: str) -> dict[str, Any]:
        async with self._pool.acquire() as conn:
            counts = await conn.fetch(
                "SELECT sync_status, COUNT(*) AS n FROM appointments WHERE tenant_id=$1 AND sync_status <> 'synced' GROUP BY sync_status", tenant_id
            )
            conflicts = await conn.fetch(
                "SELECT * FROM appointments WHERE tenant_id=$1 AND sync_status='conflict' AND status='confirmed' ORDER BY appt_date, appt_time", tenant_id
            )
        return {"counts": {row["sync_status"]: row["n"] for row in counts}, "conflicts": [_public(row) for row in conflicts]}


async def run_sync_loop(store: HybridScheduleStore, interval_seconds: float) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            outcomes = await store.sync_pending()
            if outcomes:
                logger.info(json.dumps({"event": "calendar_sync", **outcomes}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(json.dumps({"event": "calendar_sync_error", "error": type(exc).__name__}))

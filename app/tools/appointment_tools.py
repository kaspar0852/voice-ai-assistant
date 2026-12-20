import asyncio
from datetime import date as dt_date
from typing import Any
from uuid import uuid4

from app.services.clinic_profile import current_profile, overlaps, to_minutes
from app.services.tenant_context import get_current_tenant_id


DEFAULT_MOCK_BOOKINGS: list[dict[str, str]] = [
    {
        "booking_id": "BSD-MOCK0001",
        "date": "2026-12-11",
        "time": "10:00",
        "service": "checkup",
        "patient_name": "Alex Rivera",
        "patient_phone": "5550101",
    },
    {
        "booking_id": "BSD-MOCK0002",
        "date": "2026-12-11",
        "time": "14:00",
        "service": "teeth_cleaning",
        "patient_name": "Jordan Kim",
        "patient_phone": "5550102",
    },
    {
        "booking_id": "BSD-MOCK0003",
        "date": "2026-12-12",
        "time": "09:00",
        "service": "whitening",
        "patient_name": "Taylor Morgan",
        "patient_phone": "5550103",
    },
]


def staff_row(row: Any) -> dict[str, Any]:
    return {
        "booking_id": row["booking_id"], "date": row["appt_date"].isoformat(), "time": row["appt_time"],
        "service": row["service"], "patient_name": row["patient_name"], "patient_phone": row["patient_phone"],
        "status": row["status"], "sync_status": row["sync_status"] if "sync_status" in row.keys() else "synced",
    }


NO_SLOT_MATCH = "No booking was found for that phone number at that date and time."


def busy_intervals(rows: Any) -> list[tuple[int, int]]:
    return [(to_minutes(time), to_minutes(time) + int(minutes or 60)) for time, minutes in rows]


DAY_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0));"


def day_lock_key(tenant_id: str, date: str) -> str:
    return f"appointments:{tenant_id}:{date}"


def _normalize_phone(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


class ScheduleStore:
    """Async-safe multi-tenant appointment store simulating DB row locking."""

    def __init__(self, initial_bookings: list[dict[str, str]] | None = None) -> None:
        self._lock = asyncio.Lock()
        self._initial_bookings = initial_bookings
        self._bookings_by_tenant: dict[str, dict[tuple[str, str], dict[str, str]]] = {}
        self._cancelled_by_tenant: dict[str, dict[str, dict[str, str]]] = {}
        self.reset(initial_bookings)

    def _tenant_state(
        self, tenant_id: str | None = None
    ) -> tuple[dict[tuple[str, str], dict[str, str]], dict[str, dict[str, str]]]:
        tid = tenant_id or get_current_tenant_id()
        if tid not in self._bookings_by_tenant:
            seed = DEFAULT_MOCK_BOOKINGS if (tid == "default" and self._initial_bookings is None) else (self._initial_bookings or [])
            self._bookings_by_tenant[tid] = {
                (item["date"], item["time"]): dict(item) for item in seed
            }
            self._cancelled_by_tenant[tid] = {}
        return self._bookings_by_tenant[tid], self._cancelled_by_tenant[tid]

    def reset(self, initial_bookings: list[dict[str, str]] | None = None) -> None:
        """Reset schedule state (useful for deterministic test setup)."""
        self._initial_bookings = initial_bookings
        seed = DEFAULT_MOCK_BOOKINGS if initial_bookings is None else initial_bookings
        self._bookings_by_tenant = {
            "default": {(item["date"], item["time"]): dict(item) for item in seed}
        }
        self._cancelled_by_tenant = {"default": {}}

    @staticmethod
    def _busy(date_str: str, bookings: dict[tuple[str, str], dict[str, Any]]) -> list[tuple[int, int]]:
        return busy_intervals(
            (slot, record.get("duration_minutes")) for (day, slot), record in bookings.items() if day == date_str
        )

    async def check_availability(
        self, date: str, time: str, service: str
    ) -> dict[str, Any]:
        """Check whether a requested appointment slot is open."""
        profile = await current_profile()
        async with self._lock:
            bookings, _ = self._tenant_state()
            is_available, alternatives, reason = profile.evaluate(date, time, self._busy(date, bookings))
            return {
                "available": is_available,
                "date": date,
                "time": time,
                "service": service,
                "alternatives": alternatives,
                "reason": reason,
            }

    async def book_appointment(
        self,
        date: str,
        time: str,
        service: str,
        patient_name: str,
        patient_phone: str,
        restore_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Atomically verify slot availability and create a booking."""
        profile = await current_profile()
        minutes = restore_minutes or profile.slot_minutes
        async with self._lock:
            bookings, _ = self._tenant_state()
            busy = self._busy(date, bookings)
            existing = bookings.get((date, time))
            if existing is not None:
                same_patient = (
                    _normalize_phone(existing["patient_phone"])
                    == _normalize_phone(patient_phone)
                    and existing["service"] == service
                )
                if same_patient:
                    return {
                        "booked": True,
                        "idempotent_replay": True,
                        **existing,
                    }
                return {
                    "booked": False,
                    "error": "Slot is no longer available.",
                    "alternatives": profile.open_slots(date, busy),
                }

            if restore_minutes is None:
                is_available, alternatives, reason = profile.evaluate(date, time, busy)
                if not is_available:
                    return {
                        "booked": False,
                        "error": reason,
                        "alternatives": alternatives,
                    }
            elif overlaps(to_minutes(time), minutes, busy):
                return {"booked": False, "error": "Requested slot is already booked.", "alternatives": profile.open_slots(date, busy)}

            record = {
                "booking_id": f"BSD-{uuid4().hex[:8].upper()}",
                "date": date,
                "time": time,
                "service": service,
                "patient_name": patient_name,
                "patient_phone": patient_phone,
                "duration_minutes": minutes,
            }
            bookings[(date, time)] = record
            return {
                "booked": True,
                "idempotent_replay": False,
                **record,
            }

    async def cancel_appointment(
        self,
        booking_id: str | None = None,
        patient_phone: str = "",
        date: str | None = None,
        time: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an existing booking found by reference or by date and time, after verifying the phone number."""
        async with self._lock:
            bookings, cancelled_by_id = self._tenant_state()
            if booking_id is None:
                return self._cancel_by_slot(bookings, cancelled_by_id, patient_phone, str(date), str(time))
            target_key: tuple[str, str] | None = None
            target_record: dict[str, str] | None = None
            for key, record in bookings.items():
                if record["booking_id"] == booking_id:
                    target_key = key
                    target_record = record
                    break

            if target_record is None:
                cancelled_record = cancelled_by_id.get(booking_id)
                if cancelled_record is not None and (
                    _normalize_phone(cancelled_record["patient_phone"])
                    == _normalize_phone(patient_phone)
                ):
                    return {
                        "cancelled": True,
                        "idempotent_replay": True,
                        **cancelled_record,
                    }
                return {
                    "cancelled": False,
                    "error": f"No active booking found with ID '{booking_id}'.",
                }

            if _normalize_phone(target_record["patient_phone"]) != _normalize_phone(
                patient_phone
            ):
                return {
                    "cancelled": False,
                    "error": "Phone number does not match the booking on file.",
                }

            assert target_key is not None
            del bookings[target_key]
            cancelled_by_id[booking_id] = target_record
            return {
                "cancelled": True,
                "idempotent_replay": False,
                **target_record,
            }


    async def list_appointments(
        self, date_from: str, date_to: str, query: str | None = None,
        booking_id: str | None = None, include_cancelled: bool = False, limit: int = 300,
    ) -> list[dict[str, Any]]:
        async with self._lock:
            bookings, cancelled = self._tenant_state()
            rows = [dict(r, status="confirmed", sync_status="synced") for r in bookings.values()]
            if include_cancelled:
                rows += [dict(r, status="cancelled", sync_status="synced") for r in cancelled.values()]
        needle = (query or "").lower()
        rows = [
            r for r in rows
            if date_from <= r["date"] <= date_to
            and (not booking_id or r["booking_id"] == booking_id)
            and (not needle or needle in r["patient_name"].lower() or needle in r["patient_phone"] or needle in r["booking_id"].lower())
        ]
        return sorted(rows, key=lambda r: (r["date"], r["time"]))[:limit]

    def _cancel_by_slot(
        self,
        bookings: dict[tuple[str, str], dict[str, str]],
        cancelled_by_id: dict[str, dict[str, str]],
        patient_phone: str,
        date: str,
        time: str,
    ) -> dict[str, Any]:
        record = bookings.get((date, time))
        phone = _normalize_phone(patient_phone)
        if record is not None and _normalize_phone(record["patient_phone"]) == phone:
            del bookings[(date, time)]
            cancelled_by_id[record["booking_id"]] = record
            return {"cancelled": True, "idempotent_replay": False, **record}
        for earlier in reversed(list(cancelled_by_id.values())):
            if (earlier["date"], earlier["time"]) == (date, time) and _normalize_phone(earlier["patient_phone"]) == phone:
                return {"cancelled": True, "idempotent_replay": True, **earlier}
        return {"cancelled": False, "error": NO_SLOT_MATCH}


schedule_store = ScheduleStore()


class PostgresScheduleStore:
    """Persistent schedule store using PostgreSQL transactions and slot locks."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @staticmethod
    def _record(row: Any) -> dict[str, str]:
        return {
            "booking_id": row["booking_id"],
            "date": row["appt_date"].isoformat(),
            "time": row["appt_time"],
            "service": row["service"],
            "patient_name": row["patient_name"],
            "patient_phone": row["patient_phone"],
            "duration_minutes": row["duration_minutes"],
        }

    @staticmethod
    async def _day_busy(conn: Any, tenant_id: str, date: str) -> list[tuple[int, int]]:
        rows = await conn.fetch(
            "SELECT appt_time, duration_minutes FROM appointments WHERE tenant_id=$1 AND appt_date=$2 AND status='confirmed'",
            tenant_id, dt_date.fromisoformat(date),
        )
        return busy_intervals((row["appt_time"], row["duration_minutes"]) for row in rows)

    async def check_availability(self, date: str, time: str, service: str) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        profile = await current_profile()
        async with self._pool.acquire() as conn:
            busy = await self._day_busy(conn, tenant_id, date)
        is_available, alternatives, reason = profile.evaluate(date, time, busy)
        return {"available": is_available, "date": date, "time": time, "service": service,
                "alternatives": alternatives, "reason": reason}

    async def book_appointment(
        self, date: str, time: str, service: str, patient_name: str, patient_phone: str,
        restore_minutes: int | None = None,
    ) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        profile = await current_profile()
        minutes = restore_minutes or profile.slot_minutes
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(DAY_LOCK, day_lock_key(tenant_id, date))
                existing = await conn.fetchrow(
                    "SELECT * FROM appointments WHERE tenant_id=$1 AND appt_date=$2 AND appt_time=$3 AND status='confirmed' FOR UPDATE",
                    tenant_id, dt_date.fromisoformat(date), time,
                )
                busy = await self._day_busy(conn, tenant_id, date)
                if existing:
                    same_patient = (
                        _normalize_phone(existing["patient_phone"]) == _normalize_phone(patient_phone)
                        and existing["service"] == service
                    )
                    if same_patient:
                        return {"booked": True, "idempotent_replay": True, **self._record(existing)}
                    return {"booked": False, "error": "Slot is no longer available.",
                            "alternatives": profile.open_slots(date, busy)}
                if restore_minutes is None:
                    allowed, alternatives, reason = profile.evaluate(date, time, busy)
                    if not allowed:
                        return {"booked": False, "error": reason, "alternatives": alternatives}
                elif overlaps(to_minutes(time), minutes, busy):
                    return {"booked": False, "error": "Requested slot is already booked.", "alternatives": profile.open_slots(date, busy)}
                booking_id = f"BSD-{uuid4().hex[:8].upper()}"
                row = await conn.fetchrow(
                    """INSERT INTO appointments
                       (tenant_id, booking_id, appt_date, appt_time, service, patient_name, patient_phone, duration_minutes)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING *""",
                    tenant_id, booking_id, dt_date.fromisoformat(date), time, service, patient_name, patient_phone, minutes,
                )
                return {"booked": True, "idempotent_replay": False, **self._record(row)}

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

    async def cancel_appointment(
        self, booking_id: str | None = None, patient_phone: str = "", date: str | None = None, time: str | None = None
    ) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                if booking_id is None:
                    day = dt_date.fromisoformat(str(date))
                    rows = await conn.fetch(
                        "SELECT * FROM appointments WHERE tenant_id=$1 AND appt_date=$2 AND appt_time=$3 ORDER BY status='confirmed' DESC, id DESC FOR UPDATE",
                        tenant_id, day, time,
                    )
                    row = next((r for r in rows if _normalize_phone(r["patient_phone"]) == _normalize_phone(patient_phone)), None)
                    if row is None:
                        return {"cancelled": False, "error": NO_SLOT_MATCH}
                    booking_id = row["booking_id"]
                else:
                    row = await conn.fetchrow(
                        "SELECT * FROM appointments WHERE tenant_id=$1 AND booking_id=$2 FOR UPDATE",
                        tenant_id, booking_id,
                    )
                    if row is None:
                        return {"cancelled": False, "error": f"No active booking found with ID '{booking_id}'."}
                    if _normalize_phone(row["patient_phone"]) != _normalize_phone(patient_phone):
                        return {"cancelled": False, "error": "Phone number does not match the booking on file."}
                record = self._record(row)
                if row["status"] == "cancelled":
                    return {"cancelled": True, "idempotent_replay": True, **record}
                await conn.execute(
                    "UPDATE appointments SET status='cancelled' WHERE tenant_id=$1 AND booking_id=$2",
                    tenant_id, booking_id,
                )
                return {"cancelled": True, "idempotent_replay": False, **record}


def configure_schedule_store(store: Any) -> Any:
    """Replace the active tool backend and return the previous backend."""
    global schedule_store
    previous = schedule_store
    schedule_store = store
    return previous


async def check_availability(date: str, time: str, service: str) -> dict[str, Any]:
    return await schedule_store.check_availability(date=date, time=time, service=service)


async def book_appointment(
    date: str,
    time: str,
    service: str,
    patient_name: str,
    patient_phone: str,
) -> dict[str, Any]:
    return await schedule_store.book_appointment(
        date=date,
        time=time,
        service=service,
        patient_name=patient_name,
        patient_phone=patient_phone,
    )


async def reschedule_appointment(
    patient_phone: str,
    new_date: str,
    new_time: str,
    booking_id: str | None = None,
    date: str | None = None,
    time: str | None = None,
) -> dict[str, Any]:
    """Move a booking: confirm the new slot is open, release the old one, book the new one, and roll back if that fails."""
    probe = await schedule_store.check_availability(new_date, new_time, "checkup")
    if not probe.get("available"):
        return {"rescheduled": False, "error": probe.get("reason") or "That new time is not available.",
                "alternatives": probe.get("alternatives", [])}
    old = await schedule_store.cancel_appointment(patient_phone=patient_phone, booking_id=booking_id, date=date, time=time)
    if not old.get("cancelled"):
        return {"rescheduled": False, "error": old.get("error", "No matching appointment was found.")}
    booked = await schedule_store.book_appointment(
        date=new_date, time=new_time, service=old["service"],
        patient_name=old["patient_name"], patient_phone=patient_phone,
    )
    if not booked.get("booked"):
        await schedule_store.book_appointment(
            date=old["date"], time=old["time"], service=old["service"],
            patient_name=old["patient_name"], patient_phone=patient_phone,
            restore_minutes=old.get("duration_minutes") or 60,
        )
        return {"rescheduled": False, "error": booked.get("error", "The new time was just taken."),
                "alternatives": booked.get("alternatives", []), "original_kept": True}
    return {
        "rescheduled": True, "booking_id": booked["booking_id"], "service": old["service"],
        "old_date": old["date"], "old_time": old["time"], "date": new_date, "time": new_time,
        "calendar_confirmed": booked.get("calendar_confirmed", True),
        "pending_calendar_confirmation": booked.get("pending_calendar_confirmation", False),
    }


async def cancel_appointment(
    patient_phone: str = "", booking_id: str | None = None, date: str | None = None, time: str | None = None
) -> dict[str, Any]:
    return await schedule_store.cancel_appointment(
        patient_phone=patient_phone, booking_id=booking_id, date=date, time=time
    )

from __future__ import annotations

import asyncio
import base64
from datetime import date as dt_date, datetime, time as dt_time, timedelta
import hashlib
import time as time_module
from typing import Any
from zoneinfo import ZoneInfo

from app.services.google_calendar import GoogleCalendarClient
from app.services.tenant_context import get_current_tenant_id
from app.tools.appointment_tools import CLINIC_SLOTS, NO_SLOT_MATCH

SLOT_MINUTES = 60
SERVICE_LABELS = {
    "teeth_cleaning": "Cleaning",
    "checkup": "Checkup",
    "whitening": "Whitening",
    "filling": "Filling",
}


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _fingerprint(tenant_id: str, date: str, time: str, service: str, phone: str) -> bytes:
    return hashlib.sha256(f"{tenant_id}|{date}|{time}|{service}|{_digits(phone)}".encode()).digest()


def event_id_for(digest: bytes) -> str:
    return base64.b32hexencode(digest[:15]).decode("ascii").lower().rstrip("=")


def booking_id_for(digest: bytes) -> str:
    return f"BSD-{digest.hex()[:8].upper()}"


def identifiers(tenant_id: str, date: str, time: str, service: str, phone: str) -> tuple[str, str]:
    digest = _fingerprint(tenant_id, date, time, service, phone)
    return event_id_for(digest), booking_id_for(digest)


class GoogleCalendarScheduleStore:
    """Schedule store backed by one Google Calendar; one slot is one hour, same shapes as the in-memory store."""

    def __init__(
        self, client: GoogleCalendarClient, timezone: str, busy_cache_seconds: float = 0.0, clock: Any = time_module.monotonic
    ) -> None:
        self._busy_cache_seconds = busy_cache_seconds
        self._clock = clock
        self._busy_cache: dict[str, tuple[float, set[str]]] = {}
        self._client = client
        self._zone = ZoneInfo(timezone)
        self._lock = asyncio.Lock()

    def _slot_bounds(self, date: str, time: str) -> tuple[datetime, datetime]:
        hour, minute = (int(part) for part in time.split(":"))
        start = datetime.combine(dt_date.fromisoformat(date), dt_time(hour, minute), tzinfo=self._zone)
        return start, start + timedelta(minutes=SLOT_MINUTES)

    @staticmethod
    def _parse(value: dict[str, Any], zone: ZoneInfo) -> datetime:
        raw = value.get("dateTime")
        if raw:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return datetime.combine(dt_date.fromisoformat(value["date"]), dt_time(0, 0), tzinfo=zone)

    async def busy_slots(self, date: str, fresh: bool = False) -> set[str]:
        cached = self._busy_cache.get(date)
        if not fresh and cached is not None and self._clock() < cached[0]:
            return set(cached[1])
        busy = await self._read_busy_slots(date)
        if self._busy_cache_seconds > 0:
            self._busy_cache[date] = (self._clock() + self._busy_cache_seconds, set(busy))
        return busy

    async def _read_busy_slots(self, date: str) -> set[str]:
        day_start, _ = self._slot_bounds(date, "00:00")
        events = await self._client.list_events(day_start.isoformat(), (day_start + timedelta(days=1)).isoformat())
        busy: set[str] = set()
        for event in events:
            if event.get("status") == "cancelled" or event.get("transparency") == "transparent":
                continue
            event_start = self._parse(event.get("start", {}), self._zone)
            event_end = self._parse(event.get("end", {}), self._zone)
            for slot in CLINIC_SLOTS:
                slot_start, slot_end = self._slot_bounds(date, slot)
                if event_start < slot_end and event_end > slot_start:
                    busy.add(slot)
        return busy

    @staticmethod
    def evaluate(date: str, time: str, busy: set[str]) -> tuple[bool, list[str], str | None]:
        if dt_date.fromisoformat(date).weekday() == 6:
            return False, [], "The clinic is closed on Sundays."
        open_slots = [slot for slot in CLINIC_SLOTS if slot not in busy]
        if time not in CLINIC_SLOTS:
            return False, open_slots, f"Requested time '{time}' is outside standard clinic slots."
        if time in busy:
            return False, open_slots, "Requested slot is already booked."
        return True, [], None

    async def write_event(self, tenant_id: str, record: dict[str, str]) -> bool:
        event_id, booking_id = identifiers(tenant_id, record["date"], record["time"], record["service"], record["patient_phone"])
        start, end = self._slot_bounds(record["date"], record["time"])
        patient_name = record["patient_name"]
        first_name = patient_name.split()[0]
        last_initial = f" {patient_name.split()[-1][0]}." if len(patient_name.split()) > 1 else ""
        body = {
            "id": event_id,
            "summary": f"{SERVICE_LABELS.get(record['service'], record['service'])} - {first_name}{last_initial}",
            "description": f"Booked by the AI front desk. Phone: {record['patient_phone']}. Booking {booking_id}.",
            "start": {"dateTime": start.isoformat(), "timeZone": str(self._zone)},
            "end": {"dateTime": end.isoformat(), "timeZone": str(self._zone)},
            "extendedProperties": {"private": {
                "booking_id": booking_id, "tenant_id": tenant_id, "service": record["service"],
                "patient_name": patient_name, "patient_phone": _digits(record["patient_phone"]),
            }},
        }
        created = await self._client.insert_event(body)
        if not created:
            existing = await self._client.get_event(event_id, include_cancelled=True)
            if existing is not None and existing.get("status") == "cancelled":
                await self._client.restore_event(event_id, body)
                created = True
        self._busy_cache.pop(record["date"], None)
        return created

    async def slot_taken_by_other(self, date: str, time: str, own_event_id: str = "") -> bool:
        start, end = self._slot_bounds(date, time)
        events = await self._client.list_events(start.isoformat(), end.isoformat())
        return any(
            event.get("id") != own_event_id and event.get("status") != "cancelled" and event.get("transparency") != "transparent"
            for event in events
        )

    async def remove_event(self, event_id: str) -> bool:
        removed = await self._client.delete_event(event_id)
        self._busy_cache.clear()
        return removed

    async def check_availability(self, date: str, time: str, service: str) -> dict[str, Any]:
        available, alternatives, reason = self.evaluate(date, time, await self.busy_slots(date))
        return {"available": available, "date": date, "time": time, "service": service,
                "alternatives": alternatives, "reason": reason}

    async def book_appointment(self, date: str, time: str, service: str, patient_name: str, patient_phone: str) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        digest = _fingerprint(tenant_id, date, time, service, patient_phone)
        event_id, booking_id = event_id_for(digest), booking_id_for(digest)
        record = {"booking_id": booking_id, "date": date, "time": time, "service": service,
                  "patient_name": patient_name, "patient_phone": patient_phone}
        async with self._lock:
            if await self._client.get_event(event_id) is not None:
                return {"booked": True, "idempotent_replay": True, **record}
            busy = await self.busy_slots(date, fresh=True)
            available, alternatives, reason = self.evaluate(date, time, busy)
            if not available:
                return {"booked": False, "error": reason, "alternatives": alternatives}
            created = await self.write_event(tenant_id, record)
        self._busy_cache.pop(date, None)
        return {"booked": True, "idempotent_replay": not created, **record}

    async def cancel_appointment(
        self, booking_id: str | None = None, patient_phone: str = "", date: str | None = None, time: str | None = None
    ) -> dict[str, Any]:
        tenant_id = get_current_tenant_id()
        async with self._lock:
            if booking_id is not None:
                now = datetime.now(self._zone) - timedelta(days=1)
                events = await self._client.list_events(
                    now.isoformat(), (now + timedelta(days=366)).isoformat(), private_property=f"booking_id={booking_id}"
                )
            else:
                start, end = self._slot_bounds(str(date), str(time))
                events = await self._client.list_events(start.isoformat(), end.isoformat())
            candidates = [e for e in events if e.get("extendedProperties", {}).get("private", {}).get("tenant_id") == tenant_id]
            if booking_id is None:
                candidates = [e for e in candidates if _digits(e["extendedProperties"]["private"].get("patient_phone", "")) == _digits(patient_phone)]
                if not candidates:
                    return {"cancelled": False, "error": NO_SLOT_MATCH}
            elif not candidates:
                return {"cancelled": False, "error": f"No active booking found with ID '{booking_id}'."}
            match = candidates[0]
            props = match["extendedProperties"]["private"]
            if booking_id is not None and _digits(props.get("patient_phone", "")) != _digits(patient_phone):
                return {"cancelled": False, "error": "Phone number does not match the booking on file."}
            await self._client.delete_event(match["id"])
            self._busy_cache.clear()
        start_time = self._parse(match["start"], self._zone).astimezone(self._zone)
        return {"cancelled": True, "idempotent_replay": False, "booking_id": props.get("booking_id", booking_id),
                "date": start_time.date().isoformat(), "time": start_time.strftime("%H:%M"),
                "service": props.get("service", ""), "patient_name": props.get("patient_name", ""),
                "patient_phone": patient_phone}

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import sys

from app.config import get_settings
from app.services.calendar_schedule import GoogleCalendarScheduleStore
from app.services.google_calendar import (
    CalendarUnavailable,
    GoogleCalendarClient,
    ServiceAccountTokens,
    credentials_info,
)
from app.services.tenant_context import tenant_scope

SMOKE_PHONE = "5550000"


async def main() -> int:
    cfg = get_settings()
    if not cfg.google_calendar_id:
        print("GOOGLE_CALENDAR_ID is not set in .env.")
        return 1
    try:
        tokens = ServiceAccountTokens(credentials_info(cfg))
        store = GoogleCalendarScheduleStore(GoogleCalendarClient(cfg.google_calendar_id, tokens), cfg.clinic_timezone)
        day = date.today() + timedelta(days=2)
        while day.weekday() == 6:
            day += timedelta(days=1)
        with tenant_scope("calendar_smoke"):
            first = await store.check_availability(day.isoformat(), "10:00", "checkup")
            print("1. availability:", first["available"], first["alternatives"])
            booked = await store.book_appointment(day.isoformat(), "10:00", "checkup", "Smoke Test", SMOKE_PHONE)
            print("2. booked:", booked["booked"], booked.get("booking_id"), "- look for 'Checkup - Smoke T.' in your test calendar")
            again = await store.check_availability(day.isoformat(), "10:00", "checkup")
            print("3. slot now taken:", not again["available"])
            cancelled = await store.cancel_appointment(booked["booking_id"], SMOKE_PHONE)
            print("4. cancelled:", cancelled["cancelled"])
    except (CalendarUnavailable, OSError, ValueError) as exc:
        print("FAILED:", type(exc).__name__, str(exc)[:200])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

import asyncio
import json

from app.tools import appointment_tools
from app.tools.appointment_tools import ScheduleStore, configure_schedule_store
from app.tools.registry import execute_tool, validate_tool_arguments
from app.services.tenant_context import tenant_scope
from tests.test_google_calendar_store import FakeGoogle, _next_weekday, _store

PHONE = "(555) 010-2233"


def test_cancel_needs_a_phone_and_either_a_reference_or_a_full_slot() -> None:
    assert validate_tool_arguments("cancel_appointment", json.dumps({"patient_phone": PHONE}))[1]
    assert validate_tool_arguments("cancel_appointment", json.dumps({"patient_phone": PHONE, "date": "2030-01-07"}))[1]
    by_slot, error = validate_tool_arguments("cancel_appointment", json.dumps({"patient_phone": PHONE, "date": "2030-01-07", "time": "10:00"}))
    assert error is None and by_slot == {"patient_phone": PHONE, "date": "2030-01-07", "time": "10:00"}
    by_id, error = validate_tool_arguments("cancel_appointment", json.dumps({"patient_phone": PHONE, "booking_id": "bsd-1234"}))
    assert error is None and by_id["booking_id"] == "BSD-1234"


def test_memory_store_cancels_by_date_time_and_phone_only_for_the_right_caller() -> None:
    previous = configure_schedule_store(ScheduleStore())
    try:
        async def go() -> None:
            with tenant_scope("clinic_a"):
                day = _next_weekday()
                await appointment_tools.book_appointment(day, "10:00", "checkup", "Ann Lee", PHONE)
                wrong = await appointment_tools.cancel_appointment(patient_phone="5559999999", date=day, time="10:00")
                assert wrong["cancelled"] is False
                other_tenant = None
            with tenant_scope("clinic_b"):
                other_tenant = await appointment_tools.cancel_appointment(patient_phone=PHONE, date=day, time="10:00")
            assert other_tenant["cancelled"] is False
            with tenant_scope("clinic_a"):
                done = await appointment_tools.cancel_appointment(patient_phone="5550102233", date=day, time="10:00")
                again = await appointment_tools.cancel_appointment(patient_phone=PHONE, date=day, time="10:00")
                reopened = await appointment_tools.check_availability(day, "10:00", "checkup")
            assert done["cancelled"] and done["service"] == "checkup" and done["idempotent_replay"] is False
            assert again["cancelled"] and again["idempotent_replay"] is True
            assert reopened["available"] is True

        asyncio.run(go())
    finally:
        configure_schedule_store(previous)


def test_google_store_cancels_by_date_time_and_phone() -> None:
    fake, day = FakeGoogle(), _next_weekday()

    async def go() -> None:
        store = _store(fake)
        with tenant_scope("clinic_a"):
            await store.book_appointment(day, "14:00", "filling", "Ann Lee", PHONE)
            assert (await store.cancel_appointment(patient_phone="5550000000", date=day, time="14:00"))["cancelled"] is False
            done = await store.cancel_appointment(patient_phone="5550102233", date=day, time="14:00")
            assert done["cancelled"] and done["time"] == "14:00" and done["service"] == "filling"
            assert (await store.check_availability(day, "14:00", "filling"))["available"] is True

    asyncio.run(go())

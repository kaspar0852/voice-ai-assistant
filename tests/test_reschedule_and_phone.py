import asyncio
import json

import pytest

from app.agents.agent import approved_action_reply
from app.services.phone import configure_phone_policy
from app.services.tenant_context import tenant_scope
from app.tools import appointment_tools
from app.tools.appointment_tools import ScheduleStore, configure_schedule_store
from app.tools.registry import execute_validated_tool, validate_tool_arguments
from tests.test_google_calendar_store import _next_weekday

PHONE = "(212) 555-0147"


@pytest.fixture
def strict_phone():
    configure_phone_policy(True, "US")
    yield
    configure_phone_policy(False, "US")


@pytest.fixture
def memory_store():
    previous = configure_schedule_store(ScheduleStore())
    yield
    configure_schedule_store(previous)


def phone_error(number: str) -> str | None:
    return validate_tool_arguments("request_callback", json.dumps({"patient_name": "Ann Lee", "patient_phone": number, "reason": "Needs a call"}))[1]


@pytest.mark.parametrize("number", ["(415) 555-2671", "+1 415 555 2671", "202-456-1111", "+44 20 7946 0958"])
def test_strict_mode_accepts_real_looking_numbers(strict_phone, number) -> None:
    assert phone_error(number) is None


@pytest.mark.parametrize("number", ["1234567", "555-5555", "000-000-0000", "2222222222", "123-456-7890", "999999999999", "415 000"])
def test_strict_mode_rejects_gibberish_and_made_up_numbers(strict_phone, number) -> None:
    error = phone_error(number)
    assert error is not None and ("real phone number" in error or "between 7 and 15" in error)


def test_the_default_policy_still_only_checks_digit_count() -> None:
    assert phone_error("5550001234") is None


def test_rescheduling_moves_the_booking_and_frees_the_old_slot(memory_store) -> None:
    day = _next_weekday()

    async def go() -> None:
        with tenant_scope("clinic_a"):
            await appointment_tools.book_appointment(day, "10:00", "whitening", "Ann Lee", PHONE)
            moved = json.loads(await execute_validated_tool("reschedule_appointment", {
                "patient_phone": PHONE, "date": day, "time": "10:00", "new_date": day, "new_time": "14:00"}))
            assert moved["rescheduled"] and moved["service"] == "whitening" and moved["time"] == "14:00"
            assert (await appointment_tools.check_availability(day, "10:00", "checkup"))["available"] is True
            assert (await appointment_tools.check_availability(day, "14:00", "checkup"))["available"] is False

    asyncio.run(go())
    reply = approved_action_reply("reschedule_appointment", json.dumps({"rescheduled": True, "service": "whitening", "date": day, "time": "14:00"}))
    assert reply.startswith("Done. I've moved your whitening to") and "2 PM" in reply


def test_a_taken_new_slot_leaves_the_original_appointment_untouched(memory_store) -> None:
    day = _next_weekday()

    async def go() -> None:
        with tenant_scope("clinic_a"):
            await appointment_tools.book_appointment(day, "10:00", "checkup", "Ann Lee", PHONE)
            await appointment_tools.book_appointment(day, "14:00", "filling", "Bo Chan", "(212) 555-0199")
            refused = json.loads(await execute_validated_tool("reschedule_appointment", {
                "patient_phone": PHONE, "date": day, "time": "10:00", "new_date": day, "new_time": "14:00"}))
            assert refused["rescheduled"] is False
            assert (await appointment_tools.check_availability(day, "10:00", "checkup"))["available"] is False

    asyncio.run(go())


def test_the_wrong_phone_cannot_move_someone_elses_appointment(memory_store) -> None:
    day = _next_weekday()

    async def go() -> None:
        with tenant_scope("clinic_a"):
            await appointment_tools.book_appointment(day, "10:00", "checkup", "Ann Lee", PHONE)
            refused = json.loads(await execute_validated_tool("reschedule_appointment", {
                "patient_phone": "(212) 555-0111", "date": day, "time": "10:00", "new_date": day, "new_time": "15:00"}))
            assert refused["rescheduled"] is False
            assert (await appointment_tools.check_availability(day, "10:00", "checkup"))["available"] is False

    asyncio.run(go())


def test_reschedule_input_needs_a_reference_or_the_current_slot() -> None:
    assert validate_tool_arguments("reschedule_appointment", json.dumps({"patient_phone": PHONE, "new_date": "2099-01-05", "new_time": "10:00"}))[1]
    _, error = validate_tool_arguments("reschedule_appointment", json.dumps({"patient_phone": PHONE, "new_date": "2099-01-05", "new_time": "10:00", "booking_id": "BSD-1234"}))
    assert error is None


@pytest.mark.parametrize("number", ["+9779860037000", "9779860037000", "977 986 003 7000", "+977-986-0037000"])
def test_a_nepal_number_is_accepted_with_or_without_the_plus_sign(strict_phone, number) -> None:
    assert phone_error(number) is None


def test_a_rejected_number_tells_the_agent_to_ask_for_the_country_code_but_not_forever(strict_phone) -> None:
    error = phone_error("1234567")
    assert "country code" in error and "not ask more than twice" in error

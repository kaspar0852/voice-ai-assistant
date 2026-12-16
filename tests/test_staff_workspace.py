import asyncio
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import call_log as call_log_module
from app.services.call_log import MemoryCallLog, PostgresCallLog, configure_call_log, outcome_for
from app.services.callbacks import MemoryCallbackStore, configure_callback_store
from app.services.conversation_store import ConversationStore
from app.services.tenant_context import tenant_scope
from app.tools import appointment_tools
from app.tools.appointment_tools import ScheduleStore, configure_schedule_store
from auth_helpers import access_headers, make_settings, stub_tenant_admin
from tests.test_agent_pipeline import FakeLLMService
from tests.test_hybrid_schedule import postgres_url, with_db  # noqa: F401

PHONE = "(212) 555-0147"
ADMIN = lambda tenant="clinic_a": access_headers(tenant, "clinic_admin")  # noqa: E731
STAFF = lambda tenant="clinic_a": access_headers(tenant, "clinic_user")  # noqa: E731


def future_day(offset: int = 3) -> str:
    day = date.today() + timedelta(days=offset)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.isoformat()


@pytest.fixture(autouse=True)
def isolated_stores():
    previous = (
        configure_schedule_store(ScheduleStore(initial_bookings=[])),
        configure_callback_store(MemoryCallbackStore()),
        configure_call_log(MemoryCallLog()),
    )
    yield
    configure_schedule_store(previous[0])
    configure_callback_store(previous[1])
    configure_call_log(previous[2])


def client() -> TestClient:
    app = create_app(settings=make_settings(), llm_service=FakeLLMService([]), conversation_store=ConversationStore())  # type: ignore[arg-type]
    stub_tenant_admin(app)
    return TestClient(app)


def book(tenant: str, day: str, time: str, name: str = "Ann Lee", phone: str = PHONE) -> dict:
    async def go() -> dict:
        with tenant_scope(tenant):
            return await appointment_tools.book_appointment(day, time, "checkup", name, phone)

    return asyncio.run(go())


def test_staff_can_list_search_and_only_see_their_own_clinic() -> None:
    day = future_day()
    book("clinic_a", day, "10:00", "Ann Lee")
    book("clinic_a", day, "11:00", "Bo Chan", "(212) 555-0199")
    book("clinic_b", day, "10:00", "Other Clinic Patient")
    web = client()
    everyone = web.get("/api/appointments", params={"from": day, "to": day}, headers=STAFF()).json()["appointments"]
    assert [row["patient_name"] for row in everyone] == ["Ann Lee", "Bo Chan"]
    found = web.get("/api/appointments", params={"from": day, "to": day, "q": "chan"}, headers=STAFF()).json()["appointments"]
    assert [row["patient_name"] for row in found] == ["Bo Chan"]
    assert web.get("/api/appointments").status_code == 401


def test_staff_can_cancel_and_the_slot_reopens_and_other_clinics_cannot() -> None:
    day = future_day()
    booking = book("clinic_a", day, "10:00")
    web = client()
    assert web.post(f"/api/appointments/{booking['booking_id']}/cancel", headers=STAFF("clinic_b")).status_code == 404
    assert web.post(f"/api/appointments/{booking['booking_id']}/cancel", headers=STAFF()).json() == {"cancelled": True}
    listed = web.get("/api/appointments", params={"from": day, "to": day}, headers=STAFF()).json()["appointments"]
    assert listed == []
    kept = web.get("/api/appointments", params={"from": day, "to": day, "include_cancelled": True}, headers=STAFF()).json()["appointments"]
    assert kept[0]["status"] == "cancelled"


def test_staff_can_move_an_appointment_and_a_taken_slot_is_refused() -> None:
    day = future_day()
    first = book("clinic_a", day, "10:00")
    book("clinic_a", day, "14:00", "Bo Chan", "(212) 555-0199")
    web = client()
    refused = web.post(f"/api/appointments/{first['booking_id']}/reschedule", json={"new_date": day, "new_time": "14:00"}, headers=STAFF())
    assert refused.status_code == 409
    bad = web.post(f"/api/appointments/{first['booking_id']}/reschedule", json={"new_date": day, "new_time": "25:00"}, headers=STAFF())
    assert bad.status_code == 422
    moved = web.post(f"/api/appointments/{first['booking_id']}/reschedule", json={"new_date": day, "new_time": "15:00"}, headers=STAFF())
    assert moved.status_code == 200 and moved.json()["time"] == "15:00"
    times = [r["time"] for r in web.get("/api/appointments", params={"from": day, "to": day}, headers=STAFF()).json()["appointments"]]
    assert times == ["14:00", "15:00"]


def test_inbox_counts_open_callbacks_with_urgent_first() -> None:
    async def seed() -> None:
        from app.services import callbacks

        await callbacks.callback_store.create("clinic_a", "Ann Lee", "5550001", "Needs a call", urgent=False)
        await callbacks.callback_store.create("clinic_a", "Bo Chan", "5550002", "Severe swelling", urgent=True)
        await callbacks.callback_store.create("clinic_b", "Other", "5550003", "Not yours")

    asyncio.run(seed())
    data = client().get("/api/inbox", headers=STAFF()).json()
    assert data["counts"] == {"callbacks": 2, "urgent": 1, "conflicts": 0}
    assert data["callbacks"][0]["urgent"] is True


def test_call_history_is_for_clinic_admins_only_and_isolated_per_clinic() -> None:
    async def seed() -> None:
        log = call_log_module.call_log
        await log.add_message("clinic_a", "c1", "live", "user", "Hi I need a cleaning tomorrow")
        await log.add_message("clinic_a", "c1", "live", "assistant", "Sure, what time?")
        await log.add_outcome("clinic_a", "c1", "live", "booked")
        await log.add_message("clinic_b", "c9", "chat", "user", "private to clinic b")

    asyncio.run(seed())
    web = client()
    for path in ("/api/conversations", "/api/conversations/c1", "/api/insights"):
        assert web.get(path, headers=STAFF()).status_code == 403
    listed = web.get("/api/conversations", headers=ADMIN()).json()
    assert [c["id"] for c in listed["conversations"]] == ["c1"] and listed["conversations"][0]["outcomes"] == ["booked"]
    detail = web.get("/api/conversations/c1", headers=ADMIN()).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert web.get("/api/conversations/c9", headers=ADMIN()).status_code == 404
    searched = web.get("/api/conversations", params={"q": "cleaning"}, headers=ADMIN()).json()["conversations"]
    assert len(searched) == 1
    assert web.get("/api/conversations", params={"outcome": "callback"}, headers=ADMIN()).json()["conversations"] == []
    assert web.delete("/api/conversations/c1", headers=ADMIN("clinic_b")).status_code == 404
    assert web.delete("/api/conversations/c1", headers=ADMIN()).status_code == 200
    assert web.get("/api/conversations/c1", headers=ADMIN()).status_code == 404


def test_outcomes_are_recorded_when_a_bound_conversation_books_and_cancels() -> None:
    day = future_day()

    async def go() -> None:
        from app.tools.registry import execute_validated_tool

        with tenant_scope("clinic_a"):
            call_log_module.bind("call-1", "live")
            await execute_validated_tool("book_appointment", {"date": day, "time": "10:00", "service": "checkup", "patient_name": "Ann Lee", "patient_phone": PHONE})
            await execute_validated_tool("book_appointment", {"date": day, "time": "10:00", "service": "checkup", "patient_name": "Ann Lee", "patient_phone": PHONE})
            await execute_validated_tool("cancel_appointment", {"patient_phone": PHONE, "date": day, "time": "10:00"})

    asyncio.run(go())
    detail = asyncio.run(call_log_module.call_log.get("clinic_a", "call-1"))
    assert detail["outcomes"] == ["booked", "cancelled"]


def test_outcome_rules_ignore_failures_and_replays() -> None:
    assert outcome_for("book_appointment", {"booked": False}) is None
    assert outcome_for("book_appointment", {"booked": True, "idempotent_replay": True}) is None
    assert outcome_for("request_callback", {"saved": True, "already_requested": True}) is None
    assert outcome_for("request_callback", {"saved": True, "already_requested": False}) == "callback"
    assert outcome_for("check_availability", {"available": True}) is None


def test_transcript_text_is_not_stored_when_disabled() -> None:
    log = MemoryCallLog(store_text=False)

    async def go():
        await log.add_message("clinic_a", "c1", "chat", "user", "my name is Ann and my phone is 555")
        await log.add_message("clinic_a", "c1", "chat", "assistant", "hello")
        return await log.get("clinic_a", "c1")

    detail = asyncio.run(go())
    assert detail["messages"] == [] and detail["turns"] == 1


def test_purge_removes_only_old_conversations() -> None:
    log = MemoryCallLog()

    async def go() -> tuple[int, list]:
        await log.add_message("clinic_a", "old", "chat", "user", "hi")
        await log.add_message("clinic_a", "new", "chat", "user", "hi")
        log._conversations[("clinic_a", "old")]["last_at"] -= timedelta(days=100)
        removed = await log.purge(90)
        return removed, await log.list("clinic_a")

    removed, left = asyncio.run(go())
    assert removed == 1 and [c["id"] for c in left] == ["new"]


def test_insights_summarize_calls_and_upcoming_appointments() -> None:
    day = future_day(1)
    book("clinic_a", day, "10:00")

    async def seed() -> None:
        log = call_log_module.call_log
        await log.add_message("clinic_a", "c1", "live", "user", "hi")
        await log.add_outcome("clinic_a", "c1", "live", "booked")
        await log.add_message("clinic_a", "c2", "chat", "user", "hours?")

    asyncio.run(seed())
    data = client().get("/api/insights", headers=ADMIN()).json()
    assert data["calls"]["conversations"] == 2 and data["calls"]["outcomes"]["booked"] == 1 and data["calls"]["no_action"] == 1
    assert data["appointments"]["next_7_days"] >= 1


def test_postgres_call_log_and_staff_listing_match_the_memory_behaviour(postgres_url) -> None:  # noqa: F811
    from app.services.hybrid_schedule import HybridScheduleStore  # noqa: F401
    from app.tools.appointment_tools import PostgresScheduleStore

    day = future_day()

    async def scenario(pool) -> None:
        log = PostgresCallLog(pool)
        await log.ensure_schema()
        await log.ensure_schema()
        await log.add_message("clinic_a", "c1", "live", "user", "I need a cleaning")
        await log.add_message("clinic_a", "c1", "live", "assistant", "Sure")
        await log.add_outcome("clinic_a", "c1", "live", "booked")
        await log.add_outcome("clinic_a", "c1", "live", "booked")
        await log.add_message("clinic_b", "c1", "chat", "user", "same id other clinic")
        detail = await log.get("clinic_a", "c1")
        assert detail["outcomes"] == ["booked"] and detail["turns"] == 1 and [m["role"] for m in detail["messages"]] == ["user", "assistant"]
        assert len(await log.list("clinic_a", query="cleaning")) == 1 and await log.list("clinic_a", outcome="callback") == []
        assert (await log.stats("clinic_a", 30))["outcomes"]["booked"] == 1
        assert await log.delete("clinic_b", "c1") is True and await log.get("clinic_a", "c1") is not None
        assert await log.purge(90) == 0
        async with pool.acquire() as conn:
            await conn.execute("UPDATE conversations SET last_at = NOW() - INTERVAL '100 days'")
        assert await log.purge(90) == 1 and await log.get("clinic_a", "c1") is None

        store = PostgresScheduleStore(pool)
        with tenant_scope("clinic_a"):
            await store.book_appointment(day, "10:00", "checkup", "Ann Lee", PHONE)
            await store.book_appointment(day, "11:00", "filling", "Bo Chan", "(212) 555-0199")
            rows = await store.list_appointments(day, day)
            assert [r["patient_name"] for r in rows] == ["Ann Lee", "Bo Chan"]
            assert [r["patient_name"] for r in await store.list_appointments(day, day, query="BO")] == ["Bo Chan"]
            assert len(await store.list_appointments(day, day, booking_id=rows[0]["booking_id"])) == 1
        with tenant_scope("clinic_b"):
            assert await store.list_appointments(day, day) == []

    with_db(postgres_url, scenario)


def test_a_text_chat_turn_is_written_to_call_history() -> None:
    from tests.test_agent_pipeline import _text_response

    app = create_app(
        settings=make_settings(), llm_service=FakeLLMService([_text_response("Hello! How can I help?")]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )
    stub_tenant_admin(app)
    web = TestClient(app)
    reply = web.post("/chat", json={"message": "Hi there"}, headers=STAFF())
    assert reply.status_code == 200
    conversation_id = reply.json()["conversation_id"]
    detail = asyncio.run(call_log_module.call_log.get("clinic_a", conversation_id))
    assert detail["channel"] == "chat" and detail["turns"] == 1
    assert [(m["role"], m["text"]) for m in detail["messages"]] == [("user", "Hi there"), ("assistant", "Hello! How can I help?")]
    assert web.get(f"/api/conversations/{conversation_id}", headers=ADMIN()).json()["messages"][0]["text"] == "Hi there"

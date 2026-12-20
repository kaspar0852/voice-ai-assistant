import asyncio
from datetime import date as dt_date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from app.agents.agent import FrontDeskAgent
from app.main import create_app
from app.services import call_log, clinic_profile
from app.services.clinic_profile import ScheduleConfig, configure_profile_loader, profile_from_clinic
from app.services.conversation_store import ConversationStore
from app.services.tenant_context import tenant_scope
from app.tools.appointment_tools import reschedule_appointment, schedule_store
from app.tools.registry import execute_tool
from auth_helpers import CLINIC_CONFIGURATION, access_headers, make_settings
from tests.test_agent_pipeline import FakeLLMService, _fn_call
from tests.test_google_calendar_store import FakeGoogle
from tests.test_hybrid_schedule import hybrid, postgres_url, rows, with_db  # noqa: F401


def _next_weekday(weekday: int) -> str:
    day = dt_date.today() + timedelta(days=3)
    while day.weekday() != weekday:
        day += timedelta(days=1)
    return day.isoformat()


MONDAY, TUESDAY, SUNDAY = _next_weekday(0), _next_weekday(1), _next_weekday(6)


def _config(**changes) -> dict:
    return {**ScheduleConfig().model_dump(mode="json"), **changes}


class Clinic:
    def __init__(self, **changes) -> None:
        self.config = _config(**changes) if changes else None

    async def load(self, tenant_id: str) -> dict:
        return {**CLINIC_CONFIGURATION, "schedule_config": self.config}

    def change(self, **changes) -> None:
        self.config = _config(**changes)
        clinic_profile.forget("clinic_a")


@pytest.fixture
def clinic():
    schedule_store.reset()
    settings = Clinic()
    previous = configure_profile_loader(settings.load)
    yield settings
    configure_profile_loader(previous)


def _book(date: str, time: str, service: str = "checkup", phone: str = "2125550147") -> dict:
    arguments = {"date": date, "time": time, "service": service, "patient_name": "Ann Lee", "patient_phone": phone}
    with tenant_scope("clinic_a"):
        return json.loads(asyncio.run(execute_tool("book_appointment", json.dumps(arguments))))


def test_default_settings_keep_todays_times() -> None:
    profile = profile_from_clinic(CLINIC_CONFIGURATION)
    assert profile.slots_for(MONDAY) == ["09:00", "10:00", "11:00", "13:00", "14:00", "15:00", "16:00"]
    assert profile.slots_for(SUNDAY) == [] and profile.configured is False
    assert profile.filter_reference("## Pricing\n$95") == "## Pricing\n$95"


def test_half_hour_slots_respect_breaks_and_closing_time() -> None:
    config = _config(slot_minutes=30, weekly={"mon": [{"start": "09:00", "end": "10:15"}, {"start": "13:00", "end": "14:00"}]})
    profile = profile_from_clinic({**CLINIC_CONFIGURATION, "schedule_config": config})
    assert profile.slots_for(MONDAY) == ["09:00", "09:30", "13:00", "13:30"]
    assert profile.slots_for(TUESDAY) == []


@pytest.mark.parametrize("changes", [
    {"weekly": {}},
    {"weekly": {"mon": [{"start": "09:00", "end": "12:00"}, {"start": "11:00", "end": "13:00"}]}},
    {"weekly": {"mon": [{"start": "17:00", "end": "09:00"}]}},
    {"services": []},
    {"services": [{"id": "a", "name": "Aa"}, {"id": "a", "name": "Bb"}]},
    {"slot_minutes": 20},
])
def test_unusable_settings_are_rejected(changes: dict) -> None:
    with pytest.raises(ValidationError):
        ScheduleConfig.model_validate(_config(**changes))


def test_a_holiday_cannot_be_booked(clinic: Clinic) -> None:
    clinic.change(closed_dates=[{"date": MONDAY, "name": "Christmas Day"}])
    refused = _book(MONDAY, "10:00")
    assert "Christmas Day" in refused["error"] and "booked" not in refused
    assert _book(TUESDAY, "10:00")["booked"] is True


def test_a_holiday_is_refused_before_the_patient_is_asked_to_confirm(clinic: Clinic) -> None:
    clinic.change(closed_dates=[{"date": MONDAY, "name": "Christmas Day"}])
    agent = FrontDeskAgent(llm_service=FakeLLMService([]), conversation_store=ConversationStore())  # type: ignore[arg-type]
    call = _fn_call("c1", "book_appointment", json.dumps(
        {"date": MONDAY, "time": "10:00", "service": "checkup", "patient_name": "Ann Lee", "patient_phone": "2125550147"}
    ))
    with tenant_scope("clinic_a"):
        outputs, _, staged = asyncio.run(agent.run_tool_calls("c-1", [call]))
    assert staged is None and "Christmas Day" in outputs[0]


def test_only_the_clinics_services_can_be_booked(clinic: Clinic) -> None:
    clinic.change(services=[{"id": "root_canal", "name": "Root canal", "price": "$900"}])
    assert "does not offer" in _book(MONDAY, "10:00", "checkup")["error"]
    assert _book(MONDAY, "10:00", "root_canal")["booked"] is True


def test_shorter_appointments_do_not_overlap_an_older_longer_one(clinic: Clinic) -> None:
    assert _book(MONDAY, "10:00")["booked"] is True
    clinic.change(slot_minutes=30)
    assert "booked" in _book(MONDAY, "10:30", phone="2125550148")["error"]
    assert _book(MONDAY, "11:00", phone="2125550148")["booked"] is True


def test_a_failed_move_restores_a_booking_that_is_now_outside_hours(clinic: Clinic, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _book(MONDAY, "16:00")
    clinic.change(weekly={"mon": [{"start": "09:00", "end": "12:00"}], "tue": [{"start": "09:00", "end": "12:00"}]})
    original = schedule_store.book_appointment

    async def refuse_the_new_time(**kwargs):
        if kwargs["date"] == TUESDAY:
            return {"booked": False, "error": "The new time was just taken."}
        return await original(**kwargs)

    monkeypatch.setattr(schedule_store, "book_appointment", refuse_the_new_time)
    with tenant_scope("clinic_a"):
        moved = asyncio.run(reschedule_appointment("2125550147", TUESDAY, "09:00", booking_id=first["booking_id"]))
        kept = asyncio.run(schedule_store.list_appointments(MONDAY, MONDAY))
    assert moved["rescheduled"] is False
    assert [row["time"] for row in kept] == ["16:00"]


def test_overlapping_times_racing_in_the_database_give_one_booking(postgres_url, clinic: Clinic) -> None:  # noqa: F811
    clinic.change(slot_minutes=30)

    async def scenario(pool) -> None:
        store = hybrid(pool, FakeGoogle())
        with tenant_scope("clinic_a"):
            results = await asyncio.gather(
                store.book_appointment(MONDAY, "10:00", "checkup", "Ann Lee", "2125550147", restore_minutes=60),
                store.book_appointment(MONDAY, "10:30", "checkup", "Bo Kim", "2125550148", restore_minutes=60),
            )
        assert sorted(item["booked"] for item in results) == [False, True]
        assert len(await rows(pool)) == 1

    with_db(postgres_url, scenario)


def test_settings_reach_the_instructions_and_replace_old_prices(clinic: Clinic) -> None:
    clinic.change(services=[{"id": "checkup", "name": "Checkup", "price": "$150"}])
    llm = FakeLLMService([SimpleNamespace(output=[], output_text="A checkup is $150.")])
    agent = FrontDeskAgent(llm_service=llm, conversation_store=ConversationStore())  # type: ignore[arg-type]
    asyncio.run(agent.handle_message("How much is a checkup?", tenant_id="clinic_a"))
    assert "Checkup (service id checkup): $150" in llm.calls[0]["instructions"]
    enum = next(t for t in llm.calls[0]["tools"] if t["name"] == "book_appointment")["parameters"]["properties"]["service"]["enum"]
    assert enum == ["checkup"]
    knowledge = (Path(__file__).resolve().parents[1] / "data" / "bright_smile_kb.md").read_text(encoding="utf-8")
    filtered = profile_from_clinic({**CLINIC_CONFIGURATION, "schedule_config": clinic.config}).filter_reference(knowledge)
    assert "Routine Checkup" not in filtered and "costs $350" not in filtered and "**Hours:**" not in filtered
    assert "Delta Dental" in filtered and "Parking" in filtered and "comprehensive oral exam" in filtered


def test_hours_that_cannot_be_loaded_block_booking() -> None:
    async def broken(tenant_id: str) -> dict:
        raise RuntimeError("down")

    previous = configure_profile_loader(broken)
    try:
        assert "could not be loaded" in _book(MONDAY, "10:00")["error"]
    finally:
        configure_profile_loader(previous)


def _app(llm: FakeLLMService):
    schedule_store.reset()
    app = create_app(settings=make_settings(), llm_service=llm, conversation_store=ConversationStore(), voice_service=SimpleNamespace())  # type: ignore[arg-type]
    from auth_helpers import stub_tenant_admin

    stub_tenant_admin(app)
    return app


def test_the_test_box_books_nothing_and_records_nothing() -> None:
    arguments = json.dumps({"date": MONDAY, "time": "10:00", "service": "checkup", "patient_name": "Ann Lee", "patient_phone": "2125550147"})
    callback = json.dumps({"patient_name": "Ann Lee", "patient_phone": "2125550147", "reason": "billing question"})
    llm = FakeLLMService([
        SimpleNamespace(output=[_fn_call("c1", "book_appointment", arguments)], output_text=""),
        SimpleNamespace(output=[], output_text="Shall I book it?"),
        SimpleNamespace(output=[_fn_call("c2", "request_callback", callback)], output_text=""),
        SimpleNamespace(output=[], output_text="Noted."),
    ])
    client = TestClient(_app(llm), headers=access_headers(role="clinic_admin"))
    asked = client.post("/api/test-assistant", json={"message": "Book Monday at 10"}).json()
    cid = asked["conversation_id"]
    confirmed = client.post("/api/test-assistant", json={"message": "yes", "conversation_id": cid}).json()
    client.post("/api/test-assistant", json={"message": "Call me about billing", "conversation_id": cid})
    assert cid.startswith("test-") and "all set" in confirmed["reply"]
    assert client.get("/api/appointments", params={"from": MONDAY, "to": MONDAY}).json()["appointments"] == []
    assert client.get("/api/callbacks").json()["callbacks"] == []
    assert asyncio.run(call_log.call_log.get("clinic_a", cid)) is None


def test_only_clinic_admins_can_use_the_test_box() -> None:
    client = TestClient(_app(FakeLLMService([])), headers=access_headers(role="clinic_user"))
    assert client.post("/api/test-assistant", json={"message": "hi"}).status_code == 403


def test_schedule_endpoints_report_times_and_bookings_outside_hours() -> None:
    app = _app(FakeLLMService([]))
    client = TestClient(app, headers=access_headers(role="clinic_admin"))
    settings = Clinic()
    configure_profile_loader(settings.load)
    assert client.get("/api/schedule", params={"date": SUNDAY}).json()["closed_reason"].endswith("Sundays.")
    assert _book(MONDAY, "16:00")["booked"] is True
    assert client.get("/api/schedule/outside-hours").json()["appointments"] == []
    settings.change(weekly={"mon": [{"start": "09:00", "end": "12:00"}]})
    assert [r["time"] for r in client.get("/api/schedule/outside-hours").json()["appointments"]] == ["16:00"]
    configure_profile_loader(None)


def test_clinic_admin_saves_settings_and_they_are_served_back(postgres_url, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # noqa: F811
    import asyncpg

    from tenant_admin_service import main as tenant_admin

    async def prepare() -> None:
        conn = await asyncpg.connect(postgres_url)
        schema = (Path(__file__).resolve().parents[1] / "db" / "tenant_admin_schema.sql").read_text()
        await conn.execute("DROP TABLE IF EXISTS tenants")
        await conn.execute(schema.replace("    schedule_config JSONB,\n", ""))
        await conn.execute("INSERT INTO tenants(tenant_id, clinic_name) VALUES ('clinic_a', 'Bright Smile')")
        await conn.close()

    asyncio.run(prepare())
    from auth_helpers import TEST_JWT_SECRET

    monkeypatch.setattr(tenant_admin, "DATABASE_URL", postgres_url)
    monkeypatch.setattr(tenant_admin, "JWT_SECRET", TEST_JWT_SECRET)
    monkeypatch.setattr(tenant_admin, "SERVICE_TOKEN", "service")
    monkeypatch.setattr(tenant_admin, "LOGO_DIR", tmp_path)
    admin, staff = access_headers(role="clinic_admin"), access_headers(role="clinic_user")
    body = {"schedule_config": _config(closed_dates=[{"date": MONDAY, "name": "Christmas Day"}])}
    with TestClient(tenant_admin.create_app()) as client:
        assert client.get("/public/tenants/clinic_a").json()["schedule_config"] is None
        assert client.patch("/clinic/settings", json=body, headers=staff).status_code == 403
        assert client.patch("/clinic/settings", json={"schedule_config": _config(services=[])}, headers=admin).status_code == 422
        assert client.patch("/clinic/settings", json=body, headers=admin).status_code == 200
        saved = client.get("/public/tenants/clinic_a").json()["schedule_config"]
    assert saved["closed_dates"] == [{"date": MONDAY, "name": "Christmas Day"}]

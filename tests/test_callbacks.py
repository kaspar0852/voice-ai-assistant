import asyncio
import json

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.services import callbacks
from app.services.callbacks import MemoryCallbackStore, PostgresCallbackStore, configure_callback_store
from app.services.conversation_store import ConversationStore
from app.services.hybrid_schedule import HybridScheduleStore
from app.services.tenant_context import tenant_scope
from app.tools.definitions import TOOLS
from app.tools.registry import execute_tool, is_read_only_tool, requires_confirmation_tool
from auth_helpers import access_headers, make_settings, stub_tenant_admin
from tests.test_agent_pipeline import FakeLLMService
from tests.test_google_calendar_store import FakeGoogle, _next_weekday, _store
from tests.test_hybrid_schedule import postgres_url, with_db  # noqa: F401

ARGS = {"patient_name": "Ann Lee", "patient_phone": "(555) 000-1234", "reason": "Wants a cleaning Thursday morning"}


@pytest.fixture(autouse=True)
def fresh_store():
    previous = configure_callback_store(MemoryCallbackStore())
    yield
    configure_callback_store(previous)


def run_tool(arguments: dict, tenant: str = "clinic_a") -> dict:
    async def go() -> dict:
        with tenant_scope(tenant):
            return json.loads(await execute_tool("request_callback", json.dumps(arguments)))

    return asyncio.run(go())


def test_the_tool_is_offered_to_the_models_and_runs_without_a_confirmation_step() -> None:
    assert "request_callback" in {tool["name"] for tool in TOOLS}
    assert not is_read_only_tool("request_callback") and not requires_confirmation_tool("request_callback")


def test_saving_a_callback_returns_saved_and_repeats_are_not_duplicated() -> None:
    first = run_tool(ARGS)
    again = run_tool({**ARGS, "patient_phone": "5550001234", "reason": "wants a cleaning  thursday morning"})
    assert first["saved"] is True and first["already_requested"] is False
    assert again["already_requested"] is True and again["callback_id"] == first["callback_id"]
    assert len(asyncio.run(callbacks.callback_store.list_open("clinic_a"))) == 1


@pytest.mark.parametrize("bad", [
    {**ARGS, "patient_phone": "12"},
    {**ARGS, "patient_name": "A"},
    {**ARGS, "reason": "x"},
    {**ARGS, "reason": "y" * 301},
])
def test_bad_callback_details_are_rejected_before_anything_is_saved(bad: dict) -> None:
    assert run_tool(bad)["error"] == "Validation failed"
    assert asyncio.run(callbacks.callback_store.list_open("clinic_a")) == []


def test_urgent_callbacks_sort_first_and_tenants_never_see_each_other() -> None:
    run_tool(ARGS)
    run_tool({**ARGS, "patient_phone": "5550009999", "reason": "Severe swelling after an extraction", "urgent": True})
    run_tool(ARGS, tenant="clinic_b")
    mine = asyncio.run(callbacks.callback_store.list_open("clinic_a"))
    assert [item["urgent"] for item in mine] == [True, False]
    assert len(asyncio.run(callbacks.callback_store.list_open("clinic_b"))) == 1
    assert asyncio.run(callbacks.callback_store.mark_done("clinic_b", mine[0]["callback_id"])) is False


def _client() -> TestClient:
    app = create_app(settings=make_settings(), llm_service=FakeLLMService([]), conversation_store=ConversationStore())  # type: ignore[arg-type]
    stub_tenant_admin(app)
    return TestClient(app)


def test_staff_endpoints_list_and_close_requests_for_their_own_clinic_only() -> None:
    run_tool(ARGS)
    run_tool(ARGS, tenant="clinic_b")
    client = _client()
    listed = client.get("/api/callbacks", headers=access_headers("clinic_a")).json()["callbacks"]
    assert len(listed) == 1 and listed[0]["patient_phone"] == "(555) 000-1234"
    assert client.get("/api/callbacks").status_code == 401
    assert client.post(f"/api/callbacks/{listed[0]['callback_id']}/done", headers=access_headers("clinic_b")).status_code == 404
    assert client.post(f"/api/callbacks/{listed[0]['callback_id']}/done", headers=access_headers("clinic_a")).status_code == 200
    assert client.get("/api/callbacks", headers=access_headers("clinic_a")).json()["callbacks"] == []
    assert client.post(f"/api/callbacks/{listed[0]['callback_id']}/done", headers=access_headers("clinic_a")).status_code == 404


def test_postgres_store_saves_dedupes_lists_and_closes(postgres_url) -> None:  # noqa: F811
    async def scenario(pool) -> None:
        store = PostgresCallbackStore(pool)
        await store.ensure_schema()
        await store.ensure_schema()
        first, created = await store.create("clinic_a", "Ann Lee", "5550001", "Needs a rebook", urgent=False)
        second, created_again = await store.create("clinic_a", "Ann Lee", "(555) 0001", "needs a  REBOOK")
        assert created is True and created_again is False and second["callback_id"] == first["callback_id"]
        await store.create("clinic_a", "Bo Chan", "5550002", "Severe swelling", urgent=True)
        listed = await store.list_open("clinic_a")
        assert [item["urgent"] for item in listed] == [True, False] and await store.list_open("clinic_b") == []
        assert await store.mark_done("clinic_a", first["callback_id"]) is True
        assert await store.mark_done("clinic_a", first["callback_id"]) is False
        reopened, created_after_done = await store.create("clinic_a", "Ann Lee", "5550001", "Needs a rebook")
        assert created_after_done is True and reopened["callback_id"] != first["callback_id"]

    with_db(postgres_url, scenario)


def test_a_booking_clash_found_after_an_outage_creates_one_urgent_callback(postgres_url) -> None:  # noqa: F811
    fake, day = FakeGoogle(), _next_weekday()

    async def scenario(pool) -> None:
        callback_store = PostgresCallbackStore(pool)
        await callback_store.ensure_schema()
        store = HybridScheduleStore(pool, _store(fake), callbacks=callback_store)
        fake.fail_with = 503
        with tenant_scope("clinic_a"):
            booked = await store.book_appointment(day, "11:00", "whitening", "Ann Lee", "5550001")
        fake.fail_with = None
        fake.add_busy(day, "11:00", summary="Staff meeting")
        assert await store.sync_pending() == {"conflict": 1}
        assert await store.sync_pending() == {}
        items = await callback_store.list_open("clinic_a")
        assert len(items) == 1
        assert items[0]["urgent"] is True and items[0]["source"] == "sync_conflict"
        assert items[0]["booking_id"] == booked["booking_id"] and items[0]["patient_phone"] == "5550001"
        assert "clashed" in items[0]["reason"] and "11:00" in items[0]["reason"]

    with_db(postgres_url, scenario)

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.main import create_app
from app.services import live_actions, live_webrtc
from app.services.conversation_store import ConversationStore
from app.services.live_client import LIVE_URL, LiveUnavailable
from app.services.live_webrtc import LiveWebRtcService
from auth_helpers import make_settings
from tests.live_fakes import FakeLive, function_call_event
from tests.test_agent_pipeline import FakeLLMService
from tests.test_live_gateway import BOOKING_ARGS


@pytest.fixture(autouse=True)
def quick_utterances(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_webrtc, "UTTERANCE_QUIET_SECONDS", 0.05)


LIVES: list[FakeLive] = []


def _run(scenario) -> None:
    async def main() -> None:
        try:
            await scenario()
        finally:
            for live in LIVES:
                await live.close()
            LIVES.clear()

    asyncio.run(main())


def _service(live: FakeLive, status: int = 201, **settings: object):
    posts: list[httpx.Request] = []
    LIVES.append(live)

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if status != 201:
            return httpx.Response(status)
        return httpx.Response(201, json={"session": {"id": "live_123"}, "transport": {"type": "webrtc", "sdp": "ANSWER"}})

    cfg = make_settings(voice_backend="gpt_live", **settings)
    app = create_app(
        settings=cfg, llm_service=FakeLLMService([]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(), voice_service=SimpleNamespace(),
    )
    attached: list[str] = []

    async def attach(api_key: str, session_id: str) -> FakeLive:
        attached.append(session_id)
        return live

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LiveWebRtcService(app.state.agent, cfg, http=http, attach=attach), posts, attached


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    async def fake_execute(name: str, kwargs: dict) -> str:
        calls.append(name)
        return json.dumps({"booked": True, "booking_id": "BK9", "service": "teeth_cleaning", "date": kwargs.get("date"), "time": "15:00"})

    monkeypatch.setattr(live_actions, "execute_validated_tool", fake_execute)
    return calls


async def _wait(live: FakeLive, predicate, timeout: float = 3.0) -> dict:
    return await asyncio.to_thread(live.wait_for, predicate, timeout)


def test_session_is_created_from_the_offer_and_sideband_attaches() -> None:
    async def scenario() -> None:
        live = FakeLive()
        service, posts, attached = _service(live, openai_live_delegate_model="gpt-6-luna")
        created = await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        assert created["sdp_answer"] == "ANSWER" and created["session_id"] == "live_123"
        assert attached == ["live_123"]
        body = json.loads(posts[0].content)
        assert str(posts[0].url) == LIVE_URL
        assert body["transport"] == {"type": "webrtc", "sdp": "OFFER"}
        assert "format" not in body["session"]["audio"]
        assert body["session"]["delegation"]["responses"]["model"] == "gpt-6-luna"
        assert posts[0].headers["authorization"] == "Bearer test-key"
        assert (await service.state(created["conversation_id"], "clinic_a"))["pending_action"] is None
        live.push({"type": "session.closed", "reason": "remote_hangup"})
        await asyncio.sleep(0.2)
        assert service.active_sessions == 0

    _run(scenario)


def test_openai_failure_and_capacity_become_live_unavailable() -> None:
    async def scenario() -> None:
        service, _, _ = _service(FakeLive(), status=500)
        with pytest.raises(LiveUnavailable):
            await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        full, _, _ = _service(FakeLive(), live_max_concurrent_sessions=1)
        await full.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        with pytest.raises(LiveUnavailable):
            await full.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")

    _run(scenario)


def test_sideband_runs_each_tool_once_even_when_events_are_replayed() -> None:
    async def scenario() -> None:
        live = FakeLive()
        service, _, _ = _service(live)
        await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        args = json.dumps({"date": "2030-01-07", "time": "10:00", "service": "checkup"})
        event = {**function_call_event("check_availability", args, "call_7"), "event_id": "evt_1"}
        live.push(event)
        live.push(event)
        live.push(function_call_event("check_availability", args, "call_7"))
        await _wait(live, lambda e: e.get("type") == "response.create")
        await asyncio.sleep(0.2)
        assert [e["type"] for e in live.sent].count("response.create") == 1

    _run(scenario)


def test_booking_needs_the_callers_yes_heard_on_the_sideband(executed: list) -> None:
    async def scenario() -> None:
        live = FakeLive()
        service, _, _ = _service(live)
        created = await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        live.push(function_call_event("book_appointment", BOOKING_ARGS))
        staged = await _wait(live, lambda e: e.get("type") == "response.item.create")
        assert json.loads(staged["item"]["output"])["status"] == "confirmation_required"
        state = await service.state(created["conversation_id"], "clinic_a")
        assert state["pending_action"]["tool_name"] == "book_appointment"
        assert executed == []
        live.push({"type": "session.input_transcript.delta", "delta": "Yes.", "event_id": "t1"})
        note = await _wait(live, lambda e: e.get("type") == "session.commentary.append")
        assert executed == ["book_appointment"] and "all set" in note["content"]

    _run(scenario)


def test_confirm_button_is_tenant_scoped_and_runs_once(executed: list) -> None:
    async def scenario() -> None:
        live = FakeLive()
        service, _, _ = _service(live)
        created = await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        cid = created["conversation_id"]
        live.push(function_call_event("book_appointment", BOOKING_ARGS))
        await _wait(live, lambda e: e.get("type") == "response.item.create")
        assert await service.confirm(cid, "clinic_b", True) is False
        assert await service.state(cid, "clinic_b") is None
        assert await service.confirm(cid, "clinic_a", True) is True
        assert await service.confirm(cid, "clinic_a", True) is False
        assert executed == ["book_appointment"]

    _run(scenario)


def test_idle_session_ends_and_closes_the_sideband() -> None:
    async def scenario() -> None:
        live = FakeLive()
        service, _, _ = _service(live, live_idle_timeout_seconds=5)
        service._cfg = service._cfg.model_copy(update={"live_idle_timeout_seconds": 0})
        await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        await _wait(live, lambda e: e.get("type") == "session.close")
        await asyncio.sleep(0.1)
        assert live.closed and service.active_sessions == 0

    _run(scenario)


def test_a_webrtc_call_is_written_to_call_history(executed: list) -> None:
    from app.services import call_log
    from app.services.call_log import MemoryCallLog, configure_call_log

    previous = configure_call_log(MemoryCallLog())

    async def scenario() -> None:
        live = FakeLive()
        service, _, _ = _service(live)
        created = await service.create_session("OFFER", "clinic_a", "Bright Smile", "America/New_York")
        live.push({"type": "session.output_transcript.delta", "delta": "Shall I book it?", "event_id": "o1"})
        live.push({"type": "session.input_transcript.delta", "delta": "Yes.", "event_id": "t1"})
        live.push(function_call_event("book_appointment", BOOKING_ARGS))
        await _wait(live, lambda e: e.get("type") == "response.item.create")
        await _wait(live, lambda e: e.get("type") == "session.commentary.append" or e.get("type") == "response.create")
        await asyncio.sleep(1.4)
        await service.hang_up(created["conversation_id"], "clinic_a")
        detail = await call_log.call_log.get("clinic_a", created["conversation_id"])
        assert detail is not None and detail["channel"] == "live"
        assert [(m["role"], m["text"]) for m in detail["messages"]][:2] == [("assistant", "Shall I book it?"), ("user", "Yes.")]

    try:
        _run(scenario)
    finally:
        configure_call_log(previous)

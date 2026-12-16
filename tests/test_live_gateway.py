import base64
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.main import create_app
from app.services import live_actions, live_gateway
from app.services.conversation_store import ConversationStore
from auth_helpers import make_settings, stub_tenant_admin, voice_ws_url
from tests.live_fakes import FakeConnector, FakeLive, function_call_event
from tests.test_agent_pipeline import FakeLLMService
from tests.test_voice_pipeline import FakeVoiceService, _next_open_weekday

from array import array

PCM = base64.b64encode(array("h", [3000] * 2400).tobytes()).decode()
SILENT_FRAME = base64.b64encode(bytes(4800)).decode()
BOOKING_ARGS = json.dumps({
    "date": _next_open_weekday(3), "time": "15:00", "service": "teeth_cleaning",
    "patient_name": "Alex Rivera", "patient_phone": "5550199",
})


@pytest.fixture(autouse=True)
def fast_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_gateway, "TRANSCRIPT_GRACE_SECONDS", 0.05)


def _app(connector: FakeConnector, **settings: object):
    app = create_app(
        settings=make_settings(voice_backend="gpt_live", live_response_silence_seconds=0.2, **settings),
        llm_service=FakeLLMService([]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=SimpleNamespace(),
        live_connector=connector,
    )
    app.state.voice_gateway._voice = FakeVoiceService(transcripts=[])
    stub_tenant_admin(app)
    return app


def _read_until(ws, kind: str) -> dict:
    while True:
        event = ws.receive_json()
        if event["type"] == kind:
            return event


def _caller_says(ws, live: FakeLive, words: str) -> None:
    ws.send_json({"type": "speech_started"})
    ws.send_json({"type": "pcm_audio_chunk", "audio_base64": PCM})
    live.push({"type": "session.input_transcript.delta", "delta": words, "start_ms": 0, "end_ms": 500})
    ws.send_json({"type": "commit_audio", "endpoint_silence_ms": 500})


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    async def fake_execute(name: str, kwargs: dict) -> str:
        calls.append((name, kwargs))
        return json.dumps({"booked": True, "booking_id": "BK1234", "service": "teeth_cleaning", "date": kwargs.get("date"), "time": "15:00"})

    monkeypatch.setattr(live_actions, "execute_validated_tool", fake_execute)
    return calls


def test_session_start_declares_model_voice_delegate_and_tools() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector, openai_live_delegate_model="gpt-6-luna"))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            assert ws.receive_json()["type"] == "session_ready"
            start = connector.live.sent[0]
    session = start["session"]
    assert start["type"] == "session.start"
    assert session["model"] == "gpt-live-1.1"
    assert session["audio"]["output"]["voice"] == "marin"
    assert session["delegation"]["type"] == "responses"
    assert session["delegation"]["responses"]["model"] == "gpt-6-luna"
    assert {t["name"] for t in session["delegation"]["responses"]["tools"]} >= {"book_appointment", "check_availability"}
    assert "Bright Smile Dental Clinic" in session["instructions"]


def test_audio_is_forwarded_and_commit_adds_trailing_silence() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            ws.send_json({"type": "speech_started"})
            ws.send_json({"type": "pcm_audio_chunk", "audio_base64": PCM})
            ws.send_json({"type": "commit_audio"})
            connector.live.wait_for(lambda e: e.get("type") == "session.input_audio.append" and e["audio"] != PCM)
    appended = [e["audio"] for e in connector.live.sent if e["type"] == "session.input_audio.append"]
    assert appended[0] == PCM
    assert len(base64.b64decode(appended[1])) == 24000 * 2 * 700 // 1000


def test_model_audio_becomes_a_stream_and_turn_done() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            _caller_says(ws, connector.live, "Hello")
            connector.live.push({"type": "session.output_transcript.delta", "delta": "Hi there!"})
            connector.live.push({"type": "session.output_audio.delta", "delta": PCM})
            connector.live.push({"type": "session.output_audio.delta", "delta": PCM})
            start = _read_until(ws, "audio_stream_start")
            chunk = _read_until(ws, "audio_stream_chunk")
            end = _read_until(ws, "audio_stream_end")
            done = _read_until(ws, "turn_done")
    assert start["stream_id"] == chunk["stream_id"] == end["stream_id"]
    assert start["sample_rate"] == 24000 and chunk["audio_base64"] == PCM
    assert done["reply"] == "Hi there!" and done["pending_action"] is None


def test_read_only_backend_tool_runs_and_result_goes_back() -> None:
    connector = FakeConnector()
    args = json.dumps({"date": _next_open_weekday(3), "time": "15:00", "service": "checkup"})
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            connector.live.push(function_call_event("check_availability", args, "call_9"))
            output = connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
            connector.live.wait_for(lambda e: e.get("type") == "response.create")
    assert output["item"]["type"] == "function_call_output" and output["item"]["call_id"] == "call_9"
    assert "error" not in json.loads(output["item"]["output"])


def test_booking_waits_for_the_callers_own_yes(executed: list) -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            connector.live.push(function_call_event("book_appointment", BOOKING_ARGS))
            staged = connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
            assert json.loads(staged["item"]["output"])["status"] == "confirmation_required"
            assert executed == []
            connector.live.push(function_call_event("book_appointment", BOOKING_ARGS, "call_2"))
            connector.live.wait_for(lambda e: e.get("item", {}).get("call_id") == "call_2")
            assert executed == []
            connector.live.push({"type": "session.output_transcript.delta", "delta": "Shall I book it?"})
            connector.live.push({"type": "response.event", "delegation_id": "dlg_1", "event": {"type": "response.completed"}})
            done = _read_until(ws, "turn_done")
            assert done["pending_action"]["tool_name"] == "book_appointment"
            _caller_says(ws, connector.live, "Yes.")
            note = connector.live.wait_for(lambda e: e.get("type") == "session.commentary.append")
            confirmed = _read_until(ws, "transcript")
    assert confirmed["text"] == "Yes."
    assert [name for name, _ in executed] == ["book_appointment"]
    assert "all set" in note["content"] and note["delegation_id"] is None


@pytest.mark.parametrize("words,expected", [("No, never mind.", "declined"), ("Hmm, maybe, let me think.", "not a clear yes or no")])
def test_declined_or_unclear_reply_never_books(executed: list, words: str, expected: str) -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            connector.live.push(function_call_event("book_appointment", BOOKING_ARGS))
            connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
            _caller_says(ws, connector.live, words)
            note = connector.live.wait_for(lambda e: e.get("type") == "session.commentary.append")
    assert executed == []
    assert expected in note["content"]


def test_confirm_button_approves_without_speech(executed: list) -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            connector.live.push(function_call_event("book_appointment", BOOKING_ARGS))
            connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
            ws.send_json({"type": "confirm_pending", "approved": True})
            ws.send_json({"type": "confirm_pending", "approved": True})
            connector.live.wait_for(lambda e: e.get("type") == "session.commentary.append")
    assert len(executed) == 1


def test_barge_in_stops_playback_and_drops_late_audio() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            connector.live.push({"type": "session.output_audio.delta", "delta": PCM})
            _read_until(ws, "audio_stream_start")
            ws.send_json({"type": "speech_started"})
            assert _read_until(ws, "audio_stream_end")
            assert _read_until(ws, "interrupted")["cancelled"] is True
            connector.live.push({"type": "session.output_audio.delta", "delta": PCM})
            ws.send_json({"type": "text_input", "message": "x"})
            assert _read_until(ws, "error")["detail"].startswith("Unsupported")


def test_falls_back_to_cascade_when_live_is_down() -> None:
    connector = FakeConnector(fail=True)
    client = TestClient(_app(connector))
    if True:
        with client.websocket_connect(voice_ws_url()) as ws:
            assert ws.receive_json()["type"] == "session_ready"
    assert connector.calls == 1


def test_capacity_limit_sends_extra_callers_to_cascade() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector, live_max_concurrent_sessions=1))
    if True:
        with client.websocket_connect(voice_ws_url()) as first:
            first.receive_json()
            with client.websocket_connect(voice_ws_url()) as second:
                assert second.receive_json()["type"] == "session_ready"
            assert connector.calls == 1


def test_idle_session_is_ended_and_reported() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector, live_idle_timeout_seconds=5, live_max_session_seconds=30))
    if True:
        client.app.state.live_gateway._cfg = client.app.state.live_gateway._cfg.model_copy(update={"live_idle_timeout_seconds": 0})
        with client.websocket_connect(voice_ws_url()) as ws:
            ws.receive_json()
            assert _read_until(ws, "session_ended")["reason"] == "idle"
    assert connector.live.closed


def test_pilot_allow_list_and_clinic_choice_pick_the_backend() -> None:
    cfg = make_settings(live_pilot_tenant_ids="clinic_a, clinic_b")
    assert cfg.voice_backend_for("clinic_a") == "gpt_live"
    assert cfg.voice_backend_for("clinic_z") == "cascade"
    assert cfg.voice_backend_for("clinic_a", "cascade") == "cascade"
    assert make_settings(voice_backend="gpt_live").voice_backend_for("anyone") == "gpt_live"


def test_live_prompt_is_short_and_has_the_agreed_sections() -> None:
    from app.services.live_prompts import build_live_instructions

    prompt = build_live_instructions("Bright Smile Dental Clinic")
    for heading in ("Role and personality", "Backchannel policy", "Interruption policy", "Delegation policy", "Booking safety"):
        assert f"# {heading}" in prompt
    assert len(prompt.split()) < 300
    assert "only after the backend says it is saved" in prompt
    assert 'do you need my number' in prompt
    assert "Bright Smile Dental Clinic" in prompt


def test_opening_and_caller_context_are_optional_prompt_sections() -> None:
    from app.services.live_prompts import build_live_instructions

    plain = build_live_instructions("Bright Smile")
    assert "# Opening" not in plain and "# Caller context" not in plain
    full = build_live_instructions("Bright Smile", speak_first=True, caller_context="Prefers mornings.")
    assert "# Opening" in full and "AI assistant" in full and "Prefers mornings." in full


def test_turn_stays_open_until_the_result_is_spoken_after_a_delegation() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    with client.websocket_connect(voice_ws_url()) as ws:
        ws.receive_json()
        live = connector.live
        live.push({"type": "session.delegation.created", "delegation": {"id": "dlg_1", "target": "responses"}})
        live.push({"type": "session.output_transcript.delta", "delta": "One sec."})
        live.push({"type": "session.output_audio.delta", "delta": PCM})
        live.push({"type": "response.event", "delegation_id": "dlg_1", "event": {"type": "response.completed"}})
        import time
        time.sleep(0.6)
        live.push({"type": "session.output_transcript.delta", "delta": " It is $350."})
        live.push({"type": "session.output_audio.delta", "delta": PCM})
        done = _read_until(ws, "turn_done")
    assert done["reply"] == "One sec. It is $350."


def test_continuous_silence_frames_never_open_a_stream_or_keep_a_turn_open() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    with client.websocket_connect(voice_ws_url()) as ws:
        ws.receive_json()
        for _ in range(5):
            connector.live.push({"type": "session.output_audio.delta", "delta": SILENT_FRAME})
        connector.live.push({"type": "session.output_transcript.delta", "delta": "Hi!"})
        connector.live.push({"type": "session.output_audio.delta", "delta": PCM})
        start = _read_until(ws, "audio_stream_start")
        for _ in range(8):
            connector.live.push({"type": "session.output_audio.delta", "delta": SILENT_FRAME})
        done = _read_until(ws, "turn_done")
    assert start["type"] == "audio_stream_start" and done["reply"] == "Hi!"


def test_turn_stays_open_while_the_backend_continues_after_a_tool_result() -> None:
    import time

    connector = FakeConnector()
    client = TestClient(_app(connector))
    args = json.dumps({"date": _next_open_weekday(3), "time": "15:00", "service": "checkup"})
    with client.websocket_connect(voice_ws_url()) as ws:
        ws.receive_json()
        live = connector.live
        live.push({"type": "session.delegation.created", "delegation": {"id": "dlg_1", "target": "responses"}})
        live.push({"type": "session.output_transcript.delta", "delta": "One sec."})
        live.push({"type": "session.output_audio.delta", "delta": PCM})
        live.push(function_call_event("check_availability", args))
        live.push({"type": "response.event", "delegation_id": "dlg_1", "event": {"type": "response.completed"}})
        live.wait_for(lambda e: e.get("type") == "response.create")
        time.sleep(0.8)
        live.push({"type": "session.output_transcript.delta", "delta": " Three PM is open."})
        live.push({"type": "session.output_audio.delta", "delta": PCM})
        live.push({"type": "response.event", "delegation_id": "dlg_1", "event": {"type": "response.completed"}})
        done = _read_until(ws, "turn_done")
    assert done["reply"] == "One sec. Three PM is open."


def test_static_clinic_facts_are_preloaded_and_availability_stays_delegated() -> None:
    from app.services.live_prompts import build_live_instructions
    from app.tools.knowledge_tools import KnowledgeService

    facts = KnowledgeService().static_facts(1200)
    assert "Delta Dental PPO" in facts and "$350" in facts
    assert KnowledgeService().static_facts(50) == ""
    prompt = build_live_instructions("Bright Smile", clinic_facts=facts)
    assert "# Clinic facts" in prompt and "Oakwood Garage" in prompt
    assert "availability, booking, cancelling" in prompt
    assert "# Clinic facts" not in build_live_instructions("Bright Smile")


def test_session_start_carries_the_clinic_facts() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    with client.websocket_connect(voice_ws_url()) as ws:
        ws.receive_json()
    assert "# Clinic facts" in connector.live.sent[0]["session"]["instructions"]


def test_a_live_call_is_written_to_call_history(executed: list) -> None:
    import asyncio

    from app.services import call_log
    from app.services.call_log import MemoryCallLog, configure_call_log

    previous = configure_call_log(MemoryCallLog())
    try:
        connector = FakeConnector()
        client = TestClient(_app(connector))
        with client.websocket_connect(voice_ws_url()) as ws:
            conversation_id = ws.receive_json()["conversation_id"]
            connector.live.push(function_call_event("book_appointment", BOOKING_ARGS))
            connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
            connector.live.push({"type": "session.output_transcript.delta", "delta": "Shall I book it?"})
            connector.live.push({"type": "response.event", "delegation_id": "dlg_1", "event": {"type": "response.completed"}})
            _read_until(ws, "turn_done")
            _caller_says(ws, connector.live, "Yes.")
            connector.live.wait_for(lambda e: e.get("type") == "session.commentary.append")
            _read_until(ws, "transcript")
        detail = asyncio.run(call_log.call_log.get("clinic_a", conversation_id))
        assert detail is not None and detail["channel"] == "live"
        assert [(m["role"], m["text"]) for m in detail["messages"]][:2] == [("assistant", "Shall I book it?"), ("user", "Yes.")]
    finally:
        configure_call_log(previous)

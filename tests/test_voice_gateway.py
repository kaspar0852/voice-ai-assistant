import asyncio
import base64
from datetime import date as dt_date, timedelta
import json
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from auth_helpers import make_settings, stub_tenant_admin, voice_ws_url
from app.services.conversation_store import ConversationStore
from tests.test_agent_pipeline import FakeLLMService, _fn_call, _text_response
from tests.test_voice_pipeline import FakeVoiceService


def _next_open_weekday(offset_days: int = 1) -> str:
    candidate = dt_date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate.isoformat()


class SlowStreamLLMService:
    """Fake LLM that pauses mid-stream so tests can trigger deterministic barge-in."""

    def __init__(self) -> None:
        self.calls = 0

    async def stream_response(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        self.calls += 1
        if self.calls == 1:
            yield {"type": "text_delta", "delta": "Our"}
            await asyncio.sleep(2.0)
            yield {"type": "text_delta", "delta": " whitening costs $350."}
            yield {
                "type": "response_completed",
                "response": _text_response("Our whitening costs $350."),
            }
            return

        yield {"type": "text_delta", "delta": "Sure, 3 PM is open."}
        yield {
            "type": "response_completed",
            "response": _text_response("Sure, 3 PM is open."),
        }


def test_ws_voice_full_duplex_sentence_tts_and_confirmation_gate() -> None:
    target_date = _next_open_weekday(2)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_ws_book",
                        "book_appointment",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "teeth_cleaning",
                                "patient_name": "Maya Lin",
                                "patient_phone": "555-0303",
                            }
                        ),
                    )
                ]
            ),
            _text_response("I have teeth cleaning for Maya Lin at 3 PM. Should I book it?"),
            _text_response("You are booked for 3 PM."),
        ]
    )
    fake_voice = FakeVoiceService(
        transcripts=[f"Book teeth cleaning for Maya Lin at 3 PM on {target_date}."]
    )

    app = create_app(
        settings=make_settings(),
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=fake_voice,  # type: ignore[arg-type]
    )
    stub_tenant_admin(app)
    client = TestClient(app)

    with client.websocket_connect(voice_ws_url()) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "session_ready"

        part1 = base64.b64encode(b"chunk-one-").decode("ascii")
        part2 = base64.b64encode(b"chunk-two").decode("ascii")
        ws.send_json({"type": "audio_chunk", "audio_base64": part1})
        ws.send_json({"type": "audio_chunk", "audio_base64": part2})
        ws.send_json({"type": "commit_audio", "audio_filename": "stream.wav"})

        events: list[dict[str, Any]] = []
        while True:
            ev = ws.receive_json()
            events.append(ev)
            if ev["type"] == "turn_done":
                break

        types = [e["type"] for e in events]
        assert "transcript" in types
        assert "text_delta" in types
        audio_events = [e for e in events if e["type"] == "audio_delta"]
        assert [e["kind"] for e in audio_events] == ["answer", "answer"]
        assert [e["text"] for e in audio_events] == [
            "I have teeth cleaning for Maya Lin at 3 PM.",
            "Should I book it?",
        ]

        done_ev = events[-1]
        assert done_ev["pending_action"]["tool_name"] == "book_appointment"

        # Confirm via WebSocket control event
        ws.send_json(
            {
                "type": "text_input",
                "message": "Confirm",
                "confirm_pending": True,
            }
        )
        confirm_events: list[dict[str, Any]] = []
        while True:
            ev = ws.receive_json()
            confirm_events.append(ev)
            if ev["type"] == "turn_done":
                break

        assert confirm_events[-1]["pending_action"] is None
        assert confirm_events[-1]["tool_calls_executed"] == 1


def test_ws_voice_barge_in_cancels_active_turn_and_recovers() -> None:
    slow_llm = SlowStreamLLMService()
    fake_voice = FakeVoiceService(transcripts=[])

    app = create_app(
        settings=make_settings(),
        llm_service=slow_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=fake_voice,  # type: ignore[arg-type]
    )
    stub_tenant_admin(app)
    client = TestClient(app)

    with client.websocket_connect(voice_ws_url()) as ws:
        assert ws.receive_json()["type"] == "session_ready"

        ws.send_json({"type": "text_input", "message": "Tell me about whitening."})
        first_delta = ws.receive_json()
        assert first_delta == {"type": "text_delta", "delta": "Our"}

        # Patient interrupts mid-stream
        ws.send_json({"type": "interrupt"})
        interrupted = ws.receive_json()
        assert interrupted == {"type": "interrupted", "cancelled": True}

        # Next turn runs cleanly on the same connection
        ws.send_json({"type": "text_input", "message": "Is 3 PM open?"})
        follow_up: list[dict[str, Any]] = []
        while True:
            ev = ws.receive_json()
            follow_up.append(ev)
            if ev["type"] == "turn_done":
                break

        assert follow_up[-1]["reply"] == "Sure, 3 PM is open."


class _RecordingVoice(FakeVoiceService):
    def __init__(self) -> None:
        super().__init__(transcripts=[])

    async def prepare_filler_audio(self, voice: str) -> dict[str, bytes]:
        return {}


def _drive_text_turn(llm: Any, voice: Any, message: str, **gateway_settings: Any) -> list[dict[str, Any]]:
    app = create_app(
        settings=make_settings(**gateway_settings),
        llm_service=llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=voice,  # type: ignore[arg-type]
    )
    stub_tenant_admin(app)
    client = TestClient(app)
    with client.websocket_connect(voice_ws_url()) as ws:
        assert ws.receive_json()["type"] == "session_ready"
        ws.send_json({"type": "text_input", "message": message})
        events: list[dict[str, Any]] = []
        while True:
            event = ws.receive_json()
            events.append(event)
            if event["type"] == "turn_done":
                return events


def test_first_sentence_is_spoken_before_the_rest_and_nothing_is_repeated() -> None:
    reply = "[peaceful] Whitening is three hundred fifty dollars. You need a ninety five dollar exam first."
    voice = _RecordingVoice()
    events = _drive_text_turn(FakeLLMService([_text_response(reply)]), voice, "How much is whitening?")
    spoken = [call["text"] for call in voice.synthesize_calls]
    assert spoken == [
        "Whitening is three hundred fifty dollars.",
        "You need a ninety five dollar exam first.",
    ]
    assert [e["type"] for e in events if e["type"] == "audio_delta"] == ["audio_delta", "audio_delta"]


def test_single_sentence_reply_is_one_speech_request() -> None:
    voice = _RecordingVoice()
    _drive_text_turn(FakeLLMService([_text_response("We open at nine on weekdays.")]), voice, "When do you open?")
    assert [call["text"] for call in voice.synthesize_calls] == ["We open at nine on weekdays."]


def test_first_sentence_speech_can_be_disabled() -> None:
    reply = "Whitening is three hundred fifty dollars. You need an exam first."
    voice = _RecordingVoice()
    _drive_text_turn(
        FakeLLMService([_text_response(reply)]), voice, "How much is whitening?", voice_first_sentence_tts=False
    )
    assert [call["text"] for call in voice.synthesize_calls] == [reply]


def test_instant_small_talk_reply_is_not_split() -> None:
    voice = _RecordingVoice()
    _drive_text_turn(FakeLLMService([]), voice, "Hello")
    assert [call["text"] for call in voice.synthesize_calls] == ["Hi there. How can I help?"]


class _StreamingVoice(_RecordingVoice):
    async def synthesize_stream(self, text: str, response_format: str = "pcm", voice: str | None = None, speed: float | None = None) -> Any:
        self.synthesize_calls.append({"text": text, "format": response_format, "voice": voice})
        yield b"\x01\x00" * 50
        yield b"\x02\x00" * 50


def test_each_audio_stream_has_its_own_id_and_streams_do_not_interleave() -> None:
    reply = "Whitening is three hundred fifty dollars. You need a ninety five dollar exam first."
    events = _drive_text_turn(FakeLLMService([_text_response(reply)]), _StreamingVoice(), "How much is whitening?")
    stream_events = [e for e in events if e["type"].startswith("audio_stream")]

    assert [e["type"] for e in stream_events] == [
        "audio_stream_start", "audio_stream_chunk", "audio_stream_chunk", "audio_stream_end",
        "audio_stream_start", "audio_stream_chunk", "audio_stream_chunk", "audio_stream_end",
    ]
    first_id, second_id = stream_events[0]["stream_id"], stream_events[4]["stream_id"]
    assert first_id != second_id
    assert {e["stream_id"] for e in stream_events[:4]} == {first_id}
    assert {e["stream_id"] for e in stream_events[4:]} == {second_id}
    assert len({e["turn_id"] for e in stream_events}) == 1
    assert [stream_events[0]["text"], stream_events[4]["text"]] == [
        "Whitening is three hundred fifty dollars.",
        "You need a ninety five dollar exam first.",
    ]


class _SlowWarmupVoice(_RecordingVoice):
    def __init__(self) -> None:
        super().__init__()
        self.warmup_started = False

    async def prepare_filler_audio(self, voice: str) -> dict[str, bytes]:
        self.warmup_started = True
        await asyncio.sleep(30)
        return {}


def test_session_starts_without_waiting_for_clip_warmup() -> None:
    voice = _SlowWarmupVoice()
    app = create_app(
        settings=make_settings(),
        llm_service=FakeLLMService([]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=voice,  # type: ignore[arg-type]
    )
    stub_tenant_admin(app)
    client = TestClient(app)
    with client.websocket_connect(voice_ws_url()) as ws:
        assert ws.receive_json()["type"] == "session_ready"
    assert voice.warmup_started is True

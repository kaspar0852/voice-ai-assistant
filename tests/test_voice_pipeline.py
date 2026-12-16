import base64
from datetime import date as dt_date, timedelta
import json
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from auth_helpers import authed_client, make_settings
from app.services.conversation_store import ConversationStore
from app.services.voice_service import AudioFormat
from tests.test_agent_pipeline import FakeLLMService, _fn_call, _text_response


def _next_open_weekday(offset_days: int = 1) -> str:
    candidate = dt_date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate.isoformat()


class FakeVoiceService:
    """Deterministic offline STT/TTS fake for testing POST /voice/turn."""

    def __init__(self, transcripts: list[str]) -> None:
        self._transcripts = list(transcripts)
        self.transcribe_calls: list[dict[str, Any]] = []
        self.synthesize_calls: list[dict[str, Any]] = []

    async def transcribe(self, audio_bytes: bytes, filename: str = "audio.wav") -> str:
        self.transcribe_calls.append({"size": len(audio_bytes), "filename": filename})
        return self._transcripts.pop(0)

    async def synthesize(
        self,
        text: str,
        response_format: AudioFormat = "mp3",
        voice: str | None = None,
    ) -> bytes:
        self.synthesize_calls.append({"text": text, "format": response_format, "voice": voice})
        return f"AUDIO({response_format}):{text}".encode("utf-8")


def test_voice_turn_cascaded_stt_agent_tts_and_confirmation_gate() -> None:
    target_date = _next_open_weekday(2)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_voice_book",
                        "book_appointment",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "teeth_cleaning",
                                "patient_name": "Alex Rivera",
                                "patient_phone": "555-0199",
                            }
                        ),
                    )
                ]
            ),
            _text_response("I have teeth cleaning for Alex Rivera at 3 PM. Should I book it?"),
            _text_response("You are all set for 3 PM."),
        ]
    )
    fake_voice = FakeVoiceService(
        transcripts=[
            f"Book a teeth cleaning for Alex Rivera, 555-0199, at 3 PM on {target_date}.",
            "Go ahead.",
        ]
    )

    app = create_app(
        settings=make_settings(),
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=fake_voice,  # type: ignore[arg-type]
    )
    client = authed_client(app)

    raw_audio_b64 = base64.b64encode(b"RIFF-fake-wav-bytes").decode("ascii")

    # Turn 1: Spoken booking request stages PendingAction and injects Voice Output Format instructions
    resp1 = client.post(
        "/voice/turn",
        json={"audio_base64": raw_audio_b64, "audio_filename": "turn1.wav"},
    )
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert "Alex Rivera" in data1["transcript"]
    assert "3 PM" in data1["reply"]
    assert data1["pending_action"]["tool_name"] == "book_appointment"
    assert base64.b64decode(data1["audio_base64"]).startswith(b"AUDIO(mp3):")
    assert data1["latency"]["stt_ms"] >= 0
    assert data1["latency"]["agent_ms"] >= 0
    assert data1["latency"]["tts_ms"] >= 0
    assert data1["latency"]["total_ms"] >= 0
    assert "Voice Output Format" in fake_llm.calls[0]["instructions"]

    # Turn 2: Spoken confirmation executes the frozen PendingAction
    resp2 = client.post(
        "/voice/turn",
        json={
            "conversation_id": data1["conversation_id"],
            "audio_base64": raw_audio_b64,
            "response_format": "wav",
        },
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["transcript"] == "Go ahead."
    assert data2["pending_action"] is None
    assert data2["tool_calls_executed"] == 1
    assert data2["audio_format"] == "wav"
    assert base64.b64decode(data2["audio_base64"]).startswith(b"AUDIO(wav):")


def test_voice_turn_rejects_invalid_base64() -> None:
    app = create_app(
        settings=make_settings(),
        llm_service=FakeLLMService([]),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        voice_service=FakeVoiceService([]),  # type: ignore[arg-type]
    )
    client = authed_client(app)

    resp = client.post("/voice/turn", json={"audio_base64": "not-valid-base64!!!"})
    assert resp.status_code == 400

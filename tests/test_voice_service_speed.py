from types import SimpleNamespace
from typing import Any

import httpx
from openai import BadRequestError
from pydantic import ValidationError
import pytest

from app.config import Settings
from app.services.voice_service import VOICE_PRESET_LINES, VoiceService
from tests.test_voice_service_streaming import _AsyncSdkResponse, _StreamingContext


def _rejection(message: str = "Unsupported parameter: 'speed'") -> BadRequestError:
    response = httpx.Response(400, request=httpx.Request("POST", "https://api.openai.com/v1/audio/speech"))
    return BadRequestError(message, response=response, body=None)


class _Speech:
    def __init__(self, reject_speed: bool = False, reject_with: str = "Unsupported parameter: 'speed'") -> None:
        self.calls: list[dict[str, Any]] = []
        self._reject_speed = reject_speed
        self._reject_with = reject_with
        self.with_streaming_response = SimpleNamespace(create=self._stream_create)

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._reject_speed and "speed" in kwargs:
            raise _rejection(self._reject_with)
        return SimpleNamespace(content=b"audio")

    def _stream_create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._reject_speed and "speed" in kwargs:
            raise _rejection(self._reject_with)
        return _StreamingContext(_AsyncSdkResponse([b"aa", b"bb"]))


def _service(speech: _Speech, **kwargs: Any) -> VoiceService:
    service = VoiceService(api_key="test-key", tts_model="gpt-4o-mini-tts", tts_voice="alloy", **kwargs)
    service._client = SimpleNamespace(audio=SimpleNamespace(speech=speech))  # type: ignore[assignment]
    return service


@pytest.mark.anyio
async def test_default_speed_is_sent_on_both_speaking_paths() -> None:
    speech = _Speech()
    service = _service(speech)
    await service.synthesize("Hello there.")
    _ = [c async for c in service.synthesize_stream("Hello there.")]
    assert [call["speed"] for call in speech.calls] == [1.1, 1.1]


@pytest.mark.anyio
async def test_configured_and_per_call_speed_are_used() -> None:
    speech = _Speech()
    service = _service(speech, tts_speed=1.2)
    await service.synthesize("Hello there.")
    await service.synthesize("Hello there.", speed=0.95)
    assert [call["speed"] for call in speech.calls] == [1.2, 0.95]


@pytest.mark.anyio
async def test_rejected_speed_retries_once_without_it_and_is_remembered() -> None:
    speech = _Speech(reject_speed=True)
    service = _service(speech)
    assert await service.synthesize("Hello there.") == b"audio"
    assert await service.synthesize("Again, hello.") == b"audio"
    assert ["speed" in call for call in speech.calls] == [True, False, False]


@pytest.mark.anyio
async def test_rejected_speed_on_stream_retries_before_any_audio() -> None:
    speech = _Speech(reject_speed=True)
    service = _service(speech)
    chunks = [c async for c in service.synthesize_stream("Hello there.")]
    assert chunks == [b"aa", b"bb"]
    assert ["speed" in call for call in speech.calls] == [True, False]


@pytest.mark.anyio
async def test_unrelated_bad_request_is_not_swallowed() -> None:
    speech = _Speech(reject_speed=True, reject_with="Invalid voice")
    with pytest.raises(BadRequestError):
        await _service(speech).synthesize("Hello there.")
    assert len(speech.calls) == 1


@pytest.mark.anyio
async def test_preset_clips_are_cached_per_pace() -> None:
    speech = _Speech()
    service = _service(speech)
    normal = await service.prepare_filler_audio("alloy")
    brisk = await service.prepare_filler_audio("alloy", speed=1.2)
    assert set(normal) == set(brisk) == set(VOICE_PRESET_LINES)
    assert len(speech.calls) == 2 * len(VOICE_PRESET_LINES)
    await service.prepare_filler_audio("alloy")
    assert len(speech.calls) == 2 * len(VOICE_PRESET_LINES)
    line = VOICE_PRESET_LINES[0]
    assert service.get_cached_voice_audio("alloy", line) == b"audio"
    assert service.get_cached_voice_audio("alloy", line, speed=1.2) == b"audio"
    assert service.get_cached_voice_audio("alloy", line, speed=0.95) is None


def test_configured_speed_must_stay_in_a_safe_range() -> None:
    assert Settings(openai_tts_speed=1.2).openai_tts_speed == 1.2
    for unsafe in (0.5, 1.5, 3.0):
        with pytest.raises(ValidationError):
            Settings(openai_tts_speed=unsafe)

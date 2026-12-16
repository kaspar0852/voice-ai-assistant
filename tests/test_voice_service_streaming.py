from types import SimpleNamespace
from typing import Any

import pytest

from app.services.voice_service import VoiceService


class _AsyncSdkResponse:
    """Mirrors the installed SDK's AsyncStreamedBinaryAPIResponse: iter_bytes only, no aiter_bytes."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_bytes(self, chunk_size: int | None = None) -> Any:
        for chunk in self._chunks:
            yield chunk


class _StreamingContext:
    def __init__(self, response: _AsyncSdkResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _AsyncSdkResponse:
        return self._response

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _FakeSpeech:
    def __init__(self, chunks: list[bytes]) -> None:
        self.calls: list[dict[str, Any]] = []
        self._chunks = chunks
        self.with_streaming_response = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> _StreamingContext:
        self.calls.append(kwargs)
        return _StreamingContext(_AsyncSdkResponse(self._chunks))


def _service(speech: _FakeSpeech) -> VoiceService:
    service = VoiceService(api_key="test-key", tts_model="gpt-4o-mini-tts", tts_voice="alloy")
    service._client = SimpleNamespace(audio=SimpleNamespace(speech=speech))  # type: ignore[assignment]
    return service


@pytest.mark.anyio
async def test_synthesize_stream_yields_chunks_and_strips_delivery_tag() -> None:
    speech = _FakeSpeech([b"aa", b"", b"bb"])
    chunks = [c async for c in _service(speech).synthesize_stream("[peaceful] Hello there.", voice="marin")]
    assert chunks == [b"aa", b"bb"]
    assert speech.calls[0]["input"] == "Hello there."
    assert speech.calls[0]["voice"] == "marin"
    assert speech.calls[0]["response_format"] == "pcm"


@pytest.mark.anyio
async def test_synthesize_stream_skips_empty_text() -> None:
    speech = _FakeSpeech([b"aa"])
    assert [c async for c in _service(speech).synthesize_stream("[peaceful]")] == []
    assert speech.calls == []

import asyncio
import io
import logging
import re
from collections.abc import AsyncIterator
from typing import Any, Literal

from openai import AsyncOpenAI, BadRequestError

from app.services.llm_service import MissingAPIKeyError

logger = logging.getLogger("ai_front_desk.voice")

AudioFormat = Literal["mp3", "opus", "aac", "flac", "wav", "pcm"]
_MOTION_TAG_RE = re.compile(r"\[(?:peaceful|reassuring|curious|upbeat)\]", re.IGNORECASE)
FILLER_LINES = (
    "Mm, one sec.",
    "Okay, let me check.",
    "Sure, just a moment.",
    "Let me take a look.",
    "All right, one moment.",
    "Okay, I'm looking into that.",
    "Just a moment while I check.",
    "Sure, let me look that up.",
    "Umm, let me have a look.",
    "Hmm, okay, just a sec.",
    "Uh, one moment.",
    "Okay, hang on a sec.",
    "Hmm, let me see.",
    "Right, let me pull that up.",
    "Give me just a second.",
    "Mm-hm, okay, one moment.",
    "Okay, bear with me a second.",
    "Umm, sure, let me see.",
)
QUICK_REPLY_LINES = {
    "greeting": "Hi there. How can I help?",
    "thanks": "You're welcome.",
    "goodbye": "Goodbye, take care.",
}
VOICE_PRESET_LINES = (*FILLER_LINES, *QUICK_REPLY_LINES.values())


class VoiceService:
    """Thin wrapper over OpenAI's AsyncOpenAI STT (transcriptions) and TTS (speech) APIs."""

    def __init__(
        self,
        api_key: str,
        stt_model: str = "gpt-4o-mini-transcribe",
        live_stt_model: str = "gpt-live-transcribe",
        tts_model: str = "gpt-4o-mini-tts",
        tts_voice: str = "alloy",
        tts_speed: float = 1.1,
        tts_instructions: str = (
            "Speak as a warm, grounded dental receptionist talking to one person. "
            "Keep a consistent calm, attentive vocal character, pitch, and pace throughout "
            "each reply; use only subtle natural variation. Make brief check-ins sound like "
            "the same speaker and keep names, dates, and times clear. Use natural punctuation "
            "pauses without inserting extra hesitation. Avoid a polished announcer cadence "
            "or exaggerated emotion."
        ),
    ) -> None:
        self._api_key = api_key
        self._stt_model = stt_model
        self._live_stt_model = live_stt_model
        self._tts_model = tts_model
        self._tts_voice = tts_voice
        self._tts_instructions = tts_instructions
        self._tts_speed = tts_speed
        self._speed_supported = True
        self._client: AsyncOpenAI | None = None
        self._filler_audio: dict[tuple[str, str, float | None, str], bytes] = {}
        self._filler_locks: dict[tuple[str, float | None], asyncio.Lock] = {}

    def _effective_speed(self, speed: float | None) -> float | None:
        if not self._speed_supported:
            return None
        return round(speed if speed is not None else self._tts_speed, 3)

    def _speech_kwargs(
        self, text: str, voice: str | None, response_format: str, speed: float | None
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "input": text,
            "model": self._tts_model,
            "voice": voice or self._tts_voice,
            "response_format": response_format,
        }
        if self._tts_instructions and self._tts_model.startswith("gpt-4o"):
            kwargs["instructions"] = self._tts_instructions
        effective = self._effective_speed(speed)
        if effective is not None:
            kwargs["speed"] = effective
        return kwargs

    def _disable_speed_if_rejected(self, exc: BadRequestError) -> bool:
        if self._speed_supported and "speed" in str(exc).lower():
            self._speed_supported = False
            logger.warning("Speech model rejected the speed setting; continuing without it")
            return True
        return False

    def _get_client(self) -> AsyncOpenAI:
        if not self._api_key or self._api_key == "your-openai-api-key-here":
            raise MissingAPIKeyError(
                "OPENAI_API_KEY is not configured. Set a valid key in .env."
            )
        if self._client is None:
            self._client = AsyncOpenAI(api_key=self._api_key)
        return self._client

    async def open_realtime_transcription(self) -> tuple[Any, Any]:
        """Open a server-side Realtime transcription session for 24 kHz mono PCM."""
        client = self._get_client()
        manager = client.realtime.connect(extra_query={"intent": "transcription"})
        connection = await manager.enter()
        try:
            await connection.send({
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": 24000},
                            "transcription": {
                                "model": self._live_stt_model,
                                "language": "en",
                            },
                            "turn_detection": None,
                        }
                    },
                },
            })
            while True:
                event = await connection.recv()
                event_type = getattr(event, "type", None)
                if event_type in {"session.updated", "transcription_session.updated"}:
                    return manager, connection
                if event_type == "error":
                    raise RuntimeError("Realtime transcription session setup failed.")
        except Exception:
            await manager.__aexit__(None, None, None)
            raise

    async def transcribe(self, audio_bytes: bytes, filename: str = "audio.wav") -> str:
        """Convert spoken audio bytes into a text transcript."""
        if not audio_bytes:
            raise ValueError("Audio payload must not be empty.")
        client = self._get_client()
        buffer = io.BytesIO(audio_bytes)
        result = await client.audio.transcriptions.create(
            file=(filename, buffer),
            model=self._stt_model,
            language="en",
        )
        return (getattr(result, "text", "") or "").strip()

    async def synthesize(
        self,
        text: str,
        response_format: AudioFormat = "mp3",
        voice: str | None = None,
        speed: float | None = None,
    ) -> bytes:
        """Convert reply text into spoken audio bytes."""
        cleaned_text = _MOTION_TAG_RE.sub("", text).strip()
        if not cleaned_text:
            return b""
        client = self._get_client()
        for attempt in range(2):
            kwargs = self._speech_kwargs(cleaned_text, voice, response_format, speed)
            try:
                response = await client.audio.speech.create(**kwargs)
                return response.content
            except BadRequestError as exc:
                if attempt == 0 and self._disable_speed_if_rejected(exc):
                    continue
                raise
        return b""

    async def synthesize_stream(
        self,
        text: str,
        response_format: AudioFormat = "pcm",
        voice: str | None = None,
        speed: float | None = None,
    ) -> AsyncIterator[bytes]:
        """Yield speech bytes as the speech endpoint streams them."""
        cleaned_text = _MOTION_TAG_RE.sub("", text).strip()
        if not cleaned_text:
            return
        client = self._get_client()
        for attempt in range(2):
            kwargs = self._speech_kwargs(cleaned_text, voice, response_format, speed)
            kwargs["stream_format"] = "audio"
            started = False
            try:
                async with client.audio.speech.with_streaming_response.create(**kwargs) as response:
                    async for chunk in response.iter_bytes(chunk_size=4096):
                        if chunk:
                            started = True
                            yield chunk
                return
            except BadRequestError as exc:
                if attempt == 0 and not started and self._disable_speed_if_rejected(exc):
                    continue
                raise

    async def prepare_filler_audio(self, voice: str, speed: float | None = None) -> dict[str, bytes]:
        """Pre-render and cache the short acknowledgments for a tenant voice and pace."""
        effective_speed = self._effective_speed(speed)
        lock = self._filler_locks.setdefault((voice, effective_speed), asyncio.Lock())
        async with lock:
            missing = [
                line for line in VOICE_PRESET_LINES
                if (voice, self._tts_model, effective_speed, line) not in self._filler_audio
            ]
            if missing:
                semaphore = asyncio.Semaphore(5)

                async def render(line: str) -> tuple[str, bytes]:
                    async with semaphore:
                        return line, await self.synthesize(line, voice=voice, speed=speed)

                results = await asyncio.gather(
                    *(render(line) for line in missing),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, BaseException):
                        continue
                    line, audio = result
                    if audio:
                        self._filler_audio[(voice, self._tts_model, self._effective_speed(speed), line)] = audio

        final_speed = self._effective_speed(speed)
        return {
            line: self._filler_audio[(voice, self._tts_model, final_speed, line)]
            for line in VOICE_PRESET_LINES
            if (voice, self._tts_model, final_speed, line) in self._filler_audio
        }

    def get_cached_voice_audio(self, voice: str, text: str, speed: float | None = None) -> bytes | None:
        return self._filler_audio.get((voice, self._tts_model, self._effective_speed(speed), text))

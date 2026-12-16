import asyncio
import base64
import binascii
from contextlib import suppress
import json
import logging
import random
import re
import struct
import time
from typing import Any
from uuid import uuid4
from collections import deque

from fastapi import WebSocket, WebSocketDisconnect

from app.agents.agent import FrontDeskAgent
from app.services.filler_picker import FillerPicker
from app.services.llm_service import MissingAPIKeyError
from app.services.speech_chunker import FirstSentenceSplitter, remaining_after_first_sentence
from app.services.voice_service import AudioFormat, FILLER_LINES, QUICK_REPLY_LINES, VoiceService

_MOTION_TAG_RE = re.compile(r"\[(?:peaceful|reassuring|curious|upbeat)\]", re.IGNORECASE)
logger = logging.getLogger("ai_front_desk.voice")


def _wav_pcm16_mono_24k(pcm: bytes) -> bytes:
    byte_rate = 24000 * 2
    block_align = 2
    data_size = len(pcm)
    return (
        b"RIFF" + struct.pack("<I", 36 + data_size) + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 24000, byte_rate, block_align, 16)
        + b"data" + struct.pack("<I", data_size) + pcm
    )


class VoiceGateway:
    """Full-duplex WebSocket voice session manager with turn-level TTS and barge-in."""

    def __init__(
        self,
        agent: FrontDeskAgent,
        voice_service: VoiceService,
        first_sentence_tts: bool = True,
    ) -> None:
        self._first_sentence_tts = first_sentence_tts
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._agent = agent
        self._voice = voice_service

    async def handle_connection(
        self,
        websocket: WebSocket,
        conversation_id: str | None = None,
        tenant_id: str = "default",
        clinic_name: str | None = None,
        clinic_timezone: str | None = None,
        voice_id: str | None = None,
    ) -> None:
        await websocket.accept()
        filler_audio: dict[str, bytes] = {}
        filler_picker = FillerPicker(FILLER_LINES)
        prepare_fillers = getattr(self._voice, "prepare_filler_audio", None)
        if voice_id and prepare_fillers is not None:

            async def warm_preset_clips() -> None:
                try:
                    filler_audio.update(await prepare_fillers(voice_id))
                except Exception as exc:
                    logger.warning("Could not warm voice acknowledgment clips (%s)", type(exc).__name__)

            warmup_task = asyncio.create_task(warm_preset_clips())
            self._background_tasks.add(warmup_task)
            warmup_task.add_done_callback(self._background_tasks.discard)
        active_cid = conversation_id
        audio_buffer = bytearray()
        capturing_audio = False
        capture_is_pcm = False
        active_task: asyncio.Task[None] | None = None
        send_lock = asyncio.Lock()
        active_turn_starts: dict[str, float] = {}
        playback_starts: dict[str, dict[str, float]] = {}

        async def send_event(payload: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(payload)

        async def cancel_active_task() -> bool:
            nonlocal active_task
            if active_task is None or active_task.done():
                active_task = None
                return False
            active_task.cancel()
            with suppress(asyncio.CancelledError):
                await active_task
            active_task = None
            return True

        realtime_manager: Any = None
        realtime_connection: Any = None
        realtime_reader_task: asyncio.Task[None] | None = None
        pending_transcript_turns: deque[tuple[asyncio.Future[str], dict[str, str]]] = deque()
        transcription_by_item: dict[str, tuple[asyncio.Future[str], dict[str, str]]] = {}

        async def read_realtime_transcripts() -> None:
            nonlocal realtime_connection
            try:
                while realtime_connection is not None:
                    event = await realtime_connection.recv()
                    event_type = getattr(event, "type", None)
                    if event_type == "input_audio_buffer.committed":
                        if pending_transcript_turns:
                            item_id = getattr(event, "item_id", None)
                            if item_id:
                                transcription_by_item[item_id] = pending_transcript_turns.popleft()
                    elif event_type == "conversation.item.input_audio_transcription.delta":
                        item_id = getattr(event, "item_id", None)
                        delta = getattr(event, "delta", "") or ""
                        turn = transcription_by_item.get(item_id)
                        if turn is None and pending_transcript_turns:
                            turn = pending_transcript_turns[0]
                        if turn is not None:
                            turn[1]["hint"] += delta
                        if delta:
                            await send_event({"type": "transcript_delta", "delta": delta})
                    elif event_type == "conversation.item.input_audio_transcription.completed":
                        item_id = getattr(event, "item_id", None)
                        transcript = (getattr(event, "transcript", "") or "").strip()
                        turn = transcription_by_item.pop(item_id, None)
                        if turn is None and pending_transcript_turns:
                            turn = pending_transcript_turns.popleft()
                        if turn is not None and not turn[0].done():
                            turn[0].set_result(transcript)
                    elif event_type == "error":
                        raise RuntimeError("Realtime transcription returned an error.")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Realtime transcription stream stopped (%s)", type(exc).__name__)
                realtime_connection = None
                for future, _state in (*pending_transcript_turns, *transcription_by_item.values()):
                    if not future.done():
                        future.set_exception(RuntimeError("Realtime transcription stopped."))

        try:
            realtime_manager, realtime_connection = await self._voice.open_realtime_transcription()
            realtime_reader_task = asyncio.create_task(read_realtime_transcripts())
        except Exception as exc:
            logger.warning("Realtime transcription unavailable (%s); using committed-file fallback", type(exc).__name__)
            realtime_manager = None
            realtime_connection = None

        async def run_turn(
            *,
            audio_bytes: bytes | None = None,
            transcript_future: asyncio.Future[str] | None = None,
            transcript_hint_state: dict[str, str] | None = None,
            audio_filename: str = "audio.wav",
            text_message: str | None = None,
            response_format: AudioFormat = "mp3",
            confirm_pending: bool | None = None,
            endpoint_silence_ms: int = 0,
            transcript_hint: str = "",
        ) -> None:
            nonlocal active_cid
            turn_started = time.perf_counter()
            transcript_ready: float | None = None
            first_text_ms: float | None = None
            first_model_token_ms: float | None = None
            first_audio_ms: float | None = None
            first_filler_payload_ms: float | None = None
            first_answer_payload_ms: float | None = None
            first_ws_event_ms: float | None = None
            stt_ms = 0.0
            turn_id = uuid4().hex
            active_turn_starts[turn_id] = turn_started
            answer_audio_ready = asyncio.Event()
            filler_suppressed = asyncio.Event()
            audio_order_lock = asyncio.Lock()
            transcript_text: str | None = None
            filler_task: asyncio.Task[None] | None = None

            async def send_turn_event(payload: dict[str, Any]) -> None:
                nonlocal first_ws_event_ms
                await send_event(payload)
                if first_ws_event_ms is None:
                    first_ws_event_ms = round((time.perf_counter() - turn_started) * 1000, 2)

            def log_metrics(status: str, tool_calls: int = 0) -> None:
                now = time.perf_counter()
                logger.info(json.dumps({
                    "event": "voice_turn",
                    "status": status,
                    "stt_ms": round(stt_ms, 2),
                    # End-to-end client-commit latency, including STT for audio input.
                    "commit_to_first_model_token_ms": first_model_token_ms,
                    "transcript_to_first_model_token_ms": (
                        round(max(0.0, first_model_token_ms - stt_ms), 2)
                        if transcript_ready is not None and first_model_token_ms is not None
                        else None
                    ),
                    "time_to_first_response_byte_ms": first_ws_event_ms,
                    "commit_to_first_visible_text_ms": first_text_ms,
                    "commit_to_first_audio_payload_ms": first_audio_ms,
                    "commit_to_first_text_ms": first_text_ms,
                    "commit_to_first_audio_ms": first_audio_ms,
                    "commit_to_first_filler_payload_ms": first_filler_payload_ms,
                    "commit_to_first_answer_payload_ms": first_answer_payload_ms,
                    "commit_to_first_filler_playback_ms": playback_starts.get(turn_id, {}).get("filler"),
                    "commit_to_first_answer_playback_ms": playback_starts.get(turn_id, {}).get("answer"),
                    "endpoint_silence_ms": endpoint_silence_ms,
                    "speech_end_to_first_audio_ms": (
                        round(endpoint_silence_ms + first_audio_ms, 2)
                        if first_audio_ms is not None
                        else None
                    ),
                    "transcript_to_first_text_ms": (
                        round(max(0.0, first_text_ms - stt_ms), 2)
                        if transcript_ready is not None and first_text_ms is not None
                        else None
                    ),
                    "turn_total_ms": round((now - turn_started) * 1000, 2),
                    "tool_calls": tool_calls,
                    "input_kind": "audio" if audio_bytes is not None else "text",
                    "input_audio_bytes": len(audio_bytes or b""),
                    "audio_filename": audio_filename if audio_bytes is not None else None,
                }))

            def is_filler_skip_turn(value: str) -> bool:
                normalized = re.sub(r"[^a-z0-9']+", " ", value.lower()).strip()
                return normalized in {
                    "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
                    "thanks", "thank you", "thanks so much", "thank you so much",
                    "bye", "goodbye", "good bye", "see you", "see you later",
                    "take care", "have a good day", "have a nice day",
                }

            async def maybe_send_filler() -> None:
                nonlocal first_audio_ms, first_filler_payload_ms
                await asyncio.sleep(0.6)
                async with audio_order_lock:
                    if answer_audio_ready.is_set() or filler_suppressed.is_set():
                        return
                    if is_filler_skip_turn(transcript_hint):
                        return
                    if answer_audio_ready.is_set() or filler_suppressed.is_set():
                        return
                    if is_filler_skip_turn(
                        transcript_hint or (transcript_hint_state or {}).get("hint", "") or transcript_text or ""
                    ):
                        return
                    if random.random() < 0.25 or not filler_audio:
                        return
                    line = filler_picker.pick(filler_audio.keys())
                    if line is None:
                        return
                    payload_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                    if first_audio_ms is None:
                        first_audio_ms = payload_ms
                    first_filler_payload_ms = payload_ms
                    await send_turn_event({
                        "type": "audio_delta",
                        "turn_id": turn_id,
                        "kind": "filler",
                        "filler_id": line,
                        "text": line,
                        "audio_format": "mp3",
                        "audio_base64": base64.b64encode(filler_audio[line]).decode("ascii"),
                    })

            try:
                if transcript_future is not None:
                    filler_task = asyncio.create_task(maybe_send_filler())
                    stt_started = time.perf_counter()
                    try:
                        transcript = await transcript_future
                    except Exception:
                        transcript = await self._voice.transcribe(
                            _wav_pcm16_mono_24k(audio_bytes or b""), filename="recording.wav"
                        )
                    stt_ms = (time.perf_counter() - stt_started) * 1000
                    if not transcript:
                        filler_suppressed.set()
                        await send_turn_event({"type": "error", "detail": "Could not transcribe any speech from audio."})
                        log_metrics("empty_transcript")
                        return
                    transcript_text = transcript
                    if is_filler_skip_turn(transcript):
                        filler_suppressed.set()
                    await send_turn_event({"type": "transcript", "text": transcript})
                    message = transcript
                elif audio_bytes is not None:
                    filler_task = asyncio.create_task(maybe_send_filler())
                    stt_started = time.perf_counter()
                    stt_payload = _wav_pcm16_mono_24k(audio_bytes) if audio_filename == "recording.wav" else audio_bytes
                    transcript = await self._voice.transcribe(
                        stt_payload,
                        filename=audio_filename,
                    )
                    stt_ms = (time.perf_counter() - stt_started) * 1000
                    if not transcript:
                        filler_suppressed.set()
                        await send_turn_event(
                            {"type": "error", "detail": "Could not transcribe any speech from audio."}
                        )
                        log_metrics("empty_transcript")
                        return
                    transcript_text = transcript
                    if is_filler_skip_turn(transcript):
                        filler_suppressed.set()
                    await send_turn_event({"type": "transcript", "text": transcript})
                    message = transcript
                elif text_message:
                    message = text_message
                else:
                    await send_turn_event({"type": "error", "detail": "Empty voice turn input."})
                    log_metrics("empty_input")
                    return
                transcript_ready = time.perf_counter()

                done_result = None
                tts_queue: asyncio.Queue[str | None] = asyncio.Queue()
                splitter = FirstSentenceSplitter() if self._first_sentence_tts else None

                async def tts_worker() -> None:
                    nonlocal first_audio_ms, first_answer_payload_ms
                    while True:
                        item = await tts_queue.get()
                        try:
                            if item is None:
                                return
                            cleaned = _MOTION_TAG_RE.sub("", item).strip()
                            if not cleaned:
                                continue
                            stream_speech = getattr(self._voice, "synthesize_stream", None)
                            if stream_speech is not None:
                                sequence = 0
                                stream_id = uuid4().hex
                                started_stream = False
                                async for audio_chunk in stream_speech(
                                    cleaned,
                                    response_format="pcm",
                                    **({"voice": voice_id} if voice_id else {}),
                                ):
                                    if not audio_chunk:
                                        continue
                                    answer_audio_ready.set()
                                    async with audio_order_lock:
                                        if not started_stream:
                                            started_stream = True
                                            await send_turn_event({
                                                "type": "audio_stream_start",
                                                "turn_id": turn_id,
                                                "stream_id": stream_id,
                                                "kind": "answer",
                                                "text": cleaned,
                                                "audio_format": "pcm",
                                                "sample_rate": 24000,
                                            })
                                        if first_audio_ms is None:
                                            first_audio_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                                        if first_answer_payload_ms is None:
                                            first_answer_payload_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                                        await send_turn_event({
                                            "type": "audio_stream_chunk",
                                            "turn_id": turn_id,
                                            "stream_id": stream_id,
                                            "sequence": sequence,
                                            "audio_base64": base64.b64encode(audio_chunk).decode("ascii"),
                                        })
                                    sequence += 1
                                if started_stream:
                                    await send_turn_event({
                                        "type": "audio_stream_end",
                                        "turn_id": turn_id,
                                        "stream_id": stream_id,
                                    })
                            else:
                                audio_out = await self._voice.synthesize(
                                    cleaned,
                                    response_format=response_format,
                                    **({"voice": voice_id} if voice_id else {}),
                                )
                                answer_audio_ready.set()
                                if not audio_out:
                                    continue
                                async with audio_order_lock:
                                    if first_audio_ms is None:
                                        first_audio_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                                    if first_answer_payload_ms is None:
                                        first_answer_payload_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                                    await send_turn_event(
                                        {
                                            "type": "audio_delta",
                                            "turn_id": turn_id,
                                            "kind": "answer",
                                            "text": cleaned,
                                            "audio_format": response_format,
                                            "audio_base64": base64.b64encode(audio_out).decode("ascii"),
                                        }
                                    )
                        finally:
                            tts_queue.task_done()

                tts_task = asyncio.create_task(tts_worker())
                try:
                    async for event in self._agent.handle_message_stream(
                        message=message,
                        conversation_id=active_cid,
                        confirm_pending=confirm_pending,
                        voice_mode=True,
                        tenant_id=tenant_id,
                        clinic_name=clinic_name,
                        clinic_timezone=clinic_timezone,
                    ):
                        if event["type"] == "text_delta":
                            delta = event["delta"]
                            if first_model_token_ms is None:
                                first_model_token_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                            if first_text_ms is None:
                                first_text_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                            await send_turn_event({"type": "text_delta", "delta": delta})
                            if splitter is not None and not event.get("final"):
                                early_sentence = splitter.feed(delta, event.get("request_index"))
                                if early_sentence:
                                    tts_queue.put_nowait(early_sentence)
                        elif event["type"] == "tool_wait":
                            # The gateway owns acknowledgments, so tool waits don't
                            # enqueue a second spoken filler.
                            pass
                        elif event["type"] == "done":
                            done_result = event["result"]

                    # Synthesize the completed answer in one request so the TTS model
                    # keeps its phrasing and vocal delivery continuous across sentences.
                    if done_result is not None and done_result.reply.strip():
                        preset_text = QUICK_REPLY_LINES.get(done_result.preset_audio_id or "")
                        if preset_text and preset_text in filler_audio:
                            answer_audio_ready.set()
                            async with audio_order_lock:
                                payload_ms = round((time.perf_counter() - turn_started) * 1000, 2)
                                if first_audio_ms is None:
                                    first_audio_ms = payload_ms
                                first_answer_payload_ms = payload_ms
                                await send_turn_event({
                                    "type": "audio_delta",
                                    "turn_id": turn_id,
                                    "kind": "answer",
                                    "text": preset_text,
                                    "audio_format": "mp3",
                                    "audio_base64": base64.b64encode(filler_audio[preset_text]).decode("ascii"),
                                })
                        else:
                            remaining = remaining_after_first_sentence(
                                done_result.reply, splitter.spoken if splitter is not None else ""
                            )
                            if remaining.strip():
                                tts_queue.put_nowait(remaining)
                    tts_queue.put_nowait(None)
                    await tts_task
                finally:
                    if filler_task is not None and not filler_task.done():
                        filler_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await filler_task
                    if not tts_task.done():
                        tts_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await tts_task

                if done_result is not None:
                    active_cid = done_result.conversation_id
                    log_metrics("ok", done_result.tool_calls_executed)
                    await send_turn_event(
                        {
                            "type": "turn_done",
                            "conversation_id": done_result.conversation_id,
                            "reply": done_result.reply,
                            "tool_calls_executed": done_result.tool_calls_executed,
                            "pending_action": done_result.pending_action,
                        }
                    )
            except asyncio.CancelledError:
                log_metrics("interrupted")
                raise
            except MissingAPIKeyError as exc:
                log_metrics("missing_api_key")
                await send_turn_event({"type": "error", "detail": str(exc)})
            except Exception as exc:
                log_metrics("error")
                await send_turn_event({"type": "error", "detail": str(exc)})
            finally:
                if filler_task is not None and not filler_task.done():
                    filler_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await filler_task

        await send_event({"type": "session_ready", "conversation_id": active_cid})

        try:
            while True:
                msg = await websocket.receive_json()
                event_type = msg.get("type")

                if event_type == "audio_playback_started":
                    playback_turn_id = str(msg.get("turn_id", ""))
                    playback_kind = str(msg.get("kind", ""))
                    turn_started_at = active_turn_starts.get(playback_turn_id)
                    if turn_started_at is not None and playback_kind in {"filler", "answer"}:
                        elapsed_ms = round((time.perf_counter() - turn_started_at) * 1000, 2)
                        playback_starts.setdefault(playback_turn_id, {}).setdefault(playback_kind, elapsed_ms)
                        logger.info(json.dumps({
                            "event": "voice_audio_playback_started",
                            "turn_id": playback_turn_id,
                            "kind": playback_kind,
                            "commit_to_playback_ms": elapsed_ms,
                        }))

                elif event_type == "audio_chunk":
                    raw_b64 = msg.get("audio_base64", "")
                    try:
                        chunk = base64.b64decode(raw_b64, validate=True)
                    except (binascii.Error, ValueError):
                        await send_event({"type": "error", "detail": "Invalid base64 audio chunk."})
                        continue
                    # Legacy clients may send encoded clips without a VAD start event.
                    audio_buffer.extend(chunk)

                elif event_type == "pcm_audio_chunk":
                    raw_b64 = msg.get("audio_base64", "")
                    try:
                        chunk = base64.b64decode(raw_b64, validate=True)
                    except (binascii.Error, ValueError):
                        await send_event({"type": "error", "detail": "Invalid base64 PCM chunk."})
                        continue
                    if capturing_audio:
                        capture_is_pcm = True
                        audio_buffer.extend(chunk)
                        if realtime_connection is not None:
                            try:
                                await realtime_connection.send({"type": "input_audio_buffer.append", "audio": raw_b64})
                            except Exception as exc:
                                logger.warning("Could not append realtime audio (%s)", type(exc).__name__)

                elif event_type in ("speech_started", "interrupt"):
                    was_cancelled = await cancel_active_task()
                    if event_type == "speech_started":
                        audio_buffer.clear()
                        capture_is_pcm = False
                        capturing_audio = True
                        if realtime_connection is not None:
                            try:
                                await realtime_connection.send({"type": "input_audio_buffer.clear"})
                            except Exception:
                                pass
                    await send_event({"type": "interrupted", "cancelled": was_cancelled})

                elif event_type == "commit_audio":
                    if not audio_buffer:
                        await send_event({"type": "error", "detail": "No audio buffered to commit."})
                        capturing_audio = False
                        continue
                    await cancel_active_task()
                    payload = bytes(audio_buffer)
                    was_pcm = capture_is_pcm
                    audio_buffer.clear()
                    capturing_audio = False
                    capture_is_pcm = False
                    transcript_future: asyncio.Future[str] | None = None
                    transcript_hint_state: dict[str, str] | None = None
                    if realtime_connection is not None:
                        transcript_future = asyncio.get_running_loop().create_future()
                        transcript_hint_state = {"hint": ""}
                        pending_transcript_turns.append((transcript_future, transcript_hint_state))
                        try:
                            await realtime_connection.send({"type": "input_audio_buffer.commit"})
                        except Exception as exc:
                            logger.warning("Could not commit realtime audio (%s)", type(exc).__name__)
                            transcript_future.set_exception(RuntimeError("Realtime commit failed"))
                    active_task = asyncio.create_task(
                        run_turn(
                            audio_bytes=payload,
                            transcript_future=transcript_future,
                            transcript_hint_state=transcript_hint_state,
                            audio_filename="recording.wav" if was_pcm else msg.get("audio_filename", "audio.wav"),
                            response_format=msg.get("response_format", "mp3"),
                            confirm_pending=msg.get("confirm_pending"),
                            endpoint_silence_ms=int(msg.get("endpoint_silence_ms", 0) or 0),
                            transcript_hint=str(msg.get("transcript_hint", "") or ""),
                        )
                    )

                elif event_type == "discard_audio":
                    audio_buffer.clear()
                    capturing_audio = False
                    capture_is_pcm = False
                    if realtime_connection is not None:
                        try:
                            await realtime_connection.send({"type": "input_audio_buffer.clear"})
                        except Exception:
                            pass

                elif event_type == "text_input":
                    text_val = (msg.get("message") or "").strip()
                    if not text_val:
                        await send_event({"type": "error", "detail": "Empty text_input message."})
                        continue
                    await cancel_active_task()
                    active_task = asyncio.create_task(
                        run_turn(
                            text_message=text_val,
                            response_format=msg.get("response_format", "mp3"),
                            confirm_pending=msg.get("confirm_pending"),
                        )
                    )

                else:
                    await send_event(
                        {"type": "error", "detail": f"Unknown event type: {event_type}"}
                    )
        except WebSocketDisconnect:
            await cancel_active_task()
            if realtime_reader_task is not None:
                realtime_reader_task.cancel()
                with suppress(asyncio.CancelledError):
                    await realtime_reader_task
            if realtime_manager is not None:
                with suppress(Exception):
                    await realtime_manager.__aexit__(None, None, None)

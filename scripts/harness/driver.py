from __future__ import annotations

import base64
from collections.abc import Callable
import time
from typing import Any

from scripts.harness.fixtures import PCM_BYTES_PER_SECOND
from scripts.harness.metrics import TurnResult, word_error_rate
from scripts.harness.scenarios import Scenario

CHUNK_MS = 100
CHUNK_BYTES = PCM_BYTES_PER_SECOND * CHUNK_MS // 1000
END_SILENCE_MS = 500


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def run_turn(
    ws: Any,
    scenario: Scenario,
    pcm: bytes,
    repeat: int,
    sleep: Callable[[float], None] = time.sleep,
    mode: str = "cascade",
) -> TurnResult:
    result = TurnResult(scenario_id=scenario.id, repeat=repeat)
    last_chunk_ms: float | None = None
    ws.send_json({"type": "speech_started"})
    for offset in range(0, len(pcm), CHUNK_BYTES):
        ws.send_json({"type": "pcm_audio_chunk", "audio_base64": _b64(pcm[offset:offset + CHUNK_BYTES])})
        sleep(CHUNK_MS / 1000)
    speech_ended_at = time.perf_counter()
    silence = bytes(CHUNK_BYTES)
    for _ in range(END_SILENCE_MS // CHUNK_MS):
        ws.send_json({"type": "pcm_audio_chunk", "audio_base64": _b64(silence)})
        sleep(CHUNK_MS / 1000)
    if mode == "cascade":
        ws.send_json({"type": "commit_audio", "endpoint_silence_ms": END_SILENCE_MS})
    else:
        ws.send_json({"type": "speech_ended", "endpoint_silence_ms": END_SILENCE_MS})

    while True:
        event = ws.receive_json()
        elapsed = (time.perf_counter() - speech_ended_at) * 1000.0
        kind = event["type"]
        if kind == "transcript":
            result.transcript = event.get("text", "")
            result.transcript_ms = result.transcript_ms if result.transcript_ms is not None else elapsed
        elif kind == "text_delta":
            if result.first_text_ms is None:
                result.first_text_ms = elapsed
        elif kind == "audio_delta":
            if result.first_sound_ms is None:
                result.first_sound_ms = elapsed
            if event.get("kind") == "filler":
                result.filler_played = True
            elif result.answer_audio_ms is None:
                result.answer_audio_ms = elapsed
        elif kind == "audio_stream_start" and event.get("kind") == "answer":
            if result.first_sound_ms is None:
                result.first_sound_ms = elapsed
            if result.answer_audio_ms is None:
                result.answer_audio_ms = elapsed
        elif kind == "audio_stream_chunk":
            if last_chunk_ms is not None:
                result.max_gap_ms = max(result.max_gap_ms, elapsed - last_chunk_ms)
            last_chunk_ms = elapsed
            result.spoken_seconds += len(base64.b64decode(event["audio_base64"])) / PCM_BYTES_PER_SECOND
        elif kind == "error":
            result.error = str(event.get("detail", "error"))
            result.done_ms = elapsed
            break
        elif kind == "turn_done":
            result.done_ms = elapsed
            result.reply = event.get("reply", "")
            result.tools_executed = int(event.get("tool_calls_executed", 0))
            result.pending = event.get("pending_action") is not None
            break
    if result.transcript:
        result.wer = word_error_rate(scenario.text, result.transcript)
    return result

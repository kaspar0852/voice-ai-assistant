from __future__ import annotations

import asyncio
from array import array
import base64
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect

from app.config import Settings
from app.services import call_log
from app.services.clinic_profile import current_profile_or_none, live_facts
from app.services.tenant_context import tenant_scope
from app.services.live_actions import ActionGate, GateOutcome
from app.services.live_client import (
    LiveConnection,
    LiveUnavailable,
    build_session_start,
    connect_live,
    open_live_session,
)
from app.services.live_prompts import build_live_instructions
from app.tools.definitions import TOOLS, tools_for

logger = logging.getLogger("front_desk.live")
TRAILING_SILENCE_MS = 700
TRANSCRIPT_GRACE_SECONDS = 0.8
RESULT_WAIT_SECONDS = 5.0
DELEGATION_STALE_SECONDS = 20.0
WATCH_INTERVAL_SECONDS = 0.05
SAMPLE_RATE = 24000
SILENCE_PEAK = 400


def is_silent_frame(delta_b64: str) -> bool:
    try:
        samples = array("h")
        samples.frombytes(base64.b64decode(delta_b64)[: len(base64.b64decode(delta_b64)) // 2 * 2])
    except ValueError:
        return True
    return not samples or max(max(samples), -min(samples)) < SILENCE_PEAK


@dataclass
class LiveMetrics:
    started_at: float
    turns: int = 0
    delegations: int = 0
    tool_calls: int = 0
    errors: int = 0
    delegation_ms: list[float] = field(default_factory=list)
    first_audio_ms: list[float] = field(default_factory=list)
    end_reason: str = "closed"


class LiveCall:
    def __init__(
        self,
        websocket: WebSocket,
        connection: LiveConnection,
        gate: ActionGate,
        conversation_id: str,
        settings: Settings,
        clock: Any,
    ) -> None:
        self.ws = websocket
        self.live = connection
        self.gate = gate
        self.conversation_id = conversation_id
        self.cfg = settings
        self.clock = clock
        self.metrics = LiveMetrics(started_at=clock())
        self.capturing = False
        self.utterance: list[str] = []
        self.utterance_open = False
        self.utterance_ended_at: float | None = None
        self.last_input_delta_at = 0.0
        self.caller_ended_at: float | None = None
        self.stream_id: str | None = None
        self.sequence = 0
        self.reply_parts: list[str] = []
        self.last_output_at = 0.0
        self.first_audio_recorded = False
        self.turn_tools = 0
        self.claim_corrected = False
        self.delegations_in_flight: dict[str, float] = {}
        self.last_caller_audio_at = clock()
        self.delegation_done_at: float | None = None
        self.stop = asyncio.Event()

    async def to_browser(self, payload: dict[str, Any]) -> None:
        with suppress(Exception):
            await self.ws.send_json(payload)

    async def end_audio_stream(self) -> None:
        if self.stream_id is not None:
            await self.to_browser({"type": "audio_stream_end", "turn_id": self.conversation_id, "stream_id": self.stream_id})
            self.stream_id = None

    async def interrupt(self) -> None:
        had_output = self.stream_id is not None or bool(self.reply_parts)
        await self.end_audio_stream()
        self.reply_parts.clear()
        self.turn_tools = 0
        self.claim_corrected = False
        await self.to_browser({"type": "interrupted", "cancelled": had_output})

    async def handle_browser(self) -> None:
        while True:
            msg = await self.ws.receive_json()
            kind = msg.get("type")
            if kind == "pcm_audio_chunk":
                self.last_caller_audio_at = self.clock()
                try:
                    base64.b64decode(msg.get("audio_base64", ""), validate=True)
                except ValueError:
                    await self.to_browser({"type": "error", "detail": "Invalid base64 PCM chunk."})
                    continue
                await self.live.send({"type": "session.input_audio.append", "audio": msg["audio_base64"]})
            elif kind in ("speech_started", "interrupt"):
                self.last_caller_audio_at = self.clock()
                if kind == "speech_started":
                    self.capturing = True
                    self.utterance, self.utterance_open, self.utterance_ended_at = [], True, None
                await self.interrupt()
            elif kind in ("commit_audio", "speech_ended"):
                self.capturing = False
                self.caller_ended_at = self.clock()
                self.utterance_ended_at = self.caller_ended_at
                self.first_audio_recorded = False
                silence = base64.b64encode(bytes(SAMPLE_RATE * 2 * TRAILING_SILENCE_MS // 1000)).decode("ascii")
                await self.live.send({"type": "session.input_audio.append", "audio": silence})
            elif kind == "discard_audio":
                self.capturing = False
                self.utterance_open = False
            elif kind == "confirm_pending":
                outcome = await self.gate.resolve(bool(msg.get("approved", msg.get("confirm"))))
                await self.apply_outcome(outcome)
            elif kind == "audio_playback_started":
                continue
            else:
                await self.to_browser({"type": "error", "detail": f"Unsupported event in live voice mode: {kind}"})

    async def apply_outcome(self, outcome: GateOutcome | None) -> None:
        if outcome is None:
            return
        if outcome.kind == "executed":
            self.turn_tools += 1
            self.metrics.tool_calls += 1
        await self.live.send(
            {"type": "session.commentary.append", "content": outcome.note_for_voice, "delegation_id": None}
        )

    async def handle_live(self) -> None:
        async for event in self.live.events():
            kind = event.get("type", "")
            if kind == "session.output_audio.delta":
                await self.on_audio(event.get("delta", ""))
            elif kind == "session.output_transcript.delta":
                delta = event.get("delta", "")
                if delta and not self.capturing:
                    self.reply_parts.append(delta)
                    self.last_output_at = self.clock()
                    self.delegation_done_at = None
                    await self.to_browser({"type": "text_delta", "delta": delta})
                    await self.correct_false_claim()
            elif kind == "session.input_transcript.delta":
                self.last_input_delta_at = self.clock()
                if self.utterance_open and event.get("delta"):
                    self.utterance.append(event["delta"])
            elif kind == "session.delegation.created":
                delegation = event.get("delegation", {})
                self.delegations_in_flight[delegation.get("id", "")] = self.clock()
                self.metrics.delegations += 1
            elif kind == "response.event":
                await self.on_backend_event(event)
            elif kind == "error":
                self.metrics.errors += 1
                logger.warning(json.dumps({"event": "live_error", "code": (event.get("error") or {}).get("code")}))
                await self.to_browser({"type": "error", "detail": "The voice session had a problem."})
            elif kind == "session.closed":
                self.metrics.end_reason = (event.get("reason") or "closed")
                return

    async def correct_false_claim(self) -> None:
        if self.claim_corrected:
            return
        outcome = await self.gate.check_spoken("".join(self.reply_parts))
        if outcome is not None:
            self.claim_corrected = True
            await self.apply_outcome(outcome)

    async def on_audio(self, delta_b64: str) -> None:
        if not delta_b64 or self.capturing:
            return
        now = self.clock()
        silent = is_silent_frame(delta_b64)
        if silent and self.stream_id is None:
            return
        if not silent:
            self.last_output_at = now
            self.delegation_done_at = None
        if self.stream_id is None:
            self.stream_id = uuid4().hex
            self.sequence = 0
            if self.caller_ended_at is not None and not self.first_audio_recorded:
                self.first_audio_recorded = True
                self.metrics.first_audio_ms.append((now - self.caller_ended_at) * 1000)
            await self.to_browser({
                "type": "audio_stream_start", "turn_id": self.conversation_id, "stream_id": self.stream_id,
                "kind": "answer", "text": "", "audio_format": "pcm", "sample_rate": SAMPLE_RATE,
            })
        await self.to_browser({
            "type": "audio_stream_chunk", "turn_id": self.conversation_id, "stream_id": self.stream_id,
            "sequence": self.sequence, "audio_base64": delta_b64,
        })
        self.sequence += 1

    async def on_backend_event(self, envelope: dict[str, Any]) -> None:
        nested = envelope.get("event") or {}
        delegation_id = envelope.get("delegation_id", "")
        if nested.get("type") == "response.output_item.done":
            item = nested.get("item") or {}
            if item.get("type") == "function_call":
                await self.run_backend_tool(delegation_id, item)
        elif nested.get("type") in ("response.completed", "response.failed"):
            started = self.delegations_in_flight.pop(delegation_id, None)
            if started is not None:
                self.metrics.delegation_ms.append((self.clock() - started) * 1000)
            self.last_output_at = self.clock()
            self.delegation_done_at = self.last_output_at

    async def run_backend_tool(self, delegation_id: str, item: dict[str, Any]) -> None:
        output, executed = await self.gate.run_backend_call(item.get("name", ""), item.get("arguments", "{}"))
        if executed:
            self.turn_tools += 1
            self.metrics.tool_calls += 1
        await self.live.send({
            "type": "response.item.create",
            "item": {"type": "function_call_output", "call_id": item.get("call_id"), "output": output},
        })
        await self.live.send({"type": "response.create"})
        self.delegations_in_flight.setdefault(delegation_id, self.clock())
        self.delegation_done_at = None

    async def watch(self) -> None:
        silence = self.cfg.live_response_silence_seconds
        while not self.stop.is_set():
            await asyncio.sleep(WATCH_INTERVAL_SECONDS)
            now = self.clock()
            await self.finalize_utterance(now)
            for key, started in list(self.delegations_in_flight.items()):
                if now - started >= DELEGATION_STALE_SECONDS:
                    del self.delegations_in_flight[key]
            waiting_for_result = self.delegation_done_at is not None and now - self.delegation_done_at < RESULT_WAIT_SECONDS
            if (self.stream_id is not None or self.reply_parts) and not self.delegations_in_flight and not waiting_for_result and now - self.last_output_at >= silence:
                await self.finish_turn()
            if now - self.metrics.started_at >= self.cfg.live_max_session_seconds:
                self.metrics.end_reason = "max_duration"
                return
            if now - self.last_caller_audio_at >= self.cfg.live_idle_timeout_seconds:
                self.metrics.end_reason = "idle"
                return

    async def finalize_utterance(self, now: float) -> None:
        if not self.utterance_open or self.utterance_ended_at is None:
            return
        quiet = now - max(self.last_input_delta_at, self.utterance_ended_at)
        if quiet < TRANSCRIPT_GRACE_SECONDS:
            return
        text = "".join(self.utterance).strip()
        self.utterance_open = False
        self.utterance = []
        if not text:
            return
        await self.to_browser({"type": "transcript", "text": text})
        await call_log.record_message(self.conversation_id, "live", "user", text, self.gate.tenant_id)
        await self.apply_outcome(await self.gate.hear_caller(text))

    async def finish_turn(self) -> None:
        await self.end_audio_stream()
        self.delegation_done_at = None
        reply = "".join(self.reply_parts).strip()
        self.reply_parts = []
        self.claim_corrected = False
        if reply:
            await call_log.record_message(self.conversation_id, "live", "assistant", reply, self.gate.tenant_id)
        self.metrics.turns += 1
        await self.to_browser({
            "type": "turn_done",
            "conversation_id": self.conversation_id,
            "reply": reply,
            "tool_calls_executed": self.turn_tools,
            "pending_action": await self.gate.pending_public(),
        })
        self.turn_tools = 0


class LiveGateway:
    def __init__(
        self, agent: Any, settings: Settings, connector: Any = connect_live, clock: Any = time.monotonic, clinic_facts: str = ""
    ) -> None:
        self._clinic_facts = clinic_facts
        self._agent = agent
        self._cfg = settings
        self._connector = connector
        self._clock = clock
        self._active = 0

    @property
    def active_sessions(self) -> int:
        return self._active

    def has_capacity(self) -> bool:
        return self._active < self._cfg.live_max_concurrent_sessions

    async def handle_connection(
        self,
        websocket: WebSocket,
        conversation_id: str | None = None,
        tenant_id: str = "default",
        clinic_name: str | None = None,
        clinic_timezone: str | None = None,
        voice_id: str | None = None,
        custom_voice_id: str | None = None,
    ) -> bool:
        if not self.has_capacity():
            logger.warning(json.dumps({"event": "live_unavailable", "reason": "capacity"}))
            return False
        cfg = self._cfg
        clinic = clinic_name or cfg.clinic_name
        voice: Any = {"id": custom_voice_id or cfg.openai_live_custom_voice_id} if (custom_voice_id or cfg.openai_live_custom_voice_id) else cfg.openai_live_voice
        with tenant_scope(tenant_id):
            profile = await current_profile_or_none()
        start = build_session_start(
            model=cfg.openai_live_model,
            instructions=build_live_instructions(clinic, speak_first=cfg.live_speak_first, clinic_facts=live_facts(profile, self._clinic_facts)),
            voice=voice,
            delegate_model=cfg.openai_live_delegate_model,
            backend_instructions=self._agent.build_instructions(
                voice_mode=True, clinic_name=clinic, clinic_timezone=clinic_timezone, profile=profile
            ),
            tools=tools_for(profile.service_ids) if profile and profile.configured else TOOLS,
        )
        self._active += 1
        try:
            try:
                connection, _ = await open_live_session(self._connector, cfg.openai_api_key, start)
            except LiveUnavailable as exc:
                logger.warning(json.dumps({"event": "live_unavailable", "reason": str(exc)[:120]}))
                return False
            await websocket.accept()
            cid = self._agent.store.ensure_conversation(conversation_id, tenant_id=tenant_id)
            call = LiveCall(websocket, connection, ActionGate(self._agent, cid, tenant_id), cid, cfg, self._clock)
            await call.to_browser({"type": "session_ready", "conversation_id": cid})
            await self._run(call)
            return True
        finally:
            self._active -= 1

    async def _run(self, call: LiveCall) -> None:
        tasks = {
            asyncio.create_task(call.handle_browser()): "browser",
            asyncio.create_task(call.handle_live()): "live",
            asyncio.create_task(call.watch()): "watch",
        }
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if tasks[task] == "browser" and isinstance(exc, WebSocketDisconnect):
                call.metrics.end_reason = "caller_hung_up"
            elif tasks[task] == "live" and exc is None and call.metrics.end_reason == "closed":
                call.metrics.end_reason = "live_closed"
            elif exc is not None and not isinstance(exc, WebSocketDisconnect):
                call.metrics.end_reason = f"error:{type(exc).__name__}"
        call.stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        with suppress(Exception):
            await call.live.send({"type": "session.close"})
        with suppress(Exception):
            await call.live.close()
        if call.metrics.end_reason in {"idle", "max_duration"}:
            await call.to_browser({"type": "session_ended", "reason": call.metrics.end_reason})
        self._log_session(call)

    def _log_session(self, call: LiveCall) -> None:
        m = call.metrics
        seconds = self._clock() - m.started_at
        def p50(values: list[float]) -> float | None:
            return round(sorted(values)[len(values) // 2]) if values else None
        logger.info(json.dumps({
            "event": "live_session",
            "seconds": round(seconds, 1),
            "estimated_cost_usd": round(seconds / 60 * self._cfg.live_active_dollars_per_minute, 4),
            "turns": m.turns, "delegations": m.delegations, "tool_calls": m.tool_calls, "errors": m.errors,
            "delegation_ms_p50": p50(m.delegation_ms), "first_audio_ms_p50": p50(m.first_audio_ms),
            "end_reason": m.end_reason,
        }))

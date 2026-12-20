from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import time
from typing import Any

import httpx

from app.config import Settings
from app.services import call_log
from app.services.clinic_profile import current_profile_or_none, live_facts
from app.services.tenant_context import tenant_scope
from app.services.live_actions import ActionGate, GateOutcome
from app.services.live_client import (
    LIVE_URL,
    LiveConnection,
    LiveUnavailable,
    build_session_config,
    connect_live_sideband,
)
from app.services.live_prompts import build_live_instructions
from app.tools.definitions import TOOLS, tools_for

logger = logging.getLogger("front_desk.live")
UTTERANCE_QUIET_SECONDS = 1.0
WATCH_INTERVAL_SECONDS = 0.1


class SidebandCall:
    """Server side of a WebRTC call: runs tools and the confirmation gate while the browser owns the audio."""

    def __init__(self, connection: LiveConnection, gate: ActionGate, tenant_id: str, cfg: Settings, clock: Any) -> None:
        self.live = connection
        self.gate = gate
        self.tenant_id = tenant_id
        self.cfg = cfg
        self.clock = clock
        self.started_at = clock()
        self.last_transcript_at = self.started_at
        self.utterance: list[str] = []
        self.assistant_parts: list[str] = []
        self.claim_corrected = False
        self.last_delta_at: float | None = None
        self.seen_events: set[str] = set()
        self.seen_calls: set[str] = set()
        self.delegations: dict[str, float] = {}
        self.delegation_ms: list[float] = []
        self.tool_calls = 0
        self.errors = 0
        self.end_reason = "closed"
        self.ended = asyncio.Event()

    async def run(self) -> None:
        reader = asyncio.create_task(self._read())
        watcher = asyncio.create_task(self._watch())
        await asyncio.wait({reader, watcher}, return_when=asyncio.FIRST_COMPLETED)
        for task in (reader, watcher):
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        with suppress(Exception):
            await self.live.send({"type": "session.close"})
        with suppress(Exception):
            await self.live.close()
        with suppress(Exception):
            await self._flush_assistant()
        self.ended.set()
        seconds = self.clock() - self.started_at
        logger.info(json.dumps({
            "event": "live_session", "transport": "webrtc", "seconds": round(seconds, 1),
            "estimated_cost_usd": round(seconds / 60 * self.cfg.live_active_dollars_per_minute, 4),
            "delegations": len(self.delegation_ms), "tool_calls": self.tool_calls, "errors": self.errors,
            "delegation_ms_p50": round(sorted(self.delegation_ms)[len(self.delegation_ms) // 2]) if self.delegation_ms else None,
            "end_reason": self.end_reason,
        }))

    async def _read(self) -> None:
        async for event in self.live.events():
            event_id = event.get("event_id")
            if event_id:
                if event_id in self.seen_events:
                    continue
                self.seen_events.add(event_id)
            kind = event.get("type", "")
            if kind == "session.input_transcript.delta" and event.get("delta"):
                self.utterance.append(event["delta"])
                self.last_delta_at = self.last_transcript_at = self.clock()
            elif kind == "session.output_transcript.delta":
                self.last_transcript_at = self.clock()
                if event.get("delta"):
                    self.assistant_parts.append(event["delta"])
                    await self._correct_false_claim()
            elif kind == "session.delegation.created":
                self.delegations[(event.get("delegation") or {}).get("id", "")] = self.clock()
            elif kind == "response.event":
                await self._on_backend_event(event)
            elif kind == "error":
                self.errors += 1
                logger.warning(json.dumps({"event": "live_error", "code": (event.get("error") or {}).get("code")}))
            elif kind == "session.closed":
                self.end_reason = event.get("reason") or "closed"
                return

    async def _on_backend_event(self, envelope: dict[str, Any]) -> None:
        nested = envelope.get("event") or {}
        delegation_id = envelope.get("delegation_id", "")
        if nested.get("type") == "response.output_item.done":
            item = nested.get("item") or {}
            call_id = item.get("call_id")
            if item.get("type") == "function_call" and call_id not in self.seen_calls:
                self.seen_calls.add(call_id)
                output, executed = await self.gate.run_backend_call(item.get("name", ""), item.get("arguments", "{}"))
                self.tool_calls += int(executed)
                await self.live.send({"type": "response.item.create", "item": {"type": "function_call_output", "call_id": call_id, "output": output}})
                await self.live.send({"type": "response.create"})
        elif nested.get("type") in ("response.completed", "response.failed"):
            started = self.delegations.pop(delegation_id, None)
            if started is not None:
                self.delegation_ms.append((self.clock() - started) * 1000)

    async def apply_outcome(self, outcome: GateOutcome | None) -> None:
        if outcome is None:
            return
        if outcome.kind == "executed":
            self.tool_calls += 1
        await self.live.send({"type": "session.commentary.append", "content": outcome.note_for_voice, "delegation_id": None})

    async def confirm(self, approved: bool) -> bool:
        outcome = await self.gate.resolve(approved)
        await self.apply_outcome(outcome)
        return outcome is not None

    async def _correct_false_claim(self) -> None:
        if self.claim_corrected:
            return
        outcome = await self.gate.check_spoken("".join(self.assistant_parts))
        if outcome is not None:
            self.claim_corrected = True
            await self.apply_outcome(outcome)

    async def _flush_assistant(self) -> None:
        self.claim_corrected = False
        text, self.assistant_parts = "".join(self.assistant_parts).strip(), []
        if text:
            await call_log.record_message(self.gate.conversation_id, "live", "assistant", text, self.tenant_id)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(WATCH_INTERVAL_SECONDS)
            now = self.clock()
            if self.last_delta_at is not None and now - self.last_delta_at >= UTTERANCE_QUIET_SECONDS:
                text, self.utterance, self.last_delta_at = "".join(self.utterance).strip(), [], None
                if text:
                    await self._flush_assistant()
                    await call_log.record_message(self.gate.conversation_id, "live", "user", text, self.tenant_id)
                    await self.apply_outcome(await self.gate.hear_caller(text))
            if now - self.started_at >= self.cfg.live_max_session_seconds:
                self.end_reason = "max_duration"
                return
            if now - self.last_transcript_at >= self.cfg.live_idle_timeout_seconds:
                self.end_reason = "idle"
                return


class LiveWebRtcService:
    def __init__(
        self,
        agent: Any,
        settings: Settings,
        http: httpx.AsyncClient | None = None,
        attach: Any = connect_live_sideband,
        clock: Any = time.monotonic,
        clinic_facts: str = "",
    ) -> None:
        self._clinic_facts = clinic_facts
        self._agent = agent
        self._cfg = settings
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._attach = attach
        self._clock = clock
        self._calls: dict[str, tuple[str, SidebandCall]] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def active_sessions(self) -> int:
        return len(self._calls)

    def has_capacity(self) -> bool:
        return self.active_sessions < self._cfg.live_max_concurrent_sessions

    async def create_session(
        self, sdp_offer: str, tenant_id: str, clinic_name: str, clinic_timezone: str,
        conversation_id: str | None = None, custom_voice_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.has_capacity():
            raise LiveUnavailable("capacity")
        cfg = self._cfg
        voice_id = custom_voice_id or cfg.openai_live_custom_voice_id
        with tenant_scope(tenant_id):
            profile = await current_profile_or_none()
        session = build_session_config(
            model=cfg.openai_live_model,
            instructions=build_live_instructions(clinic_name, speak_first=cfg.live_speak_first, clinic_facts=live_facts(profile, self._clinic_facts)),
            voice={"id": voice_id} if voice_id else cfg.openai_live_voice,
            delegate_model=cfg.openai_live_delegate_model,
            backend_instructions=self._agent.build_instructions(voice_mode=True, clinic_name=clinic_name, clinic_timezone=clinic_timezone, profile=profile),
            tools=tools_for(profile.service_ids) if profile and profile.configured else TOOLS,
            webrtc=True,
        )
        try:
            response = await self._http.post(
                LIVE_URL,
                headers={"Authorization": f"Bearer {cfg.openai_api_key}"},
                json={"session": session, "transport": {"type": "webrtc", "sdp": sdp_offer}},
            )
            response.raise_for_status()
            body = response.json()
            session_id = body["session"]["id"]
            answer = body["transport"]["sdp"]
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise LiveUnavailable(f"GPT-Live session could not be created ({type(exc).__name__}).") from exc
        cid = self._agent.store.ensure_conversation(conversation_id, tenant_id=tenant_id)
        connection = await self._attach(cfg.openai_api_key, session_id)
        call = SidebandCall(connection, ActionGate(self._agent, cid, tenant_id), tenant_id, cfg, self._clock)
        self._calls[cid] = (tenant_id, call)
        task = asyncio.create_task(self._supervise(cid, call))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"conversation_id": cid, "session_id": session_id, "sdp_answer": answer}

    async def _supervise(self, cid: str, call: SidebandCall) -> None:
        try:
            await call.run()
        finally:
            self._calls.pop(cid, None)

    def _call_for(self, cid: str, tenant_id: str) -> SidebandCall | None:
        entry = self._calls.get(cid)
        return entry[1] if entry and entry[0] == tenant_id else None

    async def confirm(self, cid: str, tenant_id: str, approved: bool) -> bool:
        call = self._call_for(cid, tenant_id)
        return await call.confirm(approved) if call else False

    async def state(self, cid: str, tenant_id: str) -> dict[str, Any] | None:
        call = self._call_for(cid, tenant_id)
        if call is None:
            return None
        return {"active": True, "pending_action": await call.gate.pending_public()}

    async def hang_up(self, cid: str, tenant_id: str) -> bool:
        call = self._call_for(cid, tenant_id)
        if call is None:
            return False
        call.end_reason = "caller_hung_up"
        with suppress(Exception):
            await call.live.close()
        return True

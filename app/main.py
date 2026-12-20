import base64
import binascii
from contextlib import asynccontextmanager, suppress
import asyncio
import hashlib
import inspect
import json
import logging
import time
from datetime import date as dt_date, datetime, timedelta
from uuid import uuid4
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
import httpx

from app.agents.agent import FrontDeskAgent
from app.auth_tokens import decode_token
from app.config import Settings, get_settings
from app.rag.embeddings import OpenAIEmbeddingProvider
from app.rag.retriever import HybridRetriever
from app.services.conversation_store import ConversationStore
from app.services.knowledge_prefetch import build_knowledge_prefetch
from app.services.llm_service import LLMService, LLMServiceError, MissingAPIKeyError
from app.services.rate_limiter import RedisSlidingWindowRateLimiter, SlidingWindowRateLimiter
from app.services.semantic_cache import SemanticCache
from app.services import call_log as call_log_module
from app.services import clinic_profile as clinic_profile_module
from app.services.clinic_profile import ProfileUnavailable, configure_profile_loader, current_profile
from app.services import callbacks as callbacks_module
from app.services.call_log import MemoryCallLog, PostgresCallLog, configure_call_log
from app.services.phone import configure_phone_policy
from app.services.callbacks import PostgresCallbackStore, configure_callback_store
from app.services.live_client import connect_live
from app.services.live_client import LiveUnavailable
from app.services.live_gateway import LiveGateway
from app.services.live_webrtc import LiveWebRtcService
from app.services.voice_gateway import VoiceGateway
from app.services.voice_service import AudioFormat, VoiceService
from app.tools.knowledge_tools import knowledge_service
from app.services.tenant_context import tenant_scope
from app.tools import appointment_tools
from app.tools.registry import validate_tool_arguments
from app.tools.appointment_tools import PostgresScheduleStore, configure_schedule_store

logger = logging.getLogger(__name__)
staff_logger = logging.getLogger("front_desk.staff")
_front_desk_logger = logging.getLogger("front_desk")
if not _front_desk_logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
    _front_desk_logger.addHandler(_handler)
    _front_desk_logger.setLevel(logging.INFO)
    _front_desk_logger.propagate = False


class ChatRequest(BaseModel):
    conversation_id: str | None = Field(
        default=None,
        description="Existing conversation ID; omit to start a new conversation.",
    )
    message: str = Field(..., min_length=1, description="Customer message text.")
    confirm_pending: bool | None = Field(
        default=None,
        description="Optional explicit UI decision for a staged pending action.",
    )


class ChatResponse(BaseModel):
    conversation_id: str
    reply: str
    tool_calls_executed: int = 0
    pending_action: dict[str, Any] | None = None


class VoiceTurnRequest(BaseModel):
    audio_base64: str = Field(..., min_length=1, description="Base64-encoded input audio bytes.")
    audio_filename: str = Field(default="audio.wav", description="Input audio filename hint.")
    response_format: AudioFormat = Field(default="mp3", description="Output TTS audio format.")
    conversation_id: str | None = Field(default=None)
    confirm_pending: bool | None = Field(default=None)


class VoiceTurnLatency(BaseModel):
    stt_ms: float
    agent_ms: float
    tts_ms: float
    total_ms: float


class VoiceTurnResponse(BaseModel):
    conversation_id: str
    transcript: str
    reply: str
    audio_base64: str
    audio_format: AudioFormat
    tool_calls_executed: int = 0
    pending_action: dict[str, Any] | None = None
    latency: VoiceTurnLatency


def create_app(
    settings: Settings | None = None,
    llm_service: LLMService | None = None,
    conversation_store: ConversationStore | None = None,
    knowledge_retriever: HybridRetriever | None = None,
    voice_service: VoiceService | None = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    semantic_cache: SemanticCache | None = None,
    live_connector: Any = None,
    live_http: Any = None,
    live_attach: Any = None,
) -> FastAPI:
    """Build and configure the FastAPI application."""
    cfg = settings or get_settings()
    redis_client: Any = None
    if conversation_store is not None:
        store: Any = conversation_store
    elif cfg.redis_url:
        import redis.asyncio as aioredis
        from app.services.redis_conversation_store import RedisConversationStore

        redis_client = aioredis.from_url(cfg.redis_url, decode_responses=True)
        store = RedisConversationStore(redis_client)
    else:
        store = ConversationStore()
    llm = llm_service or LLMService(
        api_key=cfg.openai_api_key,
        model=cfg.openai_model,
        temperature=cfg.openai_temperature,
        max_output_tokens=cfg.openai_max_output_tokens,
        top_p=cfg.openai_top_p,
        reasoning_effort=cfg.openai_reasoning_effort,
        timeout_seconds=cfg.openai_timeout_seconds,
    )
    voice = voice_service or VoiceService(
        api_key=cfg.openai_api_key,
        stt_model=cfg.openai_stt_model,
        live_stt_model=cfg.openai_live_stt_model,
        tts_model=cfg.openai_tts_model,
        tts_voice=cfg.openai_tts_voice,
        tts_speed=cfg.openai_tts_speed,
        tts_instructions=cfg.openai_tts_instructions,
    )
    has_real_key = bool(
        cfg.openai_api_key and cfg.openai_api_key != "your-openai-api-key-here"
    )
    embedder = (
        OpenAIEmbeddingProvider(
            api_key=cfg.openai_api_key,
            model=cfg.openai_embedding_model,
        )
        if has_real_key and knowledge_retriever is None
        else None
    )
    knowledge_service.configure(
        embedding_provider=embedder,
        kb_path=cfg.knowledge_base_path,
        retriever=knowledge_retriever,
    )

    active_semantic_cache = semantic_cache
    if active_semantic_cache is None and embedder is not None and llm_service is None:
        active_semantic_cache = SemanticCache(embedding_provider=embedder)

    agent = FrontDeskAgent(
        llm_service=llm,
        conversation_store=store,
        clinic_name=cfg.clinic_name,
        clinic_timezone=cfg.clinic_timezone,
        max_tool_iterations=cfg.max_tool_iterations,
        semantic_cache=active_semantic_cache,
        knowledge_prefetch=(
            build_knowledge_prefetch(knowledge_service, cfg.knowledge_prefetch_timeout_seconds)
            if cfg.knowledge_prefetch_enabled
            else None
        ),
    )

    reminder_holder: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_phone_policy(cfg.phone_validation == "strict", cfg.phone_region)
        pg_pool: Any = None
        prior_schedule_store: Any = None
        prior_for_google: Any = None
        prior_callbacks: Any = None
        sync_task: Any = None
        reminder_task: Any = None
        retention_task: Any = None
        prior_call_log: Any = configure_call_log(MemoryCallLog(store_text=cfg.store_transcripts))
        fastapi_app.state.tenant_admin_client = httpx.AsyncClient(timeout=5.0)
        fastapi_app.state.identity_client = httpx.AsyncClient(timeout=5.0)
        if cfg.database_url:
            import asyncpg
            pg_pool = await asyncpg.create_pool(cfg.database_url)
            pg_callbacks = PostgresCallbackStore(pg_pool)
            await pg_callbacks.ensure_schema()
            prior_callbacks = configure_callback_store(pg_callbacks)
            pg_call_log = PostgresCallLog(pg_pool, store_text=cfg.store_transcripts)
            await pg_call_log.ensure_schema()
            prior_call_log = configure_call_log(pg_call_log)
            retention_task = asyncio.create_task(
                call_log_module.run_retention_loop(6 * 3600, cfg.transcript_retention_days)
            )
            async with pg_pool.acquire() as conn:
                await conn.execute("ALTER TABLE appointments ADD COLUMN IF NOT EXISTS duration_minutes INT NOT NULL DEFAULT 60;")
                await conn.execute("ALTER TABLE appointments DROP CONSTRAINT IF EXISTS appointments_tenant_id_appt_date_appt_time_key;")
                await conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_appointments_active_slot ON appointments (tenant_id, appt_date, appt_time) WHERE status='confirmed';")
            prior_schedule_store = configure_schedule_store(PostgresScheduleStore(pg_pool))
        if cfg.schedule_backend == "google":
            from app.services.calendar_schedule import GoogleCalendarScheduleStore
            from app.services.google_calendar import GoogleCalendarClient, ServiceAccountTokens, credentials_info

            tokens = ServiceAccountTokens(credentials_info(cfg))
            google_store = GoogleCalendarScheduleStore(
                GoogleCalendarClient(cfg.google_calendar_id, tokens), cfg.clinic_timezone,
                busy_cache_seconds=cfg.google_busy_cache_seconds,
            )
            if pg_pool is not None:
                from app.services.hybrid_schedule import HybridScheduleStore, ensure_schema, run_sync_loop

                await ensure_schema(pg_pool)
                hybrid_store = HybridScheduleStore(pg_pool, google_store, callbacks=pg_callbacks)
                prior_for_google = configure_schedule_store(hybrid_store)
                sync_task = asyncio.create_task(run_sync_loop(hybrid_store, cfg.schedule_sync_interval_seconds))
            else:
                prior_for_google = configure_schedule_store(google_store)
        if pg_pool is not None:
            from app.services import reminders as reminders_module

            await reminders_module.ensure_schema(pg_pool)
            sender: Any = reminders_module.OutboxSender()
            if cfg.reminder_sender == "twilio":
                sender = reminders_module.TwilioSender(
                    cfg.twilio_account_sid, cfg.twilio_auth_token, cfg.twilio_from_number, cfg.phone_region
                )
            reminder_service = reminders_module.ReminderService(
                pg_pool, sender, cfg.clinic_name, cfg.clinic_timezone, cfg.reminder_lead_hours
            )
            reminder_holder["service"] = reminder_service
            reminder_task = asyncio.create_task(
                reminders_module.run_reminder_loop(reminder_service, cfg.reminder_check_interval_seconds)
            )
        if cfg.database_url and knowledge_retriever is None and has_real_key and embedder is not None:
            from pathlib import Path
            from app.rag.postgres_retriever import PostgresHybridRetriever

            pg_retriever = PostgresHybridRetriever(pool=pg_pool, embedding_provider=embedder)
            kb_path = Path(cfg.knowledge_base_path)
            if not kb_path.is_absolute():
                kb_path = Path(__file__).resolve().parents[1] / kb_path
            if kb_path.exists():
                kb_text = kb_path.read_text(encoding="utf-8")
                await pg_retriever.ensure_ingested(markdown_text=kb_text, source=kb_path.name)
                if active_semantic_cache is not None:
                    active_semantic_cache.bump_kb_version(hashlib.sha256(kb_text.encode()).hexdigest())
            knowledge_service.configure(
                embedding_provider=embedder,
                kb_path=cfg.knowledge_base_path,
                retriever=pg_retriever,
            )
        elif not knowledge_service.is_indexed and has_real_key:
            await knowledge_service.ensure_indexed()
        try:
            yield
        finally:
            if prior_callbacks is not None:
                configure_callback_store(prior_callbacks)
            if retention_task is not None:
                retention_task.cancel()
                with suppress(asyncio.CancelledError):
                    await retention_task
            configure_call_log(prior_call_log)
            if reminder_task is not None:
                reminder_task.cancel()
                with suppress(asyncio.CancelledError):
                    await reminder_task
                reminder_holder.pop("service", None)
            if sync_task is not None:
                sync_task.cancel()
                with suppress(asyncio.CancelledError):
                    await sync_task
            if prior_for_google is not None:
                configure_schedule_store(prior_for_google)
            if pg_pool is not None:
                if prior_schedule_store is not None:
                    configure_schedule_store(prior_schedule_store)
                await pg_pool.close()
            if redis_client is not None:
                await redis_client.aclose()
            await fastapi_app.state.tenant_admin_client.aclose()
            await fastapi_app.state.identity_client.aclose()

    fastapi_app = FastAPI(
        title="AI Front Desk Officer",
        description="Backend service for Bright Smile Dental Clinic AI Front Desk Officer.",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=list({cfg.frontend_origin, "http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:3000"}),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    async def load_clinic(tenant_id: str) -> dict[str, Any] | None:
        client = getattr(fastapi_app.state, "tenant_admin_client", None)
        if client is None or client.is_closed:
            return None
        response = await client.get(f"{cfg.tenant_admin_url.rstrip('/')}/public/tenants/{tenant_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    configure_profile_loader(load_clinic)
    fastapi_app.state.agent = agent
    fastapi_app.state.conversation_store = store
    fastapi_app.state.voice_service = voice
    fastapi_app.state.voice_gateway = VoiceGateway(
        agent=agent, voice_service=voice, first_sentence_tts=cfg.voice_first_sentence_tts
    )
    clinic_facts = knowledge_service.static_facts(cfg.live_facts_max_words) if cfg.live_preload_facts else ""
    fastapi_app.state.live_webrtc = LiveWebRtcService(
        agent=agent, settings=cfg, http=live_http, clinic_facts=clinic_facts, **({"attach": live_attach} if live_attach else {})
    )
    fastapi_app.state.live_gateway = LiveGateway(
        agent=agent, settings=cfg, connector=live_connector or connect_live, clinic_facts=clinic_facts
    )
    fastapi_app.state.rate_limiter = rate_limiter or (
        RedisSlidingWindowRateLimiter(redis_client, max_requests=60, window_seconds=60.0)
        if redis_client is not None
        else SlidingWindowRateLimiter(max_requests=60, window_seconds=60.0)
    )

    async def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not cfg.auth_jwt_secret:
            raise HTTPException(status_code=503, detail="Authentication is not configured.")
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        try:
            claims = decode_token(authorization[7:].strip(), cfg.auth_jwt_secret, expected_type="access")
        except (ValueError, KeyError):
            raise HTTPException(status_code=401, detail="Your session expired. Sign in again.")
        if claims.get("role") not in {"clinic_admin", "clinic_user"}:
            raise HTTPException(status_code=403, detail="Clinic account access required.")
        tenant_id = claims.get("tenant_id")
        if not tenant_id or tenant_id not in claims.get("tenant_ids", []):
            raise HTTPException(status_code=403, detail="Your account has no active clinic.")
        if cfg.identity_service_token:
            try:
                status = await fastapi_app.state.identity_client.get(
                    f"{cfg.identity_service_url.rstrip('/')}/internal/users/{claims['sub']}/active",
                    headers={"X-Service-Token": cfg.identity_service_token},
                )
                status.raise_for_status()
                if not status.json().get("is_active", False):
                    raise HTTPException(status_code=401, detail="This account has been paused.")
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=503, detail="Identity service is unavailable.") from exc
        return claims

    async def get_tenant_configuration(tenant_id: str) -> dict[str, Any]:
        try:
            response = await fastapi_app.state.tenant_admin_client.get(
                f"{cfg.tenant_admin_url.rstrip('/')}/public/tenants/{tenant_id}"
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail="Clinic settings are unavailable.") from exc

    async def _enforce_rate_limit(http_request: Request, tenant_id: str) -> None:
        client_host = http_request.client.host if http_request.client else "unknown"
        result = fastapi_app.state.rate_limiter.check(
            f"{tenant_id}:{client_host}"
        )
        allowed, retry_after = await result if inspect.isawaitable(result) else result
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please retry shortly.",
                headers={"Retry-After": str(retry_after)},
            )

    @fastapi_app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "clinic": cfg.clinic_name,
            "knowledge_indexed": knowledge_service.is_indexed,
        }

    @fastapi_app.post("/chat", response_model=ChatResponse)
    async def chat(
        request: ChatRequest,
        http_request: Request,
        user: dict[str, Any] = Depends(current_user),
    ) -> ChatResponse:
        tenant_id = user["tenant_id"]
        await _enforce_rate_limit(http_request, tenant_id)
        clinic = await get_tenant_configuration(tenant_id)
        try:
            result = await fastapi_app.state.agent.handle_message(
                message=request.message,
                conversation_id=request.conversation_id,
                confirm_pending=request.confirm_pending,
                tenant_id=tenant_id,
                clinic_name=clinic["clinic_name"],
                clinic_timezone=clinic["timezone"],
            )
        except MissingAPIKeyError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        return ChatResponse(
            conversation_id=result.conversation_id,
            reply=result.reply,
            tool_calls_executed=result.tool_calls_executed,
            pending_action=result.pending_action,
        )

    @fastapi_app.post("/chat/stream")
    async def chat_stream(
        request: ChatRequest,
        http_request: Request,
        user: dict[str, Any] = Depends(current_user),
    ) -> StreamingResponse:
        tenant_id = user["tenant_id"]
        await _enforce_rate_limit(http_request, tenant_id)
        clinic = await get_tenant_configuration(tenant_id)

        async def event_generator() -> AsyncIterator[str]:
            try:
                async for event in fastapi_app.state.agent.handle_message_stream(
                    message=request.message,
                    conversation_id=request.conversation_id,
                    confirm_pending=request.confirm_pending,
                    tenant_id=tenant_id,
                    clinic_name=clinic["clinic_name"],
                    clinic_timezone=clinic["timezone"],
                ):
                    if event["type"] == "text_delta":
                        payload = json.dumps({"delta": event["delta"]})
                        yield f"event: delta\ndata: {payload}\n\n"
                    elif event["type"] == "done":
                        res = event["result"]
                        payload = json.dumps(
                            {
                                "conversation_id": res.conversation_id,
                                "reply": res.reply,
                                "tool_calls_executed": res.tool_calls_executed,
                                "pending_action": res.pending_action,
                            }
                        )
                        yield f"event: done\ndata: {payload}\n\n"
            except MissingAPIKeyError as exc:
                payload = json.dumps({"detail": str(exc)})
                yield f"event: error\ndata: {payload}\n\n"
            except LLMServiceError:
                payload = json.dumps({"detail": "I'm having trouble connecting right now. Please try again shortly."})
                yield f"event: error\ndata: {payload}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @fastapi_app.post("/voice/turn", response_model=VoiceTurnResponse)
    async def voice_turn(
        request: VoiceTurnRequest,
        http_request: Request,
        user: dict[str, Any] = Depends(current_user),
    ) -> VoiceTurnResponse:
        tenant_id = user["tenant_id"]
        await _enforce_rate_limit(http_request, tenant_id)
        clinic = await get_tenant_configuration(tenant_id)
        try:
            audio_bytes = base64.b64decode(request.audio_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 audio payload.") from exc

        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Audio payload must not be empty.")

        total_start = time.perf_counter()
        try:
            stt_start = time.perf_counter()
            transcript = await fastapi_app.state.voice_service.transcribe(
                audio_bytes,
                filename=request.audio_filename,
            )
            stt_ms = (time.perf_counter() - stt_start) * 1000.0

            if not transcript:
                raise HTTPException(
                    status_code=400,
                    detail="Could not transcribe any speech from audio.",
                )

            agent_start = time.perf_counter()
            result = await fastapi_app.state.agent.handle_message(
                message=transcript,
                conversation_id=request.conversation_id,
                confirm_pending=request.confirm_pending,
                voice_mode=True,
                tenant_id=tenant_id,
                clinic_name=clinic["clinic_name"],
                clinic_timezone=clinic["timezone"],
            )
            agent_ms = (time.perf_counter() - agent_start) * 1000.0

            tts_start = time.perf_counter()
            reply_audio = None
            get_cached_voice_audio = getattr(fastapi_app.state.voice_service, "get_cached_voice_audio", None)
            if result.preset_audio_id and get_cached_voice_audio is not None:
                reply_audio = get_cached_voice_audio(clinic["voice_id"], result.reply)
            if reply_audio is None:
                reply_audio = await fastapi_app.state.voice_service.synthesize(
                    result.reply,
                    response_format=request.response_format,
                    voice=clinic["voice_id"],
                )
            tts_ms = (time.perf_counter() - tts_start) * 1000.0
        except MissingAPIKeyError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        total_ms = (time.perf_counter() - total_start) * 1000.0
        return VoiceTurnResponse(
            conversation_id=result.conversation_id,
            transcript=transcript,
            reply=result.reply,
            audio_base64=base64.b64encode(reply_audio).decode("ascii"),
            audio_format=request.response_format,
            tool_calls_executed=result.tool_calls_executed,
            pending_action=result.pending_action,
            latency=VoiceTurnLatency(
                stt_ms=round(stt_ms, 2),
                agent_ms=round(agent_ms, 2),
                tts_ms=round(tts_ms, 2),
                total_ms=round(total_ms, 2),
            ),
        )

    class WebRtcOffer(BaseModel):
        sdp: str = Field(min_length=1)
        conversation_id: str | None = None

    class WebRtcConfirm(BaseModel):
        approved: bool

    @fastapi_app.post("/api/live/webrtc/session")
    async def create_live_webrtc_session(
        offer: WebRtcOffer,
        http_request: Request,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        tenant_id = user["tenant_id"]
        await _enforce_rate_limit(http_request, tenant_id)
        clinic = await get_tenant_configuration(tenant_id)
        try:
            created = await fastapi_app.state.live_webrtc.create_session(
                offer.sdp, tenant_id, clinic["clinic_name"], clinic["timezone"],
                conversation_id=offer.conversation_id, custom_voice_id=clinic.get("live_voice_id"),
            )
        except LiveUnavailable as exc:
            logger.warning("GPT-Live WebRTC unavailable: %s", str(exc)[:120])
            raise HTTPException(status_code=503, detail="Live voice is unavailable. Use the standard voice mode.") from exc
        return created

    @fastapi_app.get("/api/live/webrtc/{conversation_id}/state")
    async def live_webrtc_state(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        state = await fastapi_app.state.live_webrtc.state(conversation_id, user["tenant_id"])
        if state is None:
            raise HTTPException(status_code=404, detail="No active live call.")
        return state

    @fastapi_app.post("/api/live/webrtc/{conversation_id}/confirm")
    async def live_webrtc_confirm(
        conversation_id: str, body: WebRtcConfirm, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        resolved = await fastapi_app.state.live_webrtc.confirm(conversation_id, user["tenant_id"], body.approved)
        if not resolved:
            raise HTTPException(status_code=404, detail="Nothing is waiting for confirmation.")
        return {"resolved": True}

    @fastapi_app.post("/api/live/webrtc/{conversation_id}/hangup")
    async def live_webrtc_hangup(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {"ended": await fastapi_app.state.live_webrtc.hang_up(conversation_id, user["tenant_id"])}

    @fastapi_app.get("/api/bookings/sync-status")
    async def booking_sync_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        report = getattr(appointment_tools.schedule_store, "sync_report", None)
        if report is None:
            return {"enabled": False}
        return {"enabled": True, **await report(user["tenant_id"])}

    def require_admin(user: dict[str, Any]) -> None:
        if user.get("role") != "clinic_admin":
            raise HTTPException(status_code=403, detail="Only a clinic administrator can open this.")

    def require_listing() -> Any:
        store = appointment_tools.schedule_store
        if not hasattr(store, "list_appointments"):
            raise HTTPException(status_code=501, detail="Appointment listing is not available with the current calendar setup.")
        return store

    @fastapi_app.get("/api/appointments")
    async def list_staff_appointments(
        date_from: str | None = Query(default=None, alias="from"),
        date_to: str | None = Query(default=None, alias="to"),
        q: str | None = None,
        include_cancelled: bool = False,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        store = require_listing()
        start = date_from or datetime.now().date().isoformat()
        end = date_to or (datetime.now().date() + timedelta(days=14)).isoformat()
        try:
            dt_date.fromisoformat(start), dt_date.fromisoformat(end)
        except ValueError:
            raise HTTPException(status_code=422, detail="Dates must look like 2026-12-31.")
        with tenant_scope(user["tenant_id"]):
            rows = await store.list_appointments(start, end, query=q, include_cancelled=include_cancelled)
        return {"from": start, "to": end, "appointments": rows}

    async def find_booking(store: Any, booking_id: str, tenant_id: str) -> dict[str, Any]:
        with tenant_scope(tenant_id):
            rows = await store.list_appointments("2000-01-01", "2100-01-01", booking_id=booking_id)
        if not rows:
            raise HTTPException(status_code=404, detail="No active appointment with that reference.")
        return rows[0]

    @fastapi_app.post("/api/appointments/{booking_id}/cancel")
    async def staff_cancel_appointment(booking_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        store = require_listing()
        row = await find_booking(store, booking_id, user["tenant_id"])
        with tenant_scope(user["tenant_id"]):
            result = await store.cancel_appointment(booking_id=booking_id, patient_phone=row["patient_phone"])
        staff_logger.info(json.dumps({"event": "staff_action", "action": "cancel", "booking_id": booking_id, "user": user.get("sub")}))
        if not result.get("cancelled"):
            raise HTTPException(status_code=409, detail=result.get("error", "Could not cancel the appointment."))
        return {"cancelled": True}

    async def fresh_profile(tenant_id: str) -> Any:
        clinic_profile_module.forget(tenant_id)
        with tenant_scope(tenant_id):
            try:
                return await current_profile()
            except ProfileUnavailable:
                raise HTTPException(status_code=503, detail="Clinic settings are unavailable.")

    @fastapi_app.get("/api/schedule")
    async def clinic_schedule(date: str | None = None, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        profile = await fresh_profile(user["tenant_id"])
        result: dict[str, Any] = {"configured": profile.configured, "schedule": profile.schedule.model_dump(mode="json")}
        if date:
            try:
                result.update(slots=profile.slots_for(date), closed_reason=profile.closed_reason(date))
            except ValueError:
                raise HTTPException(status_code=422, detail="Dates must look like 2026-12-31.")
        return result

    @fastapi_app.get("/api/schedule/outside-hours")
    async def bookings_outside_hours(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_admin(user)
        store = require_listing()
        profile = await fresh_profile(user["tenant_id"])
        today = datetime.now().date()
        with tenant_scope(user["tenant_id"]):
            rows = await store.list_appointments(today.isoformat(), (today + timedelta(days=365)).isoformat(), limit=1000)
        return {"appointments": [row for row in rows if row["time"] not in profile.slots_for(row["date"])]}

    class TestMessage(BaseModel):
        message: str = Field(min_length=1, max_length=500)
        conversation_id: str | None = None

    @fastapi_app.post("/api/test-assistant")
    async def try_assistant(
        body: TestMessage, http_request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_admin(user)
        tenant_id = user["tenant_id"]
        await _enforce_rate_limit(http_request, tenant_id)
        clinic = await get_tenant_configuration(tenant_id)
        await fresh_profile(tenant_id)
        cid = body.conversation_id
        if not call_log_module.is_test_conversation(cid):
            cid = f"{call_log_module.TEST_CONVERSATION_PREFIX}{uuid4().hex}"
        result = await agent.handle_message(
            body.message, conversation_id=cid, tenant_id=tenant_id,
            clinic_name=clinic["clinic_name"], clinic_timezone=clinic["timezone"],
        )
        return {"conversation_id": result.conversation_id, "reply": result.reply}

    class RescheduleBody(BaseModel):
        new_date: str
        new_time: str

    @fastapi_app.post("/api/appointments/{booking_id}/reschedule")
    async def staff_reschedule_appointment(
        booking_id: str, body: RescheduleBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        store = require_listing()
        row = await find_booking(store, booking_id, user["tenant_id"])
        kwargs, error = validate_tool_arguments("reschedule_appointment", json.dumps({
            "booking_id": booking_id, "patient_phone": row["patient_phone"], "new_date": body.new_date, "new_time": body.new_time,
        }))
        if error is not None or kwargs is None:
            detail = (json.loads(error).get("details") or [{}])[0].get("message", "Check the new date and time.") if error else "Invalid request."
            raise HTTPException(status_code=422, detail=detail)
        with tenant_scope(user["tenant_id"]):
            result = await appointment_tools.reschedule_appointment(**kwargs)
        staff_logger.info(json.dumps({"event": "staff_action", "action": "reschedule", "booking_id": booking_id, "user": user.get("sub")}))
        if not result.get("rescheduled"):
            raise HTTPException(status_code=409, detail=result.get("error", "That time is not available."))
        return result

    @fastapi_app.get("/api/inbox")
    async def staff_inbox(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        callbacks = await callbacks_module.callback_store.list_open(user["tenant_id"])
        report_fn = getattr(appointment_tools.schedule_store, "sync_report", None)
        report = await report_fn(user["tenant_id"]) if report_fn else {"counts": {}, "conflicts": []}
        return {
            "callbacks": callbacks,
            "conflicts": report["conflicts"],
            "pending_sync": sum(n for status, n in report["counts"].items() if status in ("pending_sync", "pending_cancel")),
            "counts": {
                "callbacks": len(callbacks),
                "urgent": sum(1 for item in callbacks if item["urgent"]),
                "conflicts": len(report["conflicts"]),
            },
        }

    @fastapi_app.get("/api/conversations")
    async def list_conversations(
        limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
        outcome: str | None = None, channel: str | None = None, q: str | None = None,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        require_admin(user)
        rows = await call_log_module.call_log.list(user["tenant_id"], limit, offset, outcome, channel, q)
        return {"conversations": rows, "transcripts_stored": cfg.store_transcripts, "retention_days": cfg.transcript_retention_days}

    @fastapi_app.get("/api/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_admin(user)
        found = await call_log_module.call_log.get(user["tenant_id"], conversation_id)
        if found is None:
            raise HTTPException(status_code=404, detail="No conversation with that ID.")
        return found

    @fastapi_app.delete("/api/conversations/{conversation_id}")
    async def delete_conversation(conversation_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_admin(user)
        if not await call_log_module.call_log.delete(user["tenant_id"], conversation_id):
            raise HTTPException(status_code=404, detail="No conversation with that ID.")
        staff_logger.info(json.dumps({"event": "staff_action", "action": "delete_conversation", "user": user.get("sub")}))
        return {"deleted": True}

    @fastapi_app.get("/api/insights")
    async def insights(days: int = Query(default=30, ge=1, le=365), user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_admin(user)
        calls = await call_log_module.call_log.stats(user["tenant_id"], days)
        callbacks = await callbacks_module.callback_store.list_open(user["tenant_id"])
        today = datetime.now().date()
        upcoming: dict[str, int] | None = None
        store = appointment_tools.schedule_store
        if hasattr(store, "list_appointments"):
            with tenant_scope(user["tenant_id"]):
                week = await store.list_appointments(today.isoformat(), (today + timedelta(days=7)).isoformat())
            upcoming = {"today": sum(1 for r in week if r["date"] == today.isoformat()), "next_7_days": len(week)}
        return {"days": days, "calls": calls, "open_callbacks": len(callbacks), "appointments": upcoming}

    @fastapi_app.get("/api/messages")
    async def list_messages(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        service = reminder_holder.get("service")
        if service is None:
            return {"enabled": False, "messages": []}
        return {"enabled": True, "messages": await service.recent_messages(user["tenant_id"])}

    @fastapi_app.get("/api/callbacks")
    async def list_callbacks(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {"callbacks": await callbacks_module.callback_store.list_open(user["tenant_id"])}

    @fastapi_app.post("/api/callbacks/{callback_id}/done")
    async def finish_callback(callback_id: int, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if not await callbacks_module.callback_store.mark_done(user["tenant_id"], callback_id):
            raise HTTPException(status_code=404, detail="No open callback with that ID.")
        return {"done": True}

    @fastapi_app.websocket("/ws/voice")
    async def voice_websocket(
        websocket: WebSocket,
        conversation_id: str | None = None,
    ) -> None:
        if not cfg.auth_jwt_secret:
            await websocket.close(code=1011, reason="Authentication is not configured.")
            return
        ticket = websocket.query_params.get("ticket", "")
        try:
            claims = decode_token(ticket, cfg.auth_jwt_secret, expected_type="voice_ticket")
            if claims.get("role") not in {"clinic_admin", "clinic_user"}:
                raise ValueError("Clinic role required.")
            tenant_id = claims.get("tenant_id")
            if not tenant_id or tenant_id not in claims.get("tenant_ids", []):
                raise ValueError("Clinic tenant required.")
            if cfg.identity_service_token:
                status = await fastapi_app.state.identity_client.get(
                    f"{cfg.identity_service_url.rstrip('/')}/internal/users/{claims['sub']}/active",
                    headers={"X-Service-Token": cfg.identity_service_token},
                )
                status.raise_for_status()
                if not status.json().get("is_active", False):
                    raise ValueError("Account is paused.")
            clinic = await get_tenant_configuration(tenant_id)
        except (ValueError, KeyError, HTTPException, httpx.HTTPError) as exc:
            # Keep the client response generic, but retain a safe diagnostic on the server.
            # Never log the ticket itself because it is a short-lived bearer credential.
            logger.warning("Voice websocket authentication rejected (%s): %s", type(exc).__name__, str(exc)[:200])
            await websocket.close(code=1008, reason="Sign in to start a voice session.")
            return
        backend = cfg.voice_backend_for(tenant_id, clinic.get("voice_backend"))
        if backend == "gpt_live":
            served = await fastapi_app.state.live_gateway.handle_connection(
                websocket=websocket,
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                clinic_name=clinic["clinic_name"],
                clinic_timezone=clinic["timezone"],
                voice_id=clinic["voice_id"],
                custom_voice_id=clinic.get("live_voice_id"),
            )
            if served:
                return
            logger.warning("GPT-Live unavailable; falling back to the cascade voice path.")
        await fastapi_app.state.voice_gateway.handle_connection(
            websocket=websocket,
            conversation_id=conversation_id,
            tenant_id=tenant_id,
            clinic_name=clinic["clinic_name"],
            clinic_timezone=clinic["timezone"],
            voice_id=clinic["voice_id"],
        )

    return fastapi_app


app = create_app()

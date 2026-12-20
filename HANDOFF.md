# Project Handoff — AI Front Desk Officer (Bright Smile Dental Clinic)

**Last Updated:** 2026-12-16
**Project Root:** `/Users/kasper/Desktop/mecha/Mec/ai-front-desk` (not a git repository, so there is no history or undo)

---

## 0. Start here (new agent)

Read this section first. It is current as of 2026-12-16. The dated sections further down are a build log; where they disagree with this section, this section wins. The layout tree in section 2 predates the newest files (listed below).

### How to work with this user
- Explain in plain English with a concrete clinic example.
- Say clearly what was verified and what was not.
- Do not add new code comments, including in tests (their global rule).
- Keep paid API testing small (OpenAI balance was about $5). The user runs the real browser and voice tests.
- Build only what they ask for. Privacy defaults below were chosen by the agent, not confirmed by the user.

### Where things stand
- Built: booking, cancel (by booking ID or date+time, plus phone), reschedule, callbacks, phone number check, reminders (nothing is really sent by default), Google Calendar mirror with a Postgres source of truth, GPT-Live (WebSocket and WebRTC), clinic Workspace (Inbox, Appointments, Calls, Insights).
- Last change asked for and built: Phase 1 and Phase 3 of the admin panel plan (the Workspace).
- Phase 2 built (2026-12-16): per-clinic hours, breaks, closed dates, appointment length (30/45/60), services and prices, and a test box that books nothing. Rules live in `app/services/clinic_profile.py`; screen is `frontend/src/portal/ScheduleSettings.tsx`. A clinic that has saved nothing behaves as before; once saved, the pricing and hours text in the shared knowledge file is filtered out. Still shared by all clinics: Google calendar, the rest of the knowledge file. **Next: the user tests in the browser and by voice.** Nothing tried with the real model yet.

### Tests
- `.venv/bin/python -m pytest -q`. On 2026-12-16 with Docker stopped: 219 passed, 17 skipped. The last full run with Docker running: 236 passed. Start Docker before trusting a change to any store.
- `cd frontend && npm run build` for the frontend.

### Run
- `docker compose up --build` (API :8000, identity :8001, tenant admin :8002), then `cd frontend && npm run dev`.
- Rebuild after any backend or `requirements.txt` change; the containers do not reload.

### Check in `.env` before testing voice
- `VOICE_BACKEND=cascade` is set, so the `/ws/voice` mic path uses the classic pipeline unless the clinic record says `gpt_live` or the tenant is in `LIVE_PILOT_TENANT_IDS`. The "Live call (beta)" button uses GPT-Live over WebRTC regardless.
- `SCHEDULE_BACKEND` appears twice (`memory`, later `google`); the last one wins, so it is `google`. Delete the first line.

### Waiting on the user to test
- The four Workspace tabs in a browser (never clicked through).
- A live booking call after the latest fixes: only on-the-hour times offered, the phone number asked at most twice (say the country code for non-US numbers), a short spoken confirmation, and a real event on the calendar.

### Known problems and gaps
- False "booked/cancelled/moved" claims are now caught by `app/services/claim_guard.py` (phrase matching, English). Chat and classic voice replace the reply; GPT-Live has already spoken, so it is told to correct itself. Limits: unusual wording can slip through, and after one real booking a second false claim of the same kind in that call is accepted. Not yet tried on a real call.
- All clinics share one Google calendar and one knowledge base.
- Staff cancel/move do not notify the patient. Staff actions are logged only, with no audit table. The calls list shows the first 50.
- No consent is collected before texting. Real SMS also needs provider registration. Twilio sending is tested against a mock only.
- Healthcare compliance (BAA/HIPAA) for GPT-Live is unconfirmed; use fake patients.

### Options offered, none requested yet
- Phase 2: per-clinic hours, closed days, slot length, services and prices editor, "test the assistant" box. Large, because every schedule store changes (`appointment_tools.py`, `calendar_schedule.py`, `hybrid_schedule.py`, preloaded facts).
- Phase 4: platform admin (per-clinic setup, health view, usage and cost, onboarding checklist, rename Delete to Pause).
- Phase 5: audit log, staff account safety, reminder settings and opt-out.
- AWS SNS or email reminder sender.

### Newer files not in the layout tree
- `app/services/`: `hybrid_schedule.py`, `calendar_schedule.py`, `google_calendar.py`, `callbacks.py`, `phone.py`, `reminders.py`, `call_log.py`, `live_gateway.py`, `live_webrtc.py`, `live_actions.py`, `live_client.py`, `live_prompts.py` (the live prompt has a 300-word cap enforced by a test), `knowledge_prefetch.py`, `filler_picker.py`, `speech_chunker.py`
- `frontend/src/`: `portal/Workspace.tsx`, `api/workspace.ts`, `api/liveWebrtc.ts`

---

## 0b. Promo video: paused, needs a rethink (2026-12-18)

Everything is in `promo/`. The user listened to the build and rejected it. Start from their feedback, not from the current files.

### What the user said about the current version
- The narration (GPT-Live voices) still sounds AI-generated.
- The vibrations (the buzz and glitch sound effects) feel bad.
- The shown conversation between the receptionist and the patient is worse than before: stiff, scripted, and the patient voice rushes.
- Earlier they also said the video looks AI-generated.
- No final deliverable was accepted. `promo/output/` holds old or partial files; do not send them.

### What exists and works
- `promo/scene/` (`index.html`, `scene.css`, `scene2.js`, older `scene.js`): deterministic HTML scene engine driven by `window.renderAt(t)`. `scene2.js` is the newest, real-screen version. `promo/render.mjs --mode=h|v` screenshots frames with Chrome and pipes to ffmpeg.
- `promo/build_audio.py`: script text (`CLIP_TEXT`), timeline, synthesised music and sound effects, mix to -14 LUFS. Writes `build/timeline_h.json`, `timeline_v.json`, SRTs and `audio_*.wav`.
- `promo/voice/live_tts.py`: speaks each line through GPT-Live (`OPENAI_LIVE_MODEL`) by putting the exact words under an "# Opening" block in the session instructions while silence is streamed. Roles: narrator marin, receptionist coral, patient cedar. Clips are cached in `build/live_raw/` and trimmed into `build/clips/`. Run: `.venv/bin/python promo/voice/live_tts.py [clip ids]`.
- `promo/capture_ui.mjs`: opens the real React front end (`npm run dev`, port 5173) with fake API answers and saves real screens to `promo/build/ui/` (chat steps, confirm card, Workspace tabs, settings page) plus `meta.json` with element positions. Includes a mocked `/chat/stream`.
- `promo/REFERENCES_AND_STRATEGY.md`: research summary and what was changed because of it.
- `promo/make_deliverables.py`: writes the script and shot list text and copies the SRTs.
- Hard rules from the brief still apply: no HIPAA/BAA claims, no claim that texts are sent today, no claim of answering real phone lines, no logos or testimonials, fictional patients only, Friday December 18 at 10 AM, coral only for the claim-guard beat, at most 6 words per on-screen line, text 42 px or larger, -14 LUFS, peaks under -1 dBTP.

### Why it likely failed (my read, not confirmed by the user)
- The voice lines were written as marketing copy and spoken by a model told to read them. Real calls have hesitation, overlap, short replies and natural rhythm. A line-by-line read cannot sound like that.
- The patient voice was sped up or slowed afterwards, which adds a processed sound.
- The buzz, glitch and error sounds are synthesised tones, and they sound cheap.
- The fake chat transcript uses short, tidy turns that read like a demo script.

### Options to decide on next (the user has not chosen)
1. Record the real thing: run a real GPT-Live call in the browser ("Live call (beta)") with a person playing the patient, screen-record it, and use that audio as is. Most believable, no extra API cost beyond the call.
2. Real human narration: the user or a friend records the narrator; keep GPT-Live only for the receptionist (it is the product, so it is honest to show).
3. No narration: music plus on-screen captions and the real UI, with the real receptionist voice only inside the demo.
4. Keep generated voices but rewrite dialogue as natural speech and generate whole turns in one live session so the model reacts to the patient instead of reading.
Recommended: 1 or 2 for the demo, with all synthesised sound effects removed or replaced by a quiet, soft UI click.

### Status after the second 2026-12-18 session: two versions built, waiting for the user's ear
New deliverables are in `promo/final/` (not `promo/output/`, which is still old and must not be sent):
- A (voice): `AI_Front_Desk_master_16x9_A_voice.mp4` (74.5 s) and `AI_Front_Desk_cutdown_9x16_A_voice.mp4` (30.5 s).
- B (silent, music, soft interface sounds, text on screen): `..._master_16x9_B_silent.mp4` (67.5 s) and `..._cutdown_9x16_B_silent.mp4` (28.6 s).
- Each has a matching `.srt`; `AI_Front_Desk_script_and_notes.txt` has the script, timings, personas and claims check.

How it is wired now:
- `promo/script.py` holds everything about the words: `CLIP_TEXT`, a per-line acting direction (`CLIP_DIRECTION`), a character brief for each voice (`PERSONAS`), sync markers (`SPLITS`), fixed timings for version B (`FIXED_SECONDS`) and the on-screen text that replaces narration in B (`SILENT_TEXT`).
- `promo/voice/live_tts.py` (run with the project `.venv`) speaks each line with its persona and direction, checks the transcript against the script, and caches by hash. Changing a persona or direction re-records that line.
- `promo/build_audio.py` (run with `promo/.venv/bin/python`, which has scipy; the project `.venv` does not) builds four timelines (`timeline_{h,v}_{a,b}.json`), the SRTs and the audio. Music is a warm pad plus soft piano; UI sounds are ticks, pops, taps, a chime and a soft whoosh; speech ducks the music 12 dB. All four files measure -14.0 LUFS with true peak under -3 dBTP.
- `promo/render.mjs --mode=h|v --ver=a|b --out=...` renders a video. `promo/make_deliverables.py` writes the text file and copies the SRTs.
- Order to rebuild: `live_tts.py` (only if the script changed), `build_audio.py`, `make_deliverables.py`, then the four renders. Do not run `build_audio.py` while a render is running; it rewrites the audio files the render is reading.
- Chat fixtures in `capture_ui.mjs` match the dialogue. To recapture: start Vite (`cd frontend && npm run dev -- --port 5173`), `node promo/capture_ui.mjs`, stop Vite.

Decisions made without the user, flag them:
- The claim-guard line is "Checks before saying booked", not "Never says booked unless it is", because `claim_guard.py` is phrase-based and its limits are listed above.
- The visual glitch and shake animations were removed along with the buzz sounds.
- "24/7" was dropped from the sub-line (it broke the 6-word limit).
- The old `promo/output/` files and the old synthetic voice clips (`promo/build/archive_v1/`) are kept but unused.

Not verified: how any of it sounds. Voices were checked by transcript, pace (syllables per second, no clip sped up) and loudness only. The user must listen before anyone calls it natural.

### Third build: narrator-only explainer (2026-12-18, after the user liked the voice version)
The user asked for the two-person dialogue to be replaced by one narrator with a hook, the why-it-is-good-for-clinics, a calendar scene with small improvements, more hooks, the roadmap told properly at the end, and better sound engineering. Deliverables are in `promo/final_explainer/` (the turn-2 files in `promo/final/` are untouched and still valid):
- `AI_Front_Desk_master_16x9_explainer.mp4` (68.4 s) and `AI_Front_Desk_cutdown_9x16_explainer.mp4` (32.1 s), each with a matching `.srt`, plus `AI_Front_Desk_script_and_notes.txt` (script, scene times, audio measurements, claims check).
- Voice only. The silent version B was not rebuilt for this structure; say so if the user wants it.
- Follow-up the same day: the user said the video leaned too much on chat when the product is a voice agent. The demo is now a voice call (a drawn call panel with a ringing then live state, a waveform that moves only when someone speaks, live transcript, and the real captured confirm card), with a short "Chat works too" beat after the calendar and the braces moment also shown as a call. Master is now 72.0 s, cutdown 32.5 s. Re-recorded clips: m_meet, m_demo, v_meet, plus new m_chat. The call is a drawn illustration because the real app shows no call screen.
- Wiring: `promo/script.py` is now narrator-only (role "N", 18 clips, markers for sync). `promo/build_audio.py` builds `timeline_{h,v}_c.json`, SRTs and stereo audio with the full engineering chain and writes `audio_report_{h,v}_c.json` and `spectrum_{h,v}_c.png`. `promo/scene/scene3.js` is the scene file (index.html points at it; scene2.js is the old one). Render with `node render.mjs --mode=h|v --ver=c --out=...`. `make_deliverables.py` now writes the notes into `final_explainer/`. Old versions are in `promo/archive_v2/`.
- Measured: both MP4s are -14.0 LUFS, true peak -1.4 and -1.5 dBTP, 30 fps, 1920x1080 and 1080x1920, yuv420p limited-range BT.709. Caption lines are 6 words or fewer, no overlaps. Voice clips were matched to the script by transcript.
- Decisions to flag: roadmap items "Health and usage view" and "Staff action log" are labelled Exploring and spoken as "we're exploring" (unconfirmed by the user); "Every call answered." could be read as phone calls (the phone card says Planned and the voice says not live yet); the claim-guard line stays "checks itself before saying booked".
- The skill `saas-product-demo-video` was installed at the user's request but is Remotion and music-led, so only its craft rules were applied (see REFERENCES_AND_STRATEGY.md). The linked Medium article returned HTTP 403 and was not read.
- Not verified: how it sounds. Ask the user to listen with sound on.

### Open items
- End-card link or email is still `[PLACEHOLDER: link or email]` (set via `--contact=...` on render).
- Roadmap cards "Platform health and usage view" and "Staff action audit log" are still unconfirmed by the user.
- Stop the Vite dev server when done (the one started this session has been stopped).

---

### Fourth build: voice-first, faster (2026-12-18)
- Output in `promo/final_voice/` (master 60.8 s, cutdown 30.1 s, with .srt and notes). Build scripts: `promo/build_audio_d.py` (ver "d"), `promo/scene/scene4.js`. Chat scene removed; faster narration (about 3.2 words/s: brisk brief plus 10% atempo on narrator clips); ring-and-missed-call sound hook; receptionist greeting at pickup. Earlier builds archived in `promo/archive_v3/`.
- Nobody has listened yet. Open: end-card link, tagline, "Exploring" roadmap labels, drawn call window.

### Fifth build: soft narrator, no AI voice, new sound (2026-12-18)
- Output in `promo/final_voice_soft/` (master 63.5 s, cutdown 28.8 s). Scripts: `promo/build_audio_e.py` (ver "e"), `scene/scene4.js`. The user rejected build four's AI receptionist voice and its sound; build five uses only the softer narrator, pause tightening plus 5% tempo, and about 20 musical sound moments in place of 65. Build four kept in `promo/final_voice/`, its scripts in `promo/archive_v3/`.
- Nobody has listened yet.

## 1. Developer Profile & Mentorship Style

- **Background:** ~4 years backend / full-stack engineering experience (REST APIs, OOP, SQL, async, auth, Docker, concurrency; .NET web backend).
- **Goal:** Learn production-grade AI engineering from fundamentals (avoiding heavy agent frameworks initially) and build a portfolio-ready **Forward Deployed Engineer (FDE)** system starting with **Bright Smile Dental Clinic**.
- **Preferred Teaching Style:**
  - Explain **why** a component exists and show **real problems** (both **technically** and **how to explain to a customer/clinic owner**) before touching code.
  - Build **incrementally**, one step at a time, showing what changed and why.
  - Highlight production trade-offs, failure modes, and FDE deployment realities.

---

## 2. Current Implementation Status (Phases 1–7 Implemented)

### Project Layout
```text
ai-front-desk/
├── app/
│   ├── main.py                          # FastAPI (/health, /chat, /chat/stream, /voice/turn, /ws/voice) + CORS + rate limit
│   ├── config.py                        # Pydantic Settings (.env, LLM/Embedding/STT/TTS config)
│   ├── auth_tokens.py                   # Shared HS256 token + PBKDF2 password primitives
│   ├── agents/
│   │   └── agent.py                     # FrontDeskAgent (sync + stream, voice_mode, usage tracking, semantic cache, tenant_scope)
│   ├── services/
│   │   ├── llm_service.py               # AsyncOpenAI Responses API + streaming + exponential backoff retries
│   │   ├── voice_service.py             # AsyncOpenAI STT (transcribe) + TTS (synthesize)
│   │   ├── voice_gateway.py             # Full-duplex /ws/voice manager (sentence TTS + barge-in cancellation)
│   │   ├── conversation_store.py        # Tenant-scoped in-memory history + PendingAction + per-CID lock
│   │   ├── redis_conversation_store.py  # Redis adapter (history, PendingAction TTL, distributed lock)
│   │   ├── context_manager.py           # Pair-safe history trimming & stale tool output compaction
│   │   ├── semantic_cache.py            # Tenant + kb_version scoped SemanticCache (cosine >= 0.94)
│   │   ├── observability.py             # TokenUsage, cost estimator, structured JSON turn logger
│   │   ├── tenant_context.py            # ContextVar-based deterministic tenant_scope
│   │   ├── security.py                  # Untrusted KB excerpt isolation + injection signal detection
│   │   └── rate_limiter.py              # SlidingWindowRateLimiter (per tenant + client)
│   ├── tools/
│   │   ├── definitions.py               # OpenAI Responses API JSON schemas (TOOLS)
│   │   ├── registry.py                  # ToolSpec allowlist, Pydantic validation, read/confirm flags
│   │   ├── appointment_tools.py         # Multi-tenant ScheduleStore (check_availability, book, cancel)
│   │   └── knowledge_tools.py           # Multi-tenant KnowledgeService + untrusted excerpt wrapping
│   └── rag/
│       ├── chunker.py                   # Structure-aware Markdown chunker + word-boundary overlap snap
│       ├── embeddings.py                # EmbeddingProvider protocol + OpenAIEmbeddingProvider + cosine
│       ├── retriever.py                 # HybridRetriever (Cosine + Okapi BM25 + RRF + abstention)
│       ├── postgres_retriever.py        # PostgreSQL + pgvector + tsvector RRF retriever
│       ├── evaluator.py                 # Hit Rate@K, MRR@K, Abstention Accuracy evaluator
│       └── judge_evaluator.py           # LLMJudgeEvaluator (faithfulness 1-5 + tool-selection accuracy)
├── data/
│   └── bright_smile_kb.md               # Clinic pricing, whitening prereqs, insurance, parking, policies
├── identity_service/                    # Login, password hashes, access/refresh tokens, memberships (:8001)
├── tenant_admin_service/                # Tenant CRUD, clinic users, logo, palette, voice (:8002)
├── db/
│   ├── schema.sql                       # PostgreSQL + pgvector schema (appointments, kb_chunks, semantic_cache)
│   ├── identity_schema.sql              # Accounts, memberships, tenant access, refresh sessions
│   └── tenant_admin_schema.sql          # Tenant settings
├── frontend/                            # Vite + React + TypeScript Verba-inspired UI (type + voice + barge-in)
│   ├── src/
│   │   ├── App.tsx                      # Shared sign-in and role-based routing
│   │   ├── FrontDesk.tsx                # Streaming chat, quick chips, mic/barge-in
│   │   ├── api/                         # Chat, voice, identity, and tenant-admin clients
│   │   ├── portal/                      # System-admin console and clinic settings screens
│   │   ├── components/ConfirmationCard.tsx  # PendingAction Confirm/Cancel UI
│   │   ├── index.css                    # Clean card layout + pastel ambient glow
│   │   └── types.ts                     # Typed API & WebSocket payloads
│   ├── package.json
│   ├── tsconfig.json
│   └── vite.config.ts
├── tests/
│   ├── test_agent_pipeline.py           # Agent loop, SSE streaming, confirmation gate, tool validation
│   ├── test_voice_pipeline.py           # Cascaded POST /voice/turn + voice_mode + latency metrics
│   ├── test_voice_gateway.py            # /ws/voice full-duplex sentence TTS + barge-in cancellation
│   ├── test_production_reliability.py   # Retries/backoff, fallback, token/cost accumulation
│   ├── test_context_manager.py          # Pair-safe trimming, tool compaction, cache-stable instructions
│   ├── test_security_multitenancy.py    # Tenant isolation, prompt-injection sanitization, 429 rate limit
│   ├── test_persistence_adapters.py     # RedisConversationStore + PostgresHybridRetriever adapters
│   ├── test_semantic_cache.py           # Semantic cache hit/miss, tenant isolation, kb_version, guardrails
│   ├── test_judge_eval.py               # LLM-as-a-judge faithfulness & tool-selection eval
│   ├── test_rag_chunker.py              # Heading stack, breadcrumbs, word-boundary overlap snap
│   ├── test_rag_retriever.py            # Cosine math, paraphrase match, RRF vs vector, abstention
│   └── test_rag_eval.py                 # 10-case golden eval suite + parallel RAG/availability turn
├── Dockerfile
├── .dockerignore
├── docker-compose.yml                   # api + pgvector/pg16 + redis:7-alpine
├── .env
├── .gitignore
├── pyproject.toml
└── requirements.txt
```

### What Has Been Completed
1. **Phases 1–3 (LLM, Agent Loop & Hybrid RAG):**
   - Responses API integration, `TOOL_REGISTRY` Pydantic validation, parallel read-only tools, atomic `ScheduleStore` locking, `PendingAction` two-step confirmation gate, and custom Hybrid RAG (`chunker.py` with `_word_boundary_tail`, `HybridRetriever` with RRF + abstention, golden evals).
2. **Phase 4 (Voice AI — Steps 1–3 Complete; Step 4 Twilio Intentionally Deferred):**
   - **Streaming (`POST /chat/stream`):** `LLMService.stream_response()` + `FrontDeskAgent.handle_message_stream()` stream text deltas over SSE while buffering mid-stream `function_call` events.
   - **Cascaded Voice (`POST /voice/turn`):** `VoiceService` (`STT → FrontDeskAgent(voice_mode=True) → TTS`) returning base64 audio, transcript, `pending_action`, and `stt_ms` / `agent_ms` / `tts_ms` / `total_ms`.
   - **Full-Duplex WebSocket (`/ws/voice`):** `VoiceGateway` with turn-level answer TTS (`audio_delta`), brief spoken check-ins during read-only lookups, and immediate `asyncio.Task` cancellation on `interrupt` / `speech_started` (barge-in).
   - *Twilio Media Streams deferred by choice (avoids carrier/trial costs; plugs into `VoiceGateway` later if needed).*
3. **Phase 5 (Production AI Engineering + Semantic Caching):**
   - **Reliability & Observability:** Exponential backoff + jitter in `LLMService`, fallback replies on `LLMServiceError`, `TokenUsage` + USD cost estimation + structured JSON turn logs.
   - **Context & Prompt Caching (in progress):** Instructions put shared clinic policy before clinic-specific details and dynamic time. `LLMService` includes a stable `prompt_cache_key` (`ai-front-desk-v1`); OpenAI still performs the actual KV/prompt caching automatically when model, token threshold, and prefix eligibility allow it. This is not an application-side KV cache.
   - **Cache observability (implemented; live baseline pending):** `TurnRecorder` in `observability.py` emits one `model_request` event per provider call and exactly one `agent_turn` event per user turn (chat, chat_stream, voice) with `flow`, `turn_type`, `path` (model, small_talk, approval, rejection, semantic_cache), `status` (ok, fallback, max_iterations, interrupted, error), summed tokens, cached ratio and cost. Unknown models report `pricing_known: false`. Turn totals equal the sum of request totals (covered by `tests/test_observability_metrics.py`). `TokenUsage` extracts OpenAI `cached_tokens`; `estimated_prompt_tokens` is a rough content-free estimate (~4 chars/token) and the 1,024-token threshold is diagnostic only. Interrupted (barge-in) streams record the turn but not the unfinished request.
   - **Privacy:** Logs must not include raw instructions, user messages, tool arguments/results, cache keys containing tenant identifiers, auth tokens, or retrieved excerpts. Tenant scope remains isolated; shared cache keys do not imply shared prompt content/cache eligibility.
   - **Multi-Tenancy & Security:** `ContextVar` `tenant_scope`, tenant-scoped stores, `<kb_excerpt untrusted="true">` tag sanitization; `SlidingWindowRateLimiter` (`429` + `Retry-After`). HTTP tenant identity is now derived from the authenticated token rather than a browser-supplied header.
   - **Persistence & Evals:** `db/schema.sql`, `RedisConversationStore`, `PostgresHybridRetriever`, `docker-compose.yml`, and `LLMJudgeEvaluator`.
   - **Semantic Caching:** `SemanticCache` (`cosine >= 0.94`, `tenant_id` + `kb_version` scoped) wired safely into `FrontDeskAgent` for standalone FAQ turns only.
4. **Phase 6 (Containerization, Persistent Stores & Full-Screen React/TypeScript UI):**
   - `Dockerfile`, `.dockerignore`, `docker-compose.yml` (`api` + `postgres` + `redis` with `DATABASE_URL` and `REDIS_URL`), and `CORSMiddleware` in `app/main.py`.
   - `create_app()` and `lifespan` automatically wire `RedisConversationStore` (via `REDIS_URL`, with `_maybe_await()` in `FrontDeskAgent`) and `PostgresHybridRetriever` (via `DATABASE_URL`), auto-ingesting `data/bright_smile_kb.md` into `kb_chunks` on startup.
   - `frontend/` Vite + React + TypeScript full-screen (`100dvh`) app supporting **text streaming** (`/chat/stream`), **live voice + barge-in** (`/ws/voice`) with live interim speech narration, voice-synced text reveal, `Esc` barge-in shortcut, and inline `ConfirmationCard`.
6. **Phase 6.1 (Reliability and persistence follow-up):**
   - Streaming failures surface as readable SSE errors in the chat UI. PostgreSQL KB ingestion refreshes changed chunks, and PostgreSQL RRF includes keyword-only candidates.
   - Semantic FAQ caching is wired by default when the app creates its OpenAI embedding provider. The cache is still process-local memory; the `semantic_cache` database table is not connected.
   - PostgreSQL appointments persist when `DATABASE_URL` is set; booking writes use a transaction-scoped slot lock. Redis-backed rate limiting is shared across API workers when `REDIS_URL` is set.
7. **Phase 7 (Identity, tenant administration, login, and clinic settings):**
   - `identity_service/` is a separate FastAPI service. It stores users, clinic memberships, refresh sessions, and tenant access state in PostgreSQL; password hashes use PBKDF2-SHA256; access tokens are short-lived HS256 JWTs, with rotating HttpOnly refresh cookies.
   - `tenant_admin_service/` is a separate FastAPI service for clinic records, staff provisioning, tenant status, settings, and logo uploads. It creates/pauses user accounts through a service-token-protected identity API.
   - Roles are `system_admin`, `clinic_admin`, and `clinic_user`. The shared login page routes system admins to the tenant console, clinic admins to settings, and clinic users to the front desk.
   - Admins can create clinics, update/pause them, add or pause clinic accounts, and configure timezone, palette, logo, and voice. Clinic admins can edit timezone, pick one of four palettes, and upload PNG/JPEG/WebP logos up to 2 MB.
   - Branding is applied in the chat UI. Tenant voice configuration is applied to `/voice/turn` and `/ws/voice`. Supported choices are `alloy`, `ash`, `ballad`, `coral`, `echo`, `fable`, `onyx`, `nova`, `sage`, `shimmer`, `verse`, `marin`, and `cedar` ([OpenAI Speech API voices](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create)).
   - Front-desk routes derive `tenant_id` from the signed access token, verify that the account is active, and fetch clinic configuration from the tenant-admin service. WebSocket voice sessions use a one-minute signed ticket.
   - Compose exposes the front desk at `:8000`, identity at `:8001`, and tenant admin at `:8002`. PostgreSQL and uploaded logos use named Docker volumes.

---

## 3. Quick Commands

```bash
# Backend tests
cd /Users/kasper/Desktop/mecha/Mec/ai-front-desk
.venv/bin/pytest -v

# Run backend locally (requires valid OPENAI_API_KEY in .env)
.venv/bin/uvicorn app.main:app --reload

# Run frontend locally
cd /Users/kasper/Desktop/mecha/Mec/ai-front-desk/frontend
npm run dev

# Build frontend for production
npm run build

# Run full stack with Docker Compose
cd /Users/kasper/Desktop/mecha/Mec/ai-front-desk
docker compose up --build
```

Before starting Compose, set `BOOTSTRAP_ADMIN_EMAIL` and a 12+ character `BOOTSTRAP_ADMIN_PASSWORD` in `.env`. Set `AUTH_JWT_SECRET` and `IDENTITY_SERVICE_TOKEN` to separate random secrets (for example, generate each with `openssl rand -hex 32`). The Compose fallback secrets are for local development only. Set `COOKIE_SECURE=true` and a real HTTPS `FRONTEND_ORIGIN` in deployment. The first system administrator is created only when the bootstrap variables are present at identity-service startup.

The new identity and tenant-admin database schemas are mounted into PostgreSQL's first-run initialization directory. For a database that already has a persistent volume, apply `db/identity_schema.sql` and `db/tenant_admin_schema.sql` with `psql` before starting the new services.

---

## 4. Next Phases & Future Roadmap

### Phase 7 Follow-up: Identity hardening
- Add password reset/change flows and an invitation flow instead of handing temporary passwords through the admin console.
- Decide whether to keep the first-party identity service or replace its credential handling with a managed identity provider while preserving the token/tenant contract.
- Move logo files from the shared local volume to managed object storage when deploying multiple admin-service replicas.
- Add migrations for existing production databases and expand auth/API tests for role, tenant membership, refresh rotation, account pause, and WebSocket tickets.

### Voice UX follow-up (implemented; live-service validation pending)
- Voice-mode guidance now avoids generated thinking fillers and greeting openers. Code supplies optional acknowledgments, and per-turn voice input tells the model to proceed directly to the answer.
- At WebSocket startup, the server pre-renders eight short acknowledgments and three quick replies in the tenant voice and caches them in memory by voice/model. A turn-level 600 ms timer sends an acknowledgment only if the answer has not started, skips trivial greetings/thanks/goodbyes, randomly skips 25% of turns, and avoids repeating the last clip. Browser audio playback is queued so filler and answer audio do not overlap; barge-in stops scheduled playback.
- The browser captures mono PCM at 24 kHz with an AudioWorklet, sends 100 ms chunks, and uses 500 ms silence endpointing plus a 250 ms minimum voiced duration. The gateway streams PCM to Realtime transcription with `language=en`; if that connection cannot start or fails, it wraps the PCM as WAV and uses the standard transcription endpoint, also with `language=en`.
- The agent handles greetings, thanks, goodbyes, pending yes/no confirmations, and approved actions through deterministic fast paths. Confirmation fast paths still require an actual pending action.
- Completed answer text is synthesized in one request and the speech API response is streamed as 24 kHz PCM chunks to the browser, which schedules playback in order. Empty text after delivery-tag removal returns no audio.
- Voice turn logs separate STT, first model token, visible text, first audio payload, actual browser playback start, endpoint silence, total duration, tool count, and status. They omit transcript and audio content.
- Python compilation and frontend production build pass. The existing WebSocket tests currently stop at authentication: the fixtures do not provide a signed voice ticket or tenant settings response. No 30-session benchmark harness or natural-call audio fixture exists in the repository, so real latency/voice-quality measurements remain pending.

### Voice baseline (2026-12-15, gpt-4.1-mini, 5 conversations x 2 passes, semantic cache off)
Run with `.venv/bin/python -m scripts.baseline`; read any saved run with `.venv/bin/python -m scripts.summarize_metrics reports/<file>.jsonl`.
- First spoken word (wall clock, voice mode): p50 about 3.0-3.3 s, p95 4.1-6.9 s. Full reply p50 about 4.7-4.9 s.
- Every tool question costs two sequential model calls of about 2.2 s each (the first streams nothing while it decides to call a tool). A 3-call booking turn took 7 s.
- The prompt is about 1.7k tokens before the caller speaks (above the 1,024 caching minimum). Cache hits come in 1,536-token blocks but are inconsistent: about half of requests hit, and identical prefixes sometimes report 0 cached tokens. Cached ratio 0.42-0.49.
- Cost is about $0.001 per model turn. Small talk and approvals cost nothing and answer in under 5 ms.
- Booking flow is not deterministic: pass 1 staged the booking and "Yes" executed it; in pass 2 the model checked availability and asked again, so "Yes" went to the model.
- Small sample (8 turns per pass): treat p95 as indicative only.

### Voice latency step 1: knowledge prefetch (done 2026-12-15)
- Before the model call, `app/services/knowledge_prefetch.py` searches the tenant's knowledge base with the patient's message (about 0.5 s median, 1.5 s timeout, failures fall back to the tool) and the agent inserts the wrapped excerpts just before the user message for that request only. They are not saved to history. The `search_clinic_knowledge` tool remains as a fallback. Turn events carry `knowledge_prefetch` (hit/miss/error/off) and `knowledge_prefetch_ms`. Settings: `knowledge_prefetch_enabled`, `knowledge_prefetch_timeout_seconds`.
- The instructions no longer say "ALWAYS call search first", and the "let me look that up" voice examples were removed (they taught the model to say a filler instead of answering).
- Result (same 5 conversations, voice mode): clinic-fact questions (pricing, hours, parking, insurance) now take one model call: about 2.5-3.5 s total instead of 4.8-9.6 s. Pass 2 first text word p50 was 1.4 s (was 3.0 s); pass 1 was 2.9 s because of a cold start (one 4.5 s first token). Answers were checked by hand: grounded, abstains on braces, resists an "ignore your instructions" prompt.
- Not improved yet: availability and booking turns still take two or three sequential model calls (about 5 s). Prefetch also runs on those turns (about 0.5 s, retrieves an irrelevant hours chunk). The real audio start also waits for the whole reply plus TTS, because the answer is synthesized in one request after the text completes.
- Next candidates: skip or make prefetch cheaper (lexical-first) for availability/booking turns; start TTS on the first sentence; shorten replies (a pricing answer ran four sentences against the two-sentence rule); pre-check availability when the caller names a date and time.

### Voice latency step 2: speak sooner, skip wasted lookup, shorter replies (done 2026-12-15)
- **Bug fixed:** `VoiceService.synthesize_stream` called `aiter_bytes`, which does not exist on the installed OpenAI SDK's async streaming response (it is `iter_bytes`). Answer audio would have crashed on a real call; fake speech engines in tests hid it. `tests/test_voice_service_streaming.py` now uses an SDK-shaped fake.
- **First-sentence speech:** `app/services/speech_chunker.py` finds the first complete sentence in the streamed text (at least 25 characters, not an abbreviation, merges tiny openers). `VoiceGateway` sends it to TTS immediately and the remainder as one second request. If the early text came from a pre-tool step and the final reply does not start with it, the whole final reply is spoken. Instant replies (greeting, approval, rejection, cache hit) are marked `final` and are never split, so preset audio still works. Disable with `VOICE_FIRST_SENTENCE_TTS=false`. Trade-off: two TTS requests can differ slightly in delivery; listen for it.
- **Lookup skipped for scheduling-only messages:** `should_prefetch()` skips the knowledge search when a message is clearly scheduling (book, open, 3 PM, Tuesday...) and mentions no clinic fact (price, insurance, parking...). A wrong skip is safe because the AI still has the lookup tool. Turn events show `knowledge_prefetch: skipped`.
- **Shorter replies:** voice instructions now set a 30-word / two-sentence budget with "most important fact first". Replies are not cut by code, so a prerequisite such as the exam rule is never dropped. Turn events carry `reply_words` (count only).
- **Measuring:** `.venv/bin/python -m scripts.voice_latency` drives the real gateway over a WebSocket with real LLM and TTS and records when the caller would first hear sound and the answer. Results (16 turns, text input, no mic/STT):
  - Caller hears the answer: p50 3.85 s -> 2.54 s, p95 7.78 s -> 6.50 s.
  - FAQ gap between first text and first audio: about 2.5 s -> about 0.8-1.3 s.
  - Reply words: p50 about 19-20, max 25-33 (pricing answer went from 42-47 words to 29-32). Spoken length median barely moved (8.0 s -> 7.8 s) because TTS speaks at about 0.4 s per word.
- **Still open:** booking and availability turns still take 4-7 s (two or three sequential model calls; the first call that only emits a tool call takes about 2 s on a 1.7k-token prompt). The approval reply reads the booking ID and runs 12-14 s of speech. Fillers do not fire on the text-input path (they are tied to audio commits), so "any sound" equals "answer" in the text-based script. STT and endpointing (500 ms) are not in these numbers. Speech pace could be raised via TTS instructions. Model call latency on a smaller or faster model is untested.

### Live-test fixes (2026-12-15): cut-off speech and repetitive fillers
- **Bug (my regression from first-sentence speech):** the browser kept PCM playback state under `turn_id`. One turn now sends two audio streams (first sentence, then the rest), so the second `audio_stream_start` overwrote the first stream's state mid-playback and was scheduled immediately, so callers heard the first words and then the end of the reply. Fix: the server gives every audio stream a unique `stream_id` on start, chunk and end events (`turn_id` is kept for playback reports); `FrontDesk.tsx` keys streams by `stream_id` (falling back to `turn_id`) and reports playback with the turn id. `tests/test_voice_gateway.py` now covers two streams in one turn with a streaming fake (the earlier tests had no streaming fake, which hid this). The browser change is verified by `npm run build` and the server test only; confirm by ear.
- **Fillers:** 18 acknowledgments instead of 8, including hesitations ("Umm, let me have a look.", "Hmm, okay, just a sec.", "Uh, one moment.", "Mm-hm, okay, one moment."). `FillerPicker` plays every ready clip once in shuffled order before any repeat and never repeats back to back. Clips are rendered in the background after the session opens (21 clips take about 6 s, cached per voice and pace), so a call no longer waits for them; the first turn right after a cold server start may lack fillers and uses live speech for quick replies. Samples: `reports/filler_samples/`.
- The 25% random skip and the 600 ms timer are unchanged. If the same phrase still seems frequent, it may be the model's own wording (the voice prompt forbids openers like "let me check") rather than a clip.

### Direction (decided 2026-12-15): GPT-Live as the caller-facing voice model
- Architecture: browser audio -> our server -> GPT-Live (`wss://api.openai.com/v1/live/sessions`, model `gpt-live-1.1`, `delegation.type = responses`). GPT-Live talks to the caller; the delegated backend model (candidates `gpt-4.1-mini`, `gpt-6-luna`, `gpt-5.6-luna`; all three were accepted at session start with our 4 tool definitions) reasons and calls tools. Our server runs the tools and returns results.
- Settings: `OPENAI_LIVE_MODEL` (default and `.env` value `gpt-live-1.1`) is the caller-facing GPT-Live model. It is separate from `OPENAI_LIVE_STT_MODEL` (`gpt-live-transcribe`, used by the cascaded path). Planned next: `VOICE_BACKEND` (Phase 2) and `OPENAI_LIVE_DELEGATE_MODEL` (Phase 3, start `gpt-4.1-mini`); nothing reads `OPENAI_LIVE_MODEL` until Phase 2.
- Verified 2026-12-15 with the project key: a `gpt-live-1.1` session starts (`session.started`), and `gpt-live-transcribe` exists in the model list. NOT yet verified: end-to-end audio, tool calls through delegation, latency, barge-in behavior, custom voices on 1.1.
- Facts from the official docs (read via fetch, partly summarized for long pages): audio is PCM 24 kHz base64 (`session.input_audio.append` / `session.output_audio.delta`), streamed continuously with no client commit; backend calls arrive wrapped in `response.event` envelopes and must be read from the nested `response.output_item.done` (`call_id`, `name`, `arguments`); results go back as `response.item.create` (`function_call_output`) followed by `response.create`; `parallel_tool_calls: false` recommended at first. Caller and assistant transcripts arrive as `session.input_transcript.delta` / `session.output_transcript.delta`. Backend work continues after a caller interrupts. Context auto-compacts near 90% of 128k tokens, so keep authoritative state (PendingAction) in our app. Pricing: $0.05/min active, $0.02/min standby, per second, backend billed separately. ZDR-eligible, but creating voices is not.
- Custom voice: recorded voices need account eligibility (contact Sales), a spoken consent recording and a 5-60 s sample from the same person (20 per org); prompt-designed voices are open to all (100 per org). Docs examples use gpt-live-1; support on 1.1 is not stated. Callers must be told the speech is AI-generated.
- Safety requirement: PendingAction approval must be verified by our server from the caller transcript (reuse `_classify_confirmation_reply`), never accepted just because the model says the caller agreed.
- **Phase plan (agreed 2026-12-16; no separate spike, each phase ships with tests and the harness measures it):**
  - **Phase 0, read before coding:** fetch the Live event reference, `live-prompting`, `voice-server-controls`, `voice-latency-cost` and the function-tool declaration example (not read yet). Settle: interruption/barge-in events, tool declaration shape, session duration and concurrency limits, region (`us`/`eu`), and compliance for patient data (healthcare model variants, BAA, retention) before any real clinic traffic.
  - **Phase 1, audio-in harness (backend-agnostic):** `scripts/voice_harness.py` plus fixtures. Caller-only recordings (TTS-generated first, real recordings later) in `reports/audio_fixtures/` with a manifest of expected text and expected tool calls; real-time replay in 100 ms chunks through the browser WebSocket protocol; metrics p50/p90/p95 for end-of-speech to first sound and to answer audio, STT time, transcript accuracy (word error rate), tool correctness, quality gate (dropped turns counted); saved baseline JSON with a better/worse delta. Run it on the current cascade first to get the baseline.
  - **Phase 2, GPT-Live client and audio bridge:** `app/services/live_client.py` (websockets client: `session.start`, `session.started`, `session.input_audio.append`, `session.output_audio.delta`, transcript deltas, close) plus a local fake Live server for offline tests. `VoiceBackend` setting (`cascade` | `gpt_live`) and a Live gateway that bridges browser PCM 24 kHz to GPT-Live and back as `audio_stream_*` events with unique `stream_id`s. Browser: flush playback on interruption, show transcripts, keep the cascade path untouched.
  - **Phase 3, delegated tools:** `delegation.type = responses` with our tool definitions, `parallel_tool_calls: false`. Read calls from nested `response.output_item.done`, run them through the tool registry inside `tenant_scope`, reply with `function_call_output` then `response.create`. Per-clinic instructions and clinic knowledge (small knowledge bases go in the backend instructions or via the search tool; measure which is faster). Backend model is a setting (start `gpt-4.1-mini`, compare `gpt-6-luna` in the harness).
  - **Phase 4, server-verified confirmation gate:** write tools only stage a `PendingAction` and return `confirmation_required`. Execution happens only when our server sees a strict approval in the caller transcript (reuse `_classify_confirmation_reply`) or the UI Confirm button; modifications or rejections clear it; the idempotency key makes a repeated model call harmless. Harness scenarios: yes, no, maybe, change of mind, unrelated reply, and a model that claims approval.
  - **Phase 5, metrics and cost:** `voice_session` and per-turn events (session seconds, active vs standby, delegation latency, tool counts, backend tokens, estimated cost per call), no transcript or audio content in logs; idle timeout and max session length; summary script updated.
  - **Phase 6, voice and disclosure:** start with a prompt-designed voice (open to all), then your recorded voice if the account is eligible (consent phrase, 5-60 s sample, project key with voices scope); confirm `gpt-live-1.1` supports custom voices; caller is told the voice is AI.
  - **Phase 7, tenant control and resilience:** per-clinic backend choice and voice, fall back to the cascade when GPT-Live fails to start or drops, reconnect rules, concurrency guard.
  - **Phase 8, rollout:** harness comparison of cascade vs GPT-Live on identical fixtures, one pilot clinic, then default switch; cascade stays for typed chat and as the fallback.
  - **Not decided yet:** WebSocket bridge (chosen first: tools, safety and metrics stay on our server, and the browser already sends 24 kHz PCM) versus WebRTC (possibly lower latency, revisit after Phase 8 measurements).

### GPT-Live Phase 0 findings (official docs, read 2026-12-16)
- **No speech-start, speech-stop, interruption or assistant-audio-done events exist on the Live WebSocket.** Barge-in and utterance boundaries must come from the browser's own VAD plus our playback state. The model "may keep speaking briefly after an interruption".
- Caller transcripts arrive only as `session.input_transcript.delta` (`delta`, `start_ms`, `end_ms`); there is no completed-turn event, so the confirmation gate must segment utterances with browser speech boundaries. Assistant text arrives as `session.output_transcript.delta`. Input transcription has no documented switch; it simply arrives.
- Tool schema in `delegation.responses.tools`: `{type:"function", name, description, parameters, strict}`; `tool_choice` auto|none|required|named. Round trip: nested `response.output_item.done` -> run tool -> `response.item.create` (`function_call_output`, matching `call_id`) -> `response.create`. Errors seen: `tool_outputs_required`, `function_call_outputs_required`, `responses_validation_failed` (non-fatal), `immutable_field_update`. No full error catalog.
- The live model decides when to delegate from its own instructions ("Delegate to the backend when..." lists); put backend procedures in `delegation.responses.instructions`, not in the live instructions. `acknowledgement_delay_ms` (0-800) controls the automatic spoken acknowledgement; any `session.thinking.append` or `session.commentary.append` cancels pending acknowledgements. Use `session.commentary.append` for speakable updates and `session.thinking.append` for silent context. A spoken "I'm checking" does not prove backend work started.
- Limits stated: instructions 16,384 tokens, each append 500 tokens, initial `input` 128 messages / 8,192 tokens, context 128k with auto-summarization above 90%. NOT stated: maximum session length, concurrent-session numbers, rate limits, error-code catalog. `wake_policy`/standby is documented for WebRTC only (not in the WebSocket `session.start` schema).
- Data: regions US and EU (`us.api.openai.com`, `eu.api.openai.com`; residency can't change after project creation); storage off by default; ZDR supported for sessions; voice creation not ZDR. **BAA, HIPAA and healthcare compliance for GPT-Live are not stated.** The `*-healthcare` models appear only on the pricing page with no description. Decide compliance before real patient calls.
- Voices: default `marin`; `gpt-live-1.1` support for prompt-designed or recorded custom voices is not stated (examples use `gpt-live-1`); test in Phase 6.
- Latency guidance from OpenAI: record delegation receipt, backend start, first useful result, tool start/end, result submission, audio arrival and client playback; compare median and p95 on the same fixed recordings; time the acknowledgement separately from the useful answer.

### Phase 12 status: Google Calendar built, awaiting real key (2026-12-16)
Built (offline-tested with a fake Google API, 158 tests): `app/services/google_calendar.py` (service-account auth, list/insert/get/delete events), `app/services/calendar_schedule.py` (`GoogleCalendarScheduleStore`: same three methods as the in-memory store; 1-hour slots from `CLINIC_SLOTS` so lunch is skipped; any overlapping calendar event blocks a slot; re-check at write time; deterministic event ID + booking ID from tenant/date/time/service/phone for idempotency; cancel needs matching phone and tenant), wiring in `main.py` via `SCHEDULE_BACKEND=google`, `scripts/calendar_smoke.py`.
Settings (`.env`): `SCHEDULE_BACKEND=memory|google`, `GOOGLE_CALENDAR_ID` (saved), `GOOGLE_SERVICE_ACCOUNT_FILE` (path to the JSON key, user adds) or `GOOGLE_SERVICE_ACCOUNT_JSON` (raw or base64, for deployment).
Known limits: one calendar shared by all tenants (dev setup); clinic timezone from `CLINIC_TIMEZONE`; fixed hourly slots and service lengths; Postgres store is overridden when `SCHEDULE_BACKEND=google`; patient name and phone are stored in the event (private fields plus description), so use fake patients on a personal account.
Verified live by the user (2026-12-16): `scripts.calendar_smoke` passes against a real Google Calendar (check, book, slot taken, cancel). Key supplied as separate `.env` fields (TYPE, project_id, private_key, client_email, ...) or file/JSON. App wiring verified: with `SCHEDULE_BACKEND=google` the tool path uses `GoogleCalendarScheduleStore` and restores the memory store on shutdown. NOT yet verified: booking by voice through the Google store, calendar call latency in a real turn.

### Calendar hardening done + next design (2026-12-16)
Done: Google calls retry up to 3 attempts (429, 500/502/503/504, rate-limit 403s, network errors) with 0.3s/0.6s backoff or `Retry-After` (capped at 2 s); a lost insert response is recovered through the fixed event ID (409 -> replay); per-day busy cache `GOOGLE_BUSY_CACHE_SECONDS` (default 8) used for availability only, bookings always re-read fresh and clear it. Race tests: two callers for one slot -> one booking; same caller retrying -> one event.
Known gap: the single-process lock does not protect two server copies. Not done: voice-turn rate limit.
**Next phase idea (user, 2026-12-16): local booking table + outbox.** Save agent bookings in Postgres first (unique index per tenant/date/time enforces one booking per slot across servers), mirror to Google through a retrying outbox. If Google is down: accept as "reserved, pending confirmation", sync later; on sync, re-check for clashes with events humans added and flag conflicts for a person (needs `request_callback`). Availability while Google is down = local bookings + last cached busy list, flagged unverified. The agent must say "reserved" and not "confirmed" until synced. Reuses the existing `PostgresScheduleStore`/appointments table.

### Hybrid booking table + Google mirror (built 2026-12-16)
`app/services/hybrid_schedule.py` (`HybridScheduleStore`), used when `SCHEDULE_BACKEND=google` AND `DATABASE_URL` is set (without a database it falls back to the pure Google store). The `appointments` table is the source of truth for slots (unique active slot per tenant/date/time = one booking even across several server copies); Google Calendar is a mirror. New columns (auto-migrated at startup by `ensure_schema`, also in `db/schema.sql`): `sync_status` (`synced` | `pending_sync` | `pending_cancel` | `conflict`), `google_event_id`, `sync_attempts`, `last_sync_error`, `synced_at`.
Behaviour: availability = saved bookings + Google busy (flagged `calendar_checked: false` with a note when Google is unreachable). Booking saves locally first, then writes the event; if Google is down the booking is "reserved" (`pending_calendar_confirmation`), spoken as "I've reserved ... the clinic will confirm it shortly" (never "confirmed"). Cancel frees the slot immediately and removes the event later if needed. A background loop (`SCHEDULE_SYNC_INTERVAL_SECONDS`, default 30) retries pending rows; if a human event now occupies a reserved slot the row becomes `conflict` and is NOT overwritten. Staff endpoint: `GET /api/bookings/sync-status` (counts + conflicts with patient phone). Rebooking a cancelled slot restores the same Google event.
Tests: `tests/test_hybrid_schedule.py` (10 tests on a throwaway `postgres:16-alpine` Docker container, skipped when Docker is unavailable, or set `TEST_DATABASE_URL`). Verified end to end with real Google + real Postgres (book, mirror, cancel).
Not built: a staff screen for conflicts (only the endpoint), automatic callback to patients of a conflicting booking (needs `request_callback`), per-clinic calendars, voice-turn rate limit.

### Callback capture + short confirmation (built 2026-12-16)
`request_callback` tool (name, phone 7-15 digits, short reason, urgent flag): saved to the `callback_requests` table when `DATABASE_URL` is set (in-memory otherwise), deduped per open request (same phone + reason + booking), no confirmation gate. The agent may say "the front desk will call you" ONLY after the tool returns `saved=true` (prompts for the backend model and the Live voice model updated). Hybrid sync conflicts now create one urgent callback automatically (`source=sync_conflict`, with the booking ID). Staff endpoints: `GET /api/callbacks` (urgent first), `POST /api/callbacks/{id}/done`, both tenant-scoped. No staff screen yet.
Booking confirmation is now short and spoken: "You're all set for a teeth cleaning on Friday, December 18 at 10 AM. Want me to read your reference number for changing it later?" (reserved variant: "I've reserved ... the clinic will confirm it shortly."). The reference ID is no longer volunteered; cancelling still needs booking ID + phone, so the agent reads the ID slowly in small groups only if asked.
Tests: 189 passing (`tests/test_callbacks.py` adds Postgres store, tenant isolation, endpoints, conflict-to-callback). Wiring checked at startup against a throwaway Postgres.
Open ideas: cancel by phone + date/time (so callers don't need the ID); staff screen for callbacks/conflicts; SMS of the reference.

### Phone check, reschedule, reminders (built 2026-12-16)
Phone check: `app/services/phone.py` (free `phonenumbers` library, Google's libphonenumber rules). `PHONE_VALIDATION=strict` (default, applied at app startup) rejects invalid area codes/lengths and made-up patterns (<=2 distinct digits, 7-digit ascending/descending runs); `PHONE_REGION` (default US) is the assumed country for numbers without +. `digits` = old 7-15 digit check. It cannot prove the person owns the number (only an SMS code does; paid). Errors tell the agent to ask the caller to repeat the number.
Cancel by slot: `cancel_appointment` needs phone + (booking_id OR date+time).
Reschedule: `reschedule_appointment(patient_phone, new_date, new_time, booking_id | date+time)`; needs caller confirmation like booking. Order: check new slot, cancel old, book new with same service/name; if the new booking fails the old one is re-booked (`original_kept`). Not a single DB transaction; the rollback covers the small race window.
Reminders (Postgres only): `app/services/reminders.py`. Every `REMINDER_CHECK_INTERVAL_SECONDS` (60) confirmed appointments starting within `REMINDER_LEAD_HOURS` (24) but more than 1 h away, booked more than 1 h ago, get one text; claimed with `FOR UPDATE SKIP LOCKED` so several servers send one; 3 attempts then stop. `REMINDER_SENDER=outbox` (default) sends NOTHING, it only records the message in `outbound_messages` (`GET /api/messages`) for staff or testing; `REMINDER_SENDER=twilio` + `TWILIO_ACCOUNT_SID/AUTH_TOKEN/FROM_NUMBER` sends real SMS (paid; trial credit exists; only tested against a mock HTTP server, not the real Twilio API). Text has day/time/service only, no reference or medical detail. Needs patient consent to text (US: TCPA) and a registered Twilio sender (A2P 10DLC) before real use; nothing collects consent yet.
Tests: 216 passing.

### Clinic workspace: staff inbox, appointments, call history (built 2026-12-16)
Frontend: new `Workspace` page (`frontend/src/portal/Workspace.tsx`, API in `frontend/src/api/workspace.ts`), opened from the front-desk header link "Workspace". Tabs: Today's inbox (callbacks, calendar clashes, auto-refresh 30 s, badge), Appointments (date range, search, show cancelled, Move/Cancel), Calls (admin only: list, filters, transcript, delete), Insights (admin only: counts over 7/30/90 days). `npm run build` passes; the screens have NOT been clicked through in a browser by me.
Backend (main API, all tenant-scoped from the login token): `GET /api/appointments?from&to&q&include_cancelled`, `POST /api/appointments/{id}/cancel`, `POST /api/appointments/{id}/reschedule` {new_date,new_time}, `GET /api/inbox`, `GET /api/conversations` (+`/{id}`, `DELETE /{id}`, admin only), `GET /api/insights?days=` (admin only). Appointment listing exists for the memory, Postgres and hybrid stores; the pure-Google store (no database) returns 501.
Call history: `app/services/call_log.py` (tables `conversations`, `conversation_messages`; memory fallback without a database). Captured on every path: chat and classic voice (agent wrapper), Live WebSocket (gateway), Live WebRTC (sideband). Outcomes (booked, rescheduled, cancelled, callback) come from real tool results via a per-call context binding, not from what the model says. Settings: `STORE_TRANSCRIPTS` (default true; false keeps outcomes only), `TRANSCRIPT_RETENTION_DAYS` (default 90; a purge runs at startup and every 6 hours). Transcripts are visible to `clinic_admin` only; platform admins have no endpoint to read them.
Staff cancel/move trigger no message to the patient; staff are told to call. Conflicts are cleared by moving or cancelling the booking.
Not built: filter for appointments by service, per-clinic hours/services editor (Phase 2), audit table (staff actions are only logged as `staff_action` lines), pagination in the calls list (first 50 shown).
Tests: 236 passing; real-Postgres startup check done.

Clinic facts from `data/bright_smile_kb.md` are preloaded into the Live prompt (`LIVE_PRELOAD_FACTS`, `LIVE_FACTS_MAX_WORDS`); one shared knowledge base for now.

### GPT-Live build status (2026-12-16)
Built and offline-tested (145 tests): harness (Phase 1), Live WebSocket bridge `app/services/live_gateway.py` + `live_client.py` (2), delegated tools with `OPENAI_LIVE_DELEGATE_MODEL` (3), server-verified confirmation `live_actions.py` (4), session metrics/cost log `live_session`, idle and max-length limits (5), voice setting + `LIVE_SPEAK_FIRST` + short prompt `live_prompts.py` (6, 10), `LIVE_PILOT_TENANT_IDS` + cascade fallback + concurrency cap (7), WebRTC session endpoint `/api/live/webrtc/session` + sideband `live_webrtc.py` + browser `frontend/src/api/liveWebrtc.ts` and a "Live call (beta)" button (9), noisy/phone replay `--degrade` and silent-gap metric (11).
Verified live (real API, a few cents): WebSocket bridge, greeting (first sound ~1.4 s) and a delegated pricing lookup (ack ~1.6 s, then the real answer).
NOT verified: WebRTC in a real browser, booking yes/no through real GPT-Live, barge-in, custom/recorded voice, speak-first, `gpt-6-luna` backend, two-instance caller simulation (not built), LLM judge (not built), BAA/HIPAA status.
Bugs found by live runs and fixed: GPT-Live streams silence frames constantly (now ignored); turn closed after the "one sec" line (now waits for the spoken result); stale delegations time out after 20 s.
Baseline (cascade, 26 turns): answer starts p50 5.0 s, p95 8.5 s; heard transcript p50 1.4 s. Saved in `reports/harness/`.

### Phase 9-11 source notes (OpenAI lesson transcripts pasted by the user, 2026-12-16)
- Connect lesson: WebRTC is recommended for browser, mobile and server audio (handles compression and uneven packets; a WebSocket needs us to smooth playback). Flow: user clicks Start (mic permission) -> browser creates SDP offer -> our server (holds the API key) creates the session with offer + model + instructions -> OpenAI returns SDP answer -> browser connects. Audio tracks both ways plus a data channel for transcripts/session/delegation events. Later a server sideband WebSocket joins the same session. Long calls auto-summarize; save critical details in our app and re-supply them. SIP exists for phone callers.
- Customize lesson: choose built-in voice, prompted voice (describe accent/tone/pace) or recorded voice (with consent); make the assistant speak first via opening instructions (example: AI + "call may be recorded" notice); give saved user context at setup; keep the live prompt short and put SOPs in the backend model. Prompt order: role/personality, backchannel policy, interruptions, what to say while delegated work runs. (Implemented: `live_prompts.py`, `LIVE_SPEAK_FIRST`.)
- Evaluate lesson: measure conversation (wait time, interruptions, silent gaps during delegation, listen to recordings) and task (right tool + arguments, record saved, optional LLM judge). Crawl = clean TTS audio replayed; walk = real or noisy/phone-quality audio; run = full multi-turn with a second GPT-Live instance playing the caller. Run each scenario several times; keep passed cases as a regression suite; add real failures. (Built: crawl + walk via `--degrade noise|phone`, silent-gap metric, repeats, compare. NOT built: run-level two-Live simulation, LLM judge.)

### Phase 9 (added 2026-12-16 at the user's request): WebRTC transport
Browser connects to GPT-Live directly over WebRTC; our server mints the session (instructions, tools, voice) and attaches through the sideband WebSocket to run tools and the `ActionGate`. Reuses `ActionGate`, `live_prompts`, the backend-tool handler and metrics from Phases 2-5. Needs a browser test by the user (cannot be verified offline).

### Transport decision: WebSocket bridge now, WebRTC next (user note 2026-12-16)
- The user says OpenAI recommends WebRTC for GPT-Live (built for audio, lower latency than a WebSocket hop through our server). Built first: a server-side WebSocket bridge (`app/services/live_gateway.py`) because it is testable offline and measurable by the harness.
- WebRTC plan: browser connects to OpenAI directly (`POST /v1/live/sessions`, our server mints the session with the same instructions/tools); our server attaches via the sideband WebSocket (`/v1/live/sessions/{id}/attach`) to run tools and the confirmation gate. `ActionGate` and the backend-tool handler are transport-independent and will be reused.
- Open issues for WebRTC: audio no longer passes our server, so the browser must still tell us speech boundaries for the confirmation gate; sideband replays the last 3 s of events on attach; session creation bills 15 s of initialization; `wake_policy`/`idle_timeout_s` standby applies (WebRTC only).

### Voice pace: default speed (done 2026-12-15)
- Measured speech rate was already 130-165 words/min (normal conversation is 140-170); the very long spoken turns came from reading the booking ID (about 60 words/min) and from word count, not slow talking. Pace only shortens speaking time; it does not make the answer start sooner.
- `OPENAI_TTS_SPEED` (default 1.1, allowed 0.9-1.25) is sent as the speech engine's `speed` on every request, streamed and non-streamed. `VoiceService` takes an optional per-call `speed`, which the per-clinic setting will use.
- Preset clips (fillers and quick replies) are cached per voice, model and speed. If the speech model rejects `speed` (the replacement for gpt-4o-mini-tts may), the service retries once without it, remembers that, and logs a warning, so voice never fails over pace.
- Listening samples (four paces, two passages) are in `reports/pace_samples/`. Measured with the same sentence: 1.0 = 7.8 s, brisk instructions = 7.0 s, speed 1.15 = 7.0 s, speed 1.3 = 5.9 s (too fast).
- **Delegated task brief: per-clinic pace (not started; the developer wants this handed off while core voice performance stays the focus).**
  - Goal: each clinic chooses relaxed (0.95), normal (1.1, default) or brisk (1.2) speech pace, next to the voice choice.
  - Database: add `speech_pace TEXT NOT NULL DEFAULT 'normal'` to `tenants` in `db/tenant_admin_schema.sql`, plus a documented `ALTER TABLE tenants ADD COLUMN IF NOT EXISTS speech_pace TEXT NOT NULL DEFAULT 'normal';` for existing volumes.
  - `tenant_admin_service/main.py`: add `speech_pace` to the create and update models and to the public tenant JSON (`_tenant_json`), validate against `{relaxed, normal, brisk}` next to the `VOICES` check, and let clinic admins edit it like palette and voice.
  - `app/main.py` and `app/services/voice_gateway.py`: read `clinic["speech_pace"]` (default `normal` when missing), map it to a speed, and pass `speed=` to `prepare_filler_audio`, `get_cached_voice_audio`, `synthesize` and `synthesize_stream` (all already accept it). Both `/voice/turn` and `/ws/voice` must use it.
  - Frontend: `types.ts`, `api/portal.ts`, a selector in `portal/AdminConsole.tsx` and `portal/ClinicSettingsPage.tsx`.
  - Acceptance: tests for validation, default for old rows, pace reaching the speech request on both voice routes, and per-pace clip caching; `pytest`, `compileall` and `npm run build` pass; no raw secrets or message text in logs.
- **(Superseded detail)** Original sketch of the same work:
   `speech_pace` column (relaxed 0.95 / normal 1.1 / brisk 1.2, default normal) on the tenant record plus an `ALTER TABLE` for existing volumes, validation and public JSON in `tenant_admin_service`, pass it from `app/main.py` through `VoiceGateway` and `/voice/turn` to `prepare_filler_audio(voice, speed)` and the speech calls, and a selector next to the voice picker in `AdminConsole.tsx` and `ClinicSettingsPage.tsx`.

### Design idea (parked, from the developer): background booking service
- Delegate booking and cancelling to a background service: the voice agent hands the request off, stays free to answer other questions, then returns with the result (or the failure) when the work finishes. Goal: stop blocking the call on the slowest turns (4-7 s today, plus long confirmation speech).
- Keep the `PendingAction` confirmation gate (the patient still says yes before anything is written), use idempotency keys, and give the agent a spoken way to report success, a taken slot, or an outage. Pairs naturally with Phase 8 (Google Calendar). Not started; voice work comes first.

### Phase 8A (partly done, see the latency sections): Prompt Caching & Agent Latency Optimization
- **Baseline and metric contract:** Emit separate per-model-request and per-agent-turn structured metrics for chat, streaming chat, voice turns, tool cycles, follow-ups, approvals, and semantic-cache hits. Include request/turn type, model, latency, input/output/cached tokens, cached-token ratio, tool-call count, and status. Do not log message or prompt contents.
- **Eligibility inspection:** Record approximate prompt-token size and whether the estimated prompt passes the current model's documented caching minimum; label the estimate as approximate. Confirm model support and thresholds against current OpenAI docs before changing assumptions. Inspect cache hits from real response usage, not estimates alone.
- **Stable prefix:** Keep common policy and stable tool definitions byte-for-byte consistent and early. Place clinic-specific instructions, voice mode, dynamic clock, retrieved knowledge, and conversation history after the shared portion where API structure permits. Never weaken tenant/security instructions for cache reuse.
- **Cache visibility:** Derive `cache_hit` and cached-token ratio from provider usage and summarize them by model and flow. Use a stable, non-sensitive cache key; avoid tenant names, patient data, or secrets in keys/logs. Account for provider cache retention behavior and minimum token thresholds.
- **Measure and tune:** Compare representative short FAQ, long follow-up, tool-cycle, and voice scenarios before/after. Track p50/p95 latency, uncached/cached input, cost, and response quality. Change context trimming/tool schema only when measurements justify it.
- **Verification gate:** Add/update unit coverage for request kwargs, usage extraction, estimates/ratios, and metric classification; run backend tests, Python compilation, frontend build when affected, and a staging smoke test. Current in-progress edits have not yet passed this gate.

### Phase 9 (Future): Telephony, Retrieval Scaling & Deployment
- **Cross-encoder reranker** after RRF in `HybridRetriever` if clinic KBs grow to 100+ pages.
- **Telephony & Cloud Deployment:** Optional Twilio Media Streams / SIP adapter on `VoiceGateway` once ready for live phone traffic, plus production AWS/cloud deployment.

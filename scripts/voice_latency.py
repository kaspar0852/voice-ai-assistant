from __future__ import annotations

import base64
from datetime import datetime
import json
from pathlib import Path
import statistics
import sys
import time
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.auth_tokens import issue_token
from app.config import get_settings
from app.main import create_app
from app.tools.appointment_tools import schedule_store
from scripts.baseline import build_conversations
from scripts.summarize_metrics import percentile

SECRET = "voice-latency-script-secret-0123456789"
TENANT = "latency_check"
PASSES = 2
PCM_BYTES_PER_SECOND = 24000 * 2


def _ticket() -> str:
    claims = {"sub": "script", "role": "clinic_user", "tenant_id": TENANT, "tenant_ids": [TENANT], "typ": "voice_ticket"}
    return issue_token(claims, SECRET, lifetime_seconds=300)


def run_turn(ws: Any, message: str) -> dict[str, Any]:
    started = time.perf_counter()
    ws.send_json({"type": "text_input", "message": message})
    result: dict[str, Any] = {"first_text_ms": None, "first_sound_ms": None, "answer_audio_ms": None, "answer_audio_seconds": 0.0, "filler": False}
    while True:
        event = ws.receive_json()
        elapsed = (time.perf_counter() - started) * 1000.0
        kind = event["type"]
        if kind == "text_delta" and result["first_text_ms"] is None:
            result["first_text_ms"] = elapsed
        elif kind == "audio_delta":
            if result["first_sound_ms"] is None:
                result["first_sound_ms"] = elapsed
            if event.get("kind") == "filler":
                result["filler"] = True
            elif result["answer_audio_ms"] is None:
                result["answer_audio_ms"] = elapsed
        elif kind == "audio_stream_start" and event.get("kind") == "answer":
            if result["first_sound_ms"] is None:
                result["first_sound_ms"] = elapsed
            if result["answer_audio_ms"] is None:
                result["answer_audio_ms"] = elapsed
        elif kind == "audio_stream_chunk":
            result["answer_audio_seconds"] += len(base64.b64decode(event["audio_base64"])) / PCM_BYTES_PER_SECOND
        elif kind == "error":
            result["error"] = event.get("detail")
            result["done_ms"] = elapsed
            return result
        elif kind == "turn_done":
            result["done_ms"] = elapsed
            result["reply_words"] = len(event.get("reply", "").split())
            return result


def stat(values: list[float]) -> str:
    return f"p50 {percentile(values, 0.5):>5.0f} ms   p95 {percentile(values, 0.95):>5.0f} ms" if values else "n/a"


def main() -> int:
    cfg = get_settings().model_copy(
        update={"auth_jwt_secret": SECRET, "identity_service_token": "", "database_url": "", "redis_url": ""}
    )
    if not cfg.openai_api_key:
        print("OPENAI_API_KEY is not configured in .env.")
        return 1
    app = create_app(settings=cfg)
    rows: list[dict[str, Any]] = []
    with TestClient(app) as client:
        clinic = {"clinic_name": cfg.clinic_name, "timezone": cfg.clinic_timezone, "voice_id": cfg.openai_tts_voice}
        app.state.tenant_admin_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=clinic))
        )
        with client.websocket_connect(f"/ws/voice?ticket={_ticket()}") as warm:
            warm.receive_json()
        print(f"Model {cfg.openai_model}, TTS {cfg.openai_tts_model}, voice {cfg.openai_tts_voice}. {PASSES} passes x {len(build_conversations())} conversations.")
        for pass_number in range(1, PASSES + 1):
            schedule_store.reset()
            for name, messages in build_conversations():
                with client.websocket_connect(f"/ws/voice?ticket={_ticket()}") as ws:
                    assert ws.receive_json()["type"] == "session_ready"
                    for index, message in enumerate(messages):
                        row = {"pass": pass_number, "conversation": name, "turn": index + 1, **run_turn(ws, message)}
                        rows.append(row)
                        fmt = lambda v: f"{v:>6.0f}" if v is not None else "  none"
                        print(
                            f"P{pass_number} {name:<26} t{index + 1} text {fmt(row['first_text_ms'])} | any sound {fmt(row['first_sound_ms'])}"
                            f" | answer audio {fmt(row['answer_audio_ms'])} | spoken {row['answer_audio_seconds']:>4.1f}s"
                            f" | words {row.get('reply_words', '?')}{' | ERROR ' + str(row['error']) if 'error' in row else ''}"
                        )
    spoken = [r for r in rows if r["answer_audio_ms"] is not None]
    print("\nSummary over", len(rows), "turns (", len(spoken), "with spoken answers )")
    print("  first text appears   :", stat([r["first_text_ms"] for r in rows if r["first_text_ms"] is not None]))
    print("  caller hears any sound:", stat([r["first_sound_ms"] for r in spoken]))
    print("  caller hears the ANSWER:", stat([r["answer_audio_ms"] for r in spoken]))
    print("  answer length spoken  : median", f"{statistics.median([r['answer_audio_seconds'] for r in spoken]):.1f} s" if spoken else "n/a")
    out = Path(__file__).resolve().parents[1] / "reports" / f"voice_latency_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(rows, indent=1))
    print("Saved", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

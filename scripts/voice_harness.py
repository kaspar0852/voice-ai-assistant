from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time

import httpx
from fastapi.testclient import TestClient
from openai import AsyncOpenAI

from app.auth_tokens import issue_token
from app.config import Settings, get_settings
from app.main import create_app
from app.tools.appointment_tools import schedule_store
from scripts.harness.degrade import apply_degradation
from scripts.harness.driver import run_turn
from scripts.harness.fixtures import FIXTURE_DIR, build_fixtures, load_pcm
from scripts.harness.metrics import (
    TurnResult,
    compare,
    drop_reason,
    evaluate_checks,
    results_to_json,
    summarize,
)
from scripts.harness.scenarios import Scenario, build_scenarios, conversations

REPORT_DIR = Path(__file__).resolve().parents[1] / "reports" / "harness"
CALLER_VOICE = "echo"
CALLER_STYLE = "Speak like a real person on a phone call: natural, casual and clear, at a normal pace."
SECRET = "voice-harness-secret-0123456789abcdef"
TENANT = "harness_clinic"


def ticket() -> str:
    claims = {"sub": "harness", "role": "clinic_user", "tenant_id": TENANT, "tenant_ids": [TENANT], "typ": "voice_ticket"}
    return issue_token(claims, SECRET, lifetime_seconds=900)


def harness_settings(**overrides: object) -> Settings:
    base = get_settings().model_copy(
        update={"auth_jwt_secret": SECRET, "identity_service_token": "", "database_url": "", "redis_url": "", **overrides}
    )
    return base


def select(scenarios: list[Scenario], only: str | None) -> list[Scenario]:
    if not only:
        return scenarios
    wanted = {name.strip() for name in only.split(",")}
    return [s for s in scenarios if s.conversation in wanted or s.id in wanted]


async def cmd_build_fixtures(only: str | None) -> int:
    cfg = get_settings()
    client = AsyncOpenAI(api_key=cfg.openai_api_key)

    async def synth(text: str) -> bytes:
        response = await client.audio.speech.create(
            model=cfg.openai_tts_model, voice=CALLER_VOICE, input=text,
            response_format="pcm", instructions=CALLER_STYLE,
        )
        return response.content

    manifest = await build_fixtures(select(build_scenarios(), only), synth, CALLER_VOICE)
    for scenario_id, item in manifest.items():
        print(f"{scenario_id:<24} {item['seconds']:>5.1f}s  {item['text'][:70]}")
    print(f"Fixtures in {FIXTURE_DIR}")
    return 0


def cmd_run(label: str, repeats: int, only: str | None, backend: str, baseline: str | None, degrade: str = "none") -> int:
    cfg = harness_settings(voice_backend=backend) if "voice_backend" in Settings.model_fields else harness_settings()
    if not cfg.openai_api_key:
        print("OPENAI_API_KEY is not configured in .env.")
        return 1
    scenarios = select(build_scenarios(), only)
    app = create_app(settings=cfg)
    results: list[TurnResult] = []
    clinic = {"clinic_name": cfg.clinic_name, "timezone": cfg.clinic_timezone, "voice_id": cfg.openai_tts_voice}
    with TestClient(app) as client:
        app.state.tenant_admin_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=clinic))
        )
        with client.websocket_connect(f"/ws/voice?ticket={ticket()}") as warm:
            warm.receive_json()
        time.sleep(8)
        print(f"Backend {backend}, model {cfg.openai_model}, {repeats} repeat(s), {len(scenarios)} turns each.")
        for repeat in range(1, repeats + 1):
            schedule_store.reset()
            for name, items in conversations(scenarios):
                with client.websocket_connect(f"/ws/voice?ticket={ticket()}") as ws:
                    assert ws.receive_json()["type"] == "session_ready"
                    for scenario in items:
                        result = run_turn(ws, scenario, apply_degradation(degrade, load_pcm(scenario, CALLER_VOICE)), repeat, mode="live" if backend == "gpt_live" else "cascade")
                        result.failed_checks = evaluate_checks(scenario.checks, result)
                        result.drop_reason = drop_reason(result)
                        results.append(result)
                        fmt = lambda v: f"{v:>6.0f}" if v is not None else "  none"
                        print(
                            f"r{repeat} {scenario.id:<22} heard {fmt(result.transcript_ms)} | sound {fmt(result.first_sound_ms)}"
                            f" | answer {fmt(result.answer_audio_ms)} | wer {result.wer if result.wer is not None else '-'}"
                            f" | {'DROPPED:' + result.drop_reason if result.drop_reason else ('FAILED:' + ','.join(result.failed_checks) if result.failed_checks else 'ok')}"
                        )
    summary = summarize(results)
    payload = results_to_json(label, summary, results)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"{label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    out.write_text(json.dumps(payload, indent=1))
    print("\n" + json.dumps(summary, indent=1))
    print("Saved", out)
    if baseline:
        print("\n".join(compare(json.loads(Path(baseline).read_text()), payload)))
    return 0


def cmd_compare(before: str, after: str) -> int:
    print("\n".join(compare(json.loads(Path(before).read_text()), json.loads(Path(after).read_text()))))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audio-in voice harness")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build-fixtures")
    build.add_argument("--only")
    run = sub.add_parser("run")
    run.add_argument("--label", default="cascade")
    run.add_argument("--repeats", type=int, default=2)
    run.add_argument("--only")
    run.add_argument("--backend", default="cascade")
    run.add_argument("--baseline")
    run.add_argument("--degrade", choices=["none", "noise", "phone"], default="none")
    cmp_ = sub.add_parser("compare")
    cmp_.add_argument("before")
    cmp_.add_argument("after")
    args = parser.parse_args(argv)
    if args.command == "build-fixtures":
        return asyncio.run(cmd_build_fixtures(args.only))
    if args.command == "run":
        return cmd_run(args.label, args.repeats, args.only, args.backend, args.baseline, args.degrade)
    return cmd_compare(args.before, args.after)


if __name__ == "__main__":
    sys.exit(main())

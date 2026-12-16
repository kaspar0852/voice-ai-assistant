from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import json
import logging
from pathlib import Path
import sys
import time

from app.agents.agent import FrontDeskAgent
from app.config import get_settings
from app.rag.embeddings import OpenAIEmbeddingProvider
from app.services.conversation_store import ConversationStore
from app.services.knowledge_prefetch import build_knowledge_prefetch
from app.services.llm_service import LLMService
from app.tools.appointment_tools import schedule_store
from app.tools.knowledge_tools import knowledge_service
from scripts.summarize_metrics import format_report, parse_events, percentile

TENANT_ID = "baseline"
PASSES = 2


def _next_open_weekday(offset_days: int) -> date:
    candidate = date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate


def build_conversations() -> list[tuple[str, list[str]]]:
    target = _next_open_weekday(3)
    spoken_date = f"{target.strftime('%A')}, {target.strftime('%B')} {target.day}"
    return [
        ("pricing question", ["How much does teeth whitening cost?"]),
        ("hours then follow-up", ["What are your hours on Saturday?", "And is there parking nearby?"]),
        ("greeting then insurance", ["Hi", "Do you take Delta Dental insurance?"]),
        ("availability check", [f"Is 3 PM open on {spoken_date}?"]),
        (
            "booking with confirmation",
            [f"Book a teeth cleaning for Alex Rivera, 555-0199, at 3 PM on {spoken_date}.", "Yes"],
        ),
    ]


class MetricCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def run_turn(agent: FrontDeskAgent, message: str, conversation_id: str | None) -> tuple[str, dict[str, float | str]]:
    started = time.perf_counter()
    first_text_ms: float | None = None
    cid = conversation_id
    async for event in agent.handle_message_stream(
        message=message,
        conversation_id=conversation_id,
        voice_mode=True,
        tenant_id=TENANT_ID,
    ):
        if event["type"] == "text_delta" and first_text_ms is None:
            first_text_ms = (time.perf_counter() - started) * 1000.0
        elif event["type"] == "done":
            cid = event["result"].conversation_id
    total_ms = (time.perf_counter() - started) * 1000.0
    return cid or "", {"first_text_ms": first_text_ms if first_text_ms is not None else total_ms, "total_ms": total_ms}


async def run_pass(agent: FrontDeskAgent, conversations: list[tuple[str, list[str]]]) -> list[dict[str, float | str]]:
    schedule_store.reset()
    wall: list[dict[str, float | str]] = []
    for name, messages in conversations:
        cid: str | None = None
        for index, message in enumerate(messages):
            cid, timings = await run_turn(agent, message, cid)
            wall.append({"conversation": name, "turn": index + 1, **timings})
    return wall


def wall_report(wall: list[dict[str, float | str]]) -> str:
    first = [float(w["first_text_ms"]) for w in wall]
    total = [float(w["total_ms"]) for w in wall]
    return (
        f"Wall clock over {len(wall)} turns: first spoken word p50={percentile(first, 0.5):.0f} ms, "
        f"p95={percentile(first, 0.95):.0f} ms; full reply p50={percentile(total, 0.5):.0f} ms, "
        f"p95={percentile(total, 0.95):.0f} ms"
    )


async def main() -> int:
    cfg = get_settings()
    if not cfg.openai_api_key or cfg.openai_api_key == "your-openai-api-key-here":
        print("OPENAI_API_KEY is not configured in .env.")
        return 1

    knowledge_service.configure(
        embedding_provider=OpenAIEmbeddingProvider(api_key=cfg.openai_api_key, model=cfg.openai_embedding_model),
        kb_path=cfg.knowledge_base_path,
        retriever=None,
    )
    await knowledge_service.ensure_indexed()

    llm = LLMService(
        api_key=cfg.openai_api_key,
        model=cfg.openai_model,
        temperature=cfg.openai_temperature,
        max_output_tokens=cfg.openai_max_output_tokens,
        top_p=cfg.openai_top_p,
        reasoning_effort=cfg.openai_reasoning_effort,
        timeout_seconds=cfg.openai_timeout_seconds,
    )
    agent = FrontDeskAgent(
        llm_service=llm,
        conversation_store=ConversationStore(),
        clinic_name=cfg.clinic_name,
        clinic_timezone=cfg.clinic_timezone,
        max_tool_iterations=cfg.max_tool_iterations,
        semantic_cache=None,
        knowledge_prefetch=(
            build_knowledge_prefetch(knowledge_service, cfg.knowledge_prefetch_timeout_seconds)
            if cfg.knowledge_prefetch_enabled
            else None
        ),
    )

    capture = MetricCapture()
    logger = logging.getLogger("ai_front_desk")
    logger.setLevel(logging.INFO)
    logger.addHandler(capture)

    conversations = build_conversations()
    print(f"Model: {cfg.openai_model}. {len(conversations)} conversations x {PASSES} passes. Semantic FAQ cache is off. Knowledge prefetch: {'on' if cfg.knowledge_prefetch_enabled else 'off'}.")
    reports_dir = Path(__file__).resolve().parents[1] / "reports"
    reports_dir.mkdir(exist_ok=True)
    out_path = reports_dir / f"baseline_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jsonl"

    for pass_number in range(1, PASSES + 1):
        start_index = len(capture.lines)
        wall = await run_pass(agent, conversations)
        pass_lines = capture.lines[start_index:]
        print(f"\n=== Pass {pass_number} ===")
        print(format_report(parse_events(pass_lines)))
        print(wall_report(wall))
        with out_path.open("a", encoding="utf-8") as handle:
            for line in pass_lines:
                handle.write(json.dumps({"pass": pass_number, **json.loads(line)}) + "\n")

    print(f"\nRaw metric events saved to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

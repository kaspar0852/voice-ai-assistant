from datetime import date as dt_date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent import FrontDeskAgent
from app.rag.evaluator import EvalCase, evaluate_retriever
from app.rag.retriever import HybridRetriever
from app.services.conversation_store import ConversationStore
from app.tools.knowledge_tools import knowledge_service
from app.tools.registry import execute_tool, is_read_only_tool
from tests.test_rag_retriever import ConceptMockEmbeddingProvider


def _next_open_weekday(offset_days: int = 1) -> str:
    candidate = dt_date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate.isoformat()


class FakeLLMService:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def create_response(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        self.calls.append(
            {
                "input_items": list(input_items),
                "instructions": instructions,
                "tools": tools,
            }
        )
        return self._responses.pop(0)


def _fn_call(call_id: str, name: str, arguments: str) -> SimpleNamespace:
    return SimpleNamespace(
        type="function_call",
        call_id=call_id,
        name=name,
        arguments=arguments,
    )


def _text_response(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        output=[
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(text=text)],
            )
        ],
        output_text=text,
    )


@pytest.fixture
async def configured_kb_retriever() -> HybridRetriever:
    kb_path = Path(__file__).resolve().parents[1] / "data" / "bright_smile_kb.md"
    retriever = await HybridRetriever.from_markdown(
        markdown_text=kb_path.read_text(encoding="utf-8"),
        source="bright_smile_kb.md",
        embedding_provider=ConceptMockEmbeddingProvider(),
    )
    knowledge_service.configure(retriever=retriever)
    return retriever


@pytest.mark.anyio
async def test_rag_golden_eval_suite(configured_kb_retriever: HybridRetriever) -> None:
    golden_cases = [
        EvalCase(
            query="How much is a standard adult teeth cleaning without insurance?",
            expected_section="Pricing & Fee Schedule",
            expected_terms=("$120", "prophylaxis"),
        ),
        EvalCase(
            query="How much does it cost to brighten my teeth?",
            expected_section="Teeth Whitening",
            expected_terms=("$350", "$95"),
        ),
        EvalCase(
            query="What foods should I avoid after whitening?",
            expected_section="Whitening Aftercare",
            expected_terms=("48 hours", "coffee"),
        ),
        EvalCase(
            query="Do you accept DeltaCare HMO?",
            expected_section="Insurance & Payment Policies",
            expected_terms=("not", "hmo"),
        ),
        EvalCase(
            query="Is MetLife PDP Plus in-network?",
            expected_section="Insurance & Payment Policies",
            expected_terms=("metlife pdp plus",),
        ),
        EvalCase(
            query="What is your late cancellation fee?",
            expected_section="Cancellation & Late Arrival Policy",
            expected_terms=("$50", "24 hours"),
        ),
        EvalCase(
            query="Where do patients park?",
            expected_section="Clinic Hours, Location & Parking",
            expected_terms=("oakwood garage", "2-hour"),
        ),
        EvalCase(
            query="Are you open on Sundays?",
            expected_section="Clinic Hours, Location & Parking",
            expected_terms=("closed on sundays",),
        ),
        EvalCase(
            query="Do you offer pet grooming or veterinary dental care?",
            should_abstain=True,
        ),
        EvalCase(
            query="Do you perform general anesthesia sedation for wisdom teeth?",
            should_abstain=True,
        ),
    ]

    report = await evaluate_retriever(
        retriever=configured_kb_retriever,
        cases=golden_cases,
        top_k=3,
        min_vector_score=0.35,
    )
    assert report.failures == []
    assert report.hit_rate_at_k == 1.0
    assert report.mrr_at_k >= 0.85
    assert report.abstention_accuracy == 1.0


@pytest.mark.anyio
async def test_search_clinic_knowledge_tool_and_abstention(
    configured_kb_retriever: HybridRetriever,
) -> None:
    assert is_read_only_tool("search_clinic_knowledge") is True

    found = json.loads(
        await execute_tool(
            "search_clinic_knowledge",
            json.dumps({"query": "whitening price and prerequisite exam"}),
        )
    )
    assert found["found"] is True
    assert any("$350" in item["content"] for item in found["results"])

    # Empty / off-topic abstention returns structured guidance not to guess
    missing = json.loads(
        await execute_tool(
            "search_clinic_knowledge",
            json.dumps({"query": "helicopter landing pad"}),
        )
    )
    assert missing["found"] is False
    assert missing["results"] == []
    assert "Do NOT guess" in missing["instruction"]


@pytest.mark.anyio
async def test_agent_runs_rag_and_availability_in_parallel(
    configured_kb_retriever: HybridRetriever,
) -> None:
    target_date = _next_open_weekday(2)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_rag",
                        "search_clinic_knowledge",
                        json.dumps({"query": "teeth whitening cost"}),
                    ),
                    _fn_call(
                        "call_avail",
                        "check_availability",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "whitening",
                            }
                        ),
                    ),
                ]
            ),
            _text_response(
                "In-office LED whitening is $350 (plus a $95 exam if needed), and 15:00 is open!"
            ),
        ]
    )
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )

    result = await agent.handle_message(
        "How much is whitening and is 3pm open?"
    )
    assert result.tool_calls_executed == 2
    assert "$350" in result.reply

    second_turn_items = fake_llm.calls[1]["input_items"]
    outputs = [
        item for item in second_turn_items if item.get("type") == "function_call_output"
    ]
    assert [o["call_id"] for o in outputs] == ["call_rag", "call_avail"]
    rag_payload = json.loads(outputs[0]["output"])
    avail_payload = json.loads(outputs[1]["output"])
    assert rag_payload["found"] is True
    assert avail_payload["available"] is True

import json
from types import SimpleNamespace

import pytest

from app.rag.judge_evaluator import JudgeEvalCase, LLMJudgeEvaluator
from tests.test_agent_pipeline import FakeLLMService


@pytest.mark.anyio
async def test_llm_judge_evaluator_scores_faithfulness_and_tool_accuracy() -> None:
    fake_judge_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output_text=json.dumps(
                    {
                        "faithfulness_score": 5,
                        "grounded": True,
                        "reason": "Price matches the retrieved whitening excerpt.",
                    }
                )
            ),
            SimpleNamespace(
                output_text=json.dumps(
                    {
                        "faithfulness_score": 1,
                        "grounded": False,
                        "reason": "Invented a $99 whitening discount not in context.",
                    }
                )
            ),
        ]
    )

    evaluator = LLMJudgeEvaluator(llm_service=fake_judge_llm)  # type: ignore[arg-type]
    summary = await evaluator.evaluate_suite(
        [
            JudgeEvalCase(
                query="How much is LED whitening?",
                retrieved_contexts=["In-office LED whitening costs $350 for 60 minutes."],
                expected_tools=["search_clinic_knowledge"],
                actual_tools=["search_clinic_knowledge"],
                agent_reply="In-office LED whitening is $350 for a 60-minute session.",
            ),
            JudgeEvalCase(
                query="Do you offer braces?",
                retrieved_contexts=[],
                expected_tools=["search_clinic_knowledge"],
                actual_tools=[],
                agent_reply="Yes, we offer $99 whitening specials!",
            ),
        ]
    )

    assert summary.total_cases == 2
    assert summary.mean_faithfulness == 3.0
    assert summary.grounded_rate == 0.5
    assert summary.tool_selection_accuracy == 0.5
    assert summary.results[0].grounded is True
    assert summary.results[1].grounded is False

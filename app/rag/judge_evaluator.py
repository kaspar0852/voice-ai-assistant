from dataclasses import dataclass
import json
from typing import Any

from app.services.llm_service import LLMService

_JUDGE_INSTRUCTIONS = (
    "You are an impartial QA evaluator for a dental clinic AI front desk assistant.\n"
    "Given the user query, retrieved context excerpts, and the assistant's reply, "
    "score whether the reply is strictly grounded in the retrieved context (no invented "
    "prices, policies, or appointment times).\n"
    "Respond ONLY with valid JSON: "
    '{"faithfulness_score": <int 1..5>, "grounded": <bool>, "reason": "<short explanation>"}'
)


@dataclass(frozen=True)
class JudgeEvalCase:
    query: str
    retrieved_contexts: list[str]
    expected_tools: list[str]
    actual_tools: list[str]
    agent_reply: str


@dataclass(frozen=True)
class JudgeEvalResult:
    query: str
    faithfulness_score: int
    grounded: bool
    tool_selection_match: bool
    reason: str


@dataclass(frozen=True)
class JudgeSummary:
    total_cases: int
    mean_faithfulness: float
    grounded_rate: float
    tool_selection_accuracy: float
    results: list[JudgeEvalResult]


class LLMJudgeEvaluator:
    """Evaluates response faithfulness (LLM-as-a-judge) and tool-selection accuracy."""

    def __init__(self, llm_service: LLMService) -> None:
        self._llm = llm_service

    async def evaluate_case(self, case: JudgeEvalCase) -> JudgeEvalResult:
        prompt = json.dumps(
            {
                "query": case.query,
                "retrieved_contexts": case.retrieved_contexts,
                "agent_reply": case.agent_reply,
            },
            ensure_ascii=False,
        )
        response = await self._llm.create_response(
            input_items=[{"role": "user", "content": prompt}],
            instructions=_JUDGE_INSTRUCTIONS,
            tools=None,
        )
        raw_text = (getattr(response, "output_text", "") or "").strip()
        try:
            parsed: dict[str, Any] = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = {
                "faithfulness_score": 1,
                "grounded": False,
                "reason": "Judge output was not valid JSON.",
            }

        score = max(1, min(5, int(parsed.get("faithfulness_score", 1))))
        grounded = bool(parsed.get("grounded", score >= 4))
        reason = str(parsed.get("reason", ""))
        tool_match = sorted(case.expected_tools) == sorted(case.actual_tools)

        return JudgeEvalResult(
            query=case.query,
            faithfulness_score=score,
            grounded=grounded,
            tool_selection_match=tool_match,
            reason=reason,
        )

    async def evaluate_suite(self, cases: list[JudgeEvalCase]) -> JudgeSummary:
        if not cases:
            return JudgeSummary(
                total_cases=0,
                mean_faithfulness=0.0,
                grounded_rate=0.0,
                tool_selection_accuracy=0.0,
                results=[],
            )
        results = [await self.evaluate_case(c) for c in cases]
        n = len(results)
        return JudgeSummary(
            total_cases=n,
            mean_faithfulness=round(sum(r.faithfulness_score for r in results) / n, 3),
            grounded_rate=round(sum(1 for r in results if r.grounded) / n, 3),
            tool_selection_accuracy=round(
                sum(1 for r in results if r.tool_selection_match) / n, 3
            ),
            results=results,
        )

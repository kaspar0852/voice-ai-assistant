import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent import FrontDeskAgent
from app.services.conversation_store import ConversationStore
from app.services.llm_service import LLMService, LLMServiceError
from tests.test_agent_pipeline import _fn_call, _next_open_weekday


class _FlakyClient:
    def __init__(self, fail_times: int, response: Any) -> None:
        self._fail_times = fail_times
        self._response = response
        self.attempts = 0
        self.responses = SimpleNamespace(create=self._create)

    async def _create(self, **kwargs: Any) -> Any:
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise TimeoutError("Transient timeout")
        return self._response


@pytest.mark.anyio
async def test_llm_service_retries_transient_errors_and_succeeds() -> None:
    svc = LLMService(
        api_key="test-key",
        model="gpt-4.1-mini",
        max_retries=2,
        base_delay_seconds=0.001,
        max_delay_seconds=0.002,
    )
    fake_client = _FlakyClient(fail_times=2, response=SimpleNamespace(output_text="Recovered!"))
    svc._client = fake_client  # type: ignore[assignment]

    res = await svc.create_response(input_items=[], instructions="sys")
    assert res.output_text == "Recovered!"
    assert fake_client.attempts == 3


@pytest.mark.anyio
async def test_llm_service_raises_after_max_retries_and_agent_falls_back() -> None:
    svc = LLMService(
        api_key="test-key",
        model="gpt-4.1-mini",
        max_retries=1,
        base_delay_seconds=0.001,
        max_delay_seconds=0.002,
    )
    fake_client = _FlakyClient(fail_times=5, response=None)
    svc._client = fake_client  # type: ignore[assignment]

    with pytest.raises(LLMServiceError):
        await svc.create_response(input_items=[], instructions="sys")

    agent = FrontDeskAgent(llm_service=svc, conversation_store=ConversationStore())
    result = await agent.handle_message("What are your Saturday hours?")
    assert "trouble connecting" in result.reply.lower()
    assert result.usage is not None
    assert result.usage["total_tokens"] == 0


@pytest.mark.anyio
async def test_agent_accumulates_token_usage_and_cost_across_tool_calls() -> None:
    target_date = _next_open_weekday(2)

    class _UsageLLM:
        model = "gpt-4.1-mini"

        def __init__(self) -> None:
            self._responses = [
                SimpleNamespace(
                    output=[
                        _fn_call(
                            "call_u1",
                            "check_availability",
                            json.dumps(
                                {
                                    "date": target_date,
                                    "time": "10:00",
                                    "service": "checkup",
                                }
                            ),
                        )
                    ],
                    usage=SimpleNamespace(
                        input_tokens=500,
                        output_tokens=40,
                        input_tokens_details=SimpleNamespace(cached_tokens=200),
                    ),
                ),
                SimpleNamespace(
                    output=[],
                    output_text="10:00 AM is available.",
                    usage=SimpleNamespace(
                        input_tokens=700,
                        output_tokens=20,
                        input_tokens_details=SimpleNamespace(cached_tokens=400),
                    ),
                ),
            ]

        async def create_response(
            self,
            input_items: list[dict[str, Any]],
            instructions: str,
            tools: list[dict[str, Any]] | None = None,
        ) -> Any:
            return self._responses.pop(0)

    agent = FrontDeskAgent(
        llm_service=_UsageLLM(),  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )
    res = await agent.handle_message(f"Is 10am open on {target_date}?")
    assert res.usage is not None
    assert res.usage["input_tokens"] == 1200
    assert res.usage["cached_tokens"] == 600
    assert res.usage["output_tokens"] == 60
    assert res.usage["total_tokens"] == 1260
    assert res.usage["estimated_cost_usd"] > 0


def test_llm_service_passes_optional_generation_parameters() -> None:
    default_llm = LLMService(api_key="test-key", model="gpt-4.1-mini")
    default_kwargs = default_llm._build_request_kwargs(
        input_items=[{"role": "user", "content": "Hi"}],
        instructions="Be helpful.",
    )
    assert "temperature" not in default_kwargs
    assert "max_output_tokens" not in default_kwargs
    assert "top_p" not in default_kwargs
    assert "reasoning" not in default_kwargs

    tuned_llm = LLMService(
        api_key="test-key",
        model="gpt-5.4-mini",
        temperature=0.2,
        max_output_tokens=300,
        top_p=0.9,
        reasoning_effort="low",
        timeout_seconds=15.0,
    )
    tuned_kwargs = tuned_llm._build_request_kwargs(
        input_items=[{"role": "user", "content": "Hi"}],
        instructions="Be helpful.",
        tools=[{"type": "function", "name": "ping"}],
    )
    assert tuned_kwargs["temperature"] == 0.2
    assert tuned_kwargs["max_output_tokens"] == 300
    assert tuned_kwargs["top_p"] == 0.9
    assert tuned_kwargs["reasoning"] == {"effort": "low"}
    assert "tools" in tuned_kwargs

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent import FrontDeskAgent
from app.services.conversation_store import ConversationStore
from app.services.knowledge_prefetch import build_knowledge_prefetch
from app.services.tenant_context import get_current_tenant_id
from tests.test_agent_pipeline import (
    FakeLLMService,
    _fn_call,
    _next_open_weekday,
    _text_response,
    reset_mock_schedule,
)

_ = reset_mock_schedule

REFERENCE = '<kb_excerpt source="kb.md" section="Whitening" untrusted="true">\nWhitening is $350.\n</kb_excerpt>'


def _agent(llm: Any, prefetch: Any) -> FrontDeskAgent:
    return FrontDeskAgent(llm_service=llm, conversation_store=ConversationStore(), knowledge_prefetch=prefetch)


def _turn_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    found = []
    for record in caplog.records:
        try:
            payload = json.loads(record.getMessage())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("event") == "agent_turn":
            found.append(payload)
    return found


@pytest.fixture(autouse=True)
def capture_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="ai_front_desk")


def _reference_index(items: list[dict[str, Any]]) -> int | None:
    for index, item in enumerate(items):
        if isinstance(item.get("content"), str) and "<clinic_reference" in item["content"]:
            return index
    return None


@pytest.mark.anyio
async def test_prefetched_reference_sits_before_user_message_and_is_not_saved(caplog: pytest.LogCaptureFixture) -> None:
    async def prefetch(message: str) -> str | None:
        return REFERENCE

    llm = FakeLLMService([_text_response("Whitening is three hundred fifty dollars.")])
    store = ConversationStore()
    agent = FrontDeskAgent(llm_service=llm, conversation_store=store, knowledge_prefetch=prefetch)
    result = await agent.handle_message("How much is whitening?")

    sent = llm.calls[0]["input_items"]
    reference_index = _reference_index(sent)
    assert reference_index is not None
    assert sent[reference_index + 1] == {"role": "user", "content": "How much is whitening?"}
    assert "Whitening is $350." in sent[reference_index]["content"]
    assert len(llm.calls) == 1
    assert all("clinic_reference" not in str(item) for item in store.get_history(result.conversation_id))
    assert _turn_events(caplog)[0]["knowledge_prefetch"] == "hit"


@pytest.mark.anyio
async def test_prefetch_miss_sends_no_reference(caplog: pytest.LogCaptureFixture) -> None:
    async def prefetch(message: str) -> str | None:
        return None

    llm = FakeLLMService([_text_response("Okay.")])
    await _agent(llm, prefetch).handle_message("Tell me something unrelated to the clinic")
    assert _reference_index(llm.calls[0]["input_items"]) is None
    assert _turn_events(caplog)[0]["knowledge_prefetch"] == "miss"


@pytest.mark.anyio
async def test_prefetch_failure_does_not_break_the_turn(caplog: pytest.LogCaptureFixture) -> None:
    async def prefetch(message: str) -> str | None:
        raise asyncio.TimeoutError()

    llm = FakeLLMService([_text_response("Sorry, I will check.")])
    result = await _agent(llm, prefetch).handle_message("How much is whitening?")
    assert result.reply == "Sorry, I will check."
    event = _turn_events(caplog)[0]
    assert event["knowledge_prefetch"] == "error"
    assert event["status"] == "ok"


@pytest.mark.anyio
async def test_prefetch_disabled_reports_off(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_text_response("Hello there friend.")])
    await _agent(llm, None).handle_message("What are your hours?")
    assert _turn_events(caplog)[0]["knowledge_prefetch"] == "off"


@pytest.mark.anyio
async def test_small_talk_and_approval_skip_prefetch() -> None:
    calls: list[str] = []

    async def prefetch(message: str) -> str | None:
        calls.append(message)
        return REFERENCE

    await _agent(FakeLLMService([]), prefetch).handle_message("Thanks")
    assert calls == []


@pytest.mark.anyio
async def test_reference_survives_tool_cycle_without_breaking_call_pairs() -> None:
    async def prefetch(message: str) -> str | None:
        return REFERENCE

    availability = SimpleNamespace(
        output=[
            _fn_call(
                "call_1",
                "check_availability",
                json.dumps({"date": _next_open_weekday(2), "time": "10:00", "service": "whitening"}),
            )
        ]
    )
    llm = FakeLLMService([availability, _text_response("Ten is open.")])
    await _agent(llm, prefetch).handle_message("How much is whitening and is 10am open?")

    second = llm.calls[1]["input_items"]
    reference_index = _reference_index(second)
    assert reference_index is not None
    assert second[reference_index + 1]["role"] == "user"
    call_index = next(i for i, item in enumerate(second) if item.get("type") == "function_call")
    assert second[call_index + 1]["type"] == "function_call_output"


@pytest.mark.anyio
async def test_stream_path_uses_prefetch(caplog: pytest.LogCaptureFixture) -> None:
    async def prefetch(message: str) -> str | None:
        return REFERENCE

    llm = FakeLLMService([_text_response("Three fifty.")])
    events = [e async for e in _agent(llm, prefetch).handle_message_stream("How much is whitening?", voice_mode=True)]
    assert events[-1]["type"] == "done"
    assert len(llm.calls) == 1
    reference_index = _reference_index(llm.calls[0]["input_items"])
    assert reference_index is not None
    assert llm.calls[0]["input_items"][-1]["role"] == "developer"
    assert _turn_events(caplog)[0]["knowledge_prefetch"] == "hit"


@pytest.mark.anyio
async def test_prefetch_runs_inside_the_patients_tenant_scope() -> None:
    seen: list[str] = []

    async def prefetch(message: str) -> str | None:
        seen.append(get_current_tenant_id())
        return None

    await _agent(FakeLLMService([_text_response("Sure thing there.")]), prefetch).handle_message(
        "How much is whitening?", tenant_id="clinic_b"
    )
    assert seen == ["clinic_b"]


class _FakeKnowledge:
    def __init__(self, indexed: bool, result: dict[str, Any], delay: float = 0.0) -> None:
        self.is_indexed = indexed
        self._result = result
        self._delay = delay
        self.queries: list[str] = []

    async def search(self, query: str, top_k: int = 3) -> dict[str, Any]:
        self.queries.append(query)
        await asyncio.sleep(self._delay)
        return self._result


@pytest.mark.anyio
async def test_builder_returns_joined_excerpts_when_found() -> None:
    service = _FakeKnowledge(True, {"found": True, "results": [{"content": "A"}, {"content": "B"}]})
    assert await build_knowledge_prefetch(service)("question") == "A\nB"
    assert service.queries == ["question"]


@pytest.mark.anyio
async def test_builder_returns_none_when_not_indexed_or_not_found() -> None:
    not_indexed = _FakeKnowledge(False, {"found": True, "results": [{"content": "A"}]})
    assert await build_knowledge_prefetch(not_indexed)("q") is None
    assert not_indexed.queries == []
    assert await build_knowledge_prefetch(_FakeKnowledge(True, {"found": False, "results": []}))("q") is None


@pytest.mark.anyio
async def test_builder_raises_on_timeout() -> None:
    slow = _FakeKnowledge(True, {"found": True, "results": [{"content": "A"}]}, delay=0.5)
    with pytest.raises(asyncio.TimeoutError):
        await build_knowledge_prefetch(slow, timeout_seconds=0.01)("q")


def test_instructions_point_to_reference_block_before_tool() -> None:
    agent = _agent(FakeLLMService([]), None)
    voice = agent._build_instructions(voice_mode=True)
    assert "<clinic_reference>" in voice
    assert "ALWAYS call" not in voice
    assert "let me look that up" not in voice.lower()


@pytest.mark.anyio
async def test_scheduling_only_message_skips_prefetch(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[str] = []

    async def prefetch(message: str) -> str | None:
        calls.append(message)
        return REFERENCE

    llm = FakeLLMService([_text_response("Three PM is open.")])
    await _agent(llm, prefetch).handle_message("Is 3 PM open on Tuesday?")
    assert calls == []
    assert _reference_index(llm.calls[0]["input_items"]) is None
    assert _turn_events(caplog)[0]["knowledge_prefetch"] == "skipped"

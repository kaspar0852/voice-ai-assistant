import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.agent import FrontDeskAgent
from app.services.conversation_store import ConversationStore
from app.services.llm_service import LLMServiceError
from app.services.observability import (
    TokenUsage,
    TurnRecorder,
    extract_usage_from_response,
)
from tests.test_agent_pipeline import (
    FakeLLMService,
    _fn_call,
    _next_open_weekday,
    _text_response,
    reset_mock_schedule,
)

_ = reset_mock_schedule


def _usage(response: Any, input_tokens: int, cached: int, output_tokens: int) -> Any:
    response.usage = SimpleNamespace(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        input_tokens_details=SimpleNamespace(cached_tokens=cached),
    )
    return response


def _availability_call(call_id: str = "call_avail", secret_note: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        output=[
            _fn_call(
                call_id,
                "check_availability",
                json.dumps(
                    {
                        "date": _next_open_weekday(2),
                        "time": "10:00",
                        "service": "teeth_cleaning" + secret_note,
                    }
                ),
            )
        ]
    )


def _events(caplog: pytest.LogCaptureFixture, name: str) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for record in caplog.records:
        try:
            payload = json.loads(record.getMessage())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("event") == name:
            parsed.append(payload)
    return parsed


@pytest.fixture(autouse=True)
def capture_metric_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="ai_front_desk")


def _agent(llm: Any, **kwargs: Any) -> FrontDeskAgent:
    return FrontDeskAgent(llm_service=llm, conversation_store=ConversationStore(), **kwargs)


def test_extract_usage_reads_cached_tokens_and_ratio() -> None:
    response = _usage(SimpleNamespace(), 2000, 1500, 80)
    usage = extract_usage_from_response(response)
    assert usage == TokenUsage(input_tokens=2000, cached_tokens=1500, output_tokens=80)
    assert usage.cached_token_ratio == 0.75


def test_extract_usage_handles_missing_usage_and_zero_input() -> None:
    usage = extract_usage_from_response(SimpleNamespace())
    assert usage == TokenUsage()
    assert usage.cached_token_ratio == 0.0


def test_cost_discounts_cached_input_and_flags_unknown_pricing() -> None:
    usage = TokenUsage(input_tokens=1_000_000, cached_tokens=1_000_000, output_tokens=0)
    assert usage.estimate_cost_usd("gpt-4.1-mini") == 0.10
    recorder = TurnRecorder(flow="chat", tenant_id="t", model="made-up-model")
    assert recorder._base("agent_turn")["pricing_known"] is False


@pytest.mark.anyio
async def test_chat_turn_emits_one_request_and_one_turn(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_usage(_text_response("We open at 9."), 1500, 1024, 20)])
    result = await _agent(llm).handle_message("When do you open?", tenant_id="clinic_a")

    requests = _events(caplog, "model_request")
    turns = _events(caplog, "agent_turn")
    assert len(requests) == 1
    assert len(turns) == 1
    assert requests[0]["flow"] == "chat"
    assert requests[0]["cache_hit"] is True
    assert requests[0]["cached_token_ratio"] == pytest.approx(1024 / 1500, abs=1e-4)
    assert requests[0]["tenant_id"] == "clinic_a"
    assert turns[0]["status"] == "ok"
    assert turns[0]["path"] == "model"
    assert turns[0]["request_count"] == 1
    assert turns[0]["input_tokens"] == 1500
    assert result.usage is not None and result.usage["cached_tokens"] == 1024


@pytest.mark.anyio
async def test_tool_cycle_turn_tokens_equal_sum_of_requests(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService(
        [
            _usage(_availability_call(), 1200, 0, 30),
            _usage(_text_response("10am is open."), 1400, 1100, 25),
        ]
    )
    result = await _agent(llm).handle_message("Is 10am open?")

    requests = _events(caplog, "model_request")
    turns = _events(caplog, "agent_turn")
    assert len(requests) == 2
    assert len(turns) == 1
    assert [r["tool_call_count"] for r in requests] == [1, 0]
    assert turns[0]["request_count"] == 2
    assert turns[0]["tool_calls_executed"] == 1
    for field in ("input_tokens", "cached_tokens", "output_tokens"):
        assert turns[0][field] == sum(r[field] for r in requests)
    assert turns[0]["estimated_cost_usd"] == pytest.approx(
        sum(r["estimated_cost_usd"] for r in requests), abs=1e-6
    )
    assert result.usage is not None and result.usage["input_tokens"] == 2600


@pytest.mark.anyio
async def test_follow_up_turn_is_labelled(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_text_response("First."), _text_response("Second.")])
    agent = _agent(llm)
    first = await agent.handle_message("What are your hours?")
    await agent.handle_message("And on Saturday?", conversation_id=first.conversation_id)

    turns = _events(caplog, "agent_turn")
    assert [t["turn_type"] for t in turns] == ["initial", "follow_up"]


@pytest.mark.anyio
async def test_stream_turn_records_usage_and_first_token(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_usage(_text_response("We open at nine."), 900, 0, 12)])
    events = [e async for e in _agent(llm).handle_message_stream("When do you open?")]

    done = events[-1]
    assert done["type"] == "done"
    assert done["result"].usage is not None
    assert done["result"].usage["input_tokens"] == 900

    requests = _events(caplog, "model_request")
    turns = _events(caplog, "agent_turn")
    assert len(requests) == 1 and len(turns) == 1
    assert requests[0]["flow"] == "chat_stream"
    assert requests[0]["first_token_ms"] is not None
    assert turns[0]["status"] == "ok"
    assert turns[0]["input_tokens"] == 900


@pytest.mark.anyio
async def test_stream_tool_cycle_does_not_double_count(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService(
        [
            _usage(_availability_call(), 1000, 0, 10),
            _usage(_text_response("Yes it is open."), 1100, 900, 15),
        ]
    )
    _ = [e async for e in _agent(llm).handle_message_stream("Is 10am open?")]

    requests = _events(caplog, "model_request")
    turns = _events(caplog, "agent_turn")
    assert len(requests) == 2 and len(turns) == 1
    assert turns[0]["input_tokens"] == 2100
    assert turns[0]["cached_tokens"] == 900


@pytest.mark.anyio
async def test_voice_mode_flow_label(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_text_response("Nine to five.")])
    await _agent(llm).handle_message("What are your hours?", voice_mode=True)
    assert _events(caplog, "agent_turn")[0]["flow"] == "voice"


@pytest.mark.anyio
async def test_small_talk_emits_turn_without_model_requests(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([])
    await _agent(llm).handle_message("Hello")
    events = [e async for e in _agent(FakeLLMService([])).handle_message_stream("Thanks")]
    assert events[-1]["type"] == "done"

    assert _events(caplog, "model_request") == []
    turns = _events(caplog, "agent_turn")
    assert [t["path"] for t in turns] == ["small_talk", "small_talk"]
    assert all(t["status"] == "ok" and t["request_count"] == 0 for t in turns)
    assert all(t["input_tokens"] == 0 for t in turns)


@pytest.mark.anyio
async def test_approval_turn_emits_turn_without_model_requests(caplog: pytest.LogCaptureFixture) -> None:
    target_date = _next_open_weekday(3)
    booking_call = SimpleNamespace(
        output=[
            _fn_call(
                "call_book",
                "book_appointment",
                json.dumps(
                    {
                        "date": target_date,
                        "time": "11:00",
                        "service": "teeth_cleaning",
                        "patient_name": "Sam Lee",
                        "patient_phone": "555-0202",
                    }
                ),
            )
        ]
    )
    llm = FakeLLMService([booking_call, _text_response("Shall I book 11:00 for Sam?")])
    agent = _agent(llm)
    staged = await agent.handle_message("Book a cleaning for Sam Lee at 11 on " + target_date)
    assert staged.pending_action is not None
    caplog.clear()

    approved = await agent.handle_message(
        "yes", conversation_id=staged.conversation_id, confirm_pending=True
    )
    assert approved.pending_action is None
    assert _events(caplog, "model_request") == []
    turn = _events(caplog, "agent_turn")[0]
    assert turn["path"] == "approval"
    assert turn["status"] == "ok"
    assert turn["tool_calls_executed"] == 1


@pytest.mark.anyio
async def test_semantic_cache_hit_is_labelled(caplog: pytest.LogCaptureFixture) -> None:
    class StubCache:
        async def lookup(self, message: str, tenant_id: str) -> str:
            return "Cached answer."

        async def store(self, *args: Any, **kwargs: Any) -> None:
            return None

    result = await _agent(FakeLLMService([]), semantic_cache=StubCache()).handle_message("Do you take insurance?")  # type: ignore[arg-type]
    assert result.reply == "Cached answer."
    turn = _events(caplog, "agent_turn")[0]
    assert turn["path"] == "semantic_cache"
    assert turn["request_count"] == 0


@pytest.mark.anyio
async def test_llm_failure_records_error_request_and_fallback_turn(caplog: pytest.LogCaptureFixture) -> None:
    class FailingLLM:
        async def create_response(self, **kwargs: Any) -> Any:
            raise LLMServiceError("boom")

    result = await _agent(FailingLLM()).handle_message("What are your Saturday hours?")
    assert "trouble connecting" in result.reply.lower()

    requests = _events(caplog, "model_request")
    turns = _events(caplog, "agent_turn")
    assert [r["status"] for r in requests] == ["error"]
    assert len(turns) == 1
    assert turns[0]["status"] == "fallback"


@pytest.mark.anyio
async def test_max_iterations_status_and_request_count(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_usage(_availability_call("c1"), 500, 0, 5), _usage(_availability_call("c2"), 600, 0, 5)])
    result = await _agent(llm, max_tool_iterations=2).handle_message("Check availability")
    assert "front desk staff" in result.reply

    turn = _events(caplog, "agent_turn")[0]
    assert turn["status"] == "max_iterations"
    assert turn["request_count"] == 2
    assert turn["input_tokens"] == 1100
    assert result.usage is not None and result.usage["input_tokens"] == 1100


@pytest.mark.anyio
async def test_stream_failure_without_completion_emits_error_turn(caplog: pytest.LogCaptureFixture) -> None:
    class FailingStreamLLM:
        async def stream_response(self, **kwargs: Any) -> Any:
            raise LLMServiceError("stream boom")
            yield {}

    with pytest.raises(LLMServiceError):
        _ = [e async for e in _agent(FailingStreamLLM()).handle_message_stream("What are your hours?")]

    assert [r["status"] for r in _events(caplog, "model_request")] == ["error"]
    turn = _events(caplog, "agent_turn")[0]
    assert turn["status"] == "error"


@pytest.mark.anyio
async def test_barge_in_closing_stream_marks_turn_interrupted(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_text_response("Our whitening costs three hundred fifty dollars.")])
    stream = _agent(llm).handle_message_stream("Tell me about whitening", voice_mode=True)
    first = await stream.__anext__()
    assert first["type"] == "text_delta"
    await stream.aclose()

    turns = _events(caplog, "agent_turn")
    assert len(turns) == 1
    assert turns[0]["status"] == "interrupted"
    assert turns[0]["flow"] == "voice"


@pytest.mark.anyio
async def test_metric_events_never_contain_conversation_content(caplog: pytest.LogCaptureFixture) -> None:
    secret_message = "SECRET-MESSAGE-Jane-Doe-555-0100"
    secret_tool_arg = "SECRET-TOOL-ARG"
    secret_reply = "SECRET-REPLY-TEXT"
    llm = FakeLLMService(
        [
            _usage(_availability_call(secret_note=secret_tool_arg), 800, 0, 10),
            _usage(_text_response(secret_reply), 900, 0, 10),
        ]
    )
    await _agent(llm).handle_message(secret_message, tenant_id="clinic_a")
    _ = [e async for e in _agent(FakeLLMService([_text_response(secret_reply)])).handle_message_stream(secret_message)]

    all_logged = "\n".join(record.getMessage() for record in caplog.records)
    assert _events(caplog, "agent_turn")
    for secret in (secret_message, secret_tool_arg, secret_reply, "Jane"):
        assert secret not in all_logged


@pytest.mark.anyio
async def test_reply_word_count_is_recorded_without_content(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLLMService([_text_response("We open at nine."), _text_response("Closed on Sundays only.")])
    agent = _agent(llm)
    await agent.handle_message("When do you open?")
    _ = [e async for e in agent.handle_message_stream("And on Sundays?")]
    turns = _events(caplog, "agent_turn")
    assert [t["reply_words"] for t in turns] == [4, 4]

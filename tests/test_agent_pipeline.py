import asyncio
from datetime import date as dt_date, timedelta
import json
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.agents.agent import FrontDeskAgent
from app.config import Settings
from app.main import create_app
from auth_helpers import authed_client, make_settings
from app.services.conversation_store import ConversationStore
from app.tools.appointment_tools import schedule_store
from app.tools.registry import (
    execute_tool,
    is_read_only_tool,
    requires_confirmation_tool,
)


def _next_open_weekday(offset_days: int = 1) -> str:
    candidate = dt_date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:  # skip Sundays (clinic closed)
        candidate += timedelta(days=1)
    return candidate.isoformat()


@pytest.fixture(autouse=True)
def reset_mock_schedule() -> None:
    schedule_store.reset()


class FakeLLMService:
    """Deterministic fake LLMService for testing the Responses API agent loop."""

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

    async def stream_response(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        response = await self.create_response(input_items, instructions, tools)
        output_text = getattr(response, "output_text", None)
        if isinstance(output_text, str) and output_text:
            # Emit word-by-word deltas to simulate real token streaming
            words = output_text.split(" ")
            for idx, word in enumerate(words):
                chunk = word if idx == 0 else f" {word}"
                yield {"type": "text_delta", "delta": chunk}
        yield {"type": "response_completed", "response": response}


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


@pytest.mark.anyio
async def test_execute_tool_booked_slot_returns_alternatives() -> None:
    raw = json.dumps(
        {"date": "2026-12-11", "time": "14:00", "service": "teeth_cleaning"}
    )
    result = json.loads(await execute_tool("check_availability", raw))
    assert result["available"] is False
    assert "15:00" in result["alternatives"]
    assert "14:00" not in result["alternatives"]


@pytest.mark.anyio
async def test_execute_tool_open_slot() -> None:
    raw = json.dumps(
        {"date": "2026-12-11", "time": "15:00", "service": "checkup"}
    )
    result = json.loads(await execute_tool("check_availability", raw))
    assert result["available"] is True
    assert result["alternatives"] == []


@pytest.mark.anyio
async def test_execute_tool_validation_and_error_recovery() -> None:
    unknown = json.loads(await execute_tool("delete_db", "{}"))
    assert "Unknown tool" in unknown["error"]

    bad_json = json.loads(await execute_tool("check_availability", "{not-json"))
    assert "Invalid JSON" in bad_json["error"]

    bad_time = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps(
                {"date": "2026-12-11", "time": "2pm", "service": "teeth_cleaning"}
            ),
        )
    )
    assert bad_time["error"] == "Validation failed"
    assert any("24-hour HH:MM" in err["message"] for err in bad_time["details"])


@pytest.mark.anyio
async def test_book_appointment_state_conflict_and_idempotency() -> None:
    target_date = _next_open_weekday(3)
    assert is_read_only_tool("check_availability") is True
    assert is_read_only_tool("book_appointment") is False
    assert requires_confirmation_tool("book_appointment") is True
    assert requires_confirmation_tool("cancel_appointment") is True

    booking_payload = json.dumps(
        {
            "date": target_date,
            "time": "15:00",
            "service": "teeth_cleaning",
            "patient_name": "Sarah Lee",
            "patient_phone": "555-0192",
        }
    )
    first = json.loads(await execute_tool("book_appointment", booking_payload))
    assert first["booked"] is True
    assert first["idempotent_replay"] is False
    assert first["booking_id"].startswith("BSD-")

    check_after = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps(
                {"date": target_date, "time": "15:00", "service": "teeth_cleaning"}
            ),
        )
    )
    assert check_after["available"] is False
    assert "15:00" not in check_after["alternatives"]

    replay = json.loads(await execute_tool("book_appointment", booking_payload))
    assert replay["booked"] is True
    assert replay["idempotent_replay"] is True
    assert replay["booking_id"] == first["booking_id"]

    other_patient = json.loads(
        await execute_tool(
            "book_appointment",
            json.dumps(
                {
                    "date": target_date,
                    "time": "15:00",
                    "service": "teeth_cleaning",
                    "patient_name": "Chris Park",
                    "patient_phone": "555-9999",
                }
            ),
        )
    )
    assert other_patient["booked"] is False
    assert "no longer available" in other_patient["error"]
    assert "16:00" in other_patient["alternatives"]


@pytest.mark.anyio
async def test_cancel_appointment_ownership_and_idempotency() -> None:
    wrong_phone = json.loads(
        await execute_tool(
            "cancel_appointment",
            json.dumps({"booking_id": "BSD-MOCK0001", "patient_phone": "555-9999"}),
        )
    )
    assert wrong_phone["cancelled"] is False
    assert "does not match" in wrong_phone["error"]

    cancelled = json.loads(
        await execute_tool(
            "cancel_appointment",
            json.dumps({"booking_id": "BSD-MOCK0001", "patient_phone": "555-0101"}),
        )
    )
    assert cancelled["cancelled"] is True
    assert cancelled["idempotent_replay"] is False

    # Slot 2026-12-11 10:00 should now be open
    reopened = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps(
                {"date": "2026-12-11", "time": "10:00", "service": "checkup"}
            ),
        )
    )
    assert reopened["available"] is True

    replay = json.loads(
        await execute_tool(
            "cancel_appointment",
            json.dumps({"booking_id": "BSD-MOCK0001", "patient_phone": "5550101"}),
        )
    )
    assert replay["cancelled"] is True
    assert replay["idempotent_replay"] is True


@pytest.mark.anyio
async def test_book_appointment_atomic_concurrency_and_validation() -> None:
    target_date = _next_open_weekday(4)
    p1 = json.dumps(
        {
            "date": target_date,
            "time": "16:00",
            "service": "checkup",
            "patient_name": "Alice Wong",
            "patient_phone": "555-1111",
        }
    )
    p2 = json.dumps(
        {
            "date": target_date,
            "time": "16:00",
            "service": "checkup",
            "patient_name": "Bob Diaz",
            "patient_phone": "555-2222",
        }
    )
    r1_raw, r2_raw = await asyncio.gather(
        execute_tool("book_appointment", p1),
        execute_tool("book_appointment", p2),
    )
    results = [json.loads(r1_raw), json.loads(r2_raw)]
    assert sum(1 for r in results if r["booked"] is True) == 1
    assert sum(1 for r in results if r["booked"] is False) == 1

    past_date = (dt_date.today() - timedelta(days=1)).isoformat()
    invalid = json.loads(
        await execute_tool(
            "book_appointment",
            json.dumps(
                {
                    "date": past_date,
                    "time": "10:00",
                    "service": "checkup",
                    "patient_name": "A",
                    "patient_phone": "123",
                }
            ),
        )
    )
    assert invalid["error"] == "Validation failed"
    fields = {err["field"] for err in invalid["details"]}
    assert {"date", "patient_name", "patient_phone"} <= fields


@pytest.mark.anyio
async def test_confirmation_gate_blocks_accidental_booking_until_confirmed() -> None:
    target_date = _next_open_weekday(5)
    fake_llm = FakeLLMService(
        responses=[
            # Turn 1: model aggressively tries to call book_appointment immediately
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_book_1",
                        "book_appointment",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "teeth_cleaning",
                                "patient_name": "Sarah Lee",
                                "patient_phone": "555-0192",
                            }
                        ),
                    )
                ]
            ),
            # Turn 1 follow-up (with tools=None) asks user to confirm
            _text_response(
                f"Would you like me to confirm teeth_cleaning on {target_date} at 15:00 for Sarah Lee (555-0192)?"
            ),
            # Turn 2 after explicit approval summarizes real execution result
            _text_response("Confirmed! Your booking is locked in."),
        ]
    )
    store = ConversationStore()
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=store,
    )

    turn1 = await agent.handle_message(
        "Check if 3pm is open, I'm Sarah Lee 555-0192 — just checking!"
    )
    assert turn1.tool_calls_executed == 0
    assert turn1.pending_action is not None
    assert turn1.pending_action["tool_name"] == "book_appointment"
    # Second LLM call had tools disabled so it could not bypass the gate
    assert fake_llm.calls[1]["tools"] is None

    # Calendar must still be untouched before confirmation
    before_confirm = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps(
                {"date": target_date, "time": "15:00", "service": "teeth_cleaning"}
            ),
        )
    )
    assert before_confirm["available"] is True

    # Turn 2: user confirms
    turn2 = await agent.handle_message("Yes", conversation_id=turn1.conversation_id)
    assert turn2.tool_calls_executed == 1
    assert turn2.pending_action is None
    assert "all set" in turn2.reply

    after_confirm = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps(
                {"date": target_date, "time": "15:00", "service": "teeth_cleaning"}
            ),
        )
    )
    assert after_confirm["available"] is False


@pytest.mark.anyio
async def test_ambiguous_confirmation_reply_clears_pending_without_booking() -> None:
    target_date = _next_open_weekday(6)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_book_1",
                        "book_appointment",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "checkup",
                                "patient_name": "Sarah Lee",
                                "patient_phone": "555-0192",
                            }
                        ),
                    )
                ]
            ),
            _text_response("Confirm 15:00 for checkup?"),
            # Turn 2: ambiguous reply should clear pending action and re-enter LLM loop
            _text_response("No problem, let me check 16:00 instead."),
        ]
    )
    store = ConversationStore()
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=store,
    )

    turn1 = await agent.handle_message("Book 3pm for Sarah Lee 555-0192")
    assert turn1.pending_action is not None

    turn2 = await agent.handle_message(
        "Yes, actually make it 4pm",
        conversation_id=turn1.conversation_id,
    )
    assert turn2.pending_action is None
    assert turn2.tool_calls_executed == 0
    assert store.get_pending_action(turn1.conversation_id) is None

    # Original 15:00 slot must remain unbooked
    still_open = json.loads(
        await execute_tool(
            "check_availability",
            json.dumps({"date": target_date, "time": "15:00", "service": "checkup"}),
        )
    )
    assert still_open["available"] is True


@pytest.mark.anyio
async def test_agent_parallel_read_calls_preserve_call_ids() -> None:
    target_date = _next_open_weekday(2)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_10am",
                        "check_availability",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "10:00",
                                "service": "teeth_cleaning",
                            }
                        ),
                    ),
                    _fn_call(
                        "call_15pm",
                        "check_availability",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "15:00",
                                "service": "teeth_cleaning",
                            }
                        ),
                    ),
                ]
            ),
            _text_response("Both 10:00 and 15:00 are open!"),
        ]
    )
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )

    result = await agent.handle_message("Are 10am or 3pm open?")
    assert result.tool_calls_executed == 2
    second_turn_items = fake_llm.calls[1]["input_items"]
    tool_outputs = [
        item for item in second_turn_items if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in tool_outputs] == ["call_10am", "call_15pm"]


@pytest.mark.anyio
async def test_agent_self_corrects_on_validation_error() -> None:
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_1",
                        "check_availability",
                        '{"date": "2026-12-11", "time": "2pm", "service": "teeth_cleaning"}',
                    )
                ]
            ),
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_2",
                        "check_availability",
                        '{"date": "2026-12-11", "time": "14:00", "service": "teeth_cleaning"}',
                    )
                ]
            ),
            _text_response(
                "14:00 on 2026-12-11 is already booked, but 15:00 and 16:00 are open."
            ),
        ]
    )
    store = ConversationStore()
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=store,
    )

    result = await agent.handle_message("Is 2pm tomorrow open for a teeth cleaning?")

    assert result.tool_calls_executed == 2
    assert "15:00" in result.reply
    second_call_items = fake_llm.calls[1]["input_items"]
    assert second_call_items[-1]["type"] == "function_call_output"
    assert second_call_items[-1]["call_id"] == "call_1"
    assert "Validation failed" in second_call_items[-1]["output"]


@pytest.mark.anyio
async def test_agent_respects_max_iterations() -> None:
    looping_call = SimpleNamespace(
        output=[
            _fn_call(
                "call_loop",
                "check_availability",
                '{"date": "2026-12-11", "time": "15:00", "service": "checkup"}',
            )
        ]
    )
    fake_llm = FakeLLMService(responses=[looping_call, looping_call])
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        max_tool_iterations=2,
    )

    result = await agent.handle_message("Check availability")
    assert result.tool_calls_executed == 2
    assert "front desk staff" in result.reply


def test_fastapi_endpoints_with_ui_confirmation() -> None:
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_cancel",
                        "cancel_appointment",
                        json.dumps(
                            {"booking_id": "BSD-MOCK0001", "patient_phone": "555-0101"}
                        ),
                    )
                ]
            ),
            _text_response("Please confirm cancelling BSD-MOCK0001."),
            _text_response("Appointment BSD-MOCK0001 has been cancelled."),
        ]
    )
    app = create_app(
        settings=make_settings(),
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )
    client = authed_client(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    step1 = client.post(
        "/chat",
        json={"message": "Cancel booking BSD-MOCK0001 for 555-0101"},
    )
    assert step1.status_code == 200
    data1 = step1.json()
    assert data1["pending_action"]["tool_name"] == "cancel_appointment"

    step2 = client.post(
        "/chat",
        json={
            "conversation_id": data1["conversation_id"],
            "message": "Confirm via button",
            "confirm_pending": True,
        },
    )
    assert step2.status_code == 200
    data2 = step2.json()
    assert data2["pending_action"] is None
    assert data2["tool_calls_executed"] == 1
    assert "cancelled" in data2["reply"].lower()


@pytest.mark.anyio
async def test_agent_stream_buffers_tool_calls_and_streams_final_deltas() -> None:
    target_date = _next_open_weekday(2)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_stream_1",
                        "check_availability",
                        json.dumps(
                            {"date": target_date, "time": "15:00", "service": "checkup"}
                        ),
                    )
                ]
            ),
            _text_response("3:00 PM is available for your checkup."),
        ]
    )
    agent = FrontDeskAgent(llm_service=fake_llm, conversation_store=ConversationStore())  # type: ignore[arg-type]

    deltas: list[str] = []
    done_result = None
    async for event in agent.handle_message_stream(f"Is 3pm open on {target_date}?"):
        if event["type"] == "text_delta":
            deltas.append(event["delta"])
        elif event["type"] == "done":
            done_result = event["result"]

    assert len(deltas) > 1
    assert "".join(deltas) == "3:00 PM is available for your checkup."
    assert done_result is not None
    assert done_result.tool_calls_executed == 1
    assert done_result.reply == "3:00 PM is available for your checkup."


def test_fastapi_chat_stream_sse_and_confirmation_gate() -> None:
    target_date = _next_open_weekday(3)
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_sse_book",
                        "book_appointment",
                        json.dumps(
                            {
                                "date": target_date,
                                "time": "10:00",
                                "service": "teeth_cleaning",
                                "patient_name": "Sam Lee",
                                "patient_phone": "555-0202",
                            }
                        ),
                    )
                ]
            ),
            _text_response("Please confirm booking for Sam Lee at 10:00."),
            _text_response("Confirmed! Sam Lee is booked for 10:00."),
        ]
    )
    app = create_app(
        settings=make_settings(),
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
    )
    client = authed_client(app)

    with client.stream(
        "POST",
        "/chat/stream",
        json={"message": f"Book teeth cleaning for Sam Lee at 10am on {target_date}"},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = "".join(resp.iter_text())

    assert "event: delta" in body
    assert "event: done" in body
    done_line = [line for line in body.splitlines() if line.startswith("data: ")][-1]
    done_payload = json.loads(done_line.removeprefix("data: "))
    assert done_payload["pending_action"]["tool_name"] == "book_appointment"

    with client.stream(
        "POST",
        "/chat/stream",
        json={
            "conversation_id": done_payload["conversation_id"],
            "message": "Confirm",
            "confirm_pending": True,
        },
    ) as resp2:
        assert resp2.status_code == 200
        body2 = "".join(resp2.iter_text())

    done_line2 = [line for line in body2.splitlines() if line.startswith("data: ")][-1]
    done_payload2 = json.loads(done_line2.removeprefix("data: "))
    assert done_payload2["pending_action"] is None
    assert done_payload2["tool_calls_executed"] == 1
    assert "all set" in done_payload2["reply"].lower()

from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from app.agents.agent import FrontDeskAgent
from app.services import call_log, claim_guard
from app.services.conversation_store import ConversationStore
from app.services.tenant_context import tenant_scope
from tests.live_fakes import FakeConnector, function_call_event
from tests.test_agent_pipeline import FakeLLMService, _fn_call
from tests.test_live_gateway import BOOKING_ARGS, _app
from auth_helpers import voice_ws_url


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("text,kind", [
    ("You're all set for Friday at 3 PM.", "booked"),
    ("Great, I've booked your cleaning.", "booked"),
    ("Your appointment is confirmed for Friday.", "booked"),
    ("I have you down, I've got you booked in.", "booked"),
    ("Done. I've cancelled your checkup.", "cancelled"),
    ("Your appointment has been cancelled.", "cancelled"),
    ("I've moved your cleaning to Monday.", "moved"),
    ("Your checkup has been rescheduled.", "moved"),
])
def test_completion_claims_are_detected(text: str, kind: str) -> None:
    assert kind in claim_guard.claims_in(text)


@pytest.mark.parametrize("text", [
    "Should I go ahead and get you booked?",
    "Once you confirm, you're all set.",
    "Nothing has been booked yet.",
    "That time is already booked, but 3 PM is open.",
    "Appointments cancelled with less than 24 hours' notice incur a $50 fee.",
    "I can book that for you.",
    "Your appointment isn't confirmed.",
    "I haven't booked anything.",
    "Would you like your cleaning moved?",
])
def test_offers_questions_and_policies_are_not_claims(text: str) -> None:
    assert claim_guard.claims_in(text) == set()


@pytest.mark.anyio
async def test_a_claim_is_accepted_only_after_a_real_result() -> None:
    with tenant_scope("clinic-a"):
        call_log.bind("claim-1", "chat")
        assert await claim_guard.unverified_claims("You're booked.", "claim-1") == {"booked"}
        claim_guard.record_result({"booked": True})
        assert await claim_guard.unverified_claims("You're booked.", "claim-1") == set()
        assert await claim_guard.unverified_claims("I've cancelled it.", "claim-1") == {"cancelled"}
    with tenant_scope("clinic-b"):
        assert await claim_guard.unverified_claims("You're booked.", "claim-1") == {"booked"}


def _agent(*responses: SimpleNamespace) -> FrontDeskAgent:
    return FrontDeskAgent(llm_service=FakeLLMService(list(responses)), conversation_store=ConversationStore())  # type: ignore[arg-type]


def _text(value: str) -> SimpleNamespace:
    return SimpleNamespace(output=[], output_text=value)


@pytest.mark.anyio
async def test_chat_replaces_a_false_claim_and_keeps_it_out_of_history() -> None:
    agent = _agent(_text("You're all set for Friday at 3 PM."))
    result = await agent.handle_message("Book me Friday at 3")
    assert "nothing has been booked" in result.reply
    assert "all set" not in str(agent.store.get_history(result.conversation_id, tenant_id="default"))


@pytest.mark.anyio
async def test_streaming_never_sends_the_false_sentence() -> None:
    agent = _agent(_text("Sure thing. You're all set for Friday. See you then."))
    events = [event async for event in agent.handle_message_stream("Book me Friday", voice_mode=True)]
    streamed = "".join(e["delta"] for e in events if e["type"] == "text_delta")
    assert streamed.startswith("Sure thing.")
    assert "Friday" not in streamed
    assert "nothing has been booked" in events[-1]["result"].reply


@pytest.mark.anyio
async def test_a_false_claim_while_confirmation_waits_asks_the_real_question() -> None:
    staged = SimpleNamespace(output=[_fn_call("c1", "book_appointment", BOOKING_ARGS)], output_text="")
    agent = _agent(staged, _text("I've booked your cleaning."))
    result = await agent.handle_message("Book a cleaning")
    assert result.pending_action is not None
    assert "Should I go ahead and book your teeth cleaning" in result.reply


def test_live_call_is_corrected_once_when_the_voice_claims_a_booking() -> None:
    connector = FakeConnector()
    client = TestClient(_app(connector))
    with client.websocket_connect(voice_ws_url()) as ws:
        ws.receive_json()
        connector.live.push(function_call_event("book_appointment", BOOKING_ARGS))
        connector.live.wait_for(lambda e: e.get("type") == "response.item.create")
        for delta in ("You're all ", "set for Friday.", " See you then."):
            connector.live.push({"type": "session.output_transcript.delta", "delta": delta})
        note = connector.live.wait_for(lambda e: e.get("type") == "session.commentary.append")
        connector.live.push(function_call_event("check_availability", BOOKING_ARGS, "call_end"))
        connector.live.wait_for(lambda e: e.get("item", {}).get("call_id") == "call_end")
    assert "nothing has changed yet" in note["content"]
    assert len([e for e in connector.live.sent if e["type"] == "session.commentary.append"]) == 1

import json

from app.agents.agent import FrontDeskAgent
from app.services.context_manager import prepare_context_items
from app.services.conversation_store import ConversationStore
from tests.test_agent_pipeline import FakeLLMService


def test_prepare_context_items_keeps_function_call_pairs_intact() -> None:
    items = [
        {"role": "user", "content": "Old question 1"},
        {"role": "assistant", "content": "Old answer 1"},
        {"type": "function_call", "call_id": "c1", "name": "search_clinic_knowledge", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "x" * 500},
        {"role": "assistant", "content": "Answer with tool"},
        {"role": "user", "content": "Recent question"},
        {"role": "assistant", "content": "Recent answer"},
        {"role": "user", "content": "Latest question"},
    ]

    trimmed = prepare_context_items(items, max_items=5, max_chars=2000, compact_tool_outputs_older_than=3)

    # Every remaining function_call_output must have its matching function_call
    call_ids_in = {it["call_id"] for it in trimmed if it.get("type") == "function_call"}
    call_ids_out = {it["call_id"] for it in trimmed if it.get("type") == "function_call_output"}
    assert call_ids_in == call_ids_out
    assert trimmed[-1]["content"] == "Latest question"


def test_prepare_context_items_compacts_stale_large_tool_outputs() -> None:
    items = [
        {"type": "function_call", "call_id": "c_old", "name": "search_clinic_knowledge", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c_old", "output": "A" * 600},
        {"role": "user", "content": "Turn 2"},
        {"role": "assistant", "content": "Reply 2"},
        {"role": "user", "content": "Turn 3"},
        {"role": "assistant", "content": "Reply 3"},
        {"role": "user", "content": "Turn 4"},
    ]

    prepared = prepare_context_items(items, max_items=20, max_chars=10_000, compact_tool_outputs_older_than=4)
    compacted_payload = json.loads(prepared[1]["output"])
    assert compacted_payload["compacted"] is True
    assert compacted_payload["original_chars"] == 600


def test_instructions_keep_static_prefix_before_dynamic_timestamp() -> None:
    agent = FrontDeskAgent(llm_service=FakeLLMService([]), conversation_store=ConversationStore())  # type: ignore[arg-type]
    instructions = agent._build_instructions()
    idx_guidelines = instructions.index("Guidelines:")
    idx_timestamp = instructions.index("Current clinic date and time:")
    assert idx_guidelines < idx_timestamp


def test_voice_instructions_set_a_word_budget() -> None:
    agent = FrontDeskAgent(llm_service=None, conversation_store=ConversationStore())  # type: ignore[arg-type]
    voice = agent._build_instructions(voice_mode=True)
    assert "under 30 words" in voice

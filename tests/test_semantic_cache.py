from datetime import date as dt_date, timedelta
import json
from types import SimpleNamespace

import pytest

from app.agents.agent import FrontDeskAgent
from app.services.conversation_store import ConversationStore
from app.services.semantic_cache import SemanticCache
from tests.test_agent_pipeline import FakeLLMService, _fn_call, _text_response


def _next_open_weekday(offset_days: int = 1) -> str:
    candidate = dt_date.today() + timedelta(days=offset_days)
    while candidate.weekday() == 6:
        candidate += timedelta(days=1)
    return candidate.isoformat()


class _DeterministicFAQEmbedder:
    """Maps whitening queries near [1, 0, 0] and cleaning queries near [0, 1, 0]."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            lower = text.lower()
            if "whitening" in lower:
                vectors.append([0.99, 0.05, 0.0] if "price" in lower else [1.0, 0.0, 0.0])
            elif "cleaning" in lower:
                vectors.append([0.0, 1.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return vectors


@pytest.mark.anyio
async def test_semantic_cache_hits_on_paraphrase_and_misses_on_different_service() -> None:
    cache = SemanticCache(
        embedding_provider=_DeterministicFAQEmbedder(),
        similarity_threshold=0.94,
    )
    fake_llm = FakeLLMService(
        responses=[
            _text_response("LED whitening costs $350."),
            _text_response("Teeth cleaning costs $120."),
        ]
    )
    store = ConversationStore()
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=store,
        semantic_cache=cache,
    )

    # Turn 1: Cold miss -> calls LLM and caches
    res1 = await agent.handle_message("How much does LED whitening cost?")
    assert res1.reply == "LED whitening costs $350."
    assert len(fake_llm.calls) == 1

    # Turn 2 (new conversation, paraphrased): Semantic hit -> 0 extra LLM calls!
    res2 = await agent.handle_message("What is the price for whitening?")
    assert res2.reply == "LED whitening costs $350."
    assert res2.usage is not None
    assert res2.usage["semantic_cache_hit"] is True
    assert res2.usage["total_tokens"] == 0
    assert len(fake_llm.calls) == 1
    # History is still persisted so follow-up turns have context
    assert len(store.get_history(res2.conversation_id)) == 2

    # Turn 3 (different service, cosine ~ 0.0 < 0.94): Safe miss -> calls LLM
    res3 = await agent.handle_message("How much is teeth cleaning?")
    assert res3.reply == "Teeth cleaning costs $120."
    assert len(fake_llm.calls) == 2


@pytest.mark.anyio
async def test_semantic_cache_enforces_tenant_isolation_and_kb_version_invalidation() -> None:
    cache = SemanticCache(embedding_provider=_DeterministicFAQEmbedder(), kb_version="v1")
    await cache.store("How much is whitening?", "Clinic A whitening is $350.", tenant_id="clinic_a")

    assert await cache.lookup("What is the price for whitening?", tenant_id="clinic_a") == "Clinic A whitening is $350."
    assert await cache.lookup("What is the price for whitening?", tenant_id="clinic_b") is None

    cache.bump_kb_version("v2")
    assert await cache.lookup("What is the price for whitening?", tenant_id="clinic_a") is None


@pytest.mark.anyio
async def test_semantic_cache_never_caches_availability_or_followups() -> None:
    target_date = _next_open_weekday(2)
    cache = SemanticCache(embedding_provider=_DeterministicFAQEmbedder())
    fake_llm = FakeLLMService(
        responses=[
            SimpleNamespace(
                output=[
                    _fn_call(
                        "call_avail",
                        "check_availability",
                        json.dumps({"date": target_date, "time": "15:00", "service": "whitening"}),
                    )
                ]
            ),
            _text_response("3 PM is open for whitening."),
            _text_response("Still open at 3 PM."),
        ]
    )
    agent = FrontDeskAgent(
        llm_service=fake_llm,  # type: ignore[arg-type]
        conversation_store=ConversationStore(),
        semantic_cache=cache,
    )

    # Availability turn must NOT be stored in semantic cache
    await agent.handle_message("Is 3 PM open for whitening?")
    assert await cache.lookup("Is 3 PM open for whitening?", tenant_id="default") is None

    # Second call still hits the LLM (not cached)
    res2 = await agent.handle_message("Is 3 PM open for whitening?")
    assert res2.reply == "Still open at 3 PM."

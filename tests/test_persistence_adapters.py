from typing import Any

import pytest

from app.rag.postgres_retriever import PostgresHybridRetriever
from app.services.conversation_store import PendingAction
from app.services.redis_conversation_store import RedisConversationStore
from app.services.tenant_context import tenant_scope


class _FakeAsyncRedis:
    def __init__(self) -> None:
        self.data: dict[str, tuple[str, int | None]] = {}

    async def get(self, key: str) -> str | None:
        entry = self.data.get(key)
        return entry[0] if entry else None

    async def set(
        self, key: str, value: str, ex: int | None = None, nx: bool = False
    ) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = (value, ex)
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


class _FakeEmbedder:
    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[0.5, 0.5, 0.5] for _ in texts]


class _FakePgPool:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[Any, ...]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, *args))
        return self.rows


@pytest.mark.anyio
async def test_redis_conversation_store_history_pending_ttl_and_lock() -> None:
    fake_redis = _FakeAsyncRedis()
    store = RedisConversationStore(fake_redis, pending_ttl_seconds=120)

    with tenant_scope("clinic_a"):
        async with store.lock("c1"):
            await store.set_history("c1", [{"role": "user", "content": "Hi"}])
            action = PendingAction(
                action_id="act_1",
                tool_name="book_appointment",
                arguments={"time": "15:00"},
            )
            await store.set_pending_action("c1", action)

        assert await store.get_history("c1") == [{"role": "user", "content": "Hi"}]
        loaded = await store.get_pending_action("c1")
        assert loaded is not None
        assert loaded.action_id == "act_1"
        assert fake_redis.data["afd:clinic_a:conv:c1:pending"][1] == 120
        assert "afd:clinic_a:conv:c1:lock" not in fake_redis.data


@pytest.mark.anyio
async def test_postgres_hybrid_retriever_scopes_by_tenant_and_filters_low_scores() -> None:
    pool = _FakePgPool(
        rows=[
            {
                "chunk_id": "chk_1",
                "source": "kb.md",
                "section": "Whitening",
                "content": "LED whitening is $350.",
                "raw_content": "LED whitening is $350.",
                "vector_score": 0.82,
                "bm25_score": 1.4,
                "rrf_score": 0.032,
            },
            {
                "chunk_id": "chk_noise",
                "source": "kb.md",
                "section": "Parking",
                "content": "Parking is free.",
                "raw_content": "Parking is free.",
                "vector_score": 0.10,
                "bm25_score": 0.0,
                "rrf_score": 0.005,
            },
        ]
    )
    retriever = PostgresHybridRetriever(pool=pool, embedding_provider=_FakeEmbedder())  # type: ignore[arg-type]

    with tenant_scope("clinic_b"):
        results = await retriever.search("whitening cost", top_k=3, min_vector_score=0.25)

    assert len(results) == 1
    assert results[0].chunk.chunk_id == "chk_1"
    assert pool.calls[0][1] == "clinic_b"

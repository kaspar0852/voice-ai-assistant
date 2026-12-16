from dataclasses import dataclass
import inspect
import time

from app.rag.embeddings import EmbeddingProvider, cosine_similarity


@dataclass(frozen=True)
class _CacheEntry:
    tenant_id: str
    kb_version: str
    query_text: str
    embedding: list[float]
    reply: str
    expires_at: float


class SemanticCache:
    """Tenant- and KB-version-scoped semantic FAQ cache using embedding similarity."""

    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        similarity_threshold: float = 0.94,
        ttl_seconds: float = 86_400.0,
        kb_version: str = "v1",
    ) -> None:
        if not 0.0 < similarity_threshold <= 1.0:
            raise ValueError("similarity_threshold must be in (0, 1]")
        self._embedder = embedding_provider
        self._threshold = similarity_threshold
        self._ttl_seconds = ttl_seconds
        self._kb_version = kb_version
        self._entries: list[_CacheEntry] = []

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        method = getattr(self._embedder, "embed_texts", None) or getattr(self._embedder, "embed")
        result = method(texts)
        if inspect.isawaitable(result):
            result = await result
        return result

    @property
    def kb_version(self) -> str:
        return self._kb_version

    def bump_kb_version(self, new_version: str) -> None:
        """Invalidate older KB cache entries when clinic documents are updated."""
        self._kb_version = new_version
        self._entries = [e for e in self._entries if e.kb_version == new_version]

    async def lookup(self, query: str, tenant_id: str = "default") -> str | None:
        """Return a cached reply if an unexpired entry exceeds similarity_threshold."""
        now = time.monotonic()
        self._entries = [e for e in self._entries if e.expires_at > now]
        candidates = [
            e
            for e in self._entries
            if e.tenant_id == tenant_id and e.kb_version == self._kb_version
        ]
        if not candidates:
            return None

        query_vec = (await self._embed([query]))[0]
        best_score = -1.0
        best_reply: str | None = None
        for entry in candidates:
            score = cosine_similarity(query_vec, entry.embedding)
            if score >= self._threshold and score > best_score:
                best_score = score
                best_reply = entry.reply
        return best_reply

    async def store(self, query: str, reply: str, tenant_id: str = "default") -> None:
        """Store a stateless FAQ answer in the semantic cache."""
        query_vec = (await self._embed([query]))[0]
        self._entries.append(
            _CacheEntry(
                tenant_id=tenant_id,
                kb_version=self._kb_version,
                query_text=query,
                embedding=query_vec,
                reply=reply,
                expires_at=time.monotonic() + self._ttl_seconds,
            )
        )

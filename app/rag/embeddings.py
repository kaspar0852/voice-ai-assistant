import math
from typing import Protocol, Sequence

from openai import AsyncOpenAI


class EmbeddingProvider(Protocol):
    """Protocol for embedding backends (OpenAI directly, local models, or LangChain adapters)."""

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Return one dense embedding vector per input string."""
        ...


class OpenAIEmbeddingProvider:
    """OpenAI Embeddings API provider."""

    def __init__(
        self,
        api_key: str,
        model: str = "text-embedding-3-small",
    ) -> None:
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        response = await self._client.embeddings.create(
            model=self._model,
            input=texts,
        )
        return [item.embedding for item in response.data]


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity in [-1.0, 1.0] between two vectors."""
    if len(vec_a) != len(vec_b):
        raise ValueError("Embedding vectors must have identical dimensions.")

    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)

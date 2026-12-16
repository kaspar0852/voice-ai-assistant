from pathlib import Path
import re

import pytest

from app.rag.chunker import DocumentChunk
from app.rag.embeddings import cosine_similarity
from app.rag.retriever import HybridRetriever


class ConceptMockEmbeddingProvider:
    """Deterministic semantic embedder for testing without live OpenAI calls.

    Maps domain concept groups (including synonyms/paraphrases) into fixed
    vector dimensions so semantic matching can be tested offline.
    """

    CONCEPTS: list[tuple[str, ...]] = [
        ("price", "cost", "fee", "much", "pay", "self", "schedule", "350", "120", "95"),
        ("whitening", "brighten", "led", "tray", "aftercare", "stain", "coffee"),
        ("cleaning", "prophylaxis", "hygiene", "hygienist"),
        ("insurance", "delta", "cigna", "metlife", "aetna", "ppo", "hmo", "medicaid", "coverage"),
        ("cancel", "cancellation", "reschedule", "notice", "late", "miss", "no-show"),
        ("parking", "park", "garage", "address", "hours", "sunday", "wheelchair", "elevator", "location"),
    ]

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for text in texts:
            tokens = set(re.findall(r"[a-z0-9]+", text.lower()))
            vec = [
                float(sum(1 for kw in group if kw in tokens))
                for group in self.CONCEPTS
            ]
            vectors.append(vec)
        return vectors


def test_cosine_similarity_handles_identical_orthogonal_and_zero_vectors() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == pytest.approx(0.0)


@pytest.mark.anyio
async def test_semantic_paraphrase_retrieval_without_exact_words() -> None:
    kb_path = Path(__file__).resolve().parents[1] / "data" / "bright_smile_kb.md"
    retriever = await HybridRetriever.from_markdown(
        markdown_text=kb_path.read_text(encoding="utf-8"),
        source="bright_smile_kb.md",
        embedding_provider=ConceptMockEmbeddingProvider(),
    )

    # "brighten" does not appear in bright_smile_kb.md, yet maps to whitening
    results = await retriever.search(
        "How much does it cost to brighten my teeth?",
        top_k=2,
        min_vector_score=0.3,
    )
    assert results
    assert "Teeth Whitening" in results[0].chunk.section
    assert "$350" in results[0].chunk.raw_content


@pytest.mark.anyio
async def test_hybrid_rrf_beats_pure_vector_on_exact_term_hmo() -> None:
    class BiasedVectorEmbedder:
        """Simulates a bi-encoder ranking a generic FAQ slightly above the HMO rule."""

        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            out: list[list[float]] = []
            for t in texts:
                lower = t.lower()
                if lower.startswith("do you"):
                    out.append([1.0, 0.0])
                elif "generic" in lower:
                    out.append([1.0, 0.0])
                elif "hmo" in lower:
                    out.append([0.9, 0.4])
                else:
                    out.append([1.0, 0.0])
            return out

    chunks = [
        DocumentChunk(
            chunk_id="c_generic",
            source="kb.md",
            section="Insurance FAQ",
            content="Generic claim submission instructions for patients.",
            raw_content="Generic claim submission instructions for patients.",
        ),
        DocumentChunk(
            chunk_id="c_hmo",
            source="kb.md",
            section="Insurance & Payment Policies",
            content="We accept Delta Dental PPO. We do NOT accept HMO plans.",
            raw_content="We accept Delta Dental PPO. We do NOT accept HMO plans.",
        ),
    ]

    retriever = HybridRetriever(embedding_provider=BiasedVectorEmbedder())
    await retriever.index(chunks)

    results = await retriever.search("Do you accept HMO?", top_k=2, min_vector_score=0.2)
    assert len(results) == 2
    # Pure vector ranked c_generic #1, but RRF promoted c_hmo #1 thanks to BM25 exact match
    assert results[0].chunk.chunk_id == "c_hmo"
    assert results[0].vector_rank == 2
    assert results[0].keyword_rank == 1


@pytest.mark.anyio
async def test_retriever_abstains_on_unrelated_query() -> None:
    kb_path = Path(__file__).resolve().parents[1] / "data" / "bright_smile_kb.md"
    retriever = await HybridRetriever.from_markdown(
        markdown_text=kb_path.read_text(encoding="utf-8"),
        source="bright_smile_kb.md",
        embedding_provider=ConceptMockEmbeddingProvider(),
    )

    results = await retriever.search(
        "Do you deliver pepperoni pizza or repair car engines?",
        top_k=3,
        min_vector_score=0.35,
    )
    assert results == []

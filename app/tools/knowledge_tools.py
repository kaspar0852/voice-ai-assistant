import asyncio
from pathlib import Path
from typing import Any

from app.rag.embeddings import EmbeddingProvider, OpenAIEmbeddingProvider
from app.rag.retriever import HybridRetriever
from app.services.clinic_profile import current_profile_or_none
from app.services.security import wrap_untrusted_kb_excerpt
from app.services.tenant_context import get_current_tenant_id


_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class KnowledgeService:
    """Manages lazy/startup indexing and search over clinic Markdown documents."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._retriever: HybridRetriever | None = None
        self._tenant_retrievers: dict[str, HybridRetriever] = {}
        self._embedding_provider: EmbeddingProvider | None = None
        self._kb_path: Path = _PROJECT_ROOT / "data" / "bright_smile_kb.md"

    def configure(
        self,
        embedding_provider: EmbeddingProvider | None = None,
        kb_path: str | Path | None = None,
        retriever: HybridRetriever | None = None,
    ) -> None:
        """Configure or override the knowledge base source and retriever."""
        if kb_path is not None:
            candidate = Path(kb_path)
            self._kb_path = candidate if candidate.is_absolute() else _PROJECT_ROOT / candidate
        self._embedding_provider = embedding_provider
        self._retriever = retriever
        self._tenant_retrievers.clear()

    def configure_tenant(self, tenant_id: str, retriever: HybridRetriever) -> None:
        """Register a dedicated retriever for a specific tenant."""
        self._tenant_retrievers[tenant_id] = retriever

    def static_facts(self, max_words: int) -> str:
        try:
            text = self._kb_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return text if 0 < len(text.split()) <= max_words else ""

    @property
    def is_indexed(self) -> bool:
        return self._retriever is not None

    async def ensure_indexed(self) -> HybridRetriever:
        """Return the active retriever, indexing the KB on first use if needed."""
        if self._retriever is not None:
            return self._retriever

        async with self._lock:
            if self._retriever is not None:
                return self._retriever

            if self._embedding_provider is None:
                from app.config import get_settings

                cfg = get_settings()
                if not cfg.openai_api_key or cfg.openai_api_key == "your-openai-api-key-here":
                    raise RuntimeError(
                        "Knowledge base cannot be indexed without a valid OPENAI_API_KEY "
                        "or an injected EmbeddingProvider/HybridRetriever."
                    )
                self._embedding_provider = OpenAIEmbeddingProvider(
                    api_key=cfg.openai_api_key,
                    model=cfg.openai_embedding_model,
                )

            if not self._kb_path.exists():
                raise FileNotFoundError(f"Knowledge base file not found: {self._kb_path}")

            text = self._kb_path.read_text(encoding="utf-8")
            self._retriever = await HybridRetriever.from_markdown(
                markdown_text=text,
                source=self._kb_path.name,
                embedding_provider=self._embedding_provider,
            )
            return self._retriever

    async def search(
        self,
        query: str,
        top_k: int = 3,
        min_vector_score: float = 0.25,
    ) -> dict[str, Any]:
        """Search clinic documents and return grounded excerpts or abstention guidance."""
        tenant_id = get_current_tenant_id()
        retriever = self._tenant_retrievers.get(tenant_id) or await self.ensure_indexed()
        results = await retriever.search(
            query=query,
            top_k=top_k,
            min_vector_score=min_vector_score,
        )
        profile = await current_profile_or_none()
        excerpts = [
            (res, profile.filter_reference(res.chunk.raw_content) if profile else res.chunk.raw_content)
            for res in results
            if not (profile and profile.configured and "pricing" in res.chunk.section.lower())
        ]
        results = [res for res, _ in excerpts]
        if not results:
            return {
                "found": False,
                "query": query,
                "results": [],
                "instruction": (
                    "No matching information was found in the clinic knowledge base. "
                    "Do NOT guess or invent policies or prices. Tell the patient you "
                    "do not have that detail and offer to take a callback request."
                ),
            }

        return {
            "found": True,
            "query": query,
            "results": [
                {
                    "chunk_id": res.chunk.chunk_id,
                    "source": res.chunk.source,
                    "section": res.chunk.section,
                    "content": wrap_untrusted_kb_excerpt(
                        res.chunk.source, res.chunk.section, text
                    ),
                    "relevance_score": round(res.rrf_score, 5),
                }
                for res, text in excerpts
            ],
        }


knowledge_service = KnowledgeService()


async def search_clinic_knowledge(query: str) -> dict[str, Any]:
    return await knowledge_service.search(query=query)

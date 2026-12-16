from typing import Any

from app.rag.chunker import DocumentChunk, chunk_markdown
from app.rag.embeddings import EmbeddingProvider
from app.rag.retriever import RetrievalResult
from app.services.tenant_context import get_current_tenant_id

_HYBRID_RRF_SQL = """
WITH vector_ranked AS (
    SELECT
        chunk_id,
        source,
        section,
        content,
        raw_content,
        1 - (embedding <=> $2::vector) AS vector_score,
        ROW_NUMBER() OVER (ORDER BY embedding <=> $2::vector ASC) AS v_rank
    FROM kb_chunks
    WHERE tenant_id = $1
    ORDER BY embedding <=> $2::vector ASC
    LIMIT $4
),
bm25_ranked AS (
    SELECT
        chunk_id,
        source,
        section,
        content,
        raw_content,
        ts_rank_cd(tsv, plainto_tsquery('english', $3)) AS bm25_score,
        ROW_NUMBER() OVER (ORDER BY ts_rank_cd(tsv, plainto_tsquery('english', $3)) DESC) AS b_rank
    FROM kb_chunks
    WHERE tenant_id = $1
      AND tsv @@ plainto_tsquery('english', $3)
    ORDER BY bm25_score DESC
    LIMIT $4
)
SELECT
    COALESCE(v.chunk_id, b.chunk_id) AS chunk_id,
    COALESCE(v.source, b.source) AS source,
    COALESCE(v.section, b.section) AS section,
    COALESCE(v.content, b.content) AS content,
    COALESCE(v.raw_content, b.raw_content) AS raw_content,
    COALESCE(v.vector_score, 0.0) AS vector_score,
    v.v_rank AS vector_rank,
    COALESCE(b.bm25_score, 0.0) AS bm25_score,
    b.b_rank AS keyword_rank,
    COALESCE(1.0 / ($5 + v.v_rank), 0.0)
      + COALESCE(1.0 / ($5 + b.b_rank), 0.0) AS rrf_score
FROM vector_ranked v
FULL OUTER JOIN bm25_ranked b ON v.chunk_id = b.chunk_id
ORDER BY rrf_score DESC
LIMIT $6;
"""


class PostgresHybridRetriever:
    """PostgreSQL + pgvector + tsvector RRF retriever scoped by tenant_id."""

    def __init__(
        self,
        pool: Any,
        embedding_provider: EmbeddingProvider,
        rrf_k: int = 60,
    ) -> None:
        self._pool = pool
        self._embedder = embedding_provider
        self._rrf_k = rrf_k

    async def search(
        self,
        query: str,
        top_k: int = 3,
        min_vector_score: float = 0.25,
        tenant_id: str | None = None,
    ) -> list[RetrievalResult]:
        tid = tenant_id or get_current_tenant_id()
        query_vec = (await self._embedder.embed_texts([query]))[0]
        vec_literal = "[" + ",".join(f"{x:.6f}" for x in query_vec) + "]"
        candidate_limit = max(top_k * 4, 20)

        rows = await self._pool.fetch(
            _HYBRID_RRF_SQL,
            tid,
            vec_literal,
            query,
            candidate_limit,
            self._rrf_k,
            top_k,
        )

        results: list[RetrievalResult] = []
        for idx, row in enumerate(rows):
            v_score = float(row["vector_score"])
            b_score = float(row["bm25_score"])
            if v_score < min_vector_score and b_score <= 0.0:
                continue
            results.append(
                RetrievalResult(
                    chunk=DocumentChunk(
                        chunk_id=row["chunk_id"],
                        source=row["source"],
                        section=row["section"],
                        content=row["content"],
                        raw_content=row["raw_content"],
                    ),
                    vector_score=v_score,
                    bm25_score=b_score,
                    rrf_score=float(row["rrf_score"]),
                    vector_rank=row.get("vector_rank", idx + 1),
                    keyword_rank=row.get("keyword_rank"),
                )
            )
        return results

    async def ensure_ingested(
        self,
        markdown_text: str,
        source: str,
        tenant_id: str = "default",
    ) -> int:
        """Ingest markdown chunks into kb_chunks if not already present for this tenant/source."""
        chunks = chunk_markdown(markdown_text, source=source)
        existing_rows = await self._pool.fetch(
            "SELECT chunk_id FROM kb_chunks WHERE tenant_id = $1 AND source = $2;",
            tenant_id,
            source,
        )
        if {row["chunk_id"] for row in existing_rows} == {c.chunk_id for c in chunks} and chunks:
            return 0
        if not chunks:
            await self._pool.execute(
                "DELETE FROM kb_chunks WHERE tenant_id = $1 AND source = $2;",
                tenant_id,
                source,
            )
            return 0

        embeddings = await self._embedder.embed_texts([c.content for c in chunks])
        records = [
            (
                tenant_id,
                chunk.chunk_id,
                chunk.source,
                chunk.section,
                chunk.content,
                chunk.raw_content,
                "[" + ",".join(f"{x:.6f}" for x in vec) + "]",
            )
            for chunk, vec in zip(chunks, embeddings)
        ]
        async with self._pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0));",
                    f"kb:{tenant_id}:{source}",
                )
                await connection.execute(
                    "DELETE FROM kb_chunks WHERE tenant_id = $1 AND source = $2;",
                    tenant_id,
                    source,
                )
                await connection.executemany(
                    """
                    INSERT INTO kb_chunks (
                        tenant_id, chunk_id, source, section, content, raw_content, embedding
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7::vector);
                    """,
                    records,
                )
        return len(records)

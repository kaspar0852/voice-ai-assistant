from collections import Counter
from dataclasses import dataclass
import math
import re

from app.rag.chunker import DocumentChunk, chunk_markdown
from app.rag.embeddings import EmbeddingProvider, cosine_similarity


_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
        "for", "from", "have", "how", "i", "if", "in", "is", "it", "me", "my",
        "of", "on", "or", "our", "the", "this", "to", "we", "what", "when",
        "where", "which", "who", "will", "with", "you", "your",
    }
)


def _tokenize(text: str) -> list[str]:
    return [tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS]


@dataclass(frozen=True)
class RetrievalResult:
    """Ranked chunk returned by HybridRetriever with per-signal diagnostics."""

    chunk: DocumentChunk
    rrf_score: float
    vector_score: float
    bm25_score: float
    vector_rank: int | None
    keyword_rank: int | None


class HybridRetriever:
    """In-memory Hybrid (Dense Cosine + Okapi BM25) retriever fused via RRF."""

    def __init__(
        self,
        embedding_provider: EmbeddingProvider,
        rrf_k: int = 60,
        bm25_k1: float = 1.5,
        bm25_b: float = 0.75,
    ) -> None:
        self._embedder = embedding_provider
        self._rrf_k = rrf_k
        self._bm25_k1 = bm25_k1
        self._bm25_b = bm25_b

        self._chunks: list[DocumentChunk] = []
        self._embeddings: list[list[float]] = []
        self._doc_term_freqs: list[Counter[str]] = []
        self._doc_lengths: list[int] = []
        self._doc_freq: Counter[str] = Counter()
        self._avgdl: float = 0.0

    @classmethod
    async def from_markdown(
        cls,
        markdown_text: str,
        source: str,
        embedding_provider: EmbeddingProvider,
        max_chars: int = 550,
        overlap_chars: int = 80,
    ) -> "HybridRetriever":
        """Chunk a Markdown document and build a ready-to-query HybridRetriever."""
        chunks = chunk_markdown(
            markdown_text=markdown_text,
            source=source,
            max_chars=max_chars,
            overlap_chars=overlap_chars,
        )
        retriever = cls(embedding_provider=embedding_provider)
        await retriever.index(chunks)
        return retriever

    async def index(self, chunks: list[DocumentChunk]) -> None:
        """Compute embeddings and BM25 index statistics for all chunks."""
        self._chunks = list(chunks)
        if not self._chunks:
            self._embeddings = []
            self._doc_term_freqs = []
            self._doc_lengths = []
            self._doc_freq = Counter()
            self._avgdl = 0.0
            return

        self._embeddings = await self._embedder.embed_texts(
            [chunk.content for chunk in self._chunks]
        )

        self._doc_term_freqs = []
        self._doc_lengths = []
        self._doc_freq = Counter()

        for chunk in self._chunks:
            tokens = _tokenize(chunk.content)
            tf = Counter(tokens)
            self._doc_term_freqs.append(tf)
            self._doc_lengths.append(len(tokens))
            for term in tf:
                self._doc_freq[term] += 1

        self._avgdl = sum(self._doc_lengths) / len(self._doc_lengths)

    def _score_bm25(self, query_tokens: list[str], doc_idx: int) -> float:
        if not query_tokens or self._avgdl == 0.0:
            return 0.0

        num_docs = len(self._chunks)
        tf_map = self._doc_term_freqs[doc_idx]
        doc_len = self._doc_lengths[doc_idx]
        score = 0.0

        for term in set(query_tokens):
            tf = tf_map.get(term, 0)
            if tf == 0:
                continue
            df = self._doc_freq.get(term, 0)
            idf = math.log(((num_docs - df + 0.5) / (df + 0.5)) + 1.0)
            denom = tf + self._bm25_k1 * (
                1.0 - self._bm25_b + self._bm25_b * (doc_len / self._avgdl)
            )
            score += idf * ((tf * (self._bm25_k1 + 1.0)) / denom)

        return score

    async def search(
        self,
        query: str,
        top_k: int = 3,
        min_vector_score: float = 0.25,
        min_bm25_score: float = 1.0,
    ) -> list[RetrievalResult]:
        """Retrieve top_k chunks using Hybrid (Vector + BM25) Reciprocal Rank Fusion."""
        if not self._chunks or not query.strip():
            return []

        query_embedding = (await self._embedder.embed_texts([query]))[0]
        query_tokens = _tokenize(query)

        vector_scores = [
            cosine_similarity(query_embedding, emb) for emb in self._embeddings
        ]
        bm25_scores = [
            self._score_bm25(query_tokens, idx) for idx in range(len(self._chunks))
        ]

        vector_order = sorted(
            range(len(self._chunks)),
            key=lambda i: vector_scores[i],
            reverse=True,
        )
        vector_ranks = {idx: rank for rank, idx in enumerate(vector_order, start=1)}

        keyword_candidates = [
            idx for idx, score in enumerate(bm25_scores) if score >= min_bm25_score
        ]
        keyword_order = sorted(
            keyword_candidates,
            key=lambda i: bm25_scores[i],
            reverse=True,
        )
        keyword_ranks = {idx: rank for rank, idx in enumerate(keyword_order, start=1)}

        results: list[RetrievalResult] = []
        for idx, chunk in enumerate(self._chunks):
            vec_score = vector_scores[idx]
            kw_score = bm25_scores[idx]
            has_semantic_signal = vec_score >= min_vector_score
            has_keyword_signal = kw_score >= min_bm25_score

            # Abstain on chunks that pass neither semantic threshold nor lexical match
            if not (has_semantic_signal or has_keyword_signal):
                continue

            rrf_score = 0.0
            v_rank = vector_ranks[idx] if has_semantic_signal else None
            k_rank = keyword_ranks.get(idx)

            if v_rank is not None:
                rrf_score += 1.0 / (self._rrf_k + v_rank)
            if k_rank is not None:
                rrf_score += 1.0 / (self._rrf_k + k_rank)

            results.append(
                RetrievalResult(
                    chunk=chunk,
                    rrf_score=rrf_score,
                    vector_score=vec_score,
                    bm25_score=kw_score,
                    vector_rank=v_rank,
                    keyword_rank=k_rank,
                )
            )

        results.sort(key=lambda r: r.rrf_score, reverse=True)
        return results[:top_k]

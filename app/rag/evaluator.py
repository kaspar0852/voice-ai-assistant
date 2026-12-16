from dataclasses import dataclass

from app.rag.retriever import HybridRetriever, RetrievalResult


@dataclass(frozen=True)
class EvalCase:
    """A single retrieval evaluation test case."""

    query: str
    expected_section: str = ""
    expected_terms: tuple[str, ...] = ()
    should_abstain: bool = False


@dataclass(frozen=True)
class EvalReport:
    """Aggregate retrieval quality metrics across an evaluation dataset."""

    total_cases: int
    answerable_cases: int
    abstention_cases: int
    hit_rate_at_k: float
    mrr_at_k: float
    abstention_accuracy: float
    failures: list[str]


def _matches_case(result: RetrievalResult, case: EvalCase) -> bool:
    section_ok = (
        not case.expected_section
        or case.expected_section.lower() in result.chunk.section.lower()
    )
    body_lower = result.chunk.raw_content.lower()
    terms_ok = all(term.lower() in body_lower for term in case.expected_terms)
    return section_ok and terms_ok


async def evaluate_retriever(
    retriever: HybridRetriever,
    cases: list[EvalCase],
    top_k: int = 3,
    min_vector_score: float = 0.25,
) -> EvalReport:
    """Evaluate Hit Rate@K, MRR@K, and Abstention Accuracy on a golden dataset."""
    answerable_hits = 0
    reciprocal_ranks: list[float] = []
    abstention_correct = 0
    answerable_count = 0
    abstention_count = 0
    failures: list[str] = []

    for case in cases:
        results = await retriever.search(
            query=case.query,
            top_k=top_k,
            min_vector_score=min_vector_score,
        )

        if case.should_abstain:
            abstention_count += 1
            if not results:
                abstention_correct += 1
            else:
                failures.append(
                    f"Expected abstention for '{case.query}', got {len(results)} chunks."
                )
            continue

        answerable_count += 1
        matched_rank: int | None = None
        for rank, res in enumerate(results, start=1):
            if _matches_case(res, case):
                matched_rank = rank
                break

        if matched_rank is not None:
            answerable_hits += 1
            reciprocal_ranks.append(1.0 / matched_rank)
        else:
            reciprocal_ranks.append(0.0)
            failures.append(
                f"Miss for '{case.query}' (expected section '{case.expected_section}' "
                f"and terms {case.expected_terms})."
            )

    hit_rate = answerable_hits / answerable_count if answerable_count else 1.0
    mrr = sum(reciprocal_ranks) / answerable_count if answerable_count else 1.0
    abstention_acc = abstention_correct / abstention_count if abstention_count else 1.0

    return EvalReport(
        total_cases=len(cases),
        answerable_cases=answerable_count,
        abstention_cases=abstention_count,
        hit_rate_at_k=hit_rate,
        mrr_at_k=mrr,
        abstention_accuracy=abstention_acc,
        failures=failures,
    )

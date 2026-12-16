from pathlib import Path

from app.rag.chunker import chunk_markdown


def test_chunk_markdown_preserves_section_breadcrumbs_when_splitting() -> None:
    doc = (
        "# Clinic Guide\n\n"
        "## Teeth Whitening\n"
        "In-office LED whitening costs $350 for a 60-minute session.\n\n"
        "Important prerequisite: Patients who have not had an exam within 12 months "
        "must first complete a $95 comprehensive exam before treatment."
    )
    chunks = chunk_markdown(doc, source="pricing.md", max_chars=140, overlap_chars=25)

    assert len(chunks) >= 2
    # Every split sub-chunk still retains the parent section breadcrumb
    for chunk in chunks:
        assert "Clinic Guide > Teeth Whitening" in chunk.section
        assert "[Source: pricing.md | Section: Clinic Guide > Teeth Whitening]" in chunk.content

    assert any("$95 comprehensive exam" in chunk.raw_content for chunk in chunks)


def test_chunk_markdown_adds_overlap_across_oversized_paragraph() -> None:
    para = " ".join(f"word{i}" for i in range(60))
    doc = f"## Long Policy\n{para}"
    chunks = chunk_markdown(doc, source="policy.md", max_chars=120, overlap_chars=25)

    assert len(chunks) >= 3
    # Last word of chunk 0 should appear near the start of chunk 1 via overlap
    tail_token = chunks[0].raw_content.split()[-1]
    assert tail_token in chunks[1].raw_content


def test_bright_smile_kb_chunks_cleanly() -> None:
    kb_path = Path(__file__).resolve().parents[1] / "data" / "bright_smile_kb.md"
    text = kb_path.read_text(encoding="utf-8")
    chunks = chunk_markdown(text, source="bright_smile_kb.md", max_chars=550, overlap_chars=80)

    assert len(chunks) >= 5
    sections = {chunk.section for chunk in chunks}
    assert any("Teeth Whitening" in s for s in sections)
    assert any("Whitening Aftercare" in s for s in sections)
    assert any("Insurance & Payment Policies" in s for s in sections)
    assert len({chunk.chunk_id for chunk in chunks}) == len(chunks)


def test_chunk_overlap_snaps_to_word_boundary() -> None:
    doc = (
        "## Policy\n"
        "Patients must complete a comprehensive examination before whitening.\n\n"
        "Follow-up appointments are scheduled two weeks later."
    )
    # overlap_chars=18 lands mid-word inside "before" or "examination" if not snapped
    chunks = chunk_markdown(doc, source="policy.md", max_chars=75, overlap_chars=18)

    assert len(chunks) == 2
    first_words = set(chunks[0].raw_content.split())
    second_first_word = chunks[1].raw_content.split()[0]
    assert second_first_word in first_words

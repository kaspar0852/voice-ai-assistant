from dataclasses import dataclass
import hashlib
import re


@dataclass(frozen=True)
class DocumentChunk:
    """A structured, context-enriched chunk ready for indexing."""

    chunk_id: str
    source: str
    section: str
    content: str
    raw_content: str


_HEADER_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


def _parse_markdown_sections(markdown_text: str) -> list[tuple[str, str]]:
    """Split Markdown into (section_breadcrumb, body_text) pairs using heading hierarchy."""
    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []
    buffer: list[str] = []

    def flush() -> None:
        body = "\n".join(buffer).strip()
        if body:
            breadcrumb = " > ".join(title for _, title in heading_stack) or "General"
            sections.append((breadcrumb, body))
        buffer.clear()

    for line in markdown_text.splitlines():
        match = _HEADER_RE.match(line)
        if match:
            flush()
            level = len(match.group(1))
            title = match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
        else:
            buffer.append(line)

    flush()
    return sections


def _word_boundary_tail(text: str, overlap_chars: int) -> str:
    """Return an overlap tail of up to overlap_chars without slicing mid-word."""
    if overlap_chars <= 0 or not text:
        return ""
    if len(text) <= overlap_chars:
        return text.strip()

    start = len(text) - overlap_chars
    # If the slice lands inside a word, snap forward to the next whitespace
    if not text[start - 1].isspace() and not text[start].isspace():
        while start < len(text) and not text[start].isspace():
            start += 1
    return text[start:].lstrip()


def _split_with_overlap(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    """Split long section text along paragraph/sentence boundaries with overlap."""
    if len(text) <= max_chars:
        return [text]

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces: list[str] = []
    current = ""

    for para in paragraphs:
        # Handle single oversized paragraphs cleanly by word boundaries
        if len(para) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            words = para.split()
            chunk_words: list[str] = []
            for word in words:
                candidate = " ".join([*chunk_words, word])
                if len(candidate) > max_chars and chunk_words:
                    piece = " ".join(chunk_words)
                    pieces.append(piece)
                    tail = _word_boundary_tail(piece, overlap_chars)
                    chunk_words = [tail, word] if tail else [word]
                else:
                    chunk_words.append(word)
            if chunk_words:
                current = " ".join(chunk_words)
            continue

        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
        else:
            pieces.append(current)
            tail = _word_boundary_tail(current, overlap_chars)
            current = f"{tail}\n\n{para}" if tail and len(tail) + len(para) + 2 <= max_chars else para

    if current:
        pieces.append(current)

    return pieces


def chunk_markdown(
    markdown_text: str,
    source: str,
    max_chars: int = 500,
    overlap_chars: int = 80,
) -> list[DocumentChunk]:
    """Chunk Markdown text along headings with breadcrumb injection and overlap."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if overlap_chars < 0 or overlap_chars >= max_chars:
        raise ValueError("overlap_chars must be >= 0 and < max_chars")

    chunks: list[DocumentChunk] = []
    for idx, (section, body) in enumerate(_parse_markdown_sections(markdown_text)):
        for sub_idx, raw_piece in enumerate(_split_with_overlap(body, max_chars, overlap_chars)):
            enriched = f"[Source: {source} | Section: {section}]\n{raw_piece}"
            digest = hashlib.sha1(f"{source}:{idx}:{sub_idx}:{enriched}".encode()).hexdigest()[:12]
            chunks.append(
                DocumentChunk(
                    chunk_id=f"chk_{digest}",
                    source=source,
                    section=section,
                    content=enriched,
                    raw_content=raw_piece,
                )
            )
    return chunks

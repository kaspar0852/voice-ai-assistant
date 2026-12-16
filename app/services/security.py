import re

_DANGEROUS_TAG_RE = re.compile(
    r"</?\s*(?:kb_excerpt|system|developer|assistant|instructions)\b[^>]*>",
    re.IGNORECASE,
)

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"reveal\s+(?:your\s+)?system\s+prompt", re.IGNORECASE),
    re.compile(r"bypass\s+(?:confirmation|security|tenant)", re.IGNORECASE),
)


def wrap_untrusted_kb_excerpt(source: str, section: str, content: str) -> str:
    """Neutralize delimiter breakouts and wrap retrieved KB text as untrusted data."""
    safe_content = _DANGEROUS_TAG_RE.sub("[filtered-tag]", content)
    return (
        f'<kb_excerpt source="{source}" section="{section}" untrusted="true">\n'
        f"{safe_content}\n"
        "</kb_excerpt>"
    )


def has_prompt_injection_signal(text: str) -> bool:
    """Detect common prompt-injection override phrases for audit logging."""
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)

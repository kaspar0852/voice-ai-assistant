import re

_TAG_RE = re.compile(r"\[(?:peaceful|reassuring|curious|upbeat)\]", re.IGNORECASE)
_BOUNDARY_RE = re.compile(r"[.!?]+[\"')\]]*\s")
_ABBREVIATIONS = ("dr.", "mr.", "mrs.", "ms.", "st.", "a.m.", "p.m.", "vs.", "no.")


def _normalize(text: str) -> str:
    return " ".join(_TAG_RE.sub("", text).split())


class FirstSentenceSplitter:
    """Finds the first complete sentence in streamed text so speech can start before the reply ends."""

    def __init__(self, min_chars: int = 25) -> None:
        self._min_chars = min_chars
        self._buffer = ""
        self._request_index: int | None = None
        self.spoken = ""

    def feed(self, delta: str, request_index: int | None = None) -> str | None:
        if self.spoken:
            return None
        if request_index is not None and request_index != self._request_index:
            self._request_index = request_index
            self._buffer = ""
        self._buffer += delta
        text = _TAG_RE.sub("", self._buffer).lstrip()
        for match in _BOUNDARY_RE.finditer(text):
            candidate = text[: match.end()].strip()
            if len(candidate) < self._min_chars:
                continue
            if candidate.lower().endswith(_ABBREVIATIONS):
                continue
            self.spoken = " ".join(candidate.split())
            return self.spoken
        return None


def remaining_after_first_sentence(reply: str, spoken: str) -> str:
    """Text still to speak once `spoken` was already sent; the whole reply if it does not start with it."""
    normalized_reply = _normalize(reply)
    if spoken and normalized_reply.startswith(spoken):
        return normalized_reply[len(spoken):].strip()
    return reply

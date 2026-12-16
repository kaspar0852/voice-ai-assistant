from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any

logger = logging.getLogger("ai_front_desk")

# Approximate USD per 1M tokens (input, cached_input, output)
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float, float]] = {
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4o-mini": (0.15, 0.075, 0.60),
    "gpt-4o": (2.50, 1.25, 10.00),
}
_DEFAULT_PRICING = (0.40, 0.10, 1.60)


CACHE_MINIMUM_PROMPT_TOKENS = 1024


def is_pricing_known(model: str) -> bool:
    return model in _MODEL_PRICING_PER_1M


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token usage and estimated USD cost for an LLM turn."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )

    @property
    def cached_token_ratio(self) -> float:
        return round(self.cached_tokens / self.input_tokens, 4) if self.input_tokens else 0.0

    def estimate_cost_usd(self, model: str) -> float:
        in_rate, cached_rate, out_rate = _MODEL_PRICING_PER_1M.get(model, _DEFAULT_PRICING)
        uncached_input = max(0, self.input_tokens - self.cached_tokens)
        cost = (
            (uncached_input / 1_000_000) * in_rate
            + (self.cached_tokens / 1_000_000) * cached_rate
            + (self.output_tokens / 1_000_000) * out_rate
        )
        return round(cost, 6)

    def to_dict(self, model: str) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "estimated_cost_usd": self.estimate_cost_usd(model),
        }


def extract_usage_from_response(response: Any) -> TokenUsage:
    """Safely extract token counts from an OpenAI Responses API response object."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return TokenUsage()

    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    details = getattr(usage, "input_tokens_details", None)
    cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    return TokenUsage(
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
    )


def estimate_prompt_tokens(*, instructions: str, input_items: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
    """Rough, content-free token estimate for cache eligibility diagnostics (~4 chars/token)."""
    serialized = json.dumps({"instructions": instructions, "input": input_items, "tools": tools or []}, ensure_ascii=False)
    return max(0, len(serialized) // 4)


def cache_metrics(usage: TokenUsage) -> dict[str, Any]:
    return {
        "cache_hit": usage.cached_tokens > 0,
        "cached_token_ratio": usage.cached_token_ratio,
    }


@dataclass
class TurnRecorder:
    """Emits one `model_request` event per provider call and one `agent_turn` event per user turn.

    Events never include message text, instructions, tool arguments/results or retrieved excerpts.
    """

    flow: str
    tenant_id: str
    model: str
    conversation_id: str = ""
    turn_type: str = "initial"
    path: str = "model"
    status: str | None = None
    tool_calls_executed: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    request_count: int = 0
    prefetch_status: str = "off"
    prefetch_ms: float | None = None
    reply_words: int | None = None
    started_at: float = field(default_factory=time.perf_counter)
    _finished: bool = False

    def _base(self, event: str) -> dict[str, Any]:
        return {
            "event": event,
            "flow": self.flow,
            "turn_type": self.turn_type,
            "tenant_id": self.tenant_id,
            "conversation_id": self.conversation_id,
            "model": self.model,
            "pricing_known": is_pricing_known(self.model),
        }

    def record_request(
        self,
        *,
        usage: TokenUsage,
        latency_ms: float,
        estimated_prompt_tokens: int,
        tool_call_count: int = 0,
        first_token_ms: float | None = None,
        status: str = "ok",
    ) -> None:
        self.request_count += 1
        self.usage = self.usage + usage
        payload = {
            **self._base("model_request"),
            "request_index": self.request_count,
            "status": status,
            "latency_ms": round(latency_ms, 2),
            "first_token_ms": round(first_token_ms, 2) if first_token_ms is not None else None,
            "tool_call_count": tool_call_count,
            "estimated_prompt_tokens": estimated_prompt_tokens,
            "cache_minimum_likely_met": estimated_prompt_tokens >= CACHE_MINIMUM_PROMPT_TOKENS,
            **cache_metrics(usage),
            **usage.to_dict(self.model),
        }
        logger.info(json.dumps(payload))

    def finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        payload = {
            **self._base("agent_turn"),
            "path": self.path,
            "status": self.status or "error",
            "latency_ms": round((time.perf_counter() - self.started_at) * 1000.0, 2),
            "request_count": self.request_count,
            "reply_words": self.reply_words,
            "knowledge_prefetch": self.prefetch_status,
            "knowledge_prefetch_ms": round(self.prefetch_ms, 2) if self.prefetch_ms is not None else None,
            "tool_calls_executed": self.tool_calls_executed,
            **cache_metrics(self.usage),
            **self.usage.to_dict(self.model),
        }
        logger.info(json.dumps(payload))

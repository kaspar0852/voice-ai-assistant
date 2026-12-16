import asyncio
from collections.abc import AsyncIterator
import random
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    RateLimitError,
)


class MissingAPIKeyError(RuntimeError):
    """Raised when OPENAI_API_KEY is missing or still set to a placeholder."""


class LLMServiceError(RuntimeError):
    """Raised when the LLM provider fails after exhausting retries."""


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (RateLimitError, APITimeoutError, APIConnectionError, TimeoutError)):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code >= 500:
        return True
    return False


class LLMService:
    """Thin wrapper over OpenAI's AsyncOpenAI client using the Responses API."""

    def __init__(
        self,
        api_key: str,
        model: str,
        max_retries: int = 3,
        base_delay_seconds: float = 0.25,
        max_delay_seconds: float = 4.0,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
        top_p: float | None = None,
        reasoning_effort: str | None = None,
        timeout_seconds: float = 20.0,
        prompt_cache_key: str | None = "ai-front-desk-v1",
        prompt_cache_retention: str | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._max_retries = max_retries
        self._base_delay = base_delay_seconds
        self._max_delay = max_delay_seconds
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._top_p = top_p
        self._reasoning_effort = reasoning_effort
        self._timeout_seconds = timeout_seconds
        self._prompt_cache_key = prompt_cache_key
        self._prompt_cache_retention = prompt_cache_retention
        self._client: AsyncOpenAI | None = None

    @property
    def model(self) -> str:
        return self._model

    def _get_client(self) -> AsyncOpenAI:
        if not self._api_key or self._api_key == "your-openai-api-key-here":
            raise MissingAPIKeyError(
                "OPENAI_API_KEY is not configured. Set a valid key in .env."
            )
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=self._api_key,
                timeout=self._timeout_seconds,
            )
        return self._client

    def _build_request_kwargs(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "instructions": instructions,
            "input": input_items,
        }
        # OpenAI prompt caching is automatic. The key groups identical static
        # prefixes while tenant-specific instructions remain isolated by content.
        if self._prompt_cache_key:
            kwargs["prompt_cache_key"] = self._prompt_cache_key
        if self._prompt_cache_retention:
            kwargs["prompt_cache_retention"] = self._prompt_cache_retention
        if tools:
            kwargs["tools"] = tools
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._max_output_tokens is not None:
            kwargs["max_output_tokens"] = self._max_output_tokens
        if self._top_p is not None:
            kwargs["top_p"] = self._top_p
        if self._reasoning_effort:
            kwargs["reasoning"] = {"effort": self._reasoning_effort}
        return kwargs

    def _compute_backoff(self, attempt: int) -> float:
        exp = min(self._max_delay, self._base_delay * (2**attempt))
        return exp * (0.5 + random.random() * 0.5)

    async def create_response(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Call the OpenAI Responses API with exponential backoff on transient errors."""
        client = self._get_client()
        kwargs = self._build_request_kwargs(input_items, instructions, tools)
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                return await client.responses.create(**kwargs)
            except Exception as exc:
                last_exc = exc
                if not _is_transient_error(exc) or attempt >= self._max_retries:
                    if isinstance(exc, MissingAPIKeyError):
                        raise
                    raise LLMServiceError(f"LLM request failed: {exc}") from exc
                await asyncio.sleep(self._compute_backoff(attempt))
        raise LLMServiceError(f"LLM request failed: {last_exc}")

    async def stream_response(
        self,
        input_items: list[dict[str, Any]],
        instructions: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream normalized text deltas with retries before the first emitted delta."""
        client = self._get_client()
        kwargs = self._build_request_kwargs(input_items, instructions, tools)
        for attempt in range(self._max_retries + 1):
            emitted_any = False
            try:
                async with client.responses.stream(**kwargs) as stream:
                    async for event in stream:
                        if getattr(event, "type", None) == "response.output_text.delta":
                            delta = getattr(event, "delta", "")
                            if delta:
                                emitted_any = True
                                yield {"type": "text_delta", "delta": delta}
                    final_response = await stream.get_final_response()
                    yield {"type": "response_completed", "response": final_response}
                    return
            except Exception as exc:
                if (
                    emitted_any
                    or not _is_transient_error(exc)
                    or attempt >= self._max_retries
                ):
                    if isinstance(exc, MissingAPIKeyError):
                        raise
                    raise LLMServiceError(f"LLM stream failed: {exc}") from exc
                await asyncio.sleep(self._compute_backoff(attempt))

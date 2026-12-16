from collections import deque
import time
from typing import Any


class SlidingWindowRateLimiter:
    """Simple in-memory sliding-window rate limiter keyed by tenant and client."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds) for the given rate-limit key."""
        if self._max_requests <= 0:
            return True, 0.0

        now = time.monotonic()
        cutoff = now - self._window_seconds
        bucket = self._events.setdefault(key, deque())

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self._max_requests:
            retry_after = max(0.1, self._window_seconds - (now - bucket[0]))
            return False, round(retry_after, 2)

        bucket.append(now)
        return True, 0.0


class RedisSlidingWindowRateLimiter:
    """Cross-process sliding-window limiter backed by a Redis sorted set."""

    _SCRIPT = """
    local key = KEYS[1]
    local now = tonumber(ARGV[1])
    local window = tonumber(ARGV[2])
    local limit = tonumber(ARGV[3])
    local member = ARGV[4]
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
    local count = redis.call('ZCARD', key)
    if count >= limit then
      local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
      return {0, math.max(1, math.ceil((tonumber(first[2]) + window - now) / 1000))}
    end
    redis.call('ZADD', key, now, member)
    redis.call('PEXPIRE', key, window)
    return {1, 0}
    """

    def __init__(self, redis_client: Any, max_requests: int = 60, window_seconds: float = 60.0) -> None:
        self._redis = redis_client
        self._max_requests = max_requests
        self._window_ms = int(window_seconds * 1000)

    async def check(self, key: str) -> tuple[bool, float]:
        if self._max_requests <= 0:
            return True, 0.0
        now_ms = time.time_ns() // 1_000_000
        member = f"{now_ms}:{time.time_ns()}"
        result = await self._redis.eval(
            self._SCRIPT, 1, f"afd:rate:{key}", now_ms, self._window_ms,
            self._max_requests, member,
        )
        allowed, retry_after = int(result[0]), int(result[1])
        return bool(allowed), float(retry_after)

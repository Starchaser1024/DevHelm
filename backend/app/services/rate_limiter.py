from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx

from app.core.config import settings

T = TypeVar("T")


class UpstreamRateLimitError(Exception):
    def __init__(self, dependency: str, status_code: int = 429, retry_after_seconds: float | None = None) -> None:
        self.dependency = dependency
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Upstream dependency '{dependency}' rate limited (HTTP {status_code}, retry_after={retry_after_seconds})"
        )


class CircuitOpenError(Exception):
    def __init__(self, dependency: str, retry_after_seconds: float) -> None:
        self.dependency = dependency
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Circuit breaker open for '{dependency}' (cooldown {retry_after_seconds:.2f}s remaining)"
        )


class TokenBucket:
    def __init__(self, rate_per_second: float, burst_capacity: int) -> None:
        self.rate_per_second = max(0.1, float(rate_per_second))
        self.burst_capacity = max(1, int(burst_capacity))
        self._tokens = float(self.burst_capacity)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(float(self.burst_capacity), self._tokens + elapsed * self.rate_per_second)
        self._last_refill = now

    async def acquire(self, tokens: float = 1.0) -> float:
        waited = 0.0
        while True:
            async with self._lock:
                now = time.monotonic()
                self._refill_locked(now)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                deficit = tokens - self._tokens
                delay = deficit / self.rate_per_second
            await asyncio.sleep(delay)
            waited += delay


@dataclass
class CircuitBreakerState:
    state: str = "closed"
    consecutive_failures: int = 0
    opened_until: float = 0.0


class CircuitBreaker:
    def __init__(self, dependency: str, *, failure_threshold: int = 5, cooldown_seconds: float = 15.0) -> None:
        self.dependency = dependency
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.1, float(cooldown_seconds))
        self._state = CircuitBreakerState()

    @property
    def state_name(self) -> str:
        now = time.monotonic()
        if self._state.state == "open" and now >= self._state.opened_until:
            return "half_open"
        return self._state.state

    def before_call(self) -> None:
        now = time.monotonic()
        if self._state.state == "open":
            remaining = self._state.opened_until - now
            if remaining > 0:
                raise CircuitOpenError(self.dependency, remaining)
            self._state.state = "half_open"

    def record_success(self) -> None:
        self._state.state = "closed"
        self._state.consecutive_failures = 0
        self._state.opened_until = 0.0

    def record_failure(self, retry_after_seconds: float | None = None) -> None:
        self._state.consecutive_failures += 1
        if self._state.state == "half_open" or self._state.consecutive_failures >= self.failure_threshold:
            cooldown = max(self.cooldown_seconds, float(retry_after_seconds or 0.0))
            self._state.state = "open"
            self._state.opened_until = time.monotonic() + cooldown


def parse_retry_after_header(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = float(value.strip())
        return max(0.0, parsed)
    except ValueError:
        return None


class DependencyGuard:
    """Combines token-bucket rate limiting, 429 exponential backoff, and circuit breaking."""

    def __init__(
        self,
        dependency: str,
        *,
        rate_per_second: float,
        burst_capacity: int,
        max_retries: int | None = None,
        backoff_base_seconds: float | None = None,
        failure_threshold: int | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        self.dependency = dependency
        self.bucket = TokenBucket(rate_per_second, burst_capacity)
        self.breaker = CircuitBreaker(
            dependency,
            failure_threshold=failure_threshold or settings.upstream_circuit_failure_threshold,
            cooldown_seconds=cooldown_seconds or settings.upstream_circuit_cooldown_seconds,
        )
        self.max_retries = settings.upstream_max_retries if max_retries is None else max(0, int(max_retries))
        self.backoff_base_seconds = (
            settings.upstream_backoff_base_seconds if backoff_base_seconds is None else max(0.01, float(backoff_base_seconds))
        )

    async def execute(self, fn: Callable[[], Awaitable[T]]) -> T:
        last_rate_limit: UpstreamRateLimitError | None = None
        for attempt in range(self.max_retries + 1):
            self.breaker.before_call()
            await self.bucket.acquire()
            try:
                result = await fn()
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code if exc.response is not None else 0
                if status_code in {429, 502, 503, 504}:
                    retry_after = parse_retry_after_header(
                        exc.response.headers.get("Retry-After") if exc.response is not None else None
                    )
                    self.breaker.record_failure(retry_after_seconds=retry_after)
                    last_rate_limit = UpstreamRateLimitError(
                        self.dependency,
                        status_code=status_code,
                        retry_after_seconds=retry_after,
                    )
                    if attempt >= self.max_retries or self.breaker.state_name == "open":
                        raise last_rate_limit from exc
                    delay = self._compute_backoff(attempt, retry_after)
                    await asyncio.sleep(delay)
                    continue
                raise
            except (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout):
                self.breaker.record_failure()
                if attempt >= self.max_retries or self.breaker.state_name == "open":
                    raise
                await asyncio.sleep(self._compute_backoff(attempt, None))
                continue

            self.breaker.record_success()
            return result

        if last_rate_limit is not None:
            raise last_rate_limit
        raise RuntimeError(f"DependencyGuard exhausted retries for '{self.dependency}'")

    def _compute_backoff(self, attempt: int, retry_after: float | None) -> float:
        exp_delay = self.backoff_base_seconds * (2**attempt)
        jitter = random.uniform(0.0, exp_delay * 0.25)
        return max(float(retry_after or 0.0), exp_delay + jitter)


_GUARDS: dict[str, DependencyGuard] = {}


def get_dependency_guard(dependency: str) -> DependencyGuard:
    guard = _GUARDS.get(dependency)
    if guard is not None:
        return guard
    if dependency == "github":
        guard = DependencyGuard(
            "github",
            rate_per_second=settings.github_rate_limit_rps,
            burst_capacity=settings.github_rate_limit_burst,
        )
    else:
        guard = DependencyGuard(
            dependency,
            rate_per_second=settings.llm_rate_limit_rps,
            burst_capacity=settings.llm_rate_limit_burst,
        )
    _GUARDS[dependency] = guard
    return guard


def reset_dependency_guards() -> None:
    _GUARDS.clear()

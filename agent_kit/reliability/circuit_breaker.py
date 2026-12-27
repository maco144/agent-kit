"""Circuit breaker — closed/open/half-open state machine."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
import weakref
from enum import Enum
from typing import Any, Callable, TypeVar

from agent_kit.exceptions import CircuitOpenError, ResponseTruncatedError
from agent_kit.types import CircuitBreakerConfig

T = TypeVar("T")

# Answers about the request itself: the provider is up, so they say nothing about its health.
_REQUEST_ERROR_STATUSES = frozenset({400, 401, 403, 404, 413, 422})


def counts_as_failure(exc: BaseException) -> bool:
    """Whether an error counts toward opening the breaker: outages do, faults of the request do not.

    Timeouts, connection errors, 429 and 5xx count. 400, 401, 403, 404, 413, 422 and a response cut
    off at max_tokens do not.
    """
    if isinstance(exc, ResponseTruncatedError):
        return False
    return getattr(exc, "status_code", None) not in _REQUEST_ERROR_STATUSES


class CircuitState(str, Enum):
    CLOSED = "closed"      # Normal operation — calls pass through
    OPEN = "open"          # Failing fast — all calls rejected immediately
    HALF_OPEN = "half_open"  # Probing — limited calls allowed to test recovery


class CircuitBreakerStats:
    """Snapshot of circuit breaker state for observability."""

    def __init__(
        self,
        state: CircuitState,
        failure_count: int,
        success_count: int,
        last_failure_at: float | None,
    ) -> None:
        self.state = state
        self.failure_count = failure_count
        self.success_count = success_count
        self.last_failure_at = last_failure_at

    def __repr__(self) -> str:
        return (
            f"CircuitBreakerStats(state={self.state.value}, "
            f"failures={self.failure_count}, "
            f"successes={self.success_count})"
        )


class CircuitBreaker:
    """
    Standard three-state circuit breaker.

    States:
    - CLOSED: all calls pass through; consecutive failures tracked
    - OPEN: all calls fail fast with CircuitOpenError; recovery timer running
    - HALF_OPEN: limited probe calls allowed; successes close, failures re-open

    Usage::

        cb = CircuitBreaker("anthropic", CircuitBreakerConfig(failure_threshold=5))
        result = await cb.call(my_async_fn, arg1, arg2)
    """

    def __init__(self, resource: str, config: CircuitBreakerConfig | None = None) -> None:
        self._resource = resource
        self._config = config or CircuitBreakerConfig()
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_at: float | None = None
        # A thread lock, not an asyncio one: a shared breaker is used from many event loops,
        # and no critical section awaits.
        self._lock = threading.Lock()

    @property
    def state(self) -> CircuitState:
        return self._state

    async def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """
        Call fn through the circuit breaker.

        Raises CircuitOpenError if the circuit is OPEN.
        Records success/failure and transitions state accordingly.
        """
        with self._lock:
            self._maybe_attempt_recovery()
            if self._state == CircuitState.OPEN:
                raise CircuitOpenError(self._resource)

        try:
            if asyncio.iscoroutinefunction(fn):
                result = await fn(*args, **kwargs)
            else:
                result = fn(*args, **kwargs)
            await self._on_success()
            return result
        except Exception as exc:
            if counts_as_failure(exc):
                await self._on_failure()
            raise

    async def _on_success(self) -> None:
        with self._lock:
            self._success_count += 1
            if self._state == CircuitState.HALF_OPEN:
                if self._success_count >= self._config.success_threshold:
                    self._close()
            else:
                self._failure_count = 0

    async def _on_failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_failure_at = time.monotonic()
            if self._state == CircuitState.HALF_OPEN:
                self._open()
            elif self._failure_count >= self._config.failure_threshold:
                self._open()

    def _maybe_attempt_recovery(self) -> None:
        """Called under lock — transition OPEN → HALF_OPEN if timeout elapsed."""
        if self._state == CircuitState.OPEN and self._last_failure_at is not None:
            elapsed = time.monotonic() - self._last_failure_at
            if elapsed >= self._config.recovery_timeout_s:
                self._state = CircuitState.HALF_OPEN
                self._success_count = 0

    def _open(self) -> None:
        self._state = CircuitState.OPEN
        self._success_count = 0

    def _close(self) -> None:
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0

    def record_success(self) -> None:
        """Manually record a success (for external tracking)."""
        asyncio.get_event_loop().run_until_complete(self._on_success())

    def record_failure(self) -> None:
        """Manually record a failure (for external tracking)."""
        asyncio.get_event_loop().run_until_complete(self._on_failure())

    def stats(self) -> CircuitBreakerStats:
        return CircuitBreakerStats(
            state=self._state,
            failure_count=self._failure_count,
            success_count=self._success_count,
            last_failure_at=self._last_failure_at,
        )

    def reset(self) -> None:
        """Force the circuit back to CLOSED (use for testing or manual recovery)."""
        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_at = None


_shared: dict[tuple[Any, ...], CircuitBreaker] = {}
_shared_lock = threading.Lock()
_pinned: dict[tuple[Any, ...], Any] = {}  # providers that can't be weakly referenced, kept so their id stays theirs
_KEY_SALT = os.urandom(16)  # per process, so a key's fingerprint means nothing outside it


def _fingerprint(api_key: str | None) -> str | None:
    """A stand-in for the API key: the key itself is never kept in the shared state."""
    if api_key is None:
        return None
    return hashlib.blake2b(api_key.encode(), key=_KEY_SALT, digest_size=16).hexdigest()


def _provider_key(provider: Any) -> tuple[Any, ...]:
    """Providers with the same name, base URL and API key share; any other provider only with itself."""
    settings: Any = getattr(provider, "config", None)
    if hasattr(settings, "api_key") and hasattr(settings, "base_url"):
        return ("endpoint", provider.name(), str(settings.base_url), _fingerprint(settings.api_key))
    return ("object", id(provider))


def shared_breaker(provider: Any, config: CircuitBreakerConfig | None = None) -> CircuitBreaker:
    """The process-wide breaker for a provider, so failures count across runs.

    Runs share one breaker when their providers have the same name, base URL and API key and their
    breaker settings match. A provider whose config has no base URL and API key shares only with itself.
    """
    config = config or CircuitBreakerConfig()
    endpoint = _provider_key(provider)
    key = (*endpoint, config.model_dump_json())
    with _shared_lock:
        cb = _shared.get(key)
        if cb is None:
            cb = _shared[key] = CircuitBreaker(provider.name(), config)
            if endpoint[0] == "object":  # forget it with the provider, so a later object can't reuse its id
                try:
                    weakref.finalize(provider, _forget, key)
                except TypeError:
                    _pinned[key] = provider
        return cb


def _forget(key: tuple[Any, ...]) -> None:
    # No lock: GC can run this while the same thread holds _shared_lock. dict.pop is atomic.
    _shared.pop(key, None)


def reset_shared_breakers() -> None:
    """Close and forget every shared breaker (use for testing or manual recovery)."""
    with _shared_lock:
        for cb in list(_shared.values()):  # a copy: _forget may drop entries meanwhile
            cb.reset()  # runs that already hold one see it closed too
        _shared.clear()
        _pinned.clear()

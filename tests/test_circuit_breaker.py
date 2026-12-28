"""Tests for CircuitBreaker state machine."""

from __future__ import annotations

from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from agent_kit import Agent, AgentConfig
from agent_kit.exceptions import CircuitOpenError, ProviderError, ResponseTruncatedError
from agent_kit.providers.anthropic import AnthropicProvider
from agent_kit.reliability import CircuitBreaker, CircuitBreakerConfig, CircuitState, shared_breaker
from agent_kit.reliability import circuit_breaker as cb_module
from agent_kit.types import RetryPolicyConfig


@pytest.mark.asyncio
async def test_circuit_starts_closed():
    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=3))
    assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_circuit_opens_after_threshold():
    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=3, recovery_timeout_s=999))

    async def fail():
        raise ValueError("boom")

    for _ in range(3):
        with pytest.raises(ValueError):
            await cb.call(fail)

    assert cb.state == CircuitState.OPEN


@pytest.mark.asyncio
async def test_circuit_open_rejects_calls():
    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=1, recovery_timeout_s=999))

    async def fail():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await cb.call(fail)

    assert cb.state == CircuitState.OPEN

    with pytest.raises(CircuitOpenError):
        await cb.call(fail)


@pytest.mark.asyncio
async def test_circuit_passes_success():
    cb = CircuitBreaker("test")

    async def succeed():
        return 42

    result = await cb.call(succeed)
    assert result == 42
    assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_circuit_reset():
    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=1))

    async def fail():
        raise ValueError("boom")

    with pytest.raises(ValueError):
        await cb.call(fail)

    assert cb.state == CircuitState.OPEN
    cb.reset()
    assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_circuit_half_open_closes_on_success():
    """After recovery_timeout, circuit goes HALF_OPEN and closes on success."""
    import asyncio

    cb = CircuitBreaker(
        "test",
        CircuitBreakerConfig(
            failure_threshold=1,
            recovery_timeout_s=0.01,  # 10ms so test is fast
            success_threshold=1,
        ),
    )

    async def fail():
        raise ValueError("boom")

    async def succeed():
        return "ok"

    with pytest.raises(ValueError):
        await cb.call(fail)

    assert cb.state == CircuitState.OPEN

    await asyncio.sleep(0.02)  # let recovery timeout elapse

    # Next call should be allowed (HALF_OPEN) and succeed → CLOSED
    result = await cb.call(succeed)
    assert result == "ok"
    assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_circuit_stats():
    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=5))
    stats = cb.stats()
    assert stats.state == CircuitState.CLOSED
    assert stats.failure_count == 0


@pytest.mark.asyncio
async def test_reset_shared_breakers_closes_breakers_already_in_use():
    from agent_kit.reliability import reset_shared_breakers, shared_breaker

    config = CircuitBreakerConfig(failure_threshold=1, recovery_timeout_s=999)
    provider = AnthropicProvider(api_key="k")
    cb = shared_breaker(provider, config)
    assert shared_breaker(provider, config) is cb
    assert shared_breaker(provider, CircuitBreakerConfig(failure_threshold=2)) is not cb

    async def fail():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await cb.call(fail)
    assert cb.state == CircuitState.OPEN
    reset_shared_breakers()
    assert cb.state == CircuitState.CLOSED


# --- Shared breakers: who shares, and what counts ---------------------------------------------------

GOOD_KEY = "good-key-0123456789"
BAD_KEY = "bad-key-9876543210"
NO_RETRY = AgentConfig(retry_policy=RetryPolicyConfig(max_attempts=1))
THRESHOLD = CircuitBreakerConfig().failure_threshold
ANSWER = {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5",
    "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def endpoint(status_for_key: dict[str, int], calls: list[str]):
    """A provider factory for one fake Anthropic endpoint that answers each API key with its status."""

    def provider(api_key: str, base_url: str = "http://endpoint.test") -> AnthropicProvider:
        p = AnthropicProvider(api_key=api_key, base_url=base_url, max_retries=0)

        async def create(**kw):
            calls.append(api_key)
            status = status_for_key[api_key]
            if status == 200:
                return anthropic.types.Message.model_validate(ANSWER)
            response = NS(status_code=status, headers={}, request=None)
            raise anthropic.APIStatusError(f"HTTP {status}", response=response, body=None)

        p._client = NS(messages=NS(create=create), beta=NS(messages=NS(create=create)))  # type: ignore[assignment]
        return p

    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("a_status", [401, 503])
async def test_failures_with_one_key_never_block_another_key(a_status):
    calls: list[str] = []
    provider = endpoint({BAD_KEY: a_status, GOOD_KEY: 200}, calls)
    for _ in range(THRESHOLD + 1):
        with pytest.raises((ProviderError, CircuitOpenError)):
            await Agent(provider(BAD_KEY), config=NO_RETRY).run("a")

    result = await Agent(provider(GOOD_KEY), config=NO_RETRY).run("b")
    assert result.output == "ok"
    assert calls[-1] == GOOD_KEY


@pytest.mark.asyncio
async def test_the_same_key_at_another_base_url_has_its_own_breaker():
    calls: list[str] = []
    provider = endpoint({GOOD_KEY: 503}, calls)
    for _ in range(THRESHOLD):
        with pytest.raises(ProviderError):
            await Agent(provider(GOOD_KEY), config=NO_RETRY).run("a")
    with pytest.raises(CircuitOpenError):
        await Agent(provider(GOOD_KEY), config=NO_RETRY).run("a")
    with pytest.raises(ProviderError):  # reached the provider: not blocked
        await Agent(provider(GOOD_KEY, "http://other.test"), config=NO_RETRY).run("a")
    assert len(calls) == THRESHOLD + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 422])
async def test_request_errors_leave_the_breaker_closed(status):
    calls: list[str] = []
    provider = endpoint({BAD_KEY: status}, calls)
    for _ in range(THRESHOLD + 1):
        with pytest.raises(ProviderError) as info:
            await Agent(provider(BAD_KEY), config=NO_RETRY).run("a")
        assert info.value.status_code == status
    assert len(calls) == THRESHOLD + 1  # every run reached the provider
    assert shared_breaker(provider(BAD_KEY)).state == CircuitState.CLOSED


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503, 529])
async def test_outages_across_runs_open_the_breaker(status):
    calls: list[str] = []
    provider = endpoint({GOOD_KEY: status}, calls)
    for _ in range(THRESHOLD):
        with pytest.raises(ProviderError):
            await Agent(provider(GOOD_KEY), config=NO_RETRY).run("a")
    with pytest.raises(CircuitOpenError):
        await Agent(provider(GOOD_KEY), config=NO_RETRY).run("a")
    assert len(calls) == THRESHOLD  # the last run failed fast


@pytest.mark.asyncio
async def test_timeouts_and_connection_errors_count():
    async def fail(exc: Exception):
        raise exc

    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=3, recovery_timeout_s=999))
    for exc in (httpx.ConnectError("down"), httpx.ReadTimeout("slow"), ProviderError("no answer in time")):
        with pytest.raises(type(exc)):
            await cb.call(fail, exc)
    assert cb.state == CircuitState.OPEN


@pytest.mark.asyncio
async def test_cut_off_responses_do_not_count():
    async def cut_off():
        raise ResponseTruncatedError("anthropic", 10, False)

    cb = CircuitBreaker("test", CircuitBreakerConfig(failure_threshold=1))
    with pytest.raises(ResponseTruncatedError):
        await cb.call(cut_off)
    assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_the_api_key_is_kept_nowhere_in_the_shared_state(caplog):
    calls: list[str] = []
    provider = endpoint({BAD_KEY: 503}, calls)
    caplog.set_level("DEBUG")
    for _ in range(THRESHOLD):
        with pytest.raises(ProviderError):
            await Agent(provider(BAD_KEY), config=NO_RETRY).run("a")
    breaker = shared_breaker(provider(BAD_KEY))
    assert breaker.state == CircuitState.OPEN

    state = repr(cb_module._shared) + repr(vars(breaker)) + repr(breaker.stats()) + repr(cb_module._pinned)
    assert BAD_KEY not in state
    assert BAD_KEY not in caplog.text


@pytest.mark.asyncio
async def test_a_provider_without_endpoint_settings_shares_only_with_itself():
    class Bare:
        def name(self):
            return "bare"

    one, other = Bare(), Bare()
    assert shared_breaker(one) is shared_breaker(one)
    assert shared_breaker(one) is not shared_breaker(other)


def test_a_bare_providers_breaker_goes_with_it():
    import gc

    class Bare:
        def name(self):
            return "bare"

    provider = Bare()
    shared_breaker(provider)
    before = len(cb_module._shared)
    del provider
    gc.collect()
    assert len(cb_module._shared) == before - 1

"""Shared model price lookup for provider adapters."""

from __future__ import annotations

import logging

from agent_kit.providers.claude_prices import PRICES, Rates, claude_rates, cost_at, price_key

logger = logging.getLogger("agent_kit.providers")

_warned: set[str] = set()
_custom: dict[str, tuple[float, float]] = {}
_custom_cached: dict[str, float] = {}


def set_price(
    model_prefix: str,
    input_usd_per_mtok: float,
    output_usd_per_mtok: float,
    cached_input_usd_per_mtok: float | None = None,
) -> None:
    """
    Price a model the built-in tables don't know (or override one). Longest prefix wins.

    ``cached_input_usd_per_mtok`` is the rate for prompt-cache reads; without it the provider's
    default discount applies (Anthropic 0.1x input, OpenAI 0.5x).
    """
    _custom[model_prefix] = (input_usd_per_mtok, output_usd_per_mtok)
    if cached_input_usd_per_mtok is None:
        _custom_cached.pop(model_prefix, None)
    else:
        _custom_cached[model_prefix] = cached_input_usd_per_mtok


def clear_prices() -> None:
    """Remove every price registered with set_price()."""
    _custom.clear()
    _custom_cached.clear()


def cached_input_rate(model: str) -> float | None:
    """USD per million cache-read tokens registered with set_price(), or None for the provider default."""
    matches = [prefix for prefix in _custom_cached if model.startswith(prefix)]
    return _custom_cached[max(matches, key=len)] if matches else None


def custom_rates(model: str) -> tuple[float, float] | None:
    """(input, output) registered with set_price() for the longest matching prefix, or None."""
    matches = [prefix for prefix in _custom if model.startswith(prefix)]
    return _custom[max(matches, key=len)] if matches else None


def warn_unpriced(model: str) -> None:
    """Log one warning per model that has no price, so it shows up instead of a silent $0.00."""
    if model not in _warned:
        _warned.add(model)
        logger.warning("No pricing for model %r; cost_usd will be reported as 0.0", model)


def lookup_rates(table: dict[str, tuple[float, float]], model: str) -> tuple[float, float] | None:
    """
    Return (input, output) USD per million tokens for the longest table prefix matching ``model``.

    Unknown models return None and log one warning per model.
    """
    rates = custom_rates(model)
    if rates is not None:
        return rates
    matches = [prefix for prefix in table if model.startswith(prefix)]
    if matches:
        return table[max(matches, key=len)]
    warn_unpriced(model)
    return None


def lookup_multiplier(table: dict[str, float], model: str) -> float | None:
    """The value for the longest prefix of ``model`` in ``table``, or None."""
    matches = [prefix for prefix in table if model.startswith(prefix)]
    return table[max(matches, key=len)] if matches else None


def anthropic_rates(model: str, prompt_tokens: int = 0) -> Rates | None:
    """Claude rates from set_price() or the Claude price table; None (warned once) when unpriced."""
    custom = custom_rates(model)
    if custom is not None:
        read_rate = cached_input_rate(model)
        if read_rate is None:  # the table's cache discount for this model, else 0.1x
            key = price_key(model)
            table = PRICES[key] if key else None
            read_rate = custom[0] * (table.cache_read / table.input if table else 0.1)
        return Rates(custom[0], custom[1], read_rate)
    rates = claude_rates(model, prompt_tokens)
    if rates is None:
        warn_unpriced(model)
    return rates


def anthropic_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Advisory USD for one Claude call; 0.0 when unpriced (CostSummary.priced says which)."""
    rates = anthropic_rates(model, input_tokens + cache_read_tokens + cache_write_tokens)
    if rates is None:
        return 0.0
    return cost_at(rates, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)

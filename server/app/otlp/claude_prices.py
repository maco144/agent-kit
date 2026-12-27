"""
Claude model prices: agent-kit's one Claude price table.

Source: Anthropic's public pricing page, https://platform.claude.com/docs/en/about-claude/pricing
(read 2026-12-27). Advisory: actual billing comes from the Anthropic console.

server/app/otlp/claude_prices.py is a byte-for-byte copy, because the server image is built
without the SDK. tests/test_claude_prices.py fails when the two differ. Edit this file, then copy it.

A model is priced only when its ID is listed, optionally followed by a date snapshot
(``-20250514``, ``@20251101``) or ``-latest``, and a context tag such as ``[1m]``. A model not listed is unpriced: it does not
inherit an older model's price through a shared prefix.
"""

from __future__ import annotations

from typing import NamedTuple


class Rates(NamedTuple):
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float


# 5-minute cache writes bill at 1.25x the input rate.
CACHE_WRITE_MULTIPLIER = 1.25

PRICES: dict[str, Rates] = {
    "claude-fable-5-2": Rates(8.00, 40.00, 0.20),
    "claude-mythos-5-2": Rates(8.00, 40.00, 0.20),
    "claude-fable-5-1": Rates(10.00, 50.00, 0.25),
    "claude-mythos-5-1": Rates(10.00, 50.00, 0.25),
    "claude-fable-5": Rates(10.00, 50.00, 1.00),
    "claude-mythos-5": Rates(10.00, 50.00, 1.00),
    "claude-opus-5-6": Rates(4.00, 20.00, 0.20),
    "claude-opus-5-5": Rates(4.00, 20.00, 0.20),
    "claude-opus-5": Rates(5.00, 25.00, 0.50),
    "claude-opus-4-8": Rates(5.00, 25.00, 0.50),
    "claude-opus-4-7": Rates(5.00, 25.00, 0.50),
    "claude-opus-4-6": Rates(5.00, 25.00, 0.50),
    "claude-opus-4-5": Rates(5.00, 25.00, 0.50),
    "claude-opus-4-1": Rates(15.00, 75.00, 1.50),
    "claude-opus-4": Rates(15.00, 75.00, 1.50),
    "claude-sonnet-5-6": Rates(2.00, 10.00, 0.10),
    "claude-sonnet-5-5": Rates(2.00, 10.00, 0.10),
    "claude-sonnet-5": Rates(2.00, 10.00, 0.20),
    "claude-sonnet-4-6": Rates(3.00, 15.00, 0.30),
    "claude-sonnet-4-5": Rates(3.00, 15.00, 0.30),
    "claude-sonnet-4": Rates(3.00, 15.00, 0.30),
    "claude-haiku-5-5": Rates(0.10, 0.50, 0.01),
    "claude-haiku-4-5": Rates(1.00, 5.00, 0.10),
    # Retired, no longer on the page: the last published prices, for old runs.
    "claude-3-7-sonnet": Rates(3.00, 15.00, 0.30),
    "claude-3-5-sonnet": Rates(3.00, 15.00, 0.30),
    "claude-3-5-haiku": Rates(0.80, 4.00, 0.08),
    "claude-3-opus": Rates(15.00, 75.00, 1.50),
    "claude-3-haiku": Rates(0.25, 1.25, 0.03),
}

# A prompt over this many tokens (input, cache reads and cache writes) pays the second rates.
LONG_PROMPT_PRICES: dict[str, tuple[int, Rates]] = {
    "claude-haiku-5-5": (100_000, Rates(0.50, 2.50, 0.05)),
}


def price_key(model: str) -> str | None:
    """The PRICES entry for ``model``, allowing a date snapshot or -latest suffix; None if unlisted."""
    if model.endswith("]") and "[" in model:  # a context-window tag such as claude-opus-4-6[1m]
        model = model[: model.rindex("[")]
    if model in PRICES:
        return model
    for sep in ("-", "@"):
        base, _, suffix = model.rpartition(sep)
        if base in PRICES and ((len(suffix) == 8 and suffix.isdigit()) or suffix == "latest"):
            return base
    return None


def claude_rates(model: str, prompt_tokens: int = 0) -> Rates | None:
    """Rates for a call whose prompt is ``prompt_tokens`` long; None for an unlisted model."""
    key = price_key(model)
    if key is None:
        return None
    long_prompt = LONG_PROMPT_PRICES.get(key)
    if long_prompt is not None and prompt_tokens > long_prompt[0]:
        return long_prompt[1]
    return PRICES[key]


def claude_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float | None:
    """USD for one call; None for an unlisted model. ``input_tokens`` excludes cached tokens."""
    rates = claude_rates(model, input_tokens + cache_read_tokens + cache_write_tokens)
    if rates is None:
        return None
    return cost_at(rates, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)


def cost_at(
    rates: Rates, input_tokens: int, output_tokens: int, cache_read_tokens: int, cache_write_tokens: int
) -> float:
    """USD for one call at ``rates``."""
    return (
        input_tokens * rates.input
        + output_tokens * rates.output
        + cache_read_tokens * rates.cache_read
        + cache_write_tokens * rates.input * CACHE_WRITE_MULTIPLIER
    ) / 1_000_000

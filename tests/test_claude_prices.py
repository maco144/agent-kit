"""The Claude price table: current prices, one table for SDK and server, no silent $0."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent_kit.providers.claude_prices import (
    LONG_PROMPT_PRICES,
    PRICES,
    claude_cost,
    claude_rates,
    price_key,
)

ROOT = Path(__file__).resolve().parent.parent
MODEL_ID = re.compile(r"\bclaude-(?:fable|mythos|opus|sonnet|haiku|\d)[a-z0-9-]*[a-z0-9]")


def test_server_uses_the_same_table():
    sdk = (ROOT / "agent_kit/providers/claude_prices.py").read_bytes()
    server = (ROOT / "server/app/otlp/claude_prices.py").read_bytes()
    assert server == sdk, "copy agent_kit/providers/claude_prices.py to server/app/otlp/"


# platform.claude.com/docs/en/about-claude/pricing, 2026-12-27: (input, output, cache hit) per MTok
@pytest.mark.parametrize(("model", "input_usd", "output_usd", "cache_read_usd"), [
    ("claude-fable-5-2", 8.00, 40.00, 0.20),
    ("claude-opus-5-5", 4.00, 20.00, 0.20),
    ("claude-sonnet-5-5", 2.00, 10.00, 0.10),
    ("claude-haiku-5-5", 0.10, 0.50, 0.01),
])
def test_current_models_match_the_pricing_page(model, input_usd, output_usd, cache_read_usd):
    m = 1_000_000
    assert claude_cost(model, m // 10, 0) == pytest.approx(input_usd / 10)
    assert claude_cost(model, 0, m) == pytest.approx(output_usd)
    assert claude_cost(model, 0, 0, cache_read_tokens=m // 10) == pytest.approx(cache_read_usd / 10)
    assert claude_cost(model, 0, 0, cache_write_tokens=m // 10) == pytest.approx(input_usd * 1.25 / 10)


def test_haiku_5_5_long_prompts_pay_the_higher_rates():
    assert claude_rates("claude-haiku-5-5", 100_000) == PRICES["claude-haiku-5-5"]
    assert claude_rates("claude-haiku-5-5", 100_001) == LONG_PROMPT_PRICES["claude-haiku-5-5"][1]
    # The prompt length counts cache reads and writes too.
    assert claude_cost("claude-haiku-5-5", 1, 0, cache_read_tokens=100_000) == pytest.approx(
        (0.50 + 100_000 * 0.05) / 1_000_000
    )


@pytest.mark.parametrize("model", [
    "claude-opus-4-8-20260101", "claude-sonnet-4@20250514", "claude-3-5-sonnet-latest", "claude-opus-4-6[1m]",
])
def test_snapshots_are_priced_as_their_model(model):
    assert price_key(model) is not None


@pytest.mark.parametrize("model", ["claude-opus-5-7", "claude-haiku-6", "claude-sonnet-4-5-x", ""])
def test_unlisted_models_are_unpriced_not_priced_by_prefix(model):
    assert price_key(model) is None
    assert claude_cost(model, 1000, 1000) is None


def _named_models() -> set[str]:
    files = [*(ROOT / "agent_kit").rglob("*.py"), *(ROOT / "examples").rglob("*.py"), ROOT / "README.md"]
    return {m for f in files for m in MODEL_ID.findall(f.read_text(encoding="utf-8"))}


def test_every_model_agent_kit_names_has_a_price():
    named = _named_models()
    assert {"claude-opus-5-6", "claude-opus-5"} <= named  # the default model and the old one; the scan works
    assert sorted(m for m in named if price_key(m) is None) == []


def test_custom_price_keeps_the_models_cache_discount():
    from agent_kit.providers.pricing import anthropic_rates, clear_prices, set_price

    set_price("claude-fable-5-2", 8.0, 40.0)
    try:
        assert anthropic_rates("claude-fable-5-2").cache_read == pytest.approx(0.20)
        set_price("claude-custom", 1.0, 2.0)
        assert anthropic_rates("claude-custom").cache_read == pytest.approx(0.1)
    finally:
        clear_prices()

"""
Model prices for OTLP-ingested runs.

Claude prices come from claude_prices.py, a checked copy of the SDK's table. OpenAI prices are
a copy of agent_kit/providers/openai.py — the server doesn't depend on the SDK. Keep the two in
step when prices change.
"""

from __future__ import annotations

from app.otlp.claude_prices import CACHE_WRITE_MULTIPLIER, claude_cost

# USD per million tokens (input, output). Longest matching prefix wins, so every -pro model is listed.
# OpenAI: standard tier, developers.openai.com/api/docs/pricing, 2026-09-21.
_PRICES: dict[str, tuple[float, float]] = {
    "gpt-6-astra":       (10.00, 50.00),
    "gpt-5.6-sol":       (4.00,  20.00),
    "gpt-5.6-terra":     (2.00,  12.00),
    "gpt-5.6-luna":      (0.20,  1.20),
    "gpt-5.5":           (5.00,  30.00),
    "gpt-5.5-pro":       (30.00, 180.00),
    "gpt-5.4":           (2.50,  15.00),
    "gpt-5.4-mini":      (0.75,  4.50),
    "gpt-5.4-nano":      (0.20,  1.25),
    "gpt-5.4-pro":       (30.00, 180.00),
    "gpt-5.3-codex":     (1.75,  14.00),
    "gpt-5.2":           (1.75,  14.00),
    "gpt-5.2-pro":       (21.00, 168.00),
    "gpt-5.1":           (1.25,  10.00),
    "gpt-5":             (1.25,  10.00),
    "gpt-5-mini":        (0.25,  2.00),
    "gpt-5-nano":        (0.05,  0.40),
    "gpt-5-pro":         (15.00, 120.00),
    "gpt-4.1":           (2.00,  8.00),
    "gpt-4.1-mini":      (0.40,  1.60),
    "gpt-4.1-nano":      (0.10,  0.40),
    "gpt-4o":            (2.50,  10.00),
    "gpt-4o-mini":       (0.15,  0.60),
    "gpt-4-turbo":       (10.00, 30.00),
    "gpt-4":             (30.00, 60.00),
    "gpt-3.5-turbo":     (0.50,  1.50),
    "o1":                (15.00, 60.00),
    "o1-pro":            (150.00, 600.00),
    "o1-mini":           (3.00,  12.00),
    "o3":                (2.00,  8.00),
    "o3-mini":           (1.10,  4.40),
    "o3-pro":            (20.00, 80.00),
    "o4-mini":           (1.10,  4.40),
}

# Cache reads bill at 0.1x input except where listed (longest prefix wins).
_CACHE_READ_MULTIPLIER: dict[str, float] = {
    "gpt-": 0.5,
    "gpt-6": 0.1,
    "gpt-5": 0.1,
    "gpt-4.1": 0.25,
    "o1": 0.5,
    "o3": 0.25,
    "o3-mini": 0.5,
    "o4-mini": 0.25,
}


def estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float | None:
    """USD for one model call; None for an unpriced model. ``input_tokens`` excludes cached tokens."""
    if not model:
        return None
    if model.startswith("claude"):
        return claude_cost(model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
    matches = [prefix for prefix in _PRICES if model.startswith(prefix)]
    if not matches:
        return None
    in_rate, out_rate = _PRICES[max(matches, key=len)]
    read_matches = [prefix for prefix in _CACHE_READ_MULTIPLIER if model.startswith(prefix)]
    read_multiplier = _CACHE_READ_MULTIPLIER[max(read_matches, key=len)] if read_matches else 0.1
    return (
        input_tokens * in_rate
        + output_tokens * out_rate
        + cache_read_tokens * in_rate * read_multiplier
        + cache_write_tokens * in_rate * CACHE_WRITE_MULTIPLIER
    ) / 1_000_000

"""Token-budget trimming: estimate prompt size and plan how many oldest messages to drop."""

from __future__ import annotations

import json
import math
from typing import Any

from agent_kit.types import Message, ToolSchema

DEFAULT_TOKENS_PER_CHAR = 0.25  # used until a provider has reported real prompt tokens


def message_chars(m: Message) -> int:
    chars = len(m.content)
    if m.native_content:
        chars += len(json.dumps(m.native_content, default=str))
    for tc in m.tool_calls:
        chars += len(json.dumps(tc.arguments, default=str))
    return chars


def prompt_chars(system: str, tools: list[ToolSchema], messages: list[Message]) -> int:
    tool_chars = sum(len(t.name) + len(t.description) + len(json.dumps(t.parameters)) for t in tools)
    return len(system) + tool_chars + sum(message_chars(m) for m in messages)


# Tokens the provider adds around the request: its tool-use and output-format instructions
_REQUEST_OVERHEAD_TOKENS = 2_000


def max_prompt_tokens(system: str, tools: list[ToolSchema], messages: list[Message], schema: Any = None) -> int:
    """An upper bound on the request's prompt tokens: a token is at least one byte of its text."""

    def size(value: Any) -> int:
        return len(json.dumps(value, default=str, ensure_ascii=False).encode("utf-8", "surrogatepass"))

    total = _REQUEST_OVERHEAD_TOKENS + size(system) + size(schema)
    total += sum(size([t.name, t.description, t.parameters]) for t in tools)
    for m in messages:
        calls = [[tc.call_id, tc.tool_name, tc.arguments] for tc in m.tool_calls]
        # A provider sends the native blocks or the plain message, never both
        total += max(size([m.role, m.content, m.tool_call_id, calls]), size(m.native_content))
    return total


def since_last_compaction(messages: list[Message]) -> list[Message]:
    """The messages a server that compacted reads: from the last message holding a summary on."""
    for i in range(len(messages) - 1, -1, -1):
        blocks = messages[i].native_content or []
        if any(b.get("type") == "compaction" and b.get("content") for b in blocks):
            return messages[i:]
    return messages


def plan_trim(
    messages: list[Message], chars: int, budget_tokens: int, tokens_per_char: float
) -> tuple[int, int, int]:
    """
    Return (messages_to_drop, estimated_tokens_before, estimated_tokens_after).

    Nothing is dropped under budget. Over budget, drop oldest messages until the estimate is at most
    half the budget — one cut, so the prompt prefix stays stable (and cached) until the next one.
    The last message is never dropped.
    """
    before = math.ceil(chars * tokens_per_char)
    if before <= budget_tokens:
        return 0, before, before
    target = budget_tokens // 2
    remaining, dropped = chars, 0
    while dropped < len(messages) - 1 and math.ceil(remaining * tokens_per_char) > target:
        remaining -= message_chars(messages[dropped])
        dropped += 1
    return dropped, before, math.ceil(remaining * tokens_per_char)

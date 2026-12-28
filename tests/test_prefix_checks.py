"""Long conversations on Claude models that check history never send thinking after an edited prefix.

Claude Opus 5.6 (the default) binds each thinking block to system, tools and every earlier message,
and answers a request that changed them with a 400 ("bound to a different conversation"). The fake
server below signs each block with that prefix and records every block sent after it changed. Like
the API, it compares only what follows the last compaction block.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace as NS
from typing import Any

import pytest

from agent_kit import Agent, AgentConfig, tool
from agent_kit.memory.sqlite import SQLiteMemory
from agent_kit.providers.anthropic import AnthropicProvider

PROMPT_WORDS = 24_000  # Alex's repro: 8 runs of one Agent, request 5 dropped turns and kept turn 4's thinking


def _content(value: Any) -> Any:
    """Parsed content, without what the check ignores: cache_control markers."""
    if isinstance(value, dict):
        return {k: _content(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_content(v) for v in value]
    return value


def _blocks(message: dict[str, Any]) -> list[Any]:
    content = message["content"]
    return content if isinstance(content, list) else [{"type": "text", "text": content}]


class PrefixCheckingClaude:
    """A fake Messages API with preserved thinking and threshold compaction."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mismatches: list[str] = []  # thinking blocks a real model would answer with a 400
        self.compactions = 0
        self.messages = NS(create=self._create)
        self.beta = NS(messages=NS(create=self._create))

    @staticmethod
    def _signature(call: dict[str, Any], messages: list[dict[str, Any]], partial: list[Any]) -> str:
        """Fingerprint of what precedes a block: system, tools, messages from the last compaction block on."""
        flat = [(m["role"], b) for m in messages for b in _blocks(m)] + [("assistant", b) for b in partial]
        start = max((i for i, (_, b) in enumerate(flat) if b.get("type") == "compaction"), default=0)
        prefix = [call.get("system"), call.get("tools"), flat[start:]]
        return hashlib.sha256(json.dumps(_content(prefix), sort_keys=True).encode()).hexdigest()

    async def _create(self, **call: Any) -> NS:
        self.requests.append(call)
        messages = call["messages"]
        for i, message in enumerate(messages):
            for j, block in enumerate(_blocks(message)):
                if block.get("type") == "thinking":
                    expected = self._signature(call, messages[:i], _blocks(message)[:j])
                    if block["signature"] != expected:
                        self.mismatches.append(f"request {len(self.requests)}, message {i}")

        tokens = len(json.dumps(_content(messages))) // 4
        edits = (call.get("context_management") or {}).get("edits", [])
        trigger = next((e["trigger"]["value"] for e in edits if e["type"] == "compact_20260112"), None)
        out: list[Any] = []
        if trigger is not None and tokens >= trigger:
            self.compactions += 1
            out.append({"type": "compaction", "content": f"Summary {self.compactions} of the conversation."})
        out.append({"type": "thinking", "thinking": "", "signature": self._signature(call, messages, out)})
        out.append({"type": "text", "text": f"answer {len(self.requests)}"})
        return NS(
            content=[NS(**b) for b in out],
            stop_reason="end_turn",
            usage=NS(input_tokens=min(tokens, 30_000), output_tokens=10),
        )


def claude_agent(tools: list[Any] | None = None, **config: Any) -> tuple[Agent, PrefixCheckingClaude]:
    provider = AnthropicProvider(api_key="test")  # the default model, claude-opus-5-6
    fake = PrefixCheckingClaude()
    provider._client = fake  # type: ignore[assignment]
    return Agent(provider, tools=tools or [], config=AgentConfig(**config)), fake


def long_prompt(n: int) -> str:
    return f"Task {n}: " + " ".join(f"word{n:02d}" for _ in range(PROMPT_WORDS))


async def test_the_fake_server_catches_alexs_repro_without_the_fix():
    """Guard for the fake itself: a cut that keeps thinking is a mismatch."""
    _, fake = claude_agent()
    call = {"system": None, "tools": None, "messages": [{"role": "user", "content": "a"}]}
    first = await fake._create(**call)
    kept = {"role": "assistant", "content": [vars(b) for b in first.content]}
    await fake._create(messages=[{"role": "user", "content": "b"}, kept, {"role": "user", "content": "c"}])
    assert fake.mismatches == ["request 2, message 1"]


async def test_default_config_compacts_on_the_server_and_keeps_thinking_valid():
    agent, fake = claude_agent()
    for n in range(8):
        await agent.run(long_prompt(n))

    assert fake.mismatches == []
    assert fake.compactions >= 1
    for call in fake.requests:  # compaction at the budget, not a client-side cut
        assert call["betas"] == ["compact-2026-01-12"]
        edit = call["context_management"]["edits"][0]
        assert edit["trigger"] == {"type": "input_tokens", "value": 150_000}
    message_counts = [len(c["messages"]) for c in fake.requests]
    assert message_counts == sorted(message_counts)  # nothing was cut
    assert any(r.get("max_tokens") == 16_000 for r in fake.requests)  # room for the summary


@pytest.mark.parametrize("memory_kind", ["in_memory", "sqlite"])
async def test_memory_window_cuts_remove_the_thinking_bound_to_the_removed_turns(memory_kind):
    memory = SQLiteMemory(window=3) if memory_kind == "sqlite" else None
    agent, fake = claude_agent(memory_window=3)
    if memory is not None:
        agent._memory = memory
    for n in range(6):
        await agent.run(f"question {n}")

    assert fake.mismatches == []
    assert [len(c["messages"]) for c in fake.requests][-1] <= 3
    sent_thinking = [b for c in fake.requests for m in c["messages"] for b in _blocks(m) if b["type"] == "thinking"]
    assert sent_thinking  # thinking produced after the last cut still goes back


async def test_a_budget_below_the_compaction_minimum_trims_without_stale_thinking():
    agent, fake = claude_agent(context_budget_tokens=20_000)
    for n in range(12):
        await agent.run(" ".join(f"word{n:02d}" for _ in range(1_500)))

    counts = [len(c["messages"]) for c in fake.requests]
    assert any(later < earlier for earlier, later in zip(counts, counts[1:]))  # the trim cut turns
    assert all("context_management" not in c for c in fake.requests)
    assert fake.mismatches == []


async def test_tools_and_system_prompt_stay_the_same_across_a_long_run():
    @tool(description="Look a word up")
    async def lookup(word: str) -> str:
        return word.upper()

    agent, fake = claude_agent(tools=[lookup], system_prompt="Be brief.")
    for n in range(3):
        await agent.run(f"question {n}")

    assert len({json.dumps(_content([c.get("system"), c.get("tools")]), sort_keys=True) for c in fake.requests}) == 1
    assert fake.mismatches == []


@pytest.mark.parametrize(
    ("model", "checked"),
    [
        ("claude-opus-5-6", True),
        ("us.anthropic.claude-opus-5-6-v1:0", True),
        ("claude-sonnet-5-5@20260101", True),
        ("claude-opus-5-6[1m]", True),
        ("claude-sonnet-5-6-latest", True),
        ("claude-opus-5", False),
        ("claude-opus-5-60", False),
        ("claude-opus-5[1m]", False),
    ],
)
def test_models_that_check_history(model, checked):
    from agent_kit.providers.claude_models import checks_thinking_prefix

    assert checks_thinking_prefix(model) is checked


def test_context_management_passed_by_the_caller_is_kept_and_not_compacted_by_default():
    own = {"edits": [{"type": "clear_thinking_20251015"}]}
    config = AgentConfig(provider_options={"context_management": own})
    loop = Agent(AnthropicProvider(api_key="test"), config=config)._make_loop()
    assert loop._request_options.compaction is None  # the caller's edits are sent as given

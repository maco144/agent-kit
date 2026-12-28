"""Tests for Agent and AgentLoop."""

from __future__ import annotations

from typing import Any

import pytest

from agent_kit import Agent, AgentConfig, tool
from agent_kit.exceptions import MaxTurnsExceededError
from agent_kit.types import CircuitBreakerConfig, RetryPolicyConfig


@pytest.mark.asyncio
async def test_agent_basic_run(mock_provider):
    agent = Agent(mock_provider)
    result = await agent.run("Hello, world!")

    assert result.output == "Mock response."
    assert result.total_tokens == 15
    assert result.total_cost_usd == pytest.approx(0.0001)
    assert len(result.turns) == 1


@pytest.mark.asyncio
async def test_agent_audit_chain(mock_provider):
    agent = Agent(mock_provider, config=AgentConfig(audit_enabled=True))
    result = await agent.run("Test audit")

    assert result.audit_root_hash is not None
    assert agent.audit is not None
    assert len(agent.audit) >= 2  # agent_start + llm_complete + agent_complete
    assert agent.audit.verify()


@pytest.mark.asyncio
async def test_agent_no_audit(mock_provider):
    agent = Agent(mock_provider, config=AgentConfig(audit_enabled=False))
    result = await agent.run("No audit")
    assert result.audit_root_hash is None


@pytest.mark.asyncio
async def test_agent_with_tool(mock_provider_factory):
    call_log = []

    @tool(description="A test tool")
    def greet(name: str) -> str:
        call_log.append(name)
        return f"Hello, {name}!"

    from agent_kit.types import ToolCall
    from agent_kit.types import Turn, Message, CostSummary
    from agent_kit.providers.base import ProviderConfig

    class ToolCallingProvider:
        """Provider that requests a tool call on first turn, then returns final answer."""
        config = ProviderConfig(default_model="mock")
        _step = 0

        def name(self): return "mock"

        async def complete(self, messages, model=None, tools=None, system=None, max_tokens=4096, **kw):
            self._step += 1
            if self._step == 1:
                # First call: request the tool
                return Turn(
                    messages_in=messages,
                    message_out=Message(role="assistant", content=""),
                    tool_calls=[ToolCall(tool_name="greet", arguments={"name": "World"}, call_id="tc1")],
                    cost=CostSummary(total_tokens=10, cost_usd=0.0),
                )
            else:
                # Second call: final answer after seeing tool result
                return Turn(
                    messages_in=messages,
                    message_out=Message(role="assistant", content="Done!"),
                    cost=CostSummary(total_tokens=5, cost_usd=0.0),
                )

        async def stream(self, *a, **kw):
            yield "Done!"

    provider = ToolCallingProvider()
    agent = Agent(provider, tools=[greet])
    result = await agent.run("Greet the world")

    assert result.output == "Done!"
    assert call_log == ["World"]


@pytest.mark.asyncio
async def test_agent_max_turns_exceeded(mock_provider_factory):
    """Agent should raise MaxTurnsExceededError if it keeps calling tools forever."""
    from agent_kit.types import ToolCall, Turn, Message, CostSummary
    from agent_kit.providers.base import ProviderConfig

    class InfiniteToolProvider:
        config = ProviderConfig(default_model="mock")
        def name(self): return "mock"
        async def complete(self, messages, **kw):
            return Turn(
                messages_in=messages,
                message_out=Message(role="assistant", content=""),
                tool_calls=[ToolCall(tool_name="loop_tool", arguments={}, call_id="x")],
                cost=CostSummary(total_tokens=1),
            )
        async def stream(self, *a, **kw): yield ""

    @tool(description="loops forever")
    def loop_tool() -> str:
        return "looping"

    agent = Agent(
        InfiniteToolProvider(),
        tools=[loop_tool],
        config=AgentConfig(max_turns=3),
    )
    with pytest.raises(MaxTurnsExceededError):
        await agent.run("loop")


@pytest.mark.asyncio
async def test_circuit_breaker_state_change_logged_to_audit():
    """CB state transitions (CLOSED→OPEN) must appear in the audit chain."""
    from agent_kit.providers.base import ProviderConfig

    class FailingProvider:
        config = ProviderConfig(default_model="mock")
        def name(self): return "failing"
        async def complete(self, messages, **kw):
            raise RuntimeError("provider down")
        async def stream(self, *a, **kw):
            yield ""

    agent = Agent(
        FailingProvider(),
        config=AgentConfig(
            audit_enabled=True,
            circuit_breaker=CircuitBreakerConfig(
                failure_threshold=1,
                recovery_timeout_s=999,
            ),
            retry_policy=RetryPolicyConfig(max_attempts=1),
        ),
    )

    with pytest.raises(Exception):
        await agent.run("trigger failure")

    assert agent.audit is not None
    event_types = [e.event_type for e in agent.audit.events()]
    assert "circuit_breaker_state_change" in event_types

    cb_event = next(e for e in agent.audit.events() if e.event_type == "circuit_breaker_state_change")
    assert cb_event.actor == "failing"
    # Chain remains intact after the CB event
    assert agent.audit.verify()


@pytest.mark.asyncio
async def test_agent_memory_persists_across_runs(mock_provider_factory):
    provider = mock_provider_factory(["First.", "Second."])
    from agent_kit.memory.in_memory import InMemoryStore
    shared_mem = InMemoryStore()

    agent1 = Agent(provider, memory=shared_mem)
    await agent1.run("Turn 1")

    agent2 = Agent(provider, memory=shared_mem)
    await agent2.run("Turn 2")

    # Memory should have both turns
    history = shared_mem.history()
    contents = [m.content for m in history]
    assert "Turn 1" in contents
    assert "Turn 2" in contents


async def test_tool_calls_in_one_turn_run_concurrently():
    import asyncio

    from agent_kit.providers.base import ProviderConfig
    from agent_kit.types import CostSummary, Message, ToolCall, Turn

    both_started = asyncio.Event()
    started: list[str] = []

    @tool(description="waits for its sibling")
    async def wait_for_sibling(name: str) -> str:
        started.append(name)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        return name

    class TwoCallProvider:
        config = ProviderConfig(default_model="mock")
        step = 0

        def name(self) -> str:
            return "mock"

        async def complete(self, messages, **kw):
            self.step += 1
            if self.step == 1:
                calls = [
                    ToolCall(tool_name="wait_for_sibling", arguments={"name": n}, call_id=n)
                    for n in ("a", "b")
                ]
                return Turn(
                    message_out=Message(role="assistant", content="", tool_calls=calls),
                    tool_calls=calls,
                    cost=CostSummary(),
                )
            return Turn(message_out=Message(role="assistant", content="done"), cost=CostSummary())

        async def stream(self, *a, **kw):
            yield ""

    result = await Agent(TwoCallProvider(), tools=[wait_for_sibling]).run("go")

    assert result.output == "done"
    assert [r.output for r in result.turns[0].tool_results] == ["a", "b"]
    assert all(r.error is None for r in result.turns[0].tool_results)


async def test_sync_tools_run_off_the_event_loop():
    import asyncio
    import threading

    loop_thread = threading.get_ident()
    seen: list[int] = []

    @tool(description="records its thread")
    def which_thread() -> str:
        seen.append(threading.get_ident())
        return "ok"

    result = await which_thread(call_id="t")
    await asyncio.sleep(0)

    assert result.output == "ok"
    assert seen and seen[0] != loop_thread


async def test_stream_executes_tools_and_records_result():
    from agent_kit.providers.base import ProviderConfig
    from agent_kit.types import CostSummary, Message, ToolCall, Turn

    calls_made: list[str] = []

    @tool(description="records a call")
    def lookup(key: str) -> str:
        calls_made.append(key)
        return f"value-{key}"

    class StreamingToolProvider:
        config = ProviderConfig(default_model="mock")
        step = 0

        def name(self) -> str:
            return "mock"

        async def complete(self, messages, **kw):
            raise AssertionError("stream() must not fall back to complete()")

        async def stream(self, messages, model=None, tools=None, system=None, max_tokens=4096, **kw):
            self.step += 1
            if self.step == 1:
                assert tools, "tools must be offered while streaming"
                yield "Looking up. "
                call = ToolCall(tool_name="lookup", arguments={"key": "k1"}, call_id="c1")
                yield Turn(
                    message_out=Message(role="assistant", content="Looking up. ", tool_calls=[call]),
                    tool_calls=[call],
                    cost=CostSummary(total_tokens=3, cost_usd=0.001),
                )
            else:
                assert messages[-1].role == "tool" and messages[-1].content == '"value-k1"'
                yield "Found "
                yield "value-k1."
                yield Turn(
                    message_out=Message(role="assistant", content="Found value-k1."),
                    cost=CostSummary(total_tokens=2, cost_usd=0.001),
                )

    agent = Agent(StreamingToolProvider(), tools=[lookup])
    chunks = [c async for c in agent.stream("find k1")]

    assert "".join(chunks) == "Looking up. Found value-k1."
    assert calls_made == ["k1"]
    assert agent.last_result is not None
    assert agent.last_result.output == "Found value-k1."
    assert len(agent.last_result.turns) == 2
    assert agent.last_result.total_tokens == 5
    assert agent.audit is not None
    assert {e.event_type for e in agent.audit.events()} >= {"agent_start", "tool_call", "agent_complete"}
    assert agent.memory.history()[-1].content == "Found value-k1."


async def test_stream_accepts_text_only_providers(mock_provider_factory):
    agent = Agent(mock_provider_factory(["hello streaming world"]))
    chunks = [c async for c in agent.stream("hi")]
    assert "".join(chunks) == "hello streaming world "
    assert agent.last_result is not None
    assert agent.last_result.output == "hello streaming world "
    assert agent.memory.history()[-1].content == "hello streaming world "


async def test_run_sets_last_result(mock_provider):
    agent = Agent(mock_provider)
    result = await agent.run("hi")
    assert agent.last_result is result


async def test_result_totals_cover_only_this_run(mock_provider):
    agent = Agent(mock_provider)
    first = await agent.run("one")
    second = await agent.run("two")
    assert second.total_cost_usd == pytest.approx(first.total_cost_usd)
    assert second.total_tokens == first.total_tokens == 15
    assert second.run_id and second.run_id != first.run_id
    assert (second.status, second.pending_approvals) == ("completed", [])


async def test_long_run_id_rejected_when_reporting_to_cloud(mock_provider):
    from agent_kit.cloud.reporter import CloudReporter

    reporting = Agent(mock_provider, config=AgentConfig(cloud=CloudReporter(api_key="akt_test", project="p")))
    with pytest.raises(ValueError, match="at most 36 characters"):
        await reporting.run("hi", run_id="x" * 37)
    with pytest.raises(ValueError, match="at most 36 characters"):
        [c async for c in reporting.stream("hi", run_id="x" * 37)]
    assert (await reporting.run("hi", run_id="x" * 36)).run_id == "x" * 36
    assert (await Agent(mock_provider).run("hi", run_id="x" * 37)).run_id == "x" * 37


async def test_each_run_of_a_reused_agent_has_its_own_chain(cloud_capture, mock_provider_factory, monkeypatch):
    async def record(event: Any) -> None:
        cloud_capture.events.append(event)

    monkeypatch.setattr(cloud_capture.reporter, "_enqueue", record)
    agent = Agent(mock_provider_factory(["one", "two", "three"]), config=AgentConfig(cloud=cloud_capture.reporter))
    run_ids, roots = [], []
    for prompt in ("a", "b"):
        result = await agent.run(prompt)
        run_ids.append(result.run_id)
        roots.append(result.audit_root_hash)
    async for _ in agent.stream("c"):
        pass
    assert agent.last_result is not None and agent.audit is not None
    run_ids.append(agent.last_result.run_id)
    roots.append(agent.last_result.audit_root_hash)

    event_ids: set[str] = set()
    for run_id, root in zip(run_ids, roots, strict=True):
        cloud_capture.assert_chain_intact(run_id)
        payload = cloud_capture.flush_payload(run_id)
        assert payload["final_root_hash"] == root
        assert cloud_capture.audit_types(run_id) == ["agent_start", "llm_complete", "agent_complete"]
        event_ids |= {e["event_id"] for e in payload["events"]}
    assert len(event_ids) == 9
    assert agent.audit.verify(expected_root=roots[-1])


async def test_a_failed_run_sends_its_audit_log(cloud_capture, mock_provider, monkeypatch):
    async def record(event: Any) -> None:
        cloud_capture.events.append(event)

    async def fail(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("upstream down")

    monkeypatch.setattr(cloud_capture.reporter, "_enqueue", record)
    monkeypatch.setattr(mock_provider, "complete", fail)
    config = AgentConfig(cloud=cloud_capture.reporter, retry_policy=RetryPolicyConfig(max_attempts=1))
    agent = Agent(mock_provider, config=config)
    with pytest.raises(RuntimeError):
        await agent.run("hi", run_id="r1")
    assert cloud_capture.types()[-2:] == ["run_error", "audit_flush"]
    cloud_capture.assert_chain_intact("r1")
    assert cloud_capture.audit_types("r1") == ["agent_start", "agent_error"]
    assert agent.audit is not None
    assert cloud_capture.flush_payload("r1")["final_root_hash"] == agent.audit.root_hash()


@pytest.mark.asyncio
async def test_circuit_breaker_opens_across_runs_at_default_settings():
    """Failures from separate runs add up, so the default threshold is reachable."""
    from agent_kit.exceptions import CircuitOpenError
    from agent_kit.providers.base import ProviderConfig

    class FailingProvider:
        config = ProviderConfig(default_model="mock")
        calls = 0
        def name(self): return "failing"
        async def complete(self, messages, **kw):
            FailingProvider.calls += 1
            raise RuntimeError("provider down")
        async def stream(self, *a, **kw):
            yield ""

    threshold = CircuitBreakerConfig().failure_threshold
    config = AgentConfig(retry_policy=RetryPolicyConfig(max_attempts=1))
    for _ in range(threshold):
        with pytest.raises(RuntimeError):
            await Agent(FailingProvider(), config=config).run("try")
    assert FailingProvider.calls == threshold

    with pytest.raises(CircuitOpenError):
        await Agent(FailingProvider(), config=config).run("try again")
    assert FailingProvider.calls == threshold  # failed fast, provider not called

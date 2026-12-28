"""Cost ceilings hold while model calls run in parallel: at most one call past the cap."""

from __future__ import annotations

import asyncio
import gzip
import json
import threading
import time
from types import SimpleNamespace as NS
from typing import Any

import httpx
import pytest

from agent_kit import SUSPEND, Agent, AgentConfig, Compaction, tool
from agent_kit.agent.delegation import child_run_id
from agent_kit.cloud.budgets import BudgetGuard
from agent_kit.cloud.models import CloudEvent
from agent_kit.cloud.reporter import CloudReporter
from agent_kit.durable import SQLiteRunStore
from agent_kit.exceptions import (
    BudgetExceededError,
    MaxTurnsExceededError,
    OutputValidationError,
    ResponseTruncatedError,
    UnpricedModelError,
)
from agent_kit.hooks import Hooks, require_approval
from agent_kit.memory.budget import max_prompt_tokens
from agent_kit.providers.anthropic import AnthropicProvider
from agent_kit.providers.base import ProviderConfig
from agent_kit.spend import SpendLimit, admit
from agent_kit.types import BackoffConfig, CostSummary, Message, RetryPolicyConfig, ToolCall, Turn

CALL = 0.30
NO_RETRY = RetryPolicyConfig(max_attempts=1)


@tool(description="does nothing", idempotent=True)
async def noop() -> str:
    return "ok"


class Meter:
    """Real spend and concurrency across every provider in a test."""

    def __init__(self) -> None:
        self.spent = 0.0
        self.running = self.peak = 0


class Looping:
    """Every call costs CALL and asks for another tool call, so only a ceiling ends the run."""

    config = ProviderConfig(default_model="mock")

    def __init__(self, meter: Meter, tool_name: str = "noop", fan_out: int = 1) -> None:
        self.meter, self.tool_name, self.fan_out, self.calls = meter, tool_name, fan_out, 0

    def name(self) -> str:
        return "mock"

    async def complete(self, messages: list[Message], **kw: Any) -> Turn:
        self.calls += 1
        n = self.calls
        self.meter.running += 1
        self.meter.peak = max(self.meter.peak, self.meter.running)
        await asyncio.sleep(0.002)
        self.meter.running -= 1
        self.meter.spent += CALL
        args = {} if self.tool_name == "noop" else {"task": "go"}
        tcs = [ToolCall(tool_name=self.tool_name, arguments=args, call_id=f"c{n}-{i}") for i in range(self.fan_out)]
        return Turn(message_out=Message(role="assistant", content="", tool_calls=tcs), tool_calls=tcs,
                    cost=CostSummary(total_tokens=10, cost_usd=CALL, model="mock"))

    async def stream(self, messages: list[Message], **kw: Any) -> Any:
        yield "thinking"
        yield await self.complete(messages, **kw)


class Bounded(Looping):
    """The same, declaring what a call can cost at most."""

    def max_call_cost(self, model: str | None, prompt_tokens: int, max_tokens: int) -> float:
        return CALL * 2


async def settle() -> None:
    """Let sibling children the failed gather left behind finish."""
    await asyncio.sleep(0.05)


@pytest.mark.parametrize("provider_type", [Looping, Bounded])
@pytest.mark.parametrize("cap", [1.0, 5.0])
async def test_parallel_children_pass_the_cap_by_at_most_one_call(provider_type, cap):
    meter = Meter()
    worker = Agent(provider_type(meter), tools=[noop], config=AgentConfig(max_turns=100)).as_tool("worker", "Work.")
    lead = Agent(provider_type(meter, "worker", fan_out=8), tools=[worker], config=AgentConfig(max_run_cost_usd=cap))

    with pytest.raises(BudgetExceededError) as info:
        await lead.run("go")
    await settle()

    assert (info.value.scope, info.value.limit_usd) == ("run", cap)
    assert info.value.spent_usd == pytest.approx(meter.spent)
    assert cap <= meter.spent < cap + CALL
    if provider_type is Looping:
        assert meter.peak == 1  # nothing says what a call can cost: one at a time
    elif cap == 5.0:
        assert meter.peak > 1  # room for several: still parallel


async def test_parallel_grandchildren_share_the_top_cap():
    meter = Meter()
    leaf = Agent(Bounded(meter), tools=[noop], config=AgentConfig(max_turns=100)).as_tool("leaf", "Work.")
    middle = Agent(Bounded(meter, "leaf", fan_out=3), tools=[leaf]).as_tool("middle", "Split.")
    lead = Agent(Bounded(meter, "middle", fan_out=3), tools=[middle], config=AgentConfig(max_run_cost_usd=6.0))

    with pytest.raises(BudgetExceededError) as info:
        await lead.run("go")
    await settle()

    assert info.value.limit_usd == 6.0
    assert 6.0 <= meter.spent < 6.0 + CALL


@pytest.mark.parametrize("cap", [5.0, None])
async def test_an_unpriced_child_stops_a_capped_run(cap):
    class Unpriced(Looping):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            return Turn(message_out=Message(role="assistant", content="hi"), cost=CostSummary(model="new", priced=False))

    worker = Agent(Unpriced(Meter())).as_tool("worker", "Work.")
    meter = Meter()
    lead = Agent(Looping(meter, "worker"), tools=[worker], config=AgentConfig(max_run_cost_usd=cap, max_turns=3))
    with pytest.raises(UnpricedModelError if cap else MaxTurnsExceededError):
        await lead.run("go")
    assert meter.spent == pytest.approx(CALL if cap else CALL * 3)


async def test_a_childs_own_cap_stops_only_that_child():
    meter = Meter()
    worker = Agent(Bounded(meter), tools=[noop], config=AgentConfig(max_run_cost_usd=0.5, max_turns=100))

    class Once(Bounded):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            turn = await super().complete(messages, **kw)
            return turn if self.calls == 1 else Turn(message_out=Message(role="assistant", content="done"), cost=turn.cost)

    lead = Agent(Once(meter, "worker", fan_out=2), tools=[worker.as_tool("worker", "Work.")],
                 config=AgentConfig(max_run_cost_usd=50.0))
    result = await lead.run("go")

    assert result.output == "done"
    assert result.total_cost_usd == pytest.approx(meter.spent) == pytest.approx(CALL * 6)  # 2 lead + 2 per child


# --- Fleet budgets ----------------------------------------------------------------------------------


class Cloud:
    """A budget server whose spend is exactly the turn costs it has received."""

    def __init__(self, limit: float, ids: tuple[str, ...] = ("b1",)) -> None:
        self.limit, self.ids = limit, ids
        self.received = 0.0
        self.events: list[dict[str, Any]] = []
        self.status_calls = 0
        self.reporter = CloudReporter(api_key="akt_test", project="prod", agent_name="support",
                                      base_url="https://cloud.test", flush_interval_s=3600)
        self.reporter._http = self.client()

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            for line in gzip.decompress(request.content).splitlines():
                event = json.loads(line)
                self.events.append(event)
                self.received += event["payload"].get("cost_usd", 0.0) if event["event_type"] == "turn_complete" else 0
            return httpx.Response(202, json={"accepted": 1})
        self.status_calls += 1
        return httpx.Response(200, json={"budgets": [
            {"id": i, "name": i, "limit_usd": self.limit, "spent_usd": self.received, "tripped": False} for i in self.ids
        ]})

    def guard(self, refresh_interval_s: float = 3600) -> BudgetGuard:
        self.reporter._budget_guard = BudgetGuard(self.reporter, refresh_interval_s, http_client=self.client())
        return self.reporter._budget_guard


@pytest.mark.parametrize("provider_type", [Looping, Bounded])
@pytest.mark.parametrize("refresh", [0, 3600])
async def test_parallel_runs_pass_a_fleet_budget_by_at_most_one_call(provider_type, refresh):
    meter, cloud = Meter(), Cloud(limit=4.0)
    cloud.guard(refresh)

    def run() -> Any:
        agent = Agent(provider_type(meter), tools=[noop],
                      config=AgentConfig(cloud=cloud.reporter, enforce_budgets=True, max_turns=100))
        return agent.run("go")

    outcomes = await asyncio.gather(*(run() for _ in range(8)), return_exceptions=True)

    assert all(isinstance(o, BudgetExceededError) and o.scope == "budget" for o in outcomes)
    assert 4.0 <= meter.spent < 4.0 + CALL
    await cloud.reporter.close()
    assert cloud.received == pytest.approx(meter.spent)


async def test_agents_with_different_names_share_one_budget():
    cloud = Cloud(limit=1.0)
    guard = cloud.guard()
    await guard.check("a", "prod")
    await guard.check("b", "prod")
    guard.record_spend("a", "prod", 1.0)
    with pytest.raises(BudgetExceededError):
        await guard.check("b", "prod")


async def test_a_refresh_keeps_spend_the_server_has_not_received():
    meter, cloud = Meter(), Cloud(limit=1.0)
    guard = cloud.guard(refresh_interval_s=0)
    agent = Agent(Looping(meter), tools=[noop], config=AgentConfig(cloud=cloud.reporter, enforce_budgets=True))

    with pytest.raises(BudgetExceededError):
        await agent.run("go")  # nothing shipped yet: every refresh answers $0.00
    assert meter.spent == pytest.approx(CALL * 4)

    await cloud.reporter.flush()
    (limit,) = await guard.limits("support", "prod")
    assert limit.spent_usd == pytest.approx(CALL * 4)  # received now, and not counted twice
    await cloud.reporter.close()


async def test_a_turn_is_reported_before_its_tools_run():
    cloud = Cloud(limit=100.0)
    turns_seen: list[int] = []

    @tool(description="look at the queue")
    async def peek() -> str:
        await cloud.reporter.flush()
        turns_seen.append(sum(e["event_type"] == "turn_complete" for e in cloud.events))
        raise asyncio.CancelledError  # the run dies in the tool

    agent = Agent(Looping(Meter(), "peek"), tools=[peek], config=AgentConfig(cloud=cloud.reporter))
    agent._provider.complete = _without_args(agent._provider.complete)  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await agent.run("go")
    await cloud.reporter.close()

    assert turns_seen == [1]
    assert sum(e["event_type"] == "turn_complete" for e in cloud.events) == 1


def _without_args(complete: Any) -> Any:
    async def wrapped(messages: list[Message], **kw: Any) -> Turn:
        turn = await complete(messages, **kw)
        for tc in turn.tool_calls:
            tc.arguments = {}
        return turn

    return wrapped


# --- Holds are always given back --------------------------------------------------------------------


async def test_a_failed_call_gives_its_hold_back():
    class Flaky(Looping):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            if self.calls == 0:
                self.calls += 1
                raise RuntimeError("upstream")
            return await super().complete(messages, **kw)

    cloud = Cloud(limit=1.0)
    cloud.guard()
    agent = Agent(Flaky(Meter()), tools=[noop], config=AgentConfig(
        cloud=cloud.reporter, enforce_budgets=True, retry_policy=NO_RETRY, llm_timeout_s=1.0))
    with pytest.raises(RuntimeError):
        await agent.run("go")
    with pytest.raises(BudgetExceededError, match="exhausted"):
        await agent.run("go")
    await cloud.reporter.close()


async def test_an_open_stream_blocks_others_and_frees_on_close():
    cloud = Cloud(limit=1.0)
    guard = cloud.guard()
    config = AgentConfig(cloud=cloud.reporter, enforce_budgets=True, llm_timeout_s=0.05, retry_policy=NO_RETRY)
    stream = Agent(Looping(Meter()), tools=[noop], config=config).stream("go")
    assert await anext(stream) == "thinking"

    # The same task can't finish the stream while it waits: refused at once
    with pytest.raises(BudgetExceededError, match="a stream this task has not finished") as info:
        await Agent(Looping(Meter()), tools=[noop], config=config).run("go")
    assert info.value.spent_usd == 0.0
    # Another task gives the stream's reader the time a call can take
    with pytest.raises(BudgetExceededError, match="none finished within 0.05s"):
        await asyncio.create_task(Agent(Looping(Meter()), tools=[noop], config=config).run("go"))

    await stream.aclose()  # type: ignore[attr-defined]
    await settle()  # the event loop closes the generators underneath
    (limit,) = await guard.limits("support", "prod")
    assert limit.in_flight == []
    await cloud.reporter.close()


async def test_waiting_calls_outlast_the_running_calls_retries():
    class Stalls(Looping):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            if self.calls < 2:
                self.calls += 1
                await asyncio.sleep(10)
            return Turn(message_out=Message(role="assistant", content="done"), cost=CostSummary(cost_usd=CALL))

    cloud = Cloud(limit=100.0)
    cloud.guard()
    retry = RetryPolicyConfig(max_attempts=3, backoff=BackoffConfig(initial_delay_s=0.01, jitter=False))

    def run(provider: Any, **config: Any) -> Any:
        return Agent(provider, config=AgentConfig(cloud=cloud.reporter, enforce_budgets=True, **config)).run("go")

    slow = asyncio.create_task(run(Stalls(Meter()), llm_timeout_s=0.1, retry_policy=retry))
    await asyncio.sleep(0.01)
    ready = Stalls(Meter())
    ready.calls = 2
    quick = await run(ready, llm_timeout_s=0.02, retry_policy=NO_RETRY)
    assert (quick.output, (await slow).output) == ("done", "done")
    await cloud.reporter.close()


def test_a_ceiling_holds_across_threads():
    limit, lock, spent = SpendLimit(3.0), threading.Lock(), [0.0]
    errors: list[BaseException] = []

    async def limits() -> list[SpendLimit]:
        return [limit]

    async def spend() -> None:
        while True:
            call = await admit(limits, None, 5.0)
            await asyncio.sleep(0.001)
            with lock:
                spent[0] += CALL
            call.settle(CALL)

    def worker() -> None:
        try:
            asyncio.run(spend())
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert [type(e) for e in errors] == [BudgetExceededError] * 6
    assert 3.0 <= spent[0] + 1e-9 < 3.0 + CALL + 1e-9
    assert time.monotonic() - started < 4  # woken by the other thread, not by the timeout


# --- Cut-off calls ----------------------------------------------------------------------------------


def cut_off_response() -> Any:
    return NS(content=[NS(type="text", text="The answer is")], stop_reason="max_tokens",
              usage=NS(input_tokens=1000, output_tokens=4096, cache_read_input_tokens=0, cache_creation_input_tokens=0))


CUT_OFF_COST = (1000 * 5 + 4096 * 25) / 1e6  # claude-opus-5


class CutStream:
    def __init__(self) -> None:
        self.text_stream = self._text()

    async def _text(self) -> Any:
        yield "The answer is"

    async def __aenter__(self) -> CutStream:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def get_final_message(self) -> Any:
        return cut_off_response()


def cut_off_provider() -> AnthropicProvider:
    async def create(**kw: Any) -> Any:
        return cut_off_response()

    provider = AnthropicProvider(api_key="test", default_model="claude-opus-5")
    provider._client = NS(messages=NS(create=create, stream=lambda **kw: CutStream()))  # type: ignore[assignment]
    return provider


@pytest.mark.parametrize("mode", ["run", "stream"])
async def test_a_cut_off_call_reaches_the_run_the_store_and_the_fleet_budget(mode, tmp_path):
    cloud, store = Cloud(limit=100.0), SQLiteRunStore(tmp_path / "runs.db")
    guard = cloud.guard()
    agent = Agent(cut_off_provider(), config=AgentConfig(cloud=cloud.reporter, enforce_budgets=True, run_store=store))

    with pytest.raises(ResponseTruncatedError) as info:
        if mode == "run":
            await agent.run("question", run_id="r1")
        else:
            async for _ in agent.stream("question", run_id="r1"):
                pass

    assert info.value.cost is not None and info.value.cost.cost_usd == pytest.approx(CUT_OFF_COST)
    (limit,) = await guard.limits("support", "prod")
    assert limit.spent_usd == pytest.approx(CUT_OFF_COST)
    assert agent.tracer._total_cost_usd == pytest.approx(CUT_OFF_COST)
    stored = await store.load("r1")
    assert stored is not None and stored.status == "failed"
    assert stored.run_cost_usd == pytest.approx(CUT_OFF_COST)
    await cloud.reporter.close()
    assert cloud.received == pytest.approx(CUT_OFF_COST)
    # after the turn, so the server's snapshot has the cost
    assert [e["event_type"] for e in cloud.events[-2:]] == ["run_error", "audit_flush"]


async def test_a_cut_off_call_is_never_retried():
    policy = RetryPolicyConfig(max_attempts=3, retryable_on=["Exception"])
    agent = Agent(cut_off_provider(), config=AgentConfig(retry_policy=policy))
    calls = []
    complete = agent._provider.complete
    agent._provider.complete = lambda *a, **kw: calls.append(1) or complete(*a, **kw)  # type: ignore
    with pytest.raises(ResponseTruncatedError):
        await agent.run("question")
    assert len(calls) == 1


async def test_a_failed_runs_checkpoint_counts_rejected_answers(tmp_path):
    class Wrong(Looping):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            return Turn(message_out=Message(role="assistant", content="not a number"), cost=CostSummary(cost_usd=CALL))

    store = SQLiteRunStore(tmp_path / "runs.db")
    agent = Agent(Wrong(Meter()), config=AgentConfig(run_store=store, output_retries=1))
    with pytest.raises(OutputValidationError):
        await agent.run("how many?", output_type=int, run_id="r1")
    stored = await store.load("r1")
    assert stored is not None and stored.run_cost_usd == pytest.approx(CALL * 2)


async def test_cut_off_children_count_toward_the_parent_cap():
    meter = Meter()
    worker = Agent(cut_off_provider(), config=AgentConfig(retry_policy=NO_RETRY)).as_tool("worker", "Work.")
    lead = Agent(Looping(meter, "worker", fan_out=8), tools=[worker], config=AgentConfig(max_run_cost_usd=1.0))
    with pytest.raises(BudgetExceededError) as info:
        await lead.run("go")
    await settle()
    assert info.value.spent_usd == pytest.approx(CALL + 7 * CUT_OFF_COST)  # 0.30 + 7 x 0.1074 crosses 1.00


async def test_a_cut_off_openai_call_carries_its_cost():
    pytest.importorskip("openai")
    from agent_kit.providers.openai import OpenAIProvider

    choice = NS(message=NS(content="The", tool_calls=None), finish_reason="length",
                delta=NS(content="The", tool_calls=None))
    usage = NS(prompt_tokens=1000, completion_tokens=100, prompt_tokens_details=None)

    async def create(stream: bool = False, **kw: Any) -> Any:
        if not stream:
            return NS(choices=[choice], usage=usage)

        class Chunks:
            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *exc: Any) -> None:
                return None

            async def __aiter__(self) -> Any:
                yield NS(choices=[choice], usage=None)
                yield NS(choices=[], usage=usage)

        return Chunks()

    provider = OpenAIProvider(api_key="test", default_model="gpt-4.1")
    provider._client = NS(chat=NS(completions=NS(create=create)))  # type: ignore[assignment]
    message = [Message(role="user", content="q")]
    with pytest.raises(ResponseTruncatedError) as completed:
        await provider.complete(message)
    with pytest.raises(ResponseTruncatedError) as streamed:
        [c async for c in provider.stream(message)]
    for info in (completed, streamed):
        assert info.value.cost is not None
        assert info.value.cost.cost_usd == pytest.approx((1000 * 2 + 100 * 8) / 1e6)


# --- Resumed runs -----------------------------------------------------------------------------------


async def test_a_resumed_run_counts_what_interrupted_children_spent(tmp_path):
    """The children's checkpoints hold spend the parent never collected; it counts before anyone calls a model."""
    store = SQLiteRunStore(tmp_path / "runs.db")
    meter = Meter()

    @tool(description="dies the first time", idempotent=True)
    async def fragile() -> str:
        if meter.spent < CALL * 3.5:  # until the lead and both children have made a call
            await asyncio.sleep(0.02)
            raise asyncio.CancelledError
        return "ok"

    def lead(cap: float) -> Agent:
        child_provider = Bounded(meter, "fragile")
        child_provider.complete = _without_args(child_provider.complete)  # type: ignore[method-assign]
        worker = Agent(child_provider, tools=[fragile], config=AgentConfig(max_turns=100)).as_tool("worker", "Work.")
        return Agent(Bounded(meter, "worker", fan_out=2), tools=[worker],
                     config=AgentConfig(max_run_cost_usd=cap, run_store=store))

    with pytest.raises(asyncio.CancelledError):
        await lead(10.0).run("go", run_id="lead-1")
    await settle()
    stored = await store.load("lead-1")
    child = await store.load(child_run_id("lead-1", "c1-0"))
    assert stored is not None and stored.run_cost_usd == pytest.approx(CALL)
    assert child is not None and child.run_cost_usd == pytest.approx(CALL)
    assert meter.spent == pytest.approx(CALL * 3)

    meter.spent += 10  # let `fragile` succeed
    for _ in range(2):  # a failed resume keeps the count for the next one
        with pytest.raises(BudgetExceededError) as info:
            await lead(CALL * 3).resume("lead-1")
        assert info.value.spent_usd == pytest.approx(CALL * 3)
    assert meter.spent == pytest.approx(10 + CALL * 3)  # the cap was already reached: no further call


@pytest.mark.parametrize("from_old_version", [False, True])
async def test_a_suspended_turn_is_reported_once(from_old_version, tmp_path):
    cloud, store = Cloud(limit=100.0), SQLiteRunStore(tmp_path / "runs.db")

    def agent() -> Agent:
        return Agent(Looping(Meter()), tools=[noop], config=AgentConfig(
            cloud=cloud.reporter, run_store=store, approver=SUSPEND, max_turns=1,
            hooks=Hooks(before_tool=[require_approval("noop")])))

    first = await agent().run("go", run_id="r1")
    await cloud.reporter.flush()
    if from_old_version:  # 0.5.1 reported a turn after its tools, so not yet
        cloud.events.clear()
        stored = await store.load("r1")
        assert stored is not None and stored.pending is not None
        stored.pending.reported = False
        await store.save(stored, stored.version)
    with pytest.raises(MaxTurnsExceededError):
        await agent().resume("r1", approvals={a.call_id: True for a in first.pending_approvals})
    await cloud.reporter.close()
    assert sum(e["event_type"] == "turn_complete" for e in cloud.events) == 1


async def test_suspended_children_are_not_counted_twice_on_resume(tmp_path):
    store = SQLiteRunStore(tmp_path / "runs.db")
    meter = Meter()

    class Finishing(Bounded):
        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            turn = await super().complete(messages, **kw)
            if messages[-1].role != "tool":
                return turn
            return Turn(message_out=Message(role="assistant", content="done"), cost=turn.cost)

    def lead() -> Agent:
        worker = Agent(Finishing(meter), tools=[noop], config=AgentConfig(
            hooks=Hooks(before_tool=[require_approval("noop")]))).as_tool("worker", "Work.")
        return Agent(Finishing(meter, "worker"), tools=[worker],
                     config=AgentConfig(max_run_cost_usd=10.0, run_store=store, approver=SUSPEND))

    first = await lead().run("go", run_id="lead-1")
    assert first.status == "suspended"
    done = await lead().resume("lead-1", approvals={a.call_id: True for a in first.pending_approvals})

    assert done.output == "done" and done.total_cost_usd == pytest.approx(meter.spent) == pytest.approx(CALL * 4)
    stored = await store.load("lead-1")
    assert stored is not None and stored.run_cost_usd == pytest.approx(CALL * 4)


# --- The bound --------------------------------------------------------------------------------------


def test_prompt_bound_covers_every_byte_sent():
    text = "日本語🙂" * 50
    call = ToolCall(tool_name="search", arguments={"q": text}, call_id="c1")
    messages = [Message(role="user", content=text), Message(role="assistant", content="", tool_calls=[call])]
    assert max_prompt_tokens(text, [noop.schema], messages) > 4 * len(text.encode())


def test_anthropic_call_bound_is_the_dearest_case():
    provider = AnthropicProvider(api_key="test")
    assert provider.max_call_cost(None, 1_000_000, 100_000) == pytest.approx(4.00 * 1.25 + 2.00)  # claude-opus-5-6
    assert provider.max_call_cost("claude-future-9", 1, 1) is None


def test_passthrough_options_make_the_bound_unknown():
    config = AgentConfig(max_run_cost_usd=1.0, provider_options={"max_tokens": 64000})
    loop = Agent(AnthropicProvider(api_key="test"), config=config)._make_loop()
    assert loop._max_call_cost("", [], [], None) is None


@pytest.mark.parametrize("compaction", [None, Compaction(trigger_tokens=60_000)])
def test_a_call_that_may_compact_is_bounded_by_two_calls(compaction):
    """Default compaction (Claude Opus 5.6) or an explicit one: the summary call is one more full prompt."""
    config = AgentConfig(max_run_cost_usd=100.0, compaction=compaction, context_budget_tokens=60_000)
    provider = AnthropicProvider(api_key="test")
    loop = Agent(provider, config=config)._make_loop()
    trigger = loop._request_options.compaction.trigger_tokens
    short = [Message(role="user", content="hi")]
    long = [Message(role="user", content="x" * trigger)]

    assert loop._max_call_cost("", [], short, None) == provider.max_call_cost(None, max_prompt_tokens("", [], short), 4096)
    assert loop._max_tokens("", [], long, None) == 16_000  # it also caps the summary
    summary = Message(role="assistant", content="", native_provider="anthropic",
                      native_content=[{"type": "compaction", "content": "Summary."}])
    after = [*long, summary, Message(role="user", content="next")]
    assert loop._max_tokens("", [], after, None) == 4096  # the server reads only from the summary on
    loop._turn_max_tokens = 16_000
    bound = provider.max_call_cost(None, max_prompt_tokens("", [], long), 16_000)
    assert loop._max_call_cost("", [], long, None) == pytest.approx(2 * bound)


def test_reported_tokens_bound_what_the_last_call_read():
    """60K bytes that the provider counted as 40K tokens do not reach a 60K trigger; a cut or a summary does."""
    config = AgentConfig(max_run_cost_usd=100.0, context_budget_tokens=60_000)
    provider = AnthropicProvider(api_key="test")
    loop = Agent(provider, config=config)._make_loop()
    sent = [Message(role="user", content="x" * 30_000), Message(role="assistant", content="y" * 30_000)]
    loop._last_prompt_tokens, loop._last_read_bound = 40_000, max_prompt_tokens("", [], sent)
    loop._last_read = ("", [], None, sent)
    added = [*sent, Message(role="user", content="z" * 1_000)]
    assert max_prompt_tokens("", [], added) >= 60_000

    assert loop._max_tokens("", [], added, None) == 4096
    assert loop._max_call_cost("", [], added, None) == provider.max_call_cost(None, max_prompt_tokens("", [], added), 4096)
    cut = [Message(role="user", content="w" * 61_000), *added[1:]]
    assert loop._max_tokens("", [], cut, None) == 16_000  # what came before changed: only bytes bound it
    summary = Message(role="assistant", content="", native_provider="anthropic",
                      native_content=[{"type": "compaction", "content": "s" * 61_000}])
    assert loop._max_tokens("", [], [*added, summary], None) == 16_000
    assert loop._max_tokens("", [], [*added, Message(role="user", content="z" * 20_000)], None) == 16_000
    assert loop._max_tokens("other instructions", [], added, None) == 16_000


async def test_a_run_bounds_the_next_call_by_the_tokens_reported():
    """The first call reads 61K bytes, reported as 40K tokens: the second keeps the default output limit."""

    class Counting(Looping):
        def __init__(self) -> None:
            super().__init__(Meter())
            self.limits: list[int] = []

        async def complete(self, messages: list[Message], **kw: Any) -> Turn:
            self.limits.append(kw["max_tokens"])
            if len(self.limits) == 2:
                return Turn(message_out=Message(role="assistant", content="done"), cost=CostSummary(model="mock"))
            turn = await super().complete(messages, **kw)
            return turn.model_copy(update={"cost": CostSummary(input_tokens=40_000, model="mock")})

    provider = Counting()
    agent = Agent(provider, tools=[noop], config=AgentConfig(compaction=Compaction(trigger_tokens=60_000)))
    await agent.run("x" * 61_000)
    assert provider.limits == [16_000, 4096]


def test_a_call_that_may_compact_is_priced_at_the_tier_of_both_calls():
    """claude-haiku-5-5 bills above 100K input at higher rates; the summary and the answer add up."""
    config = AgentConfig(max_run_cost_usd=100.0, context_budget_tokens=60_000, model="claude-haiku-5-5")
    provider = AnthropicProvider(api_key="test")
    loop = Agent(provider, config=config)._make_loop()
    long = [Message(role="user", content="x" * 60_000)]
    prompt = max_prompt_tokens("", [], long)
    assert prompt < 100_000 < 2 * prompt
    assert loop._max_call_cost("", [], long, None) == pytest.approx(
        provider.max_call_cost("claude-haiku-5-5", 2 * prompt, 2 * loop._turn_max_tokens)
    )
    assert loop._max_call_cost("", [], long, None) > 2 * provider.max_call_cost("claude-haiku-5-5", prompt, loop._turn_max_tokens)


def test_events_queued_for_the_server_are_tracked():
    reporter = CloudReporter(api_key="akt_test", base_url="https://cloud.test", max_queue_size=1)
    kept, dropped = (CloudEvent(event_type="run_start", run_id="r", agent_name="a", project="p") for _ in range(2))
    reporter._put(kept)
    reporter._put(dropped)
    assert reporter.is_unshipped(kept.event_id) and not reporter.is_unshipped(dropped.event_id)
    reporter._take_batch()

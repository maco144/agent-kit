"""Run every file in examples/ end to end against a fake provider: no network, no keys.

Each example's AnthropicProvider is swapped for ExampleProvider, which calls every tool it is
offered once and then answers. Sockets are blocked, so a tool that reaches for the internet fails
as a tool error, the way it would offline. Cloud events are collected instead of sent.
A tool error fails the test unless the example's entry expects it.
A new example needs an entry in EXAMPLES, or its test fails.
"""

from __future__ import annotations

import importlib.util
import json
import re
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from agent_kit.cloud.reporter import CloudReporter
from agent_kit.providers.base import ProviderConfig
from agent_kit.types import CostSummary, Message, ToolCall, ToolSchema, Turn

EXAMPLES_DIR = Path(__file__).parent.parent / "examples"
MCP_FIXTURE = str(Path(__file__).parent / "fixtures" / "mcp_fixture_server.py")

QUOTE = {
    "customer": "Acme Corp",
    "items": [
        {"sku": "WIDGET", "quantity": 10, "unit_price_usd": 4.5},
        {"sku": "GADGET", "quantity": 2, "unit_price_usd": 12.0},
    ],
    "total_usd": 69.0,
}



@dataclass(frozen=True)
class Example:
    extra: str | None = None  # module of the optional dependency it needs
    answer: str = "The answer."  # the fake model's final answer
    # (tool, arguments) the fake model calls; None: every tool offered, with sample arguments
    calls: tuple[tuple[str, dict[str, Any]], ...] | None = None
    failing: frozenset[str] = frozenset()  # tools whose call is expected to come back an error
    printed: str | None = None  # text the output must contain; default: the answer
    two_step: bool = False  # run `start`, then `approve <call_id>`, as two invocations
    reports: bool = False  # ships a run to agent-kit Cloud


EXAMPLES: dict[str, Example] = {
    "hello_agent.py": Example(),
    "pipeline_example.py": Example(),
    # Tools that call public APIs fail: the test blocks the network
    "multi_tool_agent.py": Example(failing=frozenset({"get_crypto_price", "convert_currency"})),
    "research_dag.py": Example(),
    "safe_agent.py": Example(),
    "typed_output.py": Example(answer=json.dumps(QUOTE), printed="total $69.00"),
    "long_running_agent.py": Example(),
    # /offer hides instructions in tag characters and must be blocked; /newsletter is only flagged
    "scanned_tools.py": Example(
        calls=tuple(("fetch_page", {"path": p}) for p in ("/pricing", "/offer", "/newsletter")),
        failing=frozenset({"fetch_page"}),
        printed="fetch_page: blocked",
    ),
    # close_account stops the run by design; the prompt only asks for a lookup and a refund
    "approval_gate.py": Example(
        calls=(("lookup_order", {"order_id": "1042"}), ("refund_order", {"order_id": "1042"})),
    ),
    "cloud_monitored.py": Example(
        failing=frozenset({"get_weather", "top_hn_story", "country_facts"}), reports=True  # offline
    ),
    "delegation.py": Example(failing=frozenset({"close_account"}), two_step=True),  # denied by the lead
    "durable_approval.py": Example(two_step=True),
    # tests/fixtures' MCP server stands in for the filesystem one: a read-only tool and a destructive one
    "mcp_tools.py": Example(
        extra="mcp.server.mcpserver",
        calls=(("fs__echo", {"text": "hi"}), ("fs__delete_record", {"record_id": "r1"})),
    ),
    "claude_agent_sdk_monitored.py": Example(extra="claude_agent_sdk", reports=True),
    "openai_agents_monitored.py": Example(extra="agents", reports=True),
}

SAMPLE_VALUES: dict[str, Any] = {"string": "A-1001", "integer": 1, "number": 1.0, "boolean": True}


def sample_arguments(parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        name: SAMPLE_VALUES.get(prop.get("type"), "A-1001")
        for name, prop in parameters.get("properties", {}).items()
    }


class ExampleProvider:
    """Stands in for AnthropicProvider: calls tools once, then answers. Records tool errors."""

    example = Example()
    called: dict[str, str] = {}  # call id -> tool name
    errors: list[str] = []  # names of tools whose result came back an error

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.config = ProviderConfig(default_model=kwargs.get("default_model", "fake-model"))

    def name(self) -> str:
        return "fake"

    async def complete(
        self, messages: list[Message], tools: list[ToolSchema] | None = None, **kwargs: Any
    ) -> Turn:
        cost = CostSummary(input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.0001)
        results = [m for m in messages if m.role == "tool"]
        if tools and not results:
            calls = self._calls(tools)
            self.called.update((c.call_id, c.tool_name) for c in calls)
            out = Message(role="assistant", content="", tool_calls=calls)
            return Turn(messages_in=messages, message_out=out, tool_calls=calls, cost=cost)
        self.errors.extend(
            self.called.get(m.tool_call_id or "", "?") for m in results if m.metadata.get("is_error")
        )
        out = Message(role="assistant", content=self.example.answer)
        return Turn(messages_in=messages, message_out=out, cost=cost)

    def _calls(self, tools: list[ToolSchema]) -> list[ToolCall]:
        if self.example.calls is None:
            return [ToolCall(tool_name=t.name, arguments=sample_arguments(t.parameters)) for t in tools]
        offered = {t.name for t in tools}
        missing = {name for name, _ in self.example.calls} - offered
        assert not missing, f"scripted tools not offered: {missing}"
        return [ToolCall(tool_name=name, arguments=args) for name, args in self.example.calls]


@pytest.fixture
def no_network(monkeypatch):
    """Any attempt to open an internet socket or resolve a name fails, as if offline."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("network is disabled in the examples test")

    real_connect = socket.socket.connect

    def connect(self: socket.socket, address: Any) -> Any:
        if self.family == socket.AF_UNIX:
            return real_connect(self, address)
        refuse()

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if self.family == socket.AF_UNIX:
            return real_connect_ex(self, address)
        refuse()

    real_connect_ex = socket.socket.connect_ex
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def cloud_events(monkeypatch) -> list[Any]:
    """Cloud events the examples' reporters queue, kept here instead of being sent."""
    events: list[Any] = []
    monkeypatch.setattr(CloudReporter, "_put", lambda self, event: events.append(event))
    return events


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{Path(name).stem}", EXAMPLES_DIR / name)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fake_claude_query(module: ModuleType):
    def query(prompt: str, options: Any) -> Any:
        async def stream() -> Any:
            yield module.ResultMessage(
                subtype="success", duration_ms=5, duration_api_ms=4, is_error=False, num_turns=1,
                session_id="s1", total_cost_usd=0.001, usage={"input_tokens": 10, "output_tokens": 5},
                result=ExampleProvider.example.answer,
            )
        return stream()
    return query


def fake_openai_model(monkeypatch, request) -> None:
    """The real Runner and tracing, with the model replaced: one tool call, then an answer."""
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from agents.models.multi_provider import MultiProvider
    from agents.tracing import get_trace_provider, set_trace_provider
    from agents.tracing.provider import DefaultTraceProvider
    from agents.usage import Usage
    from openai.types.responses import (
        ResponseFunctionToolCall,
        ResponseOutputMessage,
        ResponseOutputText,
    )

    class FakeModel(Model):
        async def get_response(self, system_instructions: Any, input: Any, *args: Any, **kwargs: Any) -> Any:
            usage = Usage(requests=1, input_tokens=10, output_tokens=5, total_tokens=15)
            if not any(isinstance(i, dict) and i.get("type") == "function_call_output" for i in input):
                call = ResponseFunctionToolCall(
                    type="function_call", call_id="c1", name="order_status", arguments='{"order_id": "1042"}'
                )
                return ModelResponse(output=[call], usage=usage, response_id=None)
            text = ResponseOutputText(type="output_text", text=ExampleProvider.example.answer, annotations=[])
            message = ResponseOutputMessage(
                id="m1", type="message", role="assistant", status="completed", content=[text]
            )
            return ModelResponse(output=[message], usage=usage, response_id=None)

        def stream_response(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

    monkeypatch.setattr(MultiProvider, "get_model", lambda self, name: FakeModel())
    # A fresh provider has no processors, so nothing is exported to OpenAI; the example adds its own.
    # Swapping the provider (not its processor list) works on every openai-agents >= 0.22.
    before = get_trace_provider()
    set_trace_provider(DefaultTraceProvider())
    request.addfinalizer(lambda: set_trace_provider(before))


def prepare(name: str, monkeypatch, request) -> ModuleType:
    """Load an example with its provider, MCP server or harness model swapped for local fakes."""
    module = load(name)
    if hasattr(module, "AnthropicProvider"):
        monkeypatch.setattr(module, "AnthropicProvider", ExampleProvider)
    if name == "mcp_tools.py":
        real_stdio = module.stdio
        monkeypatch.setattr(module, "stdio", lambda name, *a, **k: real_stdio(name, sys.executable, MCP_FIXTURE))
    if name == "claude_agent_sdk_monitored.py":
        monkeypatch.setattr(module, "query", fake_claude_query(module))
    if name == "openai_agents_monitored.py":
        fake_openai_model(monkeypatch, request)
    return module


async def run_main(name: str, monkeypatch, request, *argv: str) -> None:
    module = prepare(name, monkeypatch, request)
    monkeypatch.setattr(sys, "argv", [module.__file__, *argv])
    await module.main()


def test_every_example_is_listed():
    assert sorted(p.name for p in EXAMPLES_DIR.glob("*.py")) == sorted(EXAMPLES)


@pytest.mark.parametrize("name", sorted(EXAMPLES))
async def test_example_runs(name, monkeypatch, request, tmp_path, capfd, no_network, cloud_events):
    example = EXAMPLES[name]
    if example.extra:
        pytest.importorskip(example.extra)
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTKIT_API_KEY", "akt_test")  # placeholder: events go to `cloud_events`
    monkeypatch.chdir(tmp_path)  # runs.db and anything else an example writes
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")  # terminal approvers say yes
    monkeypatch.setattr(ExampleProvider, "example", example)
    monkeypatch.setattr(ExampleProvider, "called", {})
    monkeypatch.setattr(ExampleProvider, "errors", [])

    if example.two_step:
        await run_main(name, monkeypatch, request, "start")
        started = capfd.readouterr().out
        call_ids = re.findall(r"call id (\S+)", started)
        assert len(call_ids) == 1, started
        await run_main(name, monkeypatch, request, "approve", call_ids[0])
        out = capfd.readouterr().out
        assert out.startswith("completed"), out
    else:
        await run_main(name, monkeypatch, request)
        out = capfd.readouterr().out
    assert (example.printed or example.answer) in out, out
    assert set(ExampleProvider.errors) == example.failing

    if example.reports:
        assert "run_complete" in {e.event_type.value for e in cloud_events}

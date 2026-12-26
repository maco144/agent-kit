"""
Claude Agent SDK adapter — report Claude Agent SDK runs to agent-kit Cloud.

Usage::

    from claude_agent_sdk import ClaudeAgentOptions, query
    from agent_kit.cloud import CloudReporter
    from agent_kit.integrations.claude_agent_sdk import ClaudeAgentObserver

    observer = ClaudeAgentObserver(CloudReporter(project="support"))
    options = observer.with_hooks(ClaudeAgentOptions(allowed_tools=["Read", "Grep"]))

    async for message in observer.observe(query(prompt=prompt, options=options), prompt=prompt):
        ...  # every message arrives unchanged

Each ``observe()`` call is one agent-kit run. Hooks only observe: they return no
decision and never change tool input or output. Hook events for a session that isn't
being observed are ignored, because cost and completion come from the message stream.

The SDK reports a running total per session, so with several ``observe()`` calls in one
session each run counts only what it added. That goes for tokens too: an AssistantMessage
holds the output count from the start of the reply, and subagents' replies may not arrive
at all, so a run's tokens are corrected from ``ResultMessage.model_usage`` when it ends.
For a session resumed from an earlier process that needs ``with_hooks()`` on the options
you pass to the SDK: only they say it is resumed.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from collections.abc import AsyncIterable, AsyncIterator
from typing import TYPE_CHECKING, Any, cast

from agent_kit.exceptions import BudgetExceededError
from agent_kit.integrations.recorder import RunRecorder

if TYPE_CHECKING:
    from claude_agent_sdk import HookJSONOutput

    from agent_kit.cloud.reporter import CloudReporter

logger = logging.getLogger("agent_kit.integrations")

HARNESS = "claude-agent-sdk"
_HOOK_EVENTS = (
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
)
_MAX_SESSION_TOTALS = 10_000  # a session dropped from these counts as new when it goes on
# Token counts in RunRecorder.correct_tokens order, as model_usage and usage name them
_MODEL_USAGE_KEYS = (
    "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"
)
_USAGE_KEYS = (
    "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"
)

Tokens = tuple[int, ...]


class ClaudeAgentObserver:
    """Observes Claude Agent SDK runs through hooks and the message stream.

    ``max_run_cost_usd`` becomes the SDK's ``max_budget_usd`` in ``with_hooks()``, which the
    CLI compares with the session's total. So for a client with several turns in one session
    it is a cap per session, not per ``observe()`` run: with a cap of 0.01 and turns of
    0.0045, the third turn is stopped once the session passes 0.01 and the fourth fails at
    once. For a cap per turn, start a new session for each one.
    """

    def __init__(
        self,
        reporter: CloudReporter,
        agent_name: str | None = None,
        max_run_cost_usd: float | None = None,
        enforce_budgets: bool = False,
    ) -> None:
        self._reporter = reporter
        self._agent_name = reporter.agent_name or agent_name or "claude-agent"
        self._recorder = RunRecorder(reporter, harness=HARNESS, agent_name=agent_name or "claude-agent")
        self._max_run_cost_usd = max_run_cost_usd
        self._guard = reporter.budget_guard() if enforce_budgets else None
        self._sessions: dict[str, _Observation] = {}  # session_id -> active observe() call
        self._tool_started: dict[str, float] = {}  # tool_use_id -> monotonic start
        # session_id -> its last total_cost_usd and model_usage token counts, least recent first;
        # None when a total exists but isn't known
        self._totals: dict[str, tuple[float | None, Tokens | None]] = {}
        self._lock = threading.Lock()

    def hooks(self) -> dict[str, list[Any]]:
        """Hook matchers for ``ClaudeAgentOptions.hooks``. Prefer ``with_hooks`` to merge them."""
        from claude_agent_sdk import HookMatcher

        return {event: [HookMatcher(hooks=[self._on_hook])] for event in _HOOK_EVENTS}

    def with_hooks(self, options: Any) -> Any:
        """Add agent-kit's hooks to ``options``, after any hooks already configured; once, if called again."""
        from claude_agent_sdk import HookMatcher

        async def on_prompt(
            input_data: Any, tool_use_id: str | None, context: Any
        ) -> HookJSONOutput:
            # A fork gets a new session_id but keeps the saved total, so the id in options won't do.
            if options.resume or options.continue_conversation:
                self._expect_saved_total(input_data.get("session_id"))
            return {}

        on_prompt._agent_kit_observer = self  # type: ignore[attr-defined]
        merged: dict[str, list[Any]] = {
            event: [m for m in matchers if not self._is_own(m)]
            for event, matchers in (options.hooks or {}).items()
        }
        for event, matchers in self.hooks().items():
            merged.setdefault(event, []).extend(matchers)
        merged.setdefault("UserPromptSubmit", []).append(HookMatcher(hooks=[on_prompt]))
        options.hooks = merged
        if self._max_run_cost_usd is not None and getattr(options, "max_budget_usd", None) is None:
            options.max_budget_usd = self._max_run_cost_usd  # the CLI enforces it per session
        return options

    def _is_own(self, matcher: Any) -> bool:
        """Whether ``matcher`` is one this observer's ``with_hooks`` added."""
        hooks = getattr(matcher, "hooks", None) or []
        return bool(hooks) and all(
            hook == self._on_hook or getattr(hook, "_agent_kit_observer", None) is self
            for hook in hooks
        )

    async def observe(
        self, messages: AsyncIterable[Any], prompt: str | None = None
    ) -> AsyncIterator[Any]:
        """Yield every message from ``messages`` unchanged while recording the run."""
        run = _Observation(self, str(uuid.uuid4()), prompt)
        try:
            async for message in messages:
                run.on_message(message)
                yield message
        except Exception as exc:
            run.fail(type(exc).__name__, str(exc))
            raise
        finally:
            run.close()

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    async def _on_hook(
        self, input_data: Any, tool_use_id: str | None, context: Any
    ) -> HookJSONOutput:
        try:
            self._record_hook(input_data, tool_use_id)
        except Exception:
            logger.debug("ClaudeAgentObserver hook failed", exc_info=True)
        event = input_data.get("hook_event_name") if isinstance(input_data, dict) else None
        if self._guard is None or event not in ("PreToolUse", "SubagentStart"):
            return {}
        try:
            await self._guard.check(self._agent_name, self._reporter.project)
        except BudgetExceededError as exc:
            return self._stop(input_data, str(event), exc)
        except Exception:
            logger.debug("ClaudeAgentObserver budget check failed", exc_info=True)
        return {}

    def _stop(self, data: dict[str, Any], event: str, exc: BudgetExceededError) -> HookJSONOutput:
        """Hook output that halts the agent at this boundary."""
        reason = f"agent-kit: {exc}"
        with self._lock:
            observation = self._sessions.get(data.get("session_id") or "")
        if observation is not None:
            self._recorder.audit(
                observation.run_id,
                "budget_exceeded",
                actor=exc.budget_name or "run",
                payload={"scope": exc.scope, "limit_usd": exc.limit_usd, "spent_usd": exc.spent_usd},
            )
        output: dict[str, Any] = {"continue_": False, "stopReason": reason}
        if event == "PreToolUse":
            output["hookSpecificOutput"] = {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        return cast("HookJSONOutput", output)

    def _record_spend(self, usd: float) -> None:
        if self._guard is not None:
            self._guard.record_spend(self._agent_name, self._reporter.project, usd)

    def _record_hook(self, data: dict[str, Any], tool_use_id: str | None) -> None:
        event = data.get("hook_event_name")
        with self._lock:
            observation = self._sessions.get(data.get("session_id") or "")
        if observation is None:
            logger.debug("Claude hook %s for unobserved session ignored", event)
            return
        # Hooks fire after the model response that triggered them has fully arrived, so
        # close out that turn first to keep the audit chain in causal order.
        observation.flush_turn()
        run_id = observation.run_id

        call_id = tool_use_id or data.get("tool_use_id") or ""
        if event == "PreToolUse":
            with self._lock:
                self._tool_started[call_id] = time.monotonic()
        elif event in ("PostToolUse", "PostToolUseFailure"):
            with self._lock:
                t0 = self._tool_started.pop(call_id, None)
            failed = event == "PostToolUseFailure"
            self._recorder.tool_call(
                run_id,
                call_id,
                data.get("tool_name") or "",
                success=not failed,
                error=str(data.get("error")) if failed else None,
                duration_ms=int((time.monotonic() - t0) * 1000) if t0 is not None else 0,
            )
        elif event in ("SubagentStart", "SubagentStop"):
            self._recorder.audit(
                run_id,
                "subagent_start" if event == "SubagentStart" else "subagent_stop",
                actor=data.get("agent_type") or "subagent",
                payload={"agent_id": data.get("agent_id")},
            )
        elif event == "PreCompact":
            self._recorder.audit(
                run_id, "context_compaction", actor=HARNESS, payload={"trigger": data.get("trigger")}
            )

    # ------------------------------------------------------------------
    # Session totals
    # ------------------------------------------------------------------

    def _own_totals(
        self, session_id: str, cost: float | None, tokens: Tokens | None, used_tokens: bool
    ) -> tuple[float | None, Tokens | None]:
        """What this run added to its session's running totals; None where that isn't known."""
        if cost is not None and not math.isfinite(cost):
            cost = None
        with self._lock:
            # A run without tokens can't have added a new session's total: a local command such as
            # /cost, which fires no prompt hook, came first in a resumed session.
            unknown: tuple[float | None, Tokens | None] = (None, None)
            new: tuple[float | None, Tokens | None] = (0.0, (0,) * 4)
            last_cost, last_tokens = self._totals.get(session_id, new if used_tokens else unknown)
            if cost is not None or tokens is not None:  # an unusable total is not remembered
                remembered = (
                    last_cost if cost is None else cost,
                    last_tokens if tokens is None else tokens,
                )
                self._remember_total(session_id, remembered)
        own_cost = None
        if cost is not None and last_cost is not None:
            # lower: /clear restarted the total
            own_cost = cost - last_cost if cost >= last_cost else cost
        own_tokens = None
        if tokens is not None and last_tokens is not None:
            lower = any(n < m for n, m in zip(tokens, last_tokens))
            own_tokens = tokens if lower else tuple(n - m for n, m in zip(tokens, last_tokens))
        return own_cost, own_tokens

    def _expect_saved_total(self, session_id: str | None) -> None:
        """A resumed session starts from a total saved by an earlier process."""
        with self._lock:
            if session_id and session_id not in self._totals:
                self._remember_total(session_id, (None, None))

    def _lose_total(self, session_id: str, observation: _Observation) -> None:
        """A run ended without a result, so the next total can include its cost."""
        with self._lock:
            if self._sessions.get(session_id) is observation:  # else a newer run has taken over
                self._remember_total(session_id, (None, None))

    def _remember_total(self, session_id: str, total: tuple[float | None, Tokens | None]) -> None:
        self._totals.pop(session_id, None)
        self._totals[session_id] = total
        if len(self._totals) > _MAX_SESSION_TOTALS:
            del self._totals[next(iter(self._totals))]

    def _bind(self, session_id: str, observation: _Observation) -> None:
        with self._lock:
            self._sessions[session_id] = observation

    def _unbind(self, session_id: str, observation: _Observation) -> None:
        with self._lock:
            if self._sessions.get(session_id) is observation:
                del self._sessions[session_id]


class _Observation:
    """State for one ``observe()`` call — one agent-kit run."""

    def __init__(self, observer: ClaudeAgentObserver, run_id: str, prompt: str | None) -> None:
        self._observer = observer
        self._recorder = observer._recorder
        self.run_id = run_id
        self._prompt = prompt
        self._started = False
        self._finished = False
        self._session_id: str | None = None
        # One API response can arrive as several AssistantMessages sharing a message_id;
        # accumulate them and record a single turn.
        self._turn_id: str | None = None
        self._turn_model: str | None = None
        self._turn_usage: dict[str, Any] | None = None
        self._turn_tools: list[str] = []
        self._turn_open = False
        self._used_tokens = False

    def on_message(self, message: Any) -> None:
        try:
            self._record(message)
        except Exception:
            logger.debug("ClaudeAgentObserver failed to record %s", type(message).__name__, exc_info=True)

    def _record(self, message: Any) -> None:
        kind = type(message).__name__
        data = getattr(message, "data", None) if kind == "SystemMessage" else None
        session_id = data.get("session_id") if isinstance(data, dict) else getattr(message, "session_id", None)

        if not self._started:
            model = data.get("model") if isinstance(data, dict) else getattr(message, "model", None)
            self._recorder.start(
                self.run_id,
                model=model,
                prompt=self._prompt,
                metadata={"session_id": session_id} if session_id else None,
            )
            self._started = True
        if session_id and session_id != self._session_id:
            if self._session_id:
                self._observer._unbind(self._session_id, self)
            self._session_id = session_id
            self._observer._bind(session_id, self)

        if kind == "AssistantMessage":
            if message.message_id is None or message.message_id != self._turn_id:
                self.flush_turn()
                self._turn_id = message.message_id
                self._turn_model = message.model
                self._turn_open = True
            if message.usage:
                self._turn_usage = message.usage
            self._turn_tools.extend(
                block.name for block in message.content if type(block).__name__ == "ToolUseBlock"
            )
        elif kind == "ResultMessage" and not self._finished:  # the next run counts what later ones add
            self.flush_turn()
            total = message.total_cost_usd
            session_tokens = _counts(getattr(message, "model_usage", None))
            if message.is_error:  # the CLI can report 0 after a crash, whatever the run spent
                total = total or None
                session_tokens = session_tokens if session_tokens and any(session_tokens) else None
            cost, tokens = self._observer._own_totals(
                message.session_id, total, session_tokens, self._used_tokens
            )
            # usage leaves out subagents, but it is this run's alone: the fallback
            # when the last total isn't known
            tokens = tokens or _counts(getattr(message, "usage", None))
            if tokens:
                missed_cost = self._recorder.correct_tokens(self.run_id, *tokens)
                if cost is None:  # else the harness's cost already holds them
                    self._observer._record_spend(missed_cost)
            if message.is_error:
                detail = "; ".join(message.errors or []) or message.subtype
                self._recorder.error(self.run_id, "ResultError", detail, harness_cost_usd=cost or None)
            else:
                self._recorder.complete(
                    self.run_id, num_turns=message.num_turns, harness_cost_usd=cost
                )
            self._finished = True

    def flush_turn(self) -> None:
        if not self._turn_open:
            return
        inp, out, cache_read, cache_write = _counts(self._turn_usage) or (0, 0, 0, 0)
        self._used_tokens |= bool(inp or out)
        cost = self._recorder.llm_turn(
            self.run_id,
            self._turn_model,
            input_tokens=inp,
            output_tokens=out,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            tool_names=self._turn_tools,
        )
        self._observer._record_spend(cost)
        self._turn_id = None
        self._turn_model = None
        self._turn_usage = None
        self._turn_tools = []
        self._turn_open = False

    def fail(self, error_type: str, message: str) -> None:
        if self._finished:
            return
        self._finished = True
        if self._session_id:
            self._observer._lose_total(self._session_id, self)
        try:
            self.flush_turn()
            if not self._started:
                self._recorder.start(self.run_id, model=None, prompt=self._prompt)
                self._started = True
            self._recorder.error(self.run_id, error_type, message)
        except Exception:
            logger.debug("ClaudeAgentObserver failed to record run error", exc_info=True)

    def close(self) -> None:
        if self._started and not self._finished:
            self.fail("IncompleteRun", "message stream ended without a result")
        if self._session_id:
            self._observer._unbind(self._session_id, self)


def _counts(usage: Any) -> Tokens | None:
    """Token counts from a usage or model_usage dict (summed over models); None if it has none."""
    if not isinstance(usage, dict) or not usage:
        return None
    try:
        if "input_tokens" in usage or "output_tokens" in usage:
            return tuple(int(usage.get(key) or 0) for key in _USAGE_KEYS)
        per_model = [u for u in usage.values() if isinstance(u, dict)]
        if not per_model:
            return None
        return tuple(sum(int(u.get(key) or 0) for u in per_model) for key in _MODEL_USAGE_KEYS)
    except (TypeError, ValueError):
        return None

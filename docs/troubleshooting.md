# Troubleshooting

Common issues, their root causes, and how to resolve them.

---

## Circuit breaker stuck in OPEN state

**Symptom:** An agent is raising `CircuitOpenError` and not recovering, even though the underlying provider appears healthy.

**Root cause:** The circuit breaker opened after `failure_threshold` consecutive failures and has not yet attempted recovery. Agents in one process that use the same provider name, base URL, API key and breaker settings share one breaker, so failures from separate runs add up. Only timeouts, connection errors, `429` and `5xx` count; `400`, `401`, `403`, `404`, `413`, `422` and cut-off responses do not. By default, recovery requires waiting `recovery_timeout_s` (60s) before the breaker enters HALF_OPEN and probes the provider.

**Resolution steps:**

1. **Wait for auto-recovery.** The breaker transitions to HALF_OPEN after `recovery_timeout_s`. If the next call succeeds, it returns to CLOSED.

2. **Check the provider is actually healthy.** A breaker stuck open often means the underlying error is still occurring:
   ```python
   # Temporarily bypass the breaker to test the provider directly
   result = await agent.provider.complete(messages=[...], model=...)
   ```

3. **Reduce `recovery_timeout_s` for faster recovery:**
   ```python
   from agent_kit.types import CircuitBreakerConfig
   config = AgentConfig(
       circuit_breaker=CircuitBreakerConfig(
           recovery_timeout_s=15.0,   # reduce from 60s default
           success_threshold=1,        # close after 1 successful probe
       )
   )
   ```

4. **Close it by hand** once the provider is healthy: `from agent_kit.reliability import reset_shared_breakers; reset_shared_breakers()`.

5. **In agent-kit Cloud:** `GET /v1/metrics/circuit-breaker` shows the state history and when the breaker opened. The `duration_open_ms` field shows how long it has been open.

6. **If using cloud alerting:** The `circuit_breaker_open` alert will fire automatically. Check `/v1/alerts/firing` to see the firing record, and acknowledge it once resolved with `POST /v1/alerts/firing/{id}/ack`.

---

## `ResponseTruncatedError`

**Symptom:** A run raises `ResponseTruncatedError: anthropic response cut off at max_tokens (4096) mid the answer`, or `... mid a tool call`.

**Root cause:** The model reached its output limit (`stop_reason: max_tokens` on Anthropic, `finish_reason: length` on OpenAI and Ollama). Its tool arguments or its answer are incomplete, so agent-kit stops rather than run a tool on partial input or report half an answer as a completed run. Thinking tokens count against the same limit, so adaptive thinking on Claude Opus 5.6 (the default model, which always thinks) can use up the default 4096 before the answer starts.

**Resolution:** Raise the per-turn limit — `AgentConfig(max_tokens_per_turn=16000)` — or lower the thinking effort (`AgentConfig(effort="low")`). The error is not retried: the same request would stop at the same place. The cut-off call is billed, so its cost (`exc.cost`) counts toward the run, the calling run's cap, and fleet budgets.

A stream that closes before the provider finishes the message raises `ProviderError("... stream ended before ...")` instead. It is retried when no text had been yielded yet; after text has been streamed it propagates, since replaying would duplicate output.

---

## 400 "bound to a different conversation"

**Symptom:** a request to Claude Opus 5.6 (or another model with preserved thinking) fails with a 400 saying a thinking block `is bound to a different conversation`.

**Root cause:** each thinking block is valid only while `system`, `tools` and every earlier message stay as they were when Claude produced it. agent-kit compacts on the server instead of cutting turns on these models, and removes the thinking of kept turns when it does cut (`memory_window`, or `context_budget_tokens` under 50,000). What is left is a change your code makes: registering or removing tools, changing `system_prompt`, editing the agent's memory, or alternating typed runs whose schema goes into the system prompt with untyped runs on one agent.

**Fix:** keep tools and the system prompt the same for the whole conversation, or start a new conversation (`agent.memory.clear()`). See Anthropic's [prefix checks](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks).

## Audit integrity failure

**Symptom:** An audit run shows `integrity: "failed"` in `GET /v1/audit/runs` or `GET /v1/audit/runs/{run_id}/verify` returns `verified: false`.

**Root cause:** The Merkle chain stored server-side does not match what the SDK sent. This can happen due to:
- Data corruption in transit (rare with HTTPS)
- A bug that modified events after they were hashed but before they were shipped
- Events that never arrived: the run recorded more events than are stored
- An SDK at 0.5.1 or earlier running one `Agent` several times: it sent every earlier run's events again, so the second run failed. Upgrade the SDK
- An SDK newer than the server: a server at 0.5.1 or earlier cannot verify v2 chains. Upgrade the server first
- Tampering (the audit trail is designed to detect this)

**Resolution steps:**

1. **Identify the broken link:**
   ```bash
   curl -H "Authorization: Bearer $AGENTKIT_API_KEY" \
     $AGENTKIT_BASE_URL/v1/audit/runs/{run_id}/verify
   ```
   The response includes `reason` and `broken_at_seq` — the sequence number of the first invalid or missing event, or `null` when no single event is to blame.

2. **Compare with the local audit chain:**
   ```python
   # If audit_enabled=True, agent.audit holds the latest run's chain in memory
   result = await agent.run(...)
   chain_valid = agent.audit.verify()
   print(f"Local chain valid: {chain_valid}")
   print(f"Events: {agent.audit.export_jsonl()}")
   ```

3. **Re-import from JSONL export.** If you exported the chain after the run, you can verify it offline:
   ```python
   from agent_kit.audit import AuditChain
   # Raises AuditVerificationError if any field changed or any event is missing
   chain = AuditChain.from_jsonl(open("audit.jsonl").read(), expected_root=result.audit_root_hash)
   print(chain.version)  # 1 = written by agent-kit <= 0.5.1: tool names and event ids are not covered
   ```

4. **Alert behaviour.** `audit_integrity_failure` alerts **never auto-resolve** — they require manual investigation and acknowledgement. This is by design: a tampered audit trail should not silently clear.

---

## Unexpected cost spike

**Symptom:** `total_cost_usd` in `GET /v1/metrics/cost` is much higher than expected. A `cost_anomaly` alert has fired.

**Resolution steps:**

1. **Identify the source.** Use the cost endpoint to drill down:
   ```bash
   curl "$AGENTKIT_BASE_URL/v1/metrics/cost?group_by=agent_name&resolution=1h" \
     -H "Authorization: Bearer $AGENTKIT_API_KEY"
   ```
   Compare series to find which agent's cost increased.

2. **Check run count and turns.** A cost spike could be more runs, longer turns, or a model change:
   ```bash
   curl "$AGENTKIT_BASE_URL/v1/metrics/runs?agent_name=billing-agent" \
     -H "Authorization: Bearer $AGENTKIT_API_KEY"
   ```
   Look at `avg_turns` — a sudden increase suggests the agent is looping.

3. **Look for tool call loops.** If `avg_turns` is high, the agent may be calling tools repeatedly without reaching a conclusion. Add an explicit turn limit:
   ```python
   config = AgentConfig(max_turns=10)
   ```

4. **Check for expensive model usage.** If a cheaper model was accidentally replaced with a more expensive one:
   ```bash
   curl "$AGENTKIT_BASE_URL/v1/metrics/cost?group_by=model" \
     -H "Authorization: Bearer $AGENTKIT_API_KEY"
   ```

5. **Set a cost anomaly alert** to catch future spikes:
   ```bash
   curl -X POST $AGENTKIT_BASE_URL/v1/alerts/rules \
     -H "Authorization: Bearer $AGENTKIT_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{
       "name": "Daily cost > $50",
       "type": "cost_anomaly",
       "config": {"threshold_usd": 50.0, "window_hours": 24},
       "channel_ids": ["your-channel-id"]
     }'
   ```

---

## Migrating from LangChain or CrewAI

### LangChain

LangChain agents use `AgentExecutor`. Replace it with an `Agent` + tools pattern:

**Before (LangChain)**

```python
from langchain.agents import AgentExecutor, create_react_agent
from langchain_anthropic import ChatAnthropic

llm = ChatAnthropic(model="claude-sonnet-4-6")
agent = create_react_agent(llm, tools, prompt)
executor = AgentExecutor(agent=agent, tools=tools)
result = executor.invoke({"input": "What is the Bitcoin price?"})
```

**After (agent-kit)**

```python
from agent_kit import Agent, AgentConfig, tool
from agent_kit.providers import AnthropicProvider

@tool(description="Get the current Bitcoin price")
async def get_btc_price() -> dict:
    ...

agent = Agent(
    provider=AnthropicProvider(),
    tools=[get_btc_price],
    config=AgentConfig(audit_enabled=True),
)
result = await agent.run("What is the Bitcoin price?")
```

Key differences:
- Tools are plain `async` functions decorated with `@tool`, not `BaseTool` subclasses
- No manual prompt template needed — the system prompt goes in `AgentConfig`
- The retry policy, circuit breaker, and audit trail are built in

### CrewAI

CrewAI's `Crew` maps to agent-kit's `DAGOrchestrator` or `LinearPipeline`.

**Before (CrewAI)**

```python
from crewai import Agent, Task, Crew

researcher = Agent(role="Researcher", ...)
writer = Agent(role="Writer", ...)
crew = Crew(agents=[researcher, writer], tasks=[task1, task2], process="sequential")
result = crew.kickoff()
```

**After (agent-kit)**

```python
from agent_kit.orchestrator import LinearPipeline

pipeline = LinearPipeline([
    (researcher_agent, "Research this topic: {input}"),
    (writer_agent,     "Write a post from these facts: {input}"),
])
result = await pipeline.run("The future of AI agents")
print(result.final_output)
print(f"Total cost: ${result.total_cost_usd:.4f}")
```

For parallel stages with dependencies, use `DAGOrchestrator`:

```python
from agent_kit.orchestrator import DAGOrchestrator

dag = DAGOrchestrator()
dag.add_node("research", researcher_agent, "Research: {input}")
dag.add_node("draft",    writer_agent,     "Write: {input}", depends_on=["research"])
dag.add_node("edit",     editor_agent,     "Edit: {input}",  depends_on=["draft"])
result = await dag.run("The future of AI agents")
```

---

## CloudReporter not sending events

**Symptom:** `GET /v1/metrics/summary` shows no data, but the agent is running.

**Checklist:**

1. **Verify the API key is set:**
   ```python
   import os
   print(os.environ.get("AGENTKIT_API_KEY"))  # should print your key
   ```

2. **Verify `cloud=reporter` is in AgentConfig:**
   ```python
   config = AgentConfig(cloud=reporter)  # easy to forget
   ```

3. **Check for lost events.** `reporter.dropped_events` counts every event lost, and each loss is logged at `WARNING` on the `agent_kit.cloud` logger:
   - `event queue full (max_queue_size=1000)` — events arrive faster than they ship. Increase `max_queue_size`. Logged on the first drop, then at most once a minute.
   - `rejected N event(s), not retrying — HTTP 401: ...` — the server refused the batch. A 401 means a wrong or revoked API key; other 4xx are not retried because the same batch would fail again.
   - `dropped N event(s) after 3 attempts` — the server was unreachable, or returned 5xx / 408 / 429 on every attempt.

   Each flush ships the whole queue in batches of 200.

4. **Manually flush in tests or short-lived scripts:**
   ```python
   await reporter.flush()
   # or at shutdown:
   await reporter.close()
   ```
   `CloudReporter` batches events every 5 seconds. A script that finishes in 1 second may not flush automatically. The `atexit` handler attempts a synchronous flush, but `asyncio` event loops may already be closed at that point.

5. **Check network connectivity:**
   ```bash
   curl -I $AGENTKIT_BASE_URL/healthz
   ```

6. **Self-hosted server:** Confirm `base_url` matches your server address, including any path prefix.

---

## Error rate alert firing continuously

**Symptom:** An `error_rate` alert fires every evaluation cycle (every 60 seconds) even after fixing the underlying issue.

**Root cause:** The alert evaluator looks at a rolling window (e.g. the last 24 hours). If many errors occurred earlier in the window, the rate stays elevated until the window slides past those errors.

**Resolution:**

- **Acknowledge the alert** to suppress notifications while you wait for the window to clear. You get one more when it resolves, and the alert can then fire again:
  ```bash
  curl -X POST $AGENTKIT_BASE_URL/v1/alerts/firing/{id}/ack \
    -H "Authorization: Bearer $AGENTKIT_API_KEY" \
    -H "Content-Type: application/json" \
    -d '{"comment": "Fixed — waiting for rolling window to clear"}'
  ```

- **Mute the rule** temporarily:
  ```bash
  curl -X PATCH $AGENTKIT_BASE_URL/v1/alerts/rules/{rule_id} \
    -H "Authorization: Bearer $AGENTKIT_API_KEY" \
    -H "Content-Type: application/json" \
    -d '{"muted_until": "2026-03-13T09:00:00"}'
  ```

- **Increase `min_runs`** to avoid alerts on small samples:
  ```json
  {"config": {"threshold_pct": 10.0, "window_hours": 24, "min_runs": 50}}
  ```

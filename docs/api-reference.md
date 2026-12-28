# API Reference

All endpoints require `Authorization: Bearer <api_key>` unless noted.

Base URL: your agent-kit Cloud server (there is no hosted endpoint yet — see [self-hosting](self-hosting.md)). Examples use `$AGENTKIT_BASE_URL`.

---

## Authentication

API keys are per-org. Pass the key as a Bearer token:

```
Authorization: Bearer akt_live_your_key_here
```

Missing or invalid keys return `401 Unauthorized`.

Keys are **ingest** keys unless created with `agentkit-server create-key <org-id> --scope admin`. Changing the plan, audit retention or legal holds needs an **admin** key; an ingest key gets `403`. Give agents ingest keys only.

---

## Ingest

### POST /v1/events

Ingest a batch of agent lifecycle events. Called automatically by `CloudReporter`.

**Request**

- Content-Type: `application/x-ndjson`
- Content-Encoding: `gzip`
- Body: gzip-compressed NDJSON — one JSON object per line, up to 200 events per request

Each event object:

```json
{
  "event_id": "uuid-v4",
  "event_type": "run_start | turn_complete | run_complete | run_error | circuit_state_change | audit_flush | tool_output_flagged",
  "run_id": "uuid-v4",
  "agent_name": "billing-agent",
  "project": "production",
  "occurred_at": "2026-03-12T14:00:00",
  "payload": { ... }
}
```

Payload shapes by `event_type`:

| `event_type` | Payload fields |
|---|---|
| `run_start` | `model`, `prompt_hash` |
| `turn_complete` | `turn_index`, `input_tokens`, `output_tokens`, `cost_usd`, `duration_ms`, `tool_names`, optional `reconciliation` |
| `run_complete` | `total_cost_usd`, `total_tokens`, `total_turns`, `audit_root_hash`, optional `provider` |
| `run_error` | `error_type`, `error_message`, `turn_count` |
| `circuit_state_change` | `resource`, `prev_state`, `new_state`, `failure_count` |
| `audit_flush` | `final_root_hash`, `event_count`, `events[]` |
| `tool_output_flagged` | `call_id`, `tool_name`, `action` (`allowed` / `wrapped` / `blocked` / `stopped`), `max_severity`, `findings[]` (`scanner`, `rule`, `severity`, `location`, `indicator`) — never tool output |

`occurred_at` is ISO 8601. `Z` and offsets are converted to UTC; without either it is taken as UTC. If it is missing or unreadable, the arrival time is used. In `run_*` and `turn_complete` events, a `payload` that is not an object is treated as `{}`. A `project` that is `null` is read as `default`, and an `agent_name` that is `null` as empty. `Infinity` and `NaN` in a `payload` are stored as `null`. A `turn_complete` with `"reconciliation": true` corrects the run's cost: only then may `cost_usd` be negative, and the run's cost never goes below 0. A `total_turns` or `turn_count` that is not a whole number from 0 to 2147483647 is ignored. Without a usable `total_turns`, or if it is 0, `run_complete` counts the turns received since the run started or was resumed; `run_error` without a usable `turn_count` counts none. Send the timestamps inside `audit_flush` events as UTC without `Z` or an offset: their hashes cover that text, so any other form fails verification.

**Response** `202 Accepted`

```json
{"accepted": 5, "refused": 0, "message": "ok"}
```

A line that is not a JSON object, or an event that cannot be stored (such as a `turn_complete` whose `cost_usd` is infinite, `NaN` or, without `reconciliation`, negative, or with a token count that is negative or above 2147483647), is skipped and logged on the server; the rest of the batch is kept and `accepted` counts it. `message` says how many lines were skipped. If no line is a JSON object the answer is `400`. If the batch meets a concurrent write it cannot finish, such as a deadlock, the answer is `503` with `Retry-After`: send the whole batch again. Events already stored are recognized by `event_id` and not counted twice.

When the operator has switched plan limits on for the org, a run counts once, in the month (UTC) its first event
arrives. Over the tier's monthly limit, the events of a new run are refused and counted in `refused`; runs already
counted keep sending, finish and keep their audit. A batch whose events are all refused is answered `402`, which the
SDK does not retry: the agent keeps running, and its events for that run are dropped with a warning (the SDK also
warns when an accepted batch has `refused` events). Over the limit, `POST /v1/traces` counts the spans of a new trace
in `partialSuccess.rejectedSpans`.

---

### POST /v1/traces

OTLP/HTTP trace export. Any OpenTelemetry-instrumented agent can report here with a standard exporter — no agent-kit SDK:

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=$AGENTKIT_BASE_URL
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer akt_live_..."
export OTEL_RESOURCE_ATTRIBUTES="agentkit.project=support"
```

- `Content-Type: application/x-protobuf` or `application/json`; `Content-Encoding: gzip` optional.
- Spans following the OpenTelemetry GenAI semantic conventions (`gen_ai.operation.name`) or OpenInference (`openinference.span.kind`) become runs — one trace, one run. Other spans are accepted and ignored.
- `chat` / `generate_content` / `text_completion` / `LLM` spans are turns (tokens, cost); `execute_tool` / `TOOL` spans are tool calls; `invoke_agent` / `invoke_workflow` / `AGENT` / `CHAIN` spans name the run.
- Project comes from the `agentkit.project` resource attribute (default `default`); agent name from the outermost agent span, else `service.name`.
- A run completes when the trace's root span arrives, or after 5 minutes without new spans. A failed root span or outermost agent span records a run error; failed tool spans don't.
- The audit chain is built at ingest, so these runs report `"chain_origin": "ingest"`.
- Prompt, completion, and tool argument/result content on spans is never stored.

**Response** `200 OK` — `ExportTraceServiceResponse` in the request's encoding. Malformed spans are reported in `partial_success.rejected_spans` (JSON: `partialSuccess.rejectedSpans`).

| Status | Meaning |
|---|---|
| `400` | Body isn't a decodable OTLP export |
| `401` | Missing or invalid API key |
| `415` | Content type other than protobuf or JSON |
| `503` | Concurrent write to the same run, such as a span that arrives while another request finishes its run — exporters retry automatically |

---

## Audit

### GET /v1/audit/runs

List audit runs for the org.

**Query parameters**

| Param | Type | Default | Description |
|---|---|---|---|
| `project` | string | — | Filter by project name |
| `agent_name` | string | — | Filter by agent name |
| `integrity` | string | — | `verified`, `failed`, or `pending` |
| `limit` | int | 50 | Max results (1–200) |
| `cursor` | string | — | Pagination cursor from previous response |

**Response** `200 OK`

```json
{
  "runs": [
    {
      "run_id": "uuid",
      "agent_name": "billing-agent",
      "project": "production",
      "event_count": 12,
      "started_at": "2026-03-12T14:00:00",
      "completed_at": "2026-03-12T14:00:45",
      "integrity": "verified",
      "chain_origin": "client",
      "chain_version": 2,
      "final_root_hash": "abc123..."
    }
  ],
  "next_cursor": "eyJ...",
  "total": 142
}
```

`chain_origin` is `client` when the audit chain was built by the agent-kit SDK (tamper-evident from the agent) and `ingest` when it was built from OTLP spans at `POST /v1/traces` (tamper-evident from ingest onward).

`chain_version` is the hash format. `2` covers every event field. `1` (SDK 0.5.1 or earlier) is weaker: it does not cover `actor` (the tool name) or `event_id`. `null` until the run's events arrive.

---

### GET /v1/audit/runs/{run_id}

Get a single audit run with its full event chain.

**Response** `200 OK`

```json
{
  "run_id": "uuid",
  "agent_name": "billing-agent",
  "project": "production",
  "event_count": 12,
  "integrity": "verified",
  "final_root_hash": "abc123...",
  "events": [
    {
      "seq": 0,
      "event_id": "uuid",
      "event_type": "run_start",
      "actor": "billing-agent",
      "payload_hash": "sha256...",
      "prev_root": "d6d8...ed1c",
      "leaf_hash": "sha256...",
      "timestamp": "2026-03-12T14:00:00",
      "verified": true
    }
  ]
}
```

---

### GET /v1/audit/runs/{run_id}/verify

Re-verify the Merkle chain integrity for a run: every link, the event count, and the final root hash. A run without events does not verify.

**Response** `200 OK` (verified)

```json
{
  "run_id": "uuid",
  "verified": true,
  "chain_version": 2,
  "event_count": 12,
  "final_root_hash": "abc123...",
  "verified_at": "2026-03-12T15:00:00"
}
```

**Response** `200 OK` (failed)

```json
{
  "run_id": "uuid",
  "verified": false,
  "reason": "the event does not match its hash",
  "broken_at_seq": 4,
  "broken_at_event_id": "uuid",
  "expected_leaf_hash": "abc...",
  "stored_leaf_hash": "xyz...",
  "verified_at": "2026-03-12T15:00:00"
}
```

---

### GET /v1/audit/runs/{run_id}/export

Export a run's full audit chain as a file, for archival or third-party verification.

**Query parameters**

| Param | Type | Default | Description |
|---|---|---|---|
| `format` | string | `jsonl` | `jsonl` or `csv` |

`jsonl` emits one JSON object per line and is byte-compatible with the SDK's
`AuditChain.export_jsonl()`, so a hosted export and a local export of the same run
verify identically: `AuditChain.from_jsonl(text, expected_root=<the run's final_root_hash>)`. `csv` is a flat tabular format that adds the `seq` and `verified`
columns.

**Response** `200 OK` — `application/x-ndjson` or `text/csv`, sent as an attachment
(`Content-Disposition: attachment; filename="audit_{run_id}.jsonl"`).

```
{"event_id":"uuid","event_type":"run_start","actor":"billing-agent","payload_hash":"sha256...","prev_root":"d6d8...ed1c","leaf_hash":"sha256...","timestamp":"2026-03-12T14:00:00"}
{"event_id":"uuid","event_type":"tool_call","actor":"billing-agent","payload_hash":"sha256...","prev_root":"sha256...","leaf_hash":"sha256...","timestamp":"2026-03-12T14:00:03"}
```

**Response** `404 Not Found` — run does not exist in this org.

---

### GET /v1/audit/events

Search audit events across every run in the org. Use this when you know *what*
happened but not *which run* it happened in.

**Query parameters**

| Param | Type | Default | Description |
|---|---|---|---|
| `event_type` | string | — | Exact match, e.g. `tool_call`, `circuit_open` |
| `actor` | string | — | Filter by actor (usually the agent name) |
| `from` | datetime | — | ISO-8601 lower bound on `timestamp`, inclusive |
| `to` | datetime | — | ISO-8601 upper bound on `timestamp`, inclusive |
| `project` | string | — | Filter by the parent run's project |
| `limit` | int | 50 | Max results (1–200) |
| `cursor` | string | — | Pagination cursor from the previous response |

Results are ordered by `timestamp` descending.

**Response** `200 OK`

```json
{
  "events": [
    {
      "seq": 4,
      "event_id": "uuid",
      "event_type": "tool_call",
      "actor": "billing-agent",
      "payload_hash": "sha256...",
      "prev_root": "sha256...",
      "leaf_hash": "sha256...",
      "timestamp": "2026-03-12T14:00:03",
      "verified": true
    }
  ],
  "next_cursor": "eyJ...",
  "total": 1284
}
```

---

## Metrics

All metrics endpoints accept the same time-window query parameters:

| Param | Type | Default | Description |
|---|---|---|---|
| `from` | ISO datetime | 24h ago | Window start |
| `to` | ISO datetime | now | Window end |
| `project` | string | — | Filter by project |
| `agent_name` | string | — | Filter by agent |

### GET /v1/metrics/summary

High-level org totals for the window.

**Response** `200 OK`

```json
{
  "window": {"from": "2026-03-11T14:00:00", "to": "2026-03-12T14:00:00"},
  "total_runs": 1420,
  "runs_success": 1398,
  "runs_error": 22,
  "error_rate_pct": 1.55,
  "total_cost_usd": 14.2847,
  "total_input_tokens": 4200000,
  "total_output_tokens": 1800000,
  "active_runs": 3,
  "agents_count": 5,
  "projects": ["production", "staging"]
}
```

---

### GET /v1/metrics/cost

Cost time-series, grouped by agent/model/project.

**Additional query parameters**

| Param | Values | Default | Description |
|---|---|---|---|
| `resolution` | `1m`, `1h`, `1d` | auto | Bucket size (auto-selects based on window) |
| `group_by` | `agent_name`, `model`, `project` | `agent_name` | Series grouping |

**Response** `200 OK`

```json
{
  "group_by": "agent_name",
  "resolution": "1h",
  "series": [
    {
      "label": "billing-agent",
      "project": "production",
      "total_cost_usd": 9.42,
      "data": [
        {"bucket": "2026-03-12T13:00:00", "cost_usd": 1.2, "input_tokens": 300000, "output_tokens": 120000}
      ]
    }
  ]
}
```

Resolution auto-selection: `≤2h window → 1m`, `≤72h → 1h`, `>72h → 1d`.

---

### GET /v1/metrics/runs

Run volume and error rate time-series.

**Response** `200 OK`

```json
{
  "resolution": "1h",
  "series": [
    {
      "label": "billing-agent",
      "data": [
        {
          "bucket": "2026-03-12T13:00:00",
          "runs_total": 42,
          "runs_success": 41,
          "runs_error": 1,
          "avg_turns": 3.2,
          "avg_duration_ms": 4800
        }
      ]
    }
  ]
}
```

---

### GET /v1/metrics/agents

One row per agent and project. Each provider an agent uses has its own circuit breaker; `circuit_breaker_state` is the worst of their latest states in that project: `open`, then `half_open`, then `closed`. So an open breaker still shows after another provider's breaker closes. It is `closed` if no breaker has changed state.

The state does not depend on `from` and `to`. A breaker that was open when its process stopped, or when the agent moved to another provider, keeps showing as `open` until a breaker for that provider reports `closed`, or until that breaker has had no event for 7 days: such a breaker is ignored. To see which provider it is, call `GET /v1/metrics/circuit-breaker` with the `project` and a `from` before the breaker opened; its default is the last 24 hours.

`GET /v1/support/context` shows the same state in `agents`, and lists an agent in `open_agents` if any of its breakers is open.

**Response** `200 OK`

```json
{
  "agents": [
    {
      "agent_name": "billing-agent",
      "project": "production",
      "models_used": ["claude-sonnet-4-6"],
      "runs_total": 1420,
      "error_rate_pct": 1.55,
      "total_cost_usd": 9.42,
      "avg_cost_per_run_usd": 0.00663,
      "avg_turns": 3.2,
      "circuit_breaker_state": "closed",
      "last_seen": "2026-03-12T13:58:00"
    }
  ]
}
```

---

### GET /v1/metrics/circuit-breaker

Circuit breaker event history between `from` and `to`, one row per agent, project and resource. `current_state` is the last state in that window. Filters: `project`, `agent_name`.

**Response** `200 OK`

```json
{
  "agents": [
    {
      "agent_name": "billing-agent",
      "project": "production",
      "resource": "anthropic",
      "current_state": "closed",
      "events": [
        {
          "prev_state": "closed",
          "new_state": "open",
          "failure_count": 5,
          "occurred_at": "2026-03-12T11:00:00",
          "duration_open_ms": 62000
        }
      ]
    }
  ]
}
```

`duration_open_ms` is the time between an `open` transition and the next `closed` or `half_open` transition. `null` if the breaker is still open.

---

### GET /v1/metrics/active

Live view of in-progress agent runs. An unfinished run is listed until an hour after its last activity, or after its start if it has had none yet. `active_runs` in `/v1/metrics/summary` counts the same runs with the same `project` and `agent_name` filters, whatever `from` and `to` are; `active_runs` in `/v1/support/context` uses the same rule for the whole organization.

**Response** `200 OK`

```json
{
  "count": 2,
  "active_runs": [
    {
      "run_id": "uuid",
      "agent_name": "billing-agent",
      "project": "production",
      "model": "claude-sonnet-4-6",
      "started_at": "2026-03-12T14:01:00",
      "elapsed_ms": 12400,
      "turns_so_far": 2,
      "cost_so_far_usd": 0.0042,
      "tokens_so_far": 1200
    }
  ]
}
```

---

## Alerts

### Channels

#### POST /v1/alerts/channels

Create a notification channel. Sends a test notification on creation.

**Request body**

```json
{
  "name": "ops-slack",
  "type": "slack",
  "config": {
    "webhook_url": "https://hooks.slack.com/services/..."
  }
}
```

Supported types and their `config` fields:

| Type | Config fields |
|---|---|
| `email` | `to` (list of addresses). Sent over SMTP when the server has `SMTP_HOST` configured ([self-hosting](self-hosting.md#email-alerts-smtp)); otherwise logged to `agentkit.cloud.alerts` and not delivered |
| `slack` | `webhook_url` |
| `pagerduty` | `routing_key` (Events API v2 integration key), `severity` (optional, default `error`) |
| `webhook` | `url`, `secret` (optional, for HMAC signing) |

**Response** `201 Created`

```json
{
  "channel": {"id": "uuid", "name": "ops-slack", "type": "slack", "config": {...}, "created_at": "..."},
  "test_sent": true
}
```

#### GET /v1/alerts/channels

List all channels for the org.

#### DELETE /v1/alerts/channels/{id}

Delete a channel. Does not affect rules that reference it.

#### POST /v1/alerts/channels/{id}/test

Send a test notification to the channel.

---

### Rules

#### POST /v1/alerts/rules

Create an alert rule.

**Request body**

```json
{
  "name": "CB open — any agent",
  "type": "circuit_breaker_open",
  "config": {"agent_name": "*"},
  "channel_ids": ["uuid"],
  "enabled": true
}
```

Rule types and their `config` fields:

| Type | Config fields | Trigger |
|---|---|---|
| `circuit_breaker_open` | `agent_name`, `project`, `resource` (each optional, exact or `*`) | Event-driven: fires when a matching breaker opens, resolves when that breaker closes or a run of that agent and project completes with that `provider` in its `run_complete`. One alert per agent, project and resource |
| `audit_integrity_failure` | `agent_name` (optional) | Event-driven, immediate |
| `cost_anomaly` | `threshold_usd` (float), `window_hours` (int) | Polled every 60s |
| `error_rate` | `threshold_pct` (float), `window_hours` (int), `min_runs` (int) | Polled every 60s |
| `budget_exceeded` | `budget_id` (a budget ID, or `*` for any budget) | Event-driven: fires when a budget trips, resolves when it closes |
| `tool_output_flagged` | `agent_name`, `project` (exact or `*`), `min_severity` (`low` / `medium` / `high` / `critical`, default `high`) | Event-driven: fires when an SDK scanner flags tool output at or above `min_severity`; never auto-resolves. Context: `run_id`, `agent_name`, `project`, `tool_name`, `action`, `max_severity`, `rules`, `indicators` |

**Response** `201 Created` — returns the created `AlertRuleSchema`.

#### GET /v1/alerts/rules

List all rules.

#### GET /v1/alerts/rules/{id}

Get a single rule.

#### PATCH /v1/alerts/rules/{id}

Update a rule. All fields are optional.

```json
{
  "enabled": false,
  "muted_until": "2026-03-13T09:00:00"
}
```

Setting `muted_until` suppresses notifications until that time.

- `cost_anomaly` and `error_rate`: the rule is still checked, and its alerts are recorded and resolved, but nothing is sent. The first check after the mute sends what is left: "resolved" for an alert that was sent before the mute and cleared during it, and an alert for a problem that began during the mute and is still going on, unless you acknowledged it. A problem that began and cleared during the mute is only recorded. A disabled rule sends nothing until it is enabled again.
- `circuit_breaker_open`: the same, for each circuit breaker. If the rule is disabled, a breaker that closes still resolves its alert, and "resolved" goes out once the rule is enabled again. A breaker that opens while the rule is disabled gets no alert; if it only closed for a while, its earlier alert stays open.
- Other types: something that would set off the rule during the mute is not recorded and sends no alert, also not later. The "resolved" message of a `budget_exceeded` alert is still sent during the mute.

Changing the `config` of a `cost_anomaly`, `error_rate` or `circuit_breaker_open` rule resolves its open alert (for `circuit_breaker_open`, the alerts of all its breakers), so the rule can alert for the new config. This includes an acknowledged alert. The `alert.resolved` message goes out at once, or, if the rule is muted or disabled, once that is over. Sending the same `config` again changes nothing.

Pointing a `budget_exceeded` rule at another budget resolves the open alert for the old one, and its `alert.resolved` message goes out at once, also during a mute; a disabled rule sends nothing. The alert stays open if the new `budget_id` still covers its budget, for example `*`, and that budget is still over its limit. A rule pointed at a budget that is already over its limit stays quiet until the next trip.

#### DELETE /v1/alerts/rules/{id}

Delete a rule and all its associated `AlertFiring` records.

---

### Firings

#### GET /v1/alerts/firing

List currently-firing alerts.

**Response** `200 OK`

```json
[
  {
    "id": "uuid",
    "rule_id": "uuid",
    "state": "firing",
    "fired_at": "2026-03-12T11:00:00",
    "resolved_at": null,
    "acked_at": null,
    "acked_by": null,
    "context": {"agent_name": "billing-agent", "resource": "anthropic"},
    "notifications_sent": 1
  }
]
```

`state` is `firing`, `resolved` or `acked`. A `budget_exceeded` firing whose message is not sent yet is [`pending` or `resolving`](#budget_exceeded-alerts).

#### POST /v1/alerts/firing/{id}/ack

Acknowledge a firing alert.

```json
{"comment": "Investigating — on-call eng"}
```

Sets `state = "acked"`. The alert remains visible until resolved.

An acknowledged `cost_anomaly` or `error_rate` alert does not repeat while its condition holds. When the condition clears, it resolves, and the rule can fire again. For the other types, a new event alerts even after an acknowledgement. An acknowledged `circuit_breaker_open` alert resolves, and sends its `alert.resolved` message, when its breaker closes or a run that names its provider completes. An acknowledged `budget_exceeded` alert does the same when its budget closes or is deleted, or when its rule is pointed at another budget; a disabled rule sends nothing.

---

## Budgets

Spend ceilings that stop agents. A budget covers matching agents (`project` and `agent_name`, `*` = any) over a UTC calendar period — `daily` (resets 00:00), `weekly` (Monday 00:00), or `monthly` (the 1st). Spend is what completed and unfinished runs spent in the period, so a runaway run counts before it finishes.

An unfinished run counts until the period of its last turn ends, however long it is silent, for example while it waits for an approval: the money is already spent. A crashed run that never reports its end counts the same way, so **it can hold a tripped budget closed to new model calls until the period resets or you raise the limit**. A run that continues in a later period counts there only with what it spent since the reset: 5 dollars on Monday and 1 cent on Tuesday count as 5.00 on Monday and 0.01 on Tuesday. A turn counts on the UTC day the server receives it; when the run ends, the spend since the last reset counts at the time its end event reports, but never before the server received its last turn, so a client clock that runs behind cannot move spend into a period that is over. Metrics and the `cost_anomaly` and `error_rate` alerts date the run the same way, so runs that are delivered late count when they arrive. Metrics and `cost_anomaly` alerts still count a run's whole cost when it ends.

A budget **trips** when spend reaches `limit_usd` and stays tripped until the period resets or the limit is raised above current spend. SDKs with `AgentConfig(enforce_budgets=True)` (and the Claude / OpenAI adapters with enforcement enabled) refuse the next model call while a budget covering them is tripped; [how far spend can pass the limit](cloud-quickstart.md#stop-runaway-spend) is stated in the quickstart. Budgets are re-evaluated after every ingest batch, on reads and edits, and every 60 seconds by the alert worker.

### Budget object

```json
{
  "id": "uuid",
  "name": "support daily",
  "project": "*",
  "agent_name": "support-bot",
  "period": "daily",
  "limit_usd": 200.0,
  "enabled": true,
  "spent_usd": 212.41,
  "remaining_usd": 0.0,
  "tripped": true,
  "tripped_at": "2026-09-14T14:20:11",
  "period_start": "2026-09-14T00:00:00",
  "resets_at": "2026-09-15T00:00:00"
}
```

### GET /v1/budgets

All budgets for the org with live status. **Response** `200 OK` — `{"budgets": [Budget]}`.

### POST /v1/budgets

```json
{"name": "support daily", "period": "daily", "limit_usd": 200, "agent_name": "support-bot", "project": "*", "enabled": true}
```

`name`, `period`, `limit_usd` required. **Response** `201 Created` — the budget. `400` if `period` isn't `daily`/`weekly`/`monthly` or `limit_usd` ≤ 0.

### PATCH /v1/budgets/{id}

Update any of `name`, `period`, `limit_usd`, `project`, `agent_name`, `enabled`. Re-evaluates immediately — raising the limit above current spend closes a tripped budget and resolves its alerts. **Response** `200 OK` — the budget.

### DELETE /v1/budgets/{id}

**Response** `204 No Content`. Resolves the budget's active `budget_exceeded` alerts.

### GET /v1/budgets/status

The enabled budgets covering one agent, with live status — what SDKs poll to enforce budgets.

| Param | Description |
|---|---|
| `project` | The agent's project |
| `agent_name` | The agent's name |

**Response** `200 OK` — `{"budgets": [Budget]}`.

### `budget_exceeded` alerts

Create an alert rule with `"type": "budget_exceeded"` and `"config": {"budget_id": "<id>"}` (or `"*"` for every budget). It fires once when the budget trips, with context `budget_id`, `budget_name`, `project`, `agent_name`, `period`, `limit_usd`, `spent_usd`, `resets_at`, and resolves when the budget closes. A `*` rule resolves once no budget is tripped. If the rule is disabled by then, its alert resolves without a message, also not later: close an open PagerDuty incident by hand.

If a rule fails, for example on a short database error, the worker retries only that rule every minute. Meanwhile its firing has the state `pending` (the alert is not sent yet) or `resolving` (the budget closed, but the "resolved" message is not sent yet). An alert that is still `pending` cannot be acknowledged; when the budget closes, or its rule is muted, disabled or pointed at another budget, it is removed. A rule created or unmuted while the budget is already over its limit stays quiet until the next trip. A channel that refuses a message is not a failed rule: that message is not retried every minute. A retry never repeats a message that went out: if the server stops at the very moment it sends one, that message can be lost instead.

---

## Compliance

Evidence that supports record-keeping obligations (for example EU AI Act Article 12 logging and SOC 2 audit evidence). agent-kit is not a certification and makes no claim of legal compliance.

### GET /.well-known/agentkit-signing-keys

**No authentication.** Ed25519 public keys that sign evidence bundles and deletion receipts. Retired keys stay published so older bundles keep verifying.

```json
{"keys": [{"kid": "ak-3f9a2c1d0b7e", "alg": "Ed25519", "public_key": "<base64 32 bytes>", "created_at": "2026-09-14T00:00:00", "retired_at": null, "active": true}]}
```

Verifiers should fetch keys from your agent-kit endpoint (or a pinned copy) — never trust a key supplied inside a bundle.

### GET /v1/compliance/export

A signed evidence bundle (`application/zip`) of audit runs started in `[from, to)`.

| Param | Description |
|---|---|
| `from`, `to` | ISO-8601 datetimes (UTC); required, `from` < `to` |
| `project`, `agent_name` | Optional scope filters |

| File | Contents |
|---|---|
| `manifest.json` | Format `agentkit-evidence-bundle/1`, or `/2` when the bundle holds v2 audit chains (needs an SDK newer than 0.5.1 to verify), org, scope, retention policy and active legal holds at export time, counts, SHA-256 of every other file, signing `kid` |
| `manifest.sig` | `{"kid", "alg": "Ed25519", "signature"}` over the exact `manifest.json` bytes |
| `runs.jsonl` | Run metadata: `chain_origin`, `chain_version`, `final_root_hash`, `event_count`, `integrity`, timestamps |
| `events.jsonl` | Every chain link (`prev_root`, `payload_hash`, `leaf_hash`, `timestamp`, `seq`) — hashes only |
| `verification.json` | Each chain re-verified at export time |
| `deletions.jsonl` | Signed deletion receipts for runs purged in the period |

`400` if `from >= to` or the scope holds more than 10,000 runs (narrow the range). Verify with `agent-kit verify` (`pip install agent-kit-ai[compliance]`).

### GET /v1/compliance/retention · PUT /v1/compliance/retention (admin key)

```json
{"tier": "free", "audit_retention_days": null, "source": "default", "configurable": true}
```

`null` means no limit: audit data is kept until the org sets one. This is the default on every tier.
`PUT {"audit_retention_days": 1..2555}` sets a limit (`source` becomes `override`), and `null` removes it. Out of range returns `400`.

`PUT` returns `403` without an [admin key](#authentication).

**Setting a limit deletes data.** Within about a minute the worker starts to delete every run older than the limit, except runs under a legal hold. Age counts from when a run completed or was received, whichever is later. Only a signed receipt remains. Retention applies to audit runs and events only; purging requires the worker (`python -m app.worker`, or `ENABLE_ALERT_WORKER=1` on the API in local development).

### Legal holds

- `GET /v1/compliance/holds` — `{"holds": [{"id", "project", "run_id", "reason", "created_at", "released_at"}]}`
- `POST /v1/compliance/holds` — `{"project": "claims", "reason": "case #4471"}` or `{"run_id": "…", "reason": "…"}`; exactly one scope (`400` otherwise, `404` for an unknown run)
- `POST /v1/compliance/holds/{id}/release`

Both `POST` routes need an [admin key](#authentication) (`403` otherwise).

Active holds block retention purges of matching runs.

### GET /v1/compliance/deletions

`?from=&to=` (on `deleted_at`). Each receipt records `run_id, org_id, project, agent_name, final_root_hash, event_count, chain_origin, started_at, completed_at, deleted_at, reason` plus `kid` and `signature`. The signature covers `json.dumps(<those fields>, sort_keys=True, separators=(",", ":"))` encoded as UTF-8, datetimes ISO-8601 or `null`.

---

## Support

### GET /v1/support/sla

Return the SLA definition for the authenticated org's current tier.

**Response** `200 OK`

```json
{
  "tier": "pro",
  "p1_response_hours": 4,
  "p2_response_hours": 8,
  "p3_response_hours": 24,
  "p1_coverage": "business_hours",
  "p2_coverage": "business_hours",
  "p3_coverage": "business_hours",
  "max_contacts": 3
}
```

SLA matrix:

| Tier | P1 | P2 | P3 | Coverage | Max contacts |
|---|---|---|---|---|---|
| `free` | — | — | — | none | — |
| `pro` | 4h | 8h | 24h | business hours | 3 |
| `enterprise` | 1h | 4h | 24h | 24/7 (P1) | unlimited |

---

### GET /v1/support/context

Rich operational snapshot for support sidebar widgets. Aggregates fleet state across all tables.

**Query parameters**

| Param | Type | Default | Description |
|---|---|---|---|
| `period_hours` | int | 24 | Lookback window (1–168) |

`period_hours` limits `metrics`, `alerts`, `audit`, `agents` and `circuit_breaker.recent_events`. The breaker states in `agents[].circuit_breaker_state` and `circuit_breaker.open_agents` do not depend on it: they are worked out as in [`GET /v1/metrics/agents`](#get-v1metricsagents), so a breaker without any event for 7 days is ignored.

**Response** `200 OK`

```json
{
  "org_id": "uuid",
  "org_name": "Acme Corp",
  "tier": "enterprise",
  "sla": { ... },
  "period_hours": 24,
  "generated_at": "2026-03-12T14:30:00",
  "metrics": {
    "total_runs": 1420,
    "runs_success": 1398,
    "runs_error": 22,
    "error_rate_pct": 1.55,
    "total_cost_usd": 14.28,
    "total_input_tokens": 4200000,
    "total_output_tokens": 1800000,
    "active_runs": 3,
    "agents_seen": 5
  },
  "circuit_breaker": {
    "open_agents": ["billing-agent"],
    "recent_events": [
      {"agent_name": "billing-agent", "resource": "anthropic", "prev_state": "closed", "new_state": "open", "failure_count": 5, "occurred_at": "..."}
    ]
  },
  "alerts": {
    "firing_count": 1,
    "recent_firings": [
      {"id": "uuid", "rule_name": "CB open", "state": "firing", "fired_at": "...", "resolved_at": null, "context": {...}}
    ]
  },
  "audit": {
    "total_runs": 1420,
    "verified_runs": 1415,
    "failed_runs": 2,
    "pending_runs": 3
  },
  "agents": [
    {
      "agent_name": "billing-agent",
      "project": "production",
      "runs_total": 1420,
      "error_rate_pct": 1.55,
      "total_cost_usd": 9.42,
      "circuit_breaker_state": "open",
      "last_seen": "2026-03-12T13:58:00"
    }
  ]
}
```

---

### PATCH /v1/support/tier

Update the org's plan metadata. Needs an [admin key](#authentication) (`403` otherwise). `tier` must be the org's
current tier: a different one is `403`, since the tier changes only through a payment or the operator
(`agentkit-server set-tier`).

```json
{
  "tier": "enterprise",
  "plan_metadata": {
    "cse_name": "Jane Smith",
    "slack_channel": "#agentkit-support-acme",
    "contract_id": "ENT-0042"
  }
}
```

Valid tiers: `free`, `pro`, `enterprise`.

**Response** `200 OK`

```json
{
  "org_id": "uuid",
  "tier": "enterprise",
  "plan_metadata": {"cse_name": "Jane Smith", ...},
  "sla": { ... }
}
```

---

## Health

### GET /

Unauthenticated service pointer:

```json
{"service": "agent-kit Cloud", "version": "0.1.0", "docs": "/docs", "health": "/healthz", "source": "https://github.com/maco144/agent-kit"}
```

### GET /healthz

Unauthenticated health check. Runs `SELECT 1` against the database: `200 OK` with `{"status": "ok"}` when it answers, `503 Service Unavailable` with `{"status": "unavailable", "database": "unreachable"}` when it cannot be reached within 3 seconds.

---

## Webhook body

A webhook channel receives a `POST` with this JSON when an alert fires (`alert.firing`) or resolves (`alert.resolved`):

```json
{
  "event": "alert.firing",
  "alert_id": "uuid",
  "rule_name": "CB open — any agent",
  "type": "circuit_breaker_open",
  "agent_name": "billing-agent",
  "project": "prod",
  "fired_at": "2026-03-12T11:00:00",
  "context": {"agent_name": "billing-agent", "project": "prod", "resource": "anthropic", "failure_count": 5, "occurred_at": "2026-03-12T11:00:00"}
}
```

Creating or testing a channel sends the event `alert.test`, with `type` `test` and no `alert_id`.

For `circuit_breaker_open`, `agent_name` and `project` are those of the breaker, also if the rule covers all agents or projects. `agent_name` is empty if the SDK reported none; the other channels then show `unnamed`. Slack, the email subject and the PagerDuty title name the breaker's agent, project and resource too. For other types, both fields repeat the rule's `config`, with `*` if it does not set them; what set off the alert is in `context`.

---

## Webhook signatures

When a webhook channel is configured with a `secret`, every delivery includes:

```
X-AgentKit-Signature: sha256=<hex-digest>
```

To verify:

```python
import hmac, hashlib

def verify_webhook(body: bytes, signature: str, secret: str) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
```

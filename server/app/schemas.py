"""Pydantic v2 request/response schemas for the API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


class IngestResponse(BaseModel):
    accepted: int
    refused: int = 0  # events of runs that cannot count under the org's monthly run limit (app/plans.py)
    message: str = "ok"


# ---------------------------------------------------------------------------
# Audit runs
# ---------------------------------------------------------------------------


class AuditEventSchema(BaseModel):
    seq: int
    event_id: str
    event_type: str
    actor: str
    payload_hash: str
    prev_root: str
    leaf_hash: str
    timestamp: datetime
    verified: bool

    model_config = {"from_attributes": True}


class AuditRunSummary(BaseModel):
    run_id: str
    agent_name: str
    project: str
    event_count: int
    started_at: datetime | None
    completed_at: datetime | None
    integrity: str
    chain_origin: str = "client"
    chain_version: int | None = None  # 1 = weaker format: tool names and event ids are not covered
    final_root_hash: str

    model_config = {"from_attributes": True}


class AuditRunDetail(AuditRunSummary):
    events: list[AuditEventSchema] = Field(default_factory=list)


class AuditRunList(BaseModel):
    runs: list[AuditRunSummary]
    next_cursor: str | None
    total: int


class AuditEventList(BaseModel):
    events: list[AuditEventSchema]
    next_cursor: str | None
    total: int


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


class VerifySuccess(BaseModel):
    run_id: str
    verified: bool = True
    chain_version: int  # 1 = weaker format: tool names and event ids are not covered
    event_count: int
    final_root_hash: str
    verified_at: datetime


class VerifyFailure(BaseModel):
    run_id: str
    verified: bool = False
    reason: str
    broken_at_seq: int | None  # None when no single event is to blame
    broken_at_event_id: str
    expected_leaf_hash: str
    stored_leaf_hash: str
    verified_at: datetime


# ---------------------------------------------------------------------------
# Fleet Dashboard — metrics
# ---------------------------------------------------------------------------


class MetricsWindow(BaseModel):
    from_: datetime = Field(alias="from")
    to: datetime

    model_config = {"populate_by_name": True}


class MetricsSummary(BaseModel):
    window: dict[str, str]
    total_runs: int
    runs_success: int
    runs_error: int
    error_rate_pct: float
    total_cost_usd: float
    total_input_tokens: int
    total_output_tokens: int
    active_runs: int
    agents_count: int
    projects: list[str]


class CostDataPoint(BaseModel):
    bucket: datetime
    cost_usd: float
    input_tokens: int
    output_tokens: int


class CostSeries(BaseModel):
    label: str
    project: str
    data: list[CostDataPoint]
    total_cost_usd: float


class CostResponse(BaseModel):
    group_by: str
    resolution: str
    series: list[CostSeries]


class RunsDataPoint(BaseModel):
    bucket: datetime
    runs_total: int
    runs_success: int
    runs_error: int
    avg_turns: float
    avg_duration_ms: int


class RunsSeries(BaseModel):
    label: str
    data: list[RunsDataPoint]


class RunsResponse(BaseModel):
    resolution: str
    series: list[RunsSeries]


class AgentSummary(BaseModel):
    agent_name: str
    project: str
    models_used: list[str]
    runs_total: int
    error_rate_pct: float
    total_cost_usd: float
    avg_cost_per_run_usd: float
    avg_turns: float
    circuit_breaker_state: str
    last_seen: datetime | None


class AgentsResponse(BaseModel):
    agents: list[AgentSummary]


class CBEventDetail(BaseModel):
    prev_state: str
    new_state: str
    failure_count: int
    occurred_at: datetime
    duration_open_ms: int | None = None


class CBAgentDetail(BaseModel):
    agent_name: str
    project: str
    resource: str
    current_state: str
    events: list[CBEventDetail]


class CircuitBreakerResponse(BaseModel):
    agents: list[CBAgentDetail]


class ActiveRunDetail(BaseModel):
    run_id: str
    agent_name: str
    project: str
    model: str
    started_at: datetime
    elapsed_ms: int
    turns_so_far: int
    cost_so_far_usd: float
    tokens_so_far: int

    model_config = {"from_attributes": True}


class ActiveRunsResponse(BaseModel):
    active_runs: list[ActiveRunDetail]
    count: int


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------


class AlertChannelSchema(BaseModel):
    id: str
    name: str
    type: str
    config: dict[str, Any]
    created_at: datetime

    model_config = {"from_attributes": True}


class AlertRuleSchema(BaseModel):
    id: str
    name: str
    type: str
    config: dict[str, Any]
    enabled: bool
    channel_ids: list[str]
    muted_until: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AlertFiringSchema(BaseModel):
    id: str
    rule_id: str
    state: str
    fired_at: datetime
    resolved_at: datetime | None
    acked_at: datetime | None
    acked_by: str | None
    context: dict[str, Any]
    notifications_sent: int

    model_config = {"from_attributes": True}


class CreateChannelRequest(BaseModel):
    name: str
    type: str  # email | slack | pagerduty | webhook
    config: dict[str, Any] = Field(default_factory=dict)


class CreateChannelResponse(BaseModel):
    channel: AlertChannelSchema
    test_sent: bool


class CreateRuleRequest(BaseModel):
    name: str
    type: str
    config: dict[str, Any] = Field(default_factory=dict)
    channel_ids: list[str] = Field(default_factory=list)
    enabled: bool = True


class UpdateRuleRequest(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None
    channel_ids: list[str] | None = None
    muted_until: datetime | None = None


class AckFiringRequest(BaseModel):
    comment: str | None = None


# ---------------------------------------------------------------------------
# Support context (sidebar widget)
# ---------------------------------------------------------------------------


class SLADefinition(BaseModel):
    tier: str
    p1_response_hours: int | None  # None = no SLA
    p2_response_hours: int | None
    p3_response_hours: int | None
    p1_coverage: str   # "24/7" | "business_hours" | "none"
    p2_coverage: str
    p3_coverage: str
    max_contacts: int | None  # None = unlimited


class SupportMetricsSummary(BaseModel):
    total_runs: int
    runs_success: int
    runs_error: int
    error_rate_pct: float
    total_cost_usd: float
    total_input_tokens: int
    total_output_tokens: int
    active_runs: int
    agents_seen: int


class CBStatusSummary(BaseModel):
    open_agents: list[str]       # agents with an open breaker in any project
    recent_events: list[dict]    # last N CB events


class AlertStatusSummary(BaseModel):
    firing_count: int
    recent_firings: list[dict]


class AuditStatusSummary(BaseModel):
    total_runs: int
    verified_runs: int
    failed_runs: int
    pending_runs: int


class AgentStatusRow(BaseModel):
    agent_name: str
    project: str
    runs_total: int
    error_rate_pct: float
    total_cost_usd: float
    circuit_breaker_state: str
    last_seen: datetime | None


class SupportContext(BaseModel):
    org_id: str
    org_name: str
    tier: str
    sla: SLADefinition
    period_hours: int
    metrics: SupportMetricsSummary
    circuit_breaker: CBStatusSummary
    alerts: AlertStatusSummary
    audit: AuditStatusSummary
    agents: list[AgentStatusRow]
    generated_at: datetime


class UpdateTierRequest(BaseModel):
    tier: str  # free | pro | enterprise
    plan_metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------


class CreateBudgetRequest(BaseModel):
    name: str
    period: str
    limit_usd: float
    project: str = "*"
    agent_name: str = "*"
    enabled: bool = True


class UpdateBudgetRequest(BaseModel):
    name: str | None = None
    period: str | None = None
    limit_usd: float | None = None
    project: str | None = None
    agent_name: str | None = None
    enabled: bool | None = None


class BudgetOut(BaseModel):
    id: str
    name: str
    project: str
    agent_name: str
    period: str
    limit_usd: float
    enabled: bool
    spent_usd: float
    remaining_usd: float
    tripped: bool
    tripped_at: datetime | None
    period_start: datetime
    resets_at: datetime


class BudgetList(BaseModel):
    budgets: list[BudgetOut]


# ---------------------------------------------------------------------------
# Compliance
# ---------------------------------------------------------------------------


class RetentionOut(BaseModel):
    tier: str
    audit_retention_days: int | None  # None = kept until a limit is set
    source: str  # override | default
    configurable: bool


class UpdateRetentionRequest(BaseModel):
    audit_retention_days: int | None


class CreateHoldRequest(BaseModel):
    project: str | None = None
    run_id: str | None = None
    reason: str


class HoldOut(BaseModel):
    id: str
    project: str | None
    run_id: str | None
    reason: str
    created_at: datetime
    released_at: datetime | None

    model_config = {"from_attributes": True}


class HoldList(BaseModel):
    holds: list[HoldOut]


class DeletionReceiptOut(BaseModel):
    id: str
    run_id: str
    org_id: str
    project: str
    agent_name: str
    final_root_hash: str
    event_count: int
    chain_origin: str
    started_at: datetime | None
    completed_at: datetime | None
    deleted_at: datetime
    reason: str
    kid: str
    signature: str

    model_config = {"from_attributes": True}


class DeletionList(BaseModel):
    deletions: list[DeletionReceiptOut]

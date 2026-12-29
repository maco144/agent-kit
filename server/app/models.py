"""SQLAlchemy ORM models for agent-kit Cloud."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    case,
    false,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import JSON

from app.database import Base

# The most tokens one model call may report. The 64-bit totals hold 4 billion such calls.
MAX_CALL_TOKENS = 2**31 - 1
BIG_TOTAL = BigInteger().with_variant(Integer, "sqlite")  # SQLite's INTEGER already holds 64 bits


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.utcnow()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    tier: Mapped[str] = mapped_column(
        String(16), nullable=False, default="free"
    )  # free | pro | enterprise
    plan_metadata: Mapped[dict] = mapped_column(
        JSON, nullable=False, default=dict
    )  # CSE name, slack channel, custom SLA terms, etc.
    audit_retention_days: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )  # None = no automatic deletion
    # Hosted plan limits (app/plans.py) apply only once the operator switches them on for the org
    limits_on: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)

    api_keys: Mapped[list[ApiKey]] = relationship("ApiKey", back_populates="organization")
    audit_runs: Mapped[list[AuditRun]] = relationship("AuditRun", back_populates="organization")


class ApiKey(Base):
    """
    Stores a SHA-256 hash of the API key (never the key itself).
    The prefix (first 12 chars) is stored plaintext for identification.
    """
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)  # e.g. "akt_live_a3f9"
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ingest", server_default="ingest"
    )  # ingest | admin (may also change plan metadata, retention and legal holds)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    organization: Mapped[Organization] = relationship("Organization", back_populates="api_keys")

    __table_args__ = (Index("ix_api_keys_key_hash", "key_hash"),)


# ---------------------------------------------------------------------------
# Audit Trail
# ---------------------------------------------------------------------------


class AuditRun(Base):
    """One record per Agent.run() call that flushed audit events."""
    __tablename__ = "audit_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    genesis_root: Mapped[str] = mapped_column(String(64), nullable=False, default="0" * 64)
    final_root_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    integrity: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending"
    )  # verified | failed | pending
    chain_origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="client"
    )  # client (built by the SDK) | ingest (built from OTLP spans)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)

    @property
    def chain_version(self) -> int | None:
        """Audit chain format: 2, or 1 (weaker: actor and event_id not covered). None before any event."""
        from app.audit_chain import chain_version

        return chain_version(self.genesis_root) if self.event_count else None

    organization: Mapped[Organization] = relationship("Organization", back_populates="audit_runs")
    events: Mapped[list[AuditEvent]] = relationship(
        "AuditEvent", back_populates="run", order_by="AuditEvent.seq"
    )

    __table_args__ = (
        UniqueConstraint("org_id", "run_id", name="uq_audit_runs_org_run"),
        Index("ix_audit_runs_org_id", "org_id"),
    )


class AuditEvent(Base):
    """One record per AuditEventRecord in the chain. Append-only."""
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prev_root: Mapped[str] = mapped_column(String(64), nullable=False)
    leaf_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    run: Mapped[AuditRun] = relationship("AuditRun", back_populates="events")

    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "run_id"], ["audit_runs.org_id", "audit_runs.run_id"], name="fk_audit_events_run"
        ),
        UniqueConstraint("org_id", "run_id", "seq", name="uq_audit_events_org_run_seq"),
        UniqueConstraint("org_id", "event_id", name="uq_audit_events_org_event"),
        Index("ix_audit_events_org_event_type", "org_id", "event_type"),
        Index("ix_audit_events_leaf_hash", "leaf_hash"),
    )


# ---------------------------------------------------------------------------
# Fleet Dashboard — metrics pipeline tables
# ---------------------------------------------------------------------------


class ActiveRunCache(Base):
    """
    In-progress runs. Populated on run_start (or the first turn after a failed run
    is resumed), updated on turn_complete, deleted on run_complete / run_error. The row of a run that never
    ends stays: fleet budgets count it until the period of its last turn ends (app.runs.active_since), the live
    view shows it for 1 hour after its last activity (app.runs.is_active).
    """
    __tablename__ = "active_run_cache"

    org_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    prompt_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    turns_so_far: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)
    cost_so_far_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # The part of cost_so_far_usd spent before the day of the last turn: budgets count it on those days
    booked_cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failure_message: Mapped[str | None] = mapped_column(String(500), nullable=True)

    @hybrid_property
    def unbooked_cost_usd(self) -> float:
        """What the run spent on the day of its last turn; a correction of earlier spend cannot make it negative."""
        return max(0.0, self.cost_so_far_usd - self.booked_cost_usd)

    @unbooked_cost_usd.inplace.expression
    @classmethod
    def _unbooked_cost_usd(cls) -> ColumnElement[float]:
        cost = cls.cost_so_far_usd - cls.booked_cost_usd
        return case((cost > 0, cost), else_=0.0)


class AgentMetricSnapshot(Base):
    """
    One-minute aggregation bucket per (org, project, agent_name, model).
    Runs are accumulated via upsert on run_complete / run_error.
    """
    __tablename__ = "agent_metric_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    bucket: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # truncated to minute
    runs_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    runs_success: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    runs_error: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # Budgets count cost_usd plus this: a run's whole cost is in the bucket it ended in, and this moves the
    # part spent on earlier days to those days
    budget_shift_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_turns: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)
    total_duration_ms: Mapped[int] = mapped_column(BIG_TOTAL, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint(
            "org_id", "project", "agent_name", "model", "bucket",
            name="uq_metric_snapshot_key",
        ),
        Index("ix_metric_snapshots_org_bucket", "org_id", "bucket"),
        Index("ix_metric_snapshots_org_agent_bucket", "org_id", "project", "agent_name", "bucket"),
    )


class CircuitBreakerEvent(Base):
    """One record per circuit breaker state transition."""
    __tablename__ = "circuit_breaker_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    resource: Mapped[str] = mapped_column(String(128), nullable=False)
    prev_state: Mapped[str] = mapped_column(String(16), nullable=False)
    new_state: Mapped[str] = mapped_column(String(16), nullable=False)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_cb_events_org_agent_time", "org_id", "agent_name", "occurred_at"),
        Index("ix_cb_events_org_state", "org_id", "new_state", "occurred_at"),
    )


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------


class AlertChannel(Base):
    """A notification destination (Slack, PagerDuty, webhook, email)."""
    __tablename__ = "alert_channels"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)   # email|slack|pagerduty|webhook
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)

    __table_args__ = (
        Index("ix_alert_channels_org", "org_id"),
    )


class AlertRule(Base):
    """An alert rule: type + config + which channels to notify."""
    __tablename__ = "alert_rules"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    # circuit_breaker_open | cost_anomaly | error_rate | audit_integrity_failure
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    channel_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    muted_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        Index("ix_alert_rules_org_type", "org_id", "type", "enabled"),
    )


class AlertFiring(Base):
    """One row per alert instance. Created on fire, updated on resolve/ack."""
    __tablename__ = "alert_firings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    rule_id: Mapped[str] = mapped_column(String(36), ForeignKey("alert_rules.id"), nullable=False)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="firing")
    # firing | resolved | acked; a budget alert whose message is not sent yet: pending | resolving
    fired_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    context: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    notifications_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # alert.firing | alert.resolved: the message that is not sent yet, because the rule is muted or disabled (HELD_TYPES
    # in the evaluator) or because the worker is sending it right now. alert.sending: ingest is sending the alert
    held_event: Mapped[str | None] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("ix_alert_firings_rule_state", "rule_id", "state"),
        Index("ix_alert_firings_org_state", "org_id", "state", "fired_at"),
    )


# ---------------------------------------------------------------------------
# Budgets (cost circuit breaker)
# ---------------------------------------------------------------------------


class Budget(Base):
    """A spend ceiling for matching agents over a UTC calendar period."""
    __tablename__ = "budgets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False, default="*")
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False, default="*")
    period: Mapped[str] = mapped_column(String(16), nullable=False)  # daily | weekly | monthly
    limit_usd: Mapped[float] = mapped_column(Float, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    tripped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now, nullable=False)

    __table_args__ = (
        Index("ix_budgets_org_enabled", "org_id", "enabled"),
    )


# ---------------------------------------------------------------------------
# Compliance: signing keys, legal holds, deletion receipts
# ---------------------------------------------------------------------------


class SigningKey(Base):
    """Ed25519 keys that sign evidence bundles and deletion receipts. Never deleted."""
    __tablename__ = "signing_keys"

    kid: Mapped[str] = mapped_column(String(64), primary_key=True)
    public_key: Mapped[str] = mapped_column(String(64), nullable=False)
    private_key: Mapped[str | None] = mapped_column(String(128), nullable=True)  # None for env keys
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # env | generated
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LegalHold(Base):
    """Blocks retention purges for a project or a single run until released."""
    __tablename__ = "legal_holds"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (Index("ix_legal_holds_org_released", "org_id", "released_at"),)


class DeletionReceipt(Base):
    """Signed proof that an audit run existed and was disposed of. Never purged."""
    __tablename__ = "deletion_receipts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    final_root_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    chain_origin: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    kid: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)

    __table_args__ = (Index("ix_deletion_receipts_org_deleted", "org_id", "deleted_at"),)


# ---------------------------------------------------------------------------
# Hosted plans
# ---------------------------------------------------------------------------


class RunUsage(Base):
    """Runs an org started in one calendar month (UTC), counted at the run's first event. See app/plans.py."""
    __tablename__ = "run_usage"

    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)  # "2026-12"
    runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


# ---------------------------------------------------------------------------
# Raw event log (all event types, for dashboard / metrics pipeline)
# ---------------------------------------------------------------------------


class CloudEventLog(Base):
    """Raw append-only log of every CloudEvent received from the SDK."""
    __tablename__ = "cloud_event_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_name: Mapped[str] = mapped_column(String(255), nullable=False)
    project: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("org_id", "event_id", name="uq_cloud_event_log_org_event"),
        Index("ix_cloud_event_log_org_run", "org_id", "run_id"),
        Index("ix_cloud_event_log_org_type", "org_id", "event_type"),
    )


class RunCount(Base):
    """
    A run's events since it last counted toward its org's month. A run counts again in a new month and after
    plans.EVENTS_PER_RUN events. See app/plans.py.
    """
    __tablename__ = "run_counts"

    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    month: Mapped[str | None] = mapped_column(String(7), nullable=True)  # when it last counted; None: never
    events: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    finishing: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # finishing events let in uncounted


# ---------------------------------------------------------------------------
# Billing (app/billing.py). Never read from organizations.plan_metadata, which an admin key can write.
# ---------------------------------------------------------------------------


class BillingAccount(Base):
    """One org's Square checkout and subscription: Square's ids, dates and the state worked out from them."""
    __tablename__ = "billing_accounts"

    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), primary_key=True)
    record: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now, onupdate=_now)


class BillingPayment(Base):
    """A Square payment that counted for an org. The primary key lets a payment count once, for one org."""
    __tablename__ = "billing_payments"

    payment_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)

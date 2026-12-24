"""Checkpoint models for durable runs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from agent_kit.types import AuditEventRecord, Message, PendingApproval, ToolResult, Turn

RunStatus = Literal["running", "suspended", "completed", "failed"]
CHECKPOINT_SCHEMA_VERSION = 2  # 2: v2 audit chains, audit_root_hash


class PendingTurn(BaseModel):
    """A model turn whose tool calls are not all resolved yet."""

    turn: Turn
    reported: bool = False  # turn_complete was sent; False in checkpoints from 0.5.1 and older
    results: dict[str, ToolResult] = Field(default_factory=dict)  # call_id → final (post-hook) result
    started: list[str] = Field(default_factory=list)  # call_ids whose tool execution began
    approvals: list[PendingApproval] = Field(default_factory=list)  # calls awaiting a decision
    delegated_cost_usd: dict[str, float] = Field(default_factory=dict)  # call_id → child spend added to the run
    delegated_tokens: dict[str, int] = Field(default_factory=dict)
    delegated_root_hash: dict[str, str] = Field(default_factory=dict)  # call_id → completed child's audit root


class RunCheckpoint(BaseModel):
    """Everything needed to continue a run in another process."""

    schema_version: int = CHECKPOINT_SCHEMA_VERSION
    run_id: str
    version: int
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    prompt: str
    context: dict[str, Any]
    output_type_name: str | None
    messages: list[Message]
    turns: list[Turn]
    turn_count: int
    run_cost_usd: float
    invalid_answers: int
    native_output: bool
    last_prompt_tokens: int
    last_prompt_chars: int
    audit_events: list[AuditEventRecord]
    audit_root_hash: str | None = None  # None on checkpoints written by agent-kit <= 0.5.1
    pending: PendingTurn | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    parent_run_id: str | None = None  # set on delegated (child) runs
    parent_call_id: str | None = None


class RunSummary(BaseModel):
    run_id: str
    status: RunStatus
    updated_at: datetime
    pending_approvals: int

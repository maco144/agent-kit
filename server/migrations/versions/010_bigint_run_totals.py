"""Turn and duration totals become 64-bit too. A total above 2147483647 did not fit, and its run was lost.

About 600 one-hour runs of one agent that end in the same minute reach that many milliseconds.
Existing rows keep their values. As in 009, PostgreSQL rewrites agent_metric_snapshots and blocks it until the
migration commits, so run both in one upgrade with the API and worker stopped.
SQLite integers already hold 64 bits, so nothing changes there.

Revision ID: 010
Revises: 009
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def _set_type(sql_type: str) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    # One statement for both columns: alter_column twice would rewrite the table twice
    op.execute(f"ALTER TABLE agent_metric_snapshots ALTER total_turns TYPE {sql_type},"
               f" ALTER total_duration_ms TYPE {sql_type}")


def upgrade() -> None:
    _set_type("BIGINT")


def downgrade() -> None:
    # Fails and changes nothing if a stored total no longer fits in 32 bits
    _set_type("INTEGER")

"""Token totals become 64-bit. A total above 2147483647 did not fit, and its run or turn was lost.

Existing rows keep their values. PostgreSQL rewrites both tables and blocks reads and writes on them until the
migration commits: measured at 0.5 s for 100,000 rows in agent_metric_snapshots and 5 s for 1 million (530 MB).
Stop the API and worker first: a running one can lose an event or deadlock with the migration.
SQLite integers already hold 64 bits, so nothing changes there.

Revision ID: 009
Revises: 008
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

revision = "009"
down_revision = "008"
branch_labels = None
depends_on = None


def _set_type(sql_type: str) -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    for table in ("active_run_cache", "agent_metric_snapshots"):
        # One statement for both columns: alter_column twice would rewrite the table twice
        op.execute(f"ALTER TABLE {table} ALTER input_tokens TYPE {sql_type}, ALTER output_tokens TYPE {sql_type}")


def upgrade() -> None:
    _set_type("BIGINT")


def downgrade() -> None:
    # Fails and changes nothing if a stored total no longer fits in 32 bits
    _set_type("INTEGER")

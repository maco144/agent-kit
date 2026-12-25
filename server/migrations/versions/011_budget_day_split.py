"""Fleet budgets count a run's spend on the day it was spent, also when the run goes on after a reset.

Two new columns, both 0 for existing rows, so every stored number keeps its meaning:
- active_run_cache.booked_cost_usd: the part of the run's cost spent before the day of its last turn.
- agent_metric_snapshots.budget_shift_usd: added to cost_usd by budgets only. Metrics and cost alerts keep
  counting the whole cost when the run ends.

A run under way during the upgrade has nothing booked: all it spent so far counts on the day of its last turn
before the upgrade, or the day it started if the server was 0.5.2 or older, which did not record that time for
SDK runs. From its next turn on a later day, only the new spend counts there.
Adding a column with a constant default does not rewrite the table on PostgreSQL 11 or later.

Revision 010 is reserved for another change. Whichever is merged second continues from the other.

Revision ID: 011
Revises: 009
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "011"
down_revision = "009"
branch_labels = None
depends_on = None

_COLUMNS = (("active_run_cache", "booked_cost_usd"), ("agent_metric_snapshots", "budget_shift_usd"))


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.add_column(table, sa.Column(column, sa.Float, nullable=False, server_default="0"))


def downgrade() -> None:
    # Total costs stay. Budgets count a run's whole cost in the period it ends in again
    for table, column in reversed(_COLUMNS):
        op.drop_column(table, column)

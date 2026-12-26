"""Close the acknowledged budget_exceeded alerts whose budget closed before the upgrade, without a message.

From now on an acknowledged budget alert sends "resolved" when its budget closes. Before, it stayed open for good,
also after its budget closed, so the first close after the upgrade would send a late "resolved" for each of these.
One whose budget is still over its limit, in the trip that set it off, stays open and resolves when that budget closes.
The downgrade keeps them resolved.

Revision ID: 013
Revises: 012
Create Date: 2026-12-26
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None

rules = sa.table("alert_rules", sa.column("id", sa.String), sa.column("type", sa.String))
firings = sa.table(
    "alert_firings", sa.column("id", sa.String), sa.column("rule_id", sa.String), sa.column("state", sa.String),
    sa.column("fired_at", sa.DateTime), sa.column("resolved_at", sa.DateTime), sa.column("context", sa.JSON),
)
budgets = sa.table("budgets", sa.column("id", sa.String), sa.column("tripped_at", sa.DateTime))


def upgrade() -> None:
    conn = op.get_bind()
    over = sa.select(budgets.c.id, budgets.c.tripped_at).where(budgets.c.tripped_at.is_not(None))
    tripped = dict(conn.execute(over).tuples().all())
    acked = conn.execute(
        sa.select(firings.c.id, firings.c.fired_at, firings.c.context)
        .join(rules, rules.c.id == firings.c.rule_id)
        .where(rules.c.type == "budget_exceeded", firings.c.state == "acked", firings.c.resolved_at.is_(None))
    )
    # Stale unless its budget is still in the trip that set it off
    stale = [firing_id for firing_id, fired_at, context in acked
             if fired_at < tripped.get((context or {}).get("budget_id"), datetime.max)]
    if stale:
        conn.execute(
            firings.update().where(firings.c.id.in_(stale)).values(state="resolved", resolved_at=datetime.utcnow())
        )


def downgrade() -> None:
    pass

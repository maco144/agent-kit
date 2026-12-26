"""Close the acknowledged budget_exceeded alerts from before the upgrade, without a message.

From now on an acknowledged budget alert sends "resolved" when its budget closes. Before, it stayed open for good,
also after its budget closed, so the first close after the upgrade would send a late "resolved" for each of them.
They get a resolved_at and keep the state "acked". The downgrade keeps them closed: the old code ignores resolved_at
on these alerts.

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


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE alert_firings SET resolved_at = :now WHERE state = 'acked' AND resolved_at IS NULL"
            " AND rule_id IN (SELECT id FROM alert_rules WHERE type = 'budget_exceeded')"
        ),
        {"now": datetime.utcnow()},  # UTC like the app, whatever the database's time zone
    )


def downgrade() -> None:
    pass

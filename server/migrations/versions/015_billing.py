"""Run counts per run (a run counts again after a set number of events or in a new month), and billing tables.

Revision ID: 015
Revises: 014
Create Date: 2026-12-28
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_counts",
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), primary_key=True),
        sa.Column("run_id", sa.String(36), primary_key=True),
        sa.Column("month", sa.String(7), nullable=True),
        sa.Column("events", sa.Integer, nullable=False, server_default="0"),
        sa.Column("finishing", sa.Integer, nullable=False, server_default="0"),
    )
    # Runs already seen this month were counted then: they keep that count instead of counting again
    now = datetime.utcnow()
    op.get_bind().execute(
        sa.text(
            "INSERT INTO run_counts (org_id, run_id, month, events, finishing)"
            " SELECT DISTINCT l.org_id, l.run_id, :month, 0, 0 FROM cloud_event_log l"
            " JOIN organizations o ON o.id = l.org_id WHERE l.run_id <> '' AND l.received_at >= :start"
        ),
        {"month": now.strftime("%Y-%m"), "start": now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)},
    )
    op.create_table(
        "billing_accounts",
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), primary_key=True),
        sa.Column("record", sa.JSON, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "billing_payments",
        sa.Column("payment_id", sa.String(64), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("billing_payments")
    op.drop_table("billing_accounts")
    op.drop_table("run_counts")

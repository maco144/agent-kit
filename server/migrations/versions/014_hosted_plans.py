"""Hosted plans: organizations.limits_on (off for every existing org) and the monthly run_usage count.

Revision ID: 014
Revises: 013
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("limits_on", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "run_usage",
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), primary_key=True),
        sa.Column("month", sa.String(7), primary_key=True),
        sa.Column("runs", sa.Integer, nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_table("run_usage")
    op.drop_column("organizations", "limits_on")

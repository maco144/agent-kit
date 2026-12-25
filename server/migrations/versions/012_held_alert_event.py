"""A firing remembers the message its rule held back while muted: alert_firings.held_event.

NULL for existing rows: nothing is held back. Adding a nullable column does not rewrite the table.

Revision ID: 012
Revises: 011
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("alert_firings", sa.Column("held_event", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("alert_firings", "held_event")

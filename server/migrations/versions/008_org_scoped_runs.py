"""Run and event ids are unique per organization; API keys get a scope.

Existing keys become ingest keys. No row is dropped. Older servers could store one organization's audit
events under another's run: those events move to a run of their own organization, and both runs become pending.

Revision ID: 008
Revises: 007
Create Date: 2026-12-24
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None

# Migrations 001 and 002 left these constraints unnamed. PostgreSQL named them like this; the convention gives
# them the same names on SQLite, where a batch rebuilds the table.
_NAMES = {
    "uq": "%(table_name)s_%(column_0_name)s_key",
    "fk": "%(table_name)s_%(column_0_name)s_fkey",
    "pk": "%(table_name)s_pkey",
}


def _batch(table: str):  # type: ignore[no-untyped-def]
    return op.batch_alter_table(table, naming_convention=_NAMES)


def _give_stray_events_their_own_run() -> None:
    runs = sa.table("audit_runs", *map(sa.column, (
        "id", "org_id", "project", "agent_name", "run_id", "genesis_root", "final_root_hash", "event_count",
        "integrity", "chain_origin", "created_at",
    )))
    events = sa.table("audit_events", *map(sa.column, ("org_id", "run_id", "leaf_hash")))
    conn = op.get_bind()

    def owned(org_id: str, run_id: str) -> list[str]:
        query = sa.select(events.c.leaf_hash).where(events.c.org_id == org_id, events.c.run_id == run_id)
        return list(conn.execute(query).scalars())

    strays = conn.execute(
        sa.select(events.c.org_id.label("stray_org"), runs)
        .join(runs, runs.c.run_id == events.c.run_id)
        .where(runs.c.org_id != events.c.org_id)
        .distinct()
    ).all()
    for run in strays:
        # The last flush won, so the recorded root may be the other organization's: it goes with its events
        leaves, kept = owned(run.stray_org, run.run_id), owned(run.org_id, run.run_id)
        moved = run.final_root_hash in leaves
        conn.execute(runs.insert().values(
            id=str(uuid.uuid4()), org_id=run.stray_org, project="default", agent_name="", run_id=run.run_id,
            genesis_root="0" * 64, final_root_hash=run.final_root_hash if moved else "",
            event_count=run.event_count if moved else len(leaves), integrity="pending",
            chain_origin="client", created_at=datetime.utcnow(),
        ))
        values = {"integrity": "pending"}
        if run.final_root_hash not in kept:  # the owner can deliver its own log again
            values |= {"final_root_hash": "", "event_count": len(kept)}
        conn.execute(runs.update().where(runs.c.id == run.id).values(**values))


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("scope", sa.String(16), nullable=False, server_default="ingest"))

    with _batch("audit_events") as batch:
        batch.drop_constraint("audit_events_run_id_fkey", type_="foreignkey")
        batch.drop_constraint("audit_events_event_id_key", type_="unique")
        batch.drop_constraint("uq_audit_events_run_seq", type_="unique")
        batch.drop_index("ix_audit_events_run_id")
        batch.create_unique_constraint("uq_audit_events_org_run_seq", ["org_id", "run_id", "seq"])
        batch.create_unique_constraint("uq_audit_events_org_event", ["org_id", "event_id"])
    with _batch("audit_runs") as batch:
        batch.drop_constraint("audit_runs_run_id_key", type_="unique")
        batch.drop_index("ix_audit_runs_org_run_id")
        batch.create_unique_constraint("uq_audit_runs_org_run", ["org_id", "run_id"])
    _give_stray_events_their_own_run()
    with _batch("audit_events") as batch:
        batch.create_foreign_key("fk_audit_events_run", "audit_runs", ["org_id", "run_id"], ["org_id", "run_id"])

    with _batch("active_run_cache") as batch:
        batch.drop_constraint("active_run_cache_pkey", type_="primary")
        batch.drop_index("ix_active_run_cache_org")
        batch.create_primary_key("active_run_cache_pkey", ["org_id", "run_id"])
    with _batch("cloud_event_log") as batch:
        batch.drop_constraint("cloud_event_log_event_id_key", type_="unique")
        batch.create_unique_constraint("uq_cloud_event_log_org_event", ["org_id", "event_id"])


def downgrade() -> None:
    # Checked first: SQLite cannot roll back a half-finished downgrade
    for table, column in (("audit_runs", "run_id"), ("audit_events", "event_id"), ("cloud_event_log", "event_id"),
                          ("active_run_cache", "run_id")):
        ids = sa.column(column)
        query = sa.select(ids).select_from(sa.table(table)).group_by(ids).having(sa.func.count() > 1).limit(1)
        if op.get_bind().execute(query).first():
            raise RuntimeError(f"cannot downgrade: organizations share a {column} in {table}")

    with _batch("cloud_event_log") as batch:
        batch.drop_constraint("uq_cloud_event_log_org_event", type_="unique")
        batch.create_unique_constraint("cloud_event_log_event_id_key", ["event_id"])
    with _batch("active_run_cache") as batch:
        batch.drop_constraint("active_run_cache_pkey", type_="primary")
        batch.create_primary_key("active_run_cache_pkey", ["run_id"])
        batch.create_index("ix_active_run_cache_org", ["org_id"])
    with _batch("audit_events") as batch:
        batch.drop_constraint("fk_audit_events_run", type_="foreignkey")
        batch.drop_constraint("uq_audit_events_org_event", type_="unique")
        batch.drop_constraint("uq_audit_events_org_run_seq", type_="unique")
        batch.create_unique_constraint("audit_events_event_id_key", ["event_id"])
        batch.create_unique_constraint("uq_audit_events_run_seq", ["run_id", "seq"])
        batch.create_index("ix_audit_events_run_id", ["run_id"])
    with _batch("audit_runs") as batch:
        batch.drop_constraint("uq_audit_runs_org_run", type_="unique")
        batch.create_unique_constraint("audit_runs_run_id_key", ["run_id"])
        batch.create_index("ix_audit_runs_org_run_id", ["org_id", "run_id"])
    with _batch("audit_events") as batch:
        batch.create_foreign_key("audit_events_run_id_fkey", "audit_runs", ["run_id"], ["run_id"])
    op.drop_column("api_keys", "scope")

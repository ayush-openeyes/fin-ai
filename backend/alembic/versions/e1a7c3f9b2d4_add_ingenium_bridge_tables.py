"""Ingenium bridge bookkeeping tables.

Revision ID: e1a7c3f9b2d4
Revises: d8e2f4a6b1c3

ingenium_links, ingenium_inbound_events, ingenium_outbox, ingenium_sync_state
(app/integrations/ingenium/models.py). New tables only — no existing table is
altered. Idempotent, like the rest of this chain: main.py's startup
create_all() creates these same tables (deploys don't run alembic), so skip
whatever already exists.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1a7c3f9b2d4"
down_revision: Union[str, Sequence[str], None] = "d8e2f4a6b1c3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _tables()
    if "ingenium_links" not in existing:
        op.create_table(
            "ingenium_links",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("entity_type", sa.String(), nullable=False),
            sa.Column("external_org_id", sa.Integer(), nullable=False),
            sa.Column("external_id", sa.Integer(), nullable=False),
            sa.Column("local_id", sa.String(), nullable=False),
            sa.Column("last_version", sa.BigInteger(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.UniqueConstraint("entity_type", "external_org_id", "external_id", name="uq_ingenium_link_external"),
        )
        op.create_index("ix_ingenium_links_external_org_id", "ingenium_links", ["external_org_id"])
        op.create_index("ix_ingenium_links_local_id", "ingenium_links", ["local_id"])
    if "ingenium_inbound_events" not in existing:
        op.create_table(
            "ingenium_inbound_events",
            sa.Column("event_id", sa.String(), primary_key=True),
            sa.Column("event_type", sa.String(), nullable=False),
            sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    if "ingenium_outbox" not in existing:
        op.create_table(
            "ingenium_outbox",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("external_org_id", sa.Integer(), nullable=False),
            sa.Column("event_id", sa.String(), nullable=False),
            sa.Column("event_type", sa.String(), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("event_id", name="uq_ingenium_outbox_event_id"),
        )
        op.create_index("ix_ingenium_outbox_external_org_id", "ingenium_outbox", ["external_org_id"])
        op.create_index("ix_ingenium_outbox_status", "ingenium_outbox", ["status"])
    if "ingenium_sync_state" not in existing:
        op.create_table(
            "ingenium_sync_state",
            sa.Column("key", sa.String(), primary_key=True),
            sa.Column("cursor_ts", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cursor_id", sa.String(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )


def downgrade() -> None:
    existing = _tables()
    for table in ("ingenium_sync_state", "ingenium_outbox", "ingenium_inbound_events", "ingenium_links"):
        if table in existing:
            op.drop_table(table)

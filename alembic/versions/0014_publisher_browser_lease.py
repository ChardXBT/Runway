"""Add the cross-process publisher browser lease.

Revision ID: 0014_publisher_browser_lease
Revises: 0013_publish_attempt_live_singleton
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0014_publisher_browser_lease"
down_revision = "0013_publish_attempt_live_singleton"
branch_labels = None
depends_on = None

TABLE_NAME = "publisher_browser_leases"


def _table_names() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if TABLE_NAME in _table_names():
        return
    op.create_table(
        TABLE_NAME,
        sa.Column("publisher", sa.String(length=80), nullable=False),
        sa.Column("owner_token", sa.String(length=128), nullable=False),
        sa.Column("attempt_id", sa.Integer(), nullable=True),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at_epoch", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["attempt_id"], ["publish_attempts.id"]),
        sa.PrimaryKeyConstraint("publisher"),
    )


def downgrade() -> None:
    if TABLE_NAME in _table_names():
        op.drop_table(TABLE_NAME)

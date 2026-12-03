"""Bind reconnect OAuth state to the intended connected account.

Revision ID: 0018_oauth_reconnect_binding
Revises: 0017_publisher_browser_lease
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0018_oauth_reconnect_binding"
down_revision = "0017_publisher_browser_lease"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    return {str(column["name"]) for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def upgrade() -> None:
    table_names = set(sa.inspect(op.get_bind()).get_table_names())
    if "oauth_states" not in table_names:
        return
    if "expected_account_id" not in _columns("oauth_states"):
        op.add_column(
            "oauth_states",
            sa.Column("expected_account_id", sa.Integer(), nullable=True),
        )
    # States issued before this migration cannot tell a first-time connect
    # from a reconnect. Consume them harmlessly so every reconnect consent
    # after the upgrade is bound to its intended account row.
    oauth_states = sa.table(
        "oauth_states",
        sa.column("consumed_at", sa.DateTime(timezone=True)),
    )
    op.execute(
        oauth_states.update()
        .where(oauth_states.c.consumed_at.is_(None))
        .values(consumed_at=sa.func.current_timestamp())
    )


def downgrade() -> None:
    if "oauth_states" in set(sa.inspect(op.get_bind()).get_table_names()) and (
        "expected_account_id" in _columns("oauth_states")
    ):
        op.drop_column("oauth_states", "expected_account_id")

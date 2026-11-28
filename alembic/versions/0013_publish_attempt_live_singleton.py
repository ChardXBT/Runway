"""Serialize live publish-attempt slots across independent Runway processes.

Revision ID: 0013_publish_attempt_live_singleton
Revises: 0012_creator_platforms
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision = "0013_publish_attempt_live_singleton"
down_revision = "0012_creator_platforms"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_publish_attempts_live_proposal_publisher"
LIVE_ATTEMPT_PREDICATE = (
    "(status IN ('prepared', 'queued') AND submitted_at IS NULL "
    "AND completed_at IS NULL) OR "
    "(status = 'submitting' AND submitted_at IS NOT NULL "
    "AND completed_at IS NULL) OR "
    "(status = 'blocked_session' AND submitted_at IS NULL "
    "AND completed_at IS NOT NULL)"
)
PRE_SUBMISSION_STATUSES = {"prepared", "queued", "blocked_session"}
CANONICAL_PRE_SUBMISSION_ORDER = {
    # Keep a session block conservative: a human must resume it explicitly.
    "blocked_session": 0,
    "queued": 1,
    "prepared": 2,
}


def _table_names() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    return {str(index["name"]) for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _note(existing: object, addition: str) -> str:
    current = str(existing).strip() if existing is not None else ""
    return (f"{current} {addition}" if current else addition)[:2000]


def _deduplicate_valid_live_rows() -> None:
    """Leave at most one valid live row per proposal/publisher before indexing.

    Rows with impossible status/timestamp combinations are deliberately outside
    the partial index: application code already treats them as UNKNOWN and
    fails closed. Valid duplicate pre-submission rows can be superseded safely
    because no browser composer was touched. Multiple valid in-flight rows are
    different: their outcomes are unknowable, so every one is closed as an
    unverified submission rather than choosing a winner that could be retried.
    """
    connection = op.get_bind()
    rows = list(
        connection.execute(
            sa.text(
                "SELECT id, proposal_id, publisher, status, submitted_at, completed_at, "
                "error_summary FROM publish_attempts "
                f"WHERE {LIVE_ATTEMPT_PREDICATE} "
                "ORDER BY proposal_id, publisher, id"
            )
        ).mappings()
    )
    groups: dict[tuple[object, object], list[dict[str, object]]] = {}
    for row in rows:
        groups.setdefault((row["proposal_id"], row["publisher"]), []).append(dict(row))

    now = datetime.now(UTC)
    for grouped in groups.values():
        if len(grouped) < 2:
            continue
        submitting = [row for row in grouped if row["status"] == "submitting"]
        pre_submission = [row for row in grouped if row["status"] in PRE_SUBMISSION_STATUSES]

        if len(submitting) > 1:
            for row in submitting:
                note = _note(
                    row.get("error_summary"),
                    "Migration 0013 closed duplicate in-flight publish attempts without "
                    "retrying; verify the post on YouTube before scheduling it again.",
                )
                connection.execute(
                    sa.text(
                        "UPDATE publish_attempts SET status = 'submitted_unverified', "
                        "completed_at = :now, error_summary = :error_summary "
                        "WHERE id = :id"
                    ).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True))),
                    {"now": now, "error_summary": note, "id": row["id"]},
                )

        ordered_pre_submission = sorted(
            pre_submission,
            key=lambda row: (
                CANONICAL_PRE_SUBMISSION_ORDER[str(row["status"])],
                -int(row["id"]),
            ),
        )
        canonical_id = None if submitting else int(ordered_pre_submission[0]["id"])
        for row in ordered_pre_submission:
            if canonical_id is not None and int(row["id"]) == canonical_id:
                continue
            note = _note(
                row.get("error_summary"),
                "Migration 0013 superseded this duplicate live publish attempt so one "
                "proposal has at most one active publisher slot.",
            )
            connection.execute(
                sa.text(
                    "UPDATE publish_attempts SET status = 'superseded', "
                    "completed_at = :now, error_summary = :error_summary "
                    "WHERE id = :id"
                ).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True))),
                {"now": now, "error_summary": note, "id": row["id"]},
            )


def upgrade() -> None:
    if "publish_attempts" not in _table_names():
        return
    _deduplicate_valid_live_rows()
    if INDEX_NAME not in _index_names("publish_attempts"):
        op.create_index(
            INDEX_NAME,
            "publish_attempts",
            ["proposal_id", "publisher"],
            unique=True,
            sqlite_where=sa.text(LIVE_ATTEMPT_PREDICATE),
        )


def downgrade() -> None:
    if "publish_attempts" in _table_names() and INDEX_NAME in _index_names("publish_attempts"):
        op.drop_index(INDEX_NAME, table_name="publish_attempts")

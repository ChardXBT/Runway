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
REACHED_TERMINAL_STATUSES = {
    "verified",
    "submitted_unverified",
    "failed_before_submission",
}
EXTERNAL_RESULT_STATUSES = {"verified", "submitted_unverified"}
TERMINAL_REACHED_PREDICATE = (
    "(status IN ('verified', 'submitted_unverified', 'failed_before_submission') "
    "AND submitted_at IS NOT NULL AND completed_at IS NOT NULL)"
)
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


def _parse_utc(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _valid_live_row(row: dict[str, object]) -> bool:
    status = str(row["status"])
    submitted = row["submitted_at"] is not None
    completed = row["completed_at"] is not None
    return (
        (status in {"prepared", "queued"} and not submitted and not completed)
        or (status == "submitting" and submitted and not completed)
        or (status == "blocked_session" and not submitted and completed)
    )


def _terminal_reached_row(row: dict[str, object]) -> bool:
    return (
        str(row["status"]) in REACHED_TERMINAL_STATUSES
        and row["submitted_at"] is not None
        and row["completed_at"] is not None
    )


def _settle_row(
    connection,
    row: dict[str, object],
    *,
    status: str,
    note: str,
    now: datetime,
) -> None:
    connection.execute(
        sa.text(
            "UPDATE publish_attempts SET status = :status, "
            "completed_at = :now, error_summary = :error_summary "
            "WHERE id = :id"
        ).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True))),
        {
            "status": status,
            "now": now,
            "error_summary": note,
            "id": row["id"],
        },
    )


def _settle_stale_live_row(
    connection,
    row: dict[str, object],
    *,
    now: datetime,
    reason: str,
) -> None:
    if row["status"] == "submitting":
        _settle_row(
            connection,
            row,
            status="submitted_unverified",
            note=_note(row.get("error_summary"), reason),
            now=now,
        )
    else:
        _settle_row(
            connection,
            row,
            status="superseded",
            note=_note(row.get("error_summary"), reason),
            now=now,
        )


def _deduplicate_valid_live_rows() -> None:
    """Leave at most one valid live row per proposal/publisher before indexing.

    Rows with impossible status/timestamp combinations are deliberately outside
    the partial index: application code already treats them as UNKNOWN and
    fails closed. Live rows left behind beside a terminal reached-submission
    row are overlapping duplicates, not legitimate retries, unless the live row
    was prepared after the latest failed attempt finished. Successful or
    unverified external results conservatively close every overlapping live row.
    """
    connection = op.get_bind()
    rows = list(
        connection.execute(
            sa.text(
                "SELECT id, proposal_id, publisher, status, prepared_at, submitted_at, "
                "completed_at, error_summary FROM publish_attempts "
                f"WHERE {LIVE_ATTEMPT_PREDICATE} OR {TERMINAL_REACHED_PREDICATE} "
                "ORDER BY proposal_id, publisher, id"
            )
        ).mappings()
    )
    groups: dict[tuple[object, object], list[dict[str, object]]] = {}
    for row in rows:
        groups.setdefault((row["proposal_id"], row["publisher"]), []).append(dict(row))

    now = datetime.now(UTC)
    for grouped in groups.values():
        live_rows = [row for row in grouped if _valid_live_row(row)]
        terminal_reached = [row for row in grouped if _terminal_reached_row(row)]
        if live_rows and terminal_reached:
            if any(row["status"] in EXTERNAL_RESULT_STATUSES for row in terminal_reached):
                for row in live_rows:
                    _settle_stale_live_row(
                        connection,
                        row,
                        now=now,
                        reason=(
                            "Migration 0013 settled this overlapping live publish attempt "
                            "because another attempt already reached YouTube; verify the "
                            "post before scheduling it again."
                        ),
                    )
                live_rows = []
            else:
                failure_rows = [
                    row for row in terminal_reached if row["status"] == "failed_before_submission"
                ]
                failure_times = [_parse_utc(row["completed_at"]) for row in failure_rows]
                latest_failure = (
                    max(failure_times)
                    if failure_times and all(value is not None for value in failure_times)
                    else None
                )
                retained_rows = []
                for row in live_rows:
                    prepared_at = _parse_utc(row["prepared_at"])
                    if (
                        latest_failure is None
                        or prepared_at is None
                        or prepared_at <= latest_failure
                    ):
                        _settle_stale_live_row(
                            connection,
                            row,
                            now=now,
                            reason=(
                                "Migration 0013 settled this overlapping live publish "
                                "attempt because another attempt reached the submission "
                                "boundary after it was prepared; verify the post on "
                                "YouTube before scheduling it again."
                            ),
                        )
                    else:
                        retained_rows.append(row)
                live_rows = retained_rows

        if len(live_rows) < 2:
            continue
        submitting = [row for row in live_rows if row["status"] == "submitting"]
        pre_submission = [row for row in live_rows if row["status"] in PRE_SUBMISSION_STATUSES]

        if len(submitting) > 1:
            for row in submitting:
                _settle_row(
                    connection,
                    row,
                    status="submitted_unverified",
                    note=_note(
                        row.get("error_summary"),
                        "Migration 0013 closed duplicate in-flight publish attempts without "
                        "retrying; verify the post on YouTube before scheduling it again.",
                    ),
                    now=now,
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
            _settle_row(
                connection,
                row,
                status="superseded",
                note=_note(
                    row.get("error_summary"),
                    "Migration 0013 superseded this duplicate live publish attempt so one "
                    "proposal has at most one active publisher slot.",
                ),
                now=now,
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

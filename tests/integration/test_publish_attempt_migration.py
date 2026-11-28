from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from alembic import command
from runway.config import Settings

INDEX_NAME = "uq_publish_attempts_live_proposal_publisher"
PUBLISHER = "youtube-visible-browser-v1"


def _alembic_config(settings: Settings) -> Config:
    config = Config(str(settings.project_root / "alembic.ini"))
    config.set_main_option("script_location", str(settings.project_root / "alembic"))
    config.set_main_option("sqlalchemy.url", settings.database_url)
    return config


def _insert_attempt(
    connection,
    *,
    proposal_id: int,
    status: str,
    token: str,
    publisher: str = PUBLISHER,
    submitted: bool = False,
    completed: bool = False,
    prepared_at: str = "2026-10-01 00:00:00",
    event_at: str = "2026-10-01 00:00:00",
) -> int:
    result = connection.execute(
        text(
            "INSERT INTO publish_attempts (proposal_id, publisher, status, "
            "confirmation_token_hash, payload_hash, planned_publish_at, "
            "screenshot_paths_json, prepared_at, expires_at, submitted_at, completed_at) "
            "VALUES (:proposal_id, :publisher, :status, :token, :payload, "
            "'2026-10-02T10:00:00-04:00', '[]', :now, :expires, :submitted_at, "
            ":completed_at)"
        ),
        {
            "proposal_id": proposal_id,
            "publisher": publisher,
            "status": status,
            "token": token * 64,
            "payload": "p" * 64,
            "now": prepared_at,
            "expires": "2026-10-02 00:00:00",
            "submitted_at": event_at if submitted else None,
            "completed_at": event_at if completed else None,
        },
    )
    return int(result.lastrowid)


def _attempt_rows(engine, proposal_id: int, publisher: str = PUBLISHER) -> list[dict[str, object]]:
    with engine.connect() as connection:
        return list(
            connection.execute(
                text(
                    "SELECT id, status, submitted_at, completed_at, error_summary "
                    "FROM publish_attempts WHERE proposal_id = :proposal_id "
                    "AND publisher = :publisher ORDER BY id"
                ),
                {"proposal_id": proposal_id, "publisher": publisher},
            ).mappings()
        )


def test_0013_migration_deduplicates_live_rows_and_enforces_singleton_index(
    tmp_path: Path,
) -> None:
    settings = Settings(data_dir=tmp_path / "migration-data")
    settings.ensure_directories()
    config = _alembic_config(settings)
    command.upgrade(config, "0012_creator_platforms")

    engine = create_engine(settings.database_url)
    # Replaying old migrations with the current ORM can already contain the new
    # index because earlier batch table rebuilds reflect the current metadata.
    # Drop it here so the fixture is the important production shape: a real
    # 0012 database written before this migration existed.
    with engine.begin() as connection:
        connection.execute(text(f"DROP INDEX IF EXISTS {INDEX_NAME}"))
    with engine.begin() as connection:
        queued_first = _insert_attempt(connection, proposal_id=1, status="queued", token="a")
        queued_second = _insert_attempt(connection, proposal_id=1, status="queued", token="b")
        submitting_first = _insert_attempt(
            connection,
            proposal_id=2,
            status="submitting",
            token="c",
            submitted=True,
        )
        submitting_second = _insert_attempt(
            connection,
            proposal_id=2,
            status="submitting",
            token="d",
            submitted=True,
        )
        mixed_submitting = _insert_attempt(
            connection,
            proposal_id=3,
            status="submitting",
            token="e",
            submitted=True,
        )
        mixed_queued = _insert_attempt(connection, proposal_id=3, status="queued", token="f")
        prepared_first = _insert_attempt(connection, proposal_id=4, status="prepared", token="h")
        prepared_second = _insert_attempt(connection, proposal_id=4, status="prepared", token="i")
        blocked_canonical = _insert_attempt(
            connection,
            proposal_id=5,
            status="blocked_session",
            token="j",
            completed=True,
        )
        blocked_newer_queued = _insert_attempt(
            connection,
            proposal_id=5,
            status="queued",
            token="k",
        )
        verified_terminal = _insert_attempt(
            connection,
            proposal_id=6,
            status="verified",
            token="l",
            submitted=True,
            completed=True,
        )
        verified_shadowed_queued = _insert_attempt(
            connection,
            proposal_id=6,
            status="queued",
            token="m",
        )
        verified_shadowed_submitting = _insert_attempt(
            connection,
            proposal_id=6,
            status="submitting",
            token="r",
            submitted=True,
        )
        failed_terminal = _insert_attempt(
            connection,
            proposal_id=7,
            status="failed_before_submission",
            token="n",
            submitted=True,
            completed=True,
        )
        failed_shadowed_queued = _insert_attempt(
            connection,
            proposal_id=7,
            status="queued",
            token="o",
        )
        failed_before_retry = _insert_attempt(
            connection,
            proposal_id=8,
            status="failed_before_submission",
            token="p",
            submitted=True,
            completed=True,
        )
        legitimate_retry = _insert_attempt(
            connection,
            proposal_id=8,
            status="queued",
            token="q",
            prepared_at="2026-10-01 00:10:00",
        )
        other_publisher = _insert_attempt(
            connection,
            proposal_id=1,
            publisher="other-publisher",
            status="queued",
            token="g",
        )
    engine.dispose()

    command.upgrade(config, "head")
    engine = create_engine(settings.database_url)

    proposal_one = _attempt_rows(engine, 1)
    by_id = {int(row["id"]): row for row in proposal_one}
    assert by_id[queued_first]["status"] == "superseded"
    assert by_id[queued_first]["completed_at"] is not None
    assert by_id[queued_second]["status"] == "queued"
    assert by_id[queued_second]["completed_at"] is None
    assert "Migration 0013" in str(by_id[queued_first]["error_summary"])

    proposal_two = _attempt_rows(engine, 2)
    by_id = {int(row["id"]): row for row in proposal_two}
    assert by_id[submitting_first]["status"] == "submitted_unverified"
    assert by_id[submitting_second]["status"] == "submitted_unverified"
    assert by_id[submitting_first]["completed_at"] is not None
    assert by_id[submitting_second]["completed_at"] is not None

    proposal_three = _attempt_rows(engine, 3)
    by_id = {int(row["id"]): row for row in proposal_three}
    assert by_id[mixed_submitting]["status"] == "submitting"
    assert by_id[mixed_submitting]["completed_at"] is None
    assert by_id[mixed_queued]["status"] == "superseded"

    proposal_four = _attempt_rows(engine, 4)
    by_id = {int(row["id"]): row for row in proposal_four}
    assert by_id[prepared_first]["status"] == "superseded"
    assert by_id[prepared_second]["status"] == "prepared"
    assert by_id[prepared_second]["completed_at"] is None

    proposal_five = _attempt_rows(engine, 5)
    by_id = {int(row["id"]): row for row in proposal_five}
    assert by_id[blocked_canonical]["status"] == "blocked_session"
    assert by_id[blocked_canonical]["completed_at"] is not None
    assert by_id[blocked_newer_queued]["status"] == "superseded"
    assert by_id[blocked_newer_queued]["completed_at"] is not None

    proposal_six = _attempt_rows(engine, 6)
    by_id = {int(row["id"]): row for row in proposal_six}
    assert by_id[verified_terminal]["status"] == "verified"
    assert by_id[verified_shadowed_queued]["status"] == "superseded"
    assert by_id[verified_shadowed_submitting]["status"] == "submitted_unverified"
    assert by_id[verified_shadowed_submitting]["completed_at"] is not None

    proposal_seven = _attempt_rows(engine, 7)
    by_id = {int(row["id"]): row for row in proposal_seven}
    assert by_id[failed_terminal]["status"] == "failed_before_submission"
    assert by_id[failed_shadowed_queued]["status"] == "superseded"

    proposal_eight = _attempt_rows(engine, 8)
    by_id = {int(row["id"]): row for row in proposal_eight}
    assert by_id[failed_before_retry]["status"] == "failed_before_submission"
    assert by_id[legitimate_retry]["status"] == "queued"
    assert by_id[legitimate_retry]["completed_at"] is None

    other_rows = _attempt_rows(engine, 1, publisher="other-publisher")
    assert [int(row["id"]) for row in other_rows] == [other_publisher]
    assert other_rows[0]["status"] == "queued"

    indexes = inspect(engine).get_indexes("publish_attempts")
    live_index = next(index for index in indexes if index["name"] == INDEX_NAME)
    assert live_index["unique"] is True or live_index["unique"] == 1
    assert live_index["column_names"] == ["proposal_id", "publisher"]
    with engine.connect() as connection:
        index_sql = connection.execute(
            text("SELECT sql FROM sqlite_master WHERE name = :name"),
            {"name": INDEX_NAME},
        ).scalar_one()
        assert "WHERE" in index_sql
        assert "submitting" in index_sql
        assert "blocked_session" in index_sql
        assert "completed_at IS NULL" in index_sql

        with pytest.raises(IntegrityError, match="UNIQUE constraint"):
            connection.execute(
                text(
                    "INSERT INTO publish_attempts (proposal_id, publisher, status, "
                    "confirmation_token_hash, payload_hash, planned_publish_at, "
                    "screenshot_paths_json, prepared_at, expires_at) "
                    "VALUES (1, :publisher, 'queued', 'hmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmmm"
                    "mmmmmmmmmmmmmmmmmmmmmmmmmmmm', :payload, "
                    "'2026-10-02T10:00:00-04:00', '[]', '2026-10-01 00:00:00', "
                    "'2026-10-02 00:00:00')"
                ),
                {"publisher": PUBLISHER, "payload": "p" * 64},
            )
    engine.dispose()

    command.downgrade(config, "0012_creator_platforms")
    engine = create_engine(settings.database_url)
    assert INDEX_NAME not in {
        str(index["name"]) for index in inspect(engine).get_indexes("publish_attempts")
    }
    engine.dispose()

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command
from runway.config import Settings
from runway.db import initialize_database
from runway.db.bootstrap import SchemaMismatchError

NEW_TABLES = {
    "connected_accounts",
    "oauth_states",
    "content_groups",
    "platform_content",
    "content_metric_snapshots",
    "account_metric_snapshots",
    "account_metric_days",
    "comment_records",
    "reply_drafts",
    "platform_actions",
    "sync_runs",
    "sync_cursors",
    "content_drafts",
    "draft_targets",
}


def _alembic_config(settings: Settings) -> Config:
    config = Config(str(settings.project_root / "alembic.ini"))
    config.set_main_option(
        "script_location",
        str(settings.project_root / "alembic"),
    )
    config.set_main_option("sqlalchemy.url", settings.database_url)
    return config


def _seed_0011_rows(engine) -> None:
    now = "2026-10-01 00:00:00"
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO channels (name, handle, youtube_channel_id, timezone, "
                "default_post_time, planning_horizon_days, duplicate_window_days, "
                "created_at, updated_at) VALUES "
                "('Northwind', '@northwindstudio', NULL, 'UTC', '09:00', 7, 14, "
                f"'{now}', '{now}')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO proposals (generation_run_id, channel_id, candidate_image_id, "
                "caption_slate_id, backup_candidate_ids_json, planned_publish_at, "
                "scheduled_publish_at, recommended_caption, alternative_captions_json, "
                "caption_rationale, caption_confidence, caption_reference_post_ids_json, "
                "factual_uncertainty_warning, final_caption, status, selection_reason, "
                "style_score, novelty_score, quality_score, "
                "closest_historical_matches_json, warnings_json, rights_decision, "
                "rights_reviewed_at, approved_at, rejected_at, external_post_id, "
                "external_post_url, scheduled_verified_at, created_at, updated_at) VALUES "
                "(0, 1, 0, NULL, '[]', '2026-10-02T09:00:00', NULL, 'cap', '[]', '', "
                "NULL, '[]', NULL, 'cap', 'draft', 'seed', 0.5, 0.5, 0.5, '[]', '[]', "
                f"NULL, NULL, NULL, NULL, NULL, NULL, NULL, '{now}', '{now}')"
            )
        )


def test_0012_upgrade_and_downgrade_preserve_existing_rows(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "migration-data")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    config = _alembic_config(settings)
    command.upgrade(config, "0011_runtime_performance")

    engine = create_engine(settings.database_url)
    _seed_0011_rows(engine)
    engine.dispose()

    command.upgrade(config, "head")
    engine = create_engine(settings.database_url)
    upgraded = inspect(engine)
    assert set(upgraded.get_table_names()) >= NEW_TABLES
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM channels")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM proposals")).scalar_one() == 1
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0019_oauth_reconnect_binding"
        )
    engine.dispose()

    command.downgrade(config, "0011_runtime_performance")
    engine = create_engine(settings.database_url)
    downgraded = inspect(engine)
    assert NEW_TABLES.isdisjoint(downgraded.get_table_names())
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM channels")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM proposals")).scalar_one() == 1
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0011_runtime_performance"
        )
    engine.dispose()


def test_0018_agent_run_lease_upgrade_and_downgrade_preserve_existing_runs(
    tmp_path: Path,
) -> None:
    settings = Settings(data_dir=tmp_path / "lease-migration-data")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    config = _alembic_config(settings)
    command.upgrade(config, "0017_publisher_browser_lease")

    engine = create_engine(settings.database_url)
    _seed_0011_rows(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO intelligence_agent_runs (channel_id, run_key, capability, provider, "
                "model, prompt_version, status, input_json, output_json, budget_json, usage_json, "
                "configuration_hash, attempt_count, error_summary, started_at, completed_at) "
                "VALUES (1, 'legacy-running', 'candidate_analysis', 'mock', 'fixture', 'v1', "
                "'running', '{}', '{}', '{}', '{}', 'hash', 0, NULL, "
                "'2026-10-01 00:00:00', NULL)"
            )
        )
    engine.dispose()

    command.upgrade(config, "0018_agent_run_leases")
    engine = create_engine(settings.database_url)
    upgraded_columns = {
        column["name"] for column in inspect(engine).get_columns("intelligence_agent_runs")
    }
    assert {"lease_owner", "lease_expires_at"} <= upgraded_columns
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT run_key, status, lease_owner, lease_expires_at FROM intelligence_agent_runs"
            )
        ).one()
        assert row == ("legacy-running", "running", None, None)
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0018_agent_run_leases"
        )
    engine.dispose()

    command.downgrade(config, "0017_publisher_browser_lease")
    engine = create_engine(settings.database_url)
    downgraded_columns = {
        column["name"] for column in inspect(engine).get_columns("intelligence_agent_runs")
    }
    assert {"lease_owner", "lease_expires_at"}.isdisjoint(downgraded_columns)
    assert "publisher_browser_leases" in inspect(engine).get_table_names()
    with engine.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM intelligence_agent_runs")).scalar_one()
            == 1
        )
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0017_publisher_browser_lease"
        )
    engine.dispose()


def test_initialize_database_rejects_partial_connected_accounts_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(data_dir=tmp_path / "partial-creator-platform")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(settings.database_url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE connected_accounts (id INTEGER PRIMARY KEY)"))
    engine.dispose()

    disposed = 0
    real_dispose = type(engine).dispose

    def record_dispose(self: object) -> None:
        nonlocal disposed
        disposed += 1
        real_dispose(self)  # type: ignore[arg-type]

    monkeypatch.setattr(type(engine), "dispose", record_dispose)

    with pytest.raises(SchemaMismatchError) as excinfo:
        initialize_database(settings)

    message = str(excinfo.value)
    assert "schema" in message
    assert "connected_accounts" in message
    assert "platform" in message
    assert disposed >= 1


def test_initialize_database_preserves_compatible_connected_account_rows(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "compatible-creator-platform")
    first = initialize_database(settings)
    with first.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO connected_accounts (platform, external_account_id, handle, "
                "display_name, avatar_url, profile_url, account_type, status, granted_scopes_json, "
                "token_ref, connected_at, last_verified_at, last_sync_at, last_sync_status, "
                "last_error, metadata_json, created_at, updated_at) VALUES "
                "('youtube', 'external-1', '@northwind', 'Northwind', NULL, NULL, 'channel', "
                "'connected', '[]', 'token-ref-1', '2026-10-01 00:00:00', NULL, NULL, NULL, "
                "NULL, '{}', '2026-10-01 00:00:00', '2026-10-01 00:00:00')"
            )
        )
    first.engine.dispose()

    second = initialize_database(settings)
    try:
        with second.engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT platform, external_account_id, token_ref FROM connected_accounts "
                    "WHERE external_account_id='external-1'"
                )
            ).one()
        assert tuple(row) == ("youtube", "external-1", "token-ref-1")
    finally:
        second.engine.dispose()

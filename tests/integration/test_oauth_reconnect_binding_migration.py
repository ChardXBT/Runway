from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command
from runway.config import Settings


def _config(settings: Settings) -> Config:
    config = Config(str(settings.project_root / "alembic.ini"))
    config.set_main_option("script_location", str(settings.project_root / "alembic"))
    config.set_main_option("sqlalchemy.url", settings.database_url)
    return config


def _seed_pre_0016_schema(database_url: str) -> None:
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        connection.execute(
            text("INSERT INTO alembic_version (version_num) VALUES ('0015_lineup_slot_claims')")
        )
        connection.execute(
            text(
                "CREATE TABLE oauth_states ("
                "id INTEGER PRIMARY KEY, platform VARCHAR(20) NOT NULL, "
                "state VARCHAR(128) NOT NULL UNIQUE, code_verifier TEXT, "
                "redirect_uri TEXT NOT NULL, created_at DATETIME NOT NULL, "
                "expires_at DATETIME NOT NULL, consumed_at DATETIME)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO oauth_states (platform, state, code_verifier, redirect_uri, "
                "created_at, expires_at, consumed_at) VALUES "
                "('youtube', 'state-fixture', 'verifier-fixture', 'http://127.0.0.1:8000/cb', "
                "'2026-10-01 00:00:00', '2026-10-01 00:10:00', NULL)"
            )
        )
    engine.dispose()


def test_0016_adds_and_rolls_back_reconnect_account_binding(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "migration-data")
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    config = _config(settings)
    _seed_pre_0016_schema(settings.database_url)

    command.upgrade(config, "head")
    engine = create_engine(settings.database_url)
    columns = {column["name"] for column in inspect(engine).get_columns("oauth_states")}
    assert "expected_account_id" in columns
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT state, expected_account_id, consumed_at FROM oauth_states")
        ).one()
        assert (row.state, row.expected_account_id) == ("state-fixture", None)
        assert row.consumed_at is not None
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0016_oauth_reconnect_binding"
        )
    engine.dispose()

    command.downgrade(config, "0015_lineup_slot_claims")
    engine = create_engine(settings.database_url)
    columns = {column["name"] for column in inspect(engine).get_columns("oauth_states")}
    assert "expected_account_id" not in columns
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM oauth_states")).scalar_one() == 1
    engine.dispose()

from __future__ import annotations

from alembic.config import Config
from sqlalchemy import Engine, select

from alembic import command
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import Channel
from runway.db.schema_contract import (
    compare_schema_snapshots,
    load_schema_snapshot,
    schema_snapshot,
)


def run_migrations(settings: Settings) -> None:
    config = Config(str(settings.project_root / "alembic.ini"))
    config.set_main_option("script_location", str(settings.project_root / "alembic"))
    config.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(config, "head")


class SchemaMismatchError(RuntimeError):
    """The migrated database does not satisfy the committed schema contract."""


def _difference_summary(differences: dict[str, object], limit: int = 30) -> str:
    parts: list[str] = []
    missing_tables = differences.get("missing_tables")
    if isinstance(missing_tables, list) and missing_tables:
        parts.append("missing tables " + ", ".join(str(table) for table in missing_tables[:limit]))
    tables = differences.get("tables")
    if isinstance(tables, dict):
        for table in sorted(tables):
            table_differences = tables[table]
            if not isinstance(table_differences, dict):
                continue
            missing_columns = table_differences.get("missing_columns")
            if isinstance(missing_columns, list) and missing_columns:
                names = [
                    str(column.get("name"))
                    for column in missing_columns
                    if isinstance(column, dict)
                ]
                parts.append(f"{table} missing columns " + ", ".join(names[:limit]))
            changed_columns = table_differences.get("changed_columns")
            if isinstance(changed_columns, list) and changed_columns:
                names = [
                    str(change.get("expected", {}).get("name"))
                    for change in changed_columns
                    if isinstance(change, dict) and isinstance(change.get("expected"), dict)
                ]
                parts.append(f"{table} changed columns " + ", ".join(names[:limit]))
            if len(parts) >= limit:
                break
    unexpected_tables = differences.get("unexpected_tables")
    if isinstance(unexpected_tables, list) and unexpected_tables:
        parts.append(
            "unexpected tables " + ", ".join(str(table) for table in unexpected_tables[:limit])
        )
    return "; ".join(parts[:limit]) or "see database schema-verify output"


def verify_schema_contract(settings: Settings, engine: Engine) -> None:
    expected = load_schema_snapshot(
        settings.project_root / "docs" / "schema" / "intelligence-data-flywheel.json"
    )
    observed = schema_snapshot(engine)
    result = compare_schema_snapshots(expected, observed)
    if result["matches"]:
        return
    differences = result.get("differences")
    detail = _difference_summary(differences if isinstance(differences, dict) else {})
    raise SchemaMismatchError(
        "database schema mismatch after migrations: "
        f"{detail}. The database is not safe for normal use; restore a backup or migrate it "
        "explicitly, then run `runway database schema-verify`."
    )


def initialize_database(settings: Settings) -> Database:
    settings.ensure_directories()
    run_migrations(settings)
    database = Database(settings)
    try:
        verify_schema_contract(settings, database.engine)
    except BaseException:
        database.engine.dispose()
        raise
    with database.session() as session:
        channel = session.scalar(select(Channel).where(Channel.handle == settings.channel_handle))
        if channel is None:
            session.add(
                Channel(
                    name=settings.channel_name,
                    handle=settings.channel_handle,
                    timezone=settings.timezone,
                    default_post_time=settings.default_post_time,
                    # Legacy non-null column retained for database compatibility.
                    # Zero means the current scheduler has no horizon cap.
                    planning_horizon_days=0,
                    duplicate_window_days=settings.duplicate_window_days,
                )
            )
    return database

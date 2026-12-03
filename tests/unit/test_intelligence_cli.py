from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from runway.cli.main import app
from runway.config import get_settings
from runway.db import initialize_database
from runway.db.models import RepresentationSet
from runway.db.repositories import get_channel


def _json_output(value: str) -> dict[str, object]:
    return json.loads(value[value.index("{") :])


def _configure_data_dir(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setenv("RUNWAY_DATA_DIR", str(path))
    monkeypatch.setenv("RUNWAY_PUBLISHING_ENABLED", "false")
    monkeypatch.setenv("RUNWAY_AGENT_RUNTIME", "mock")
    get_settings.cache_clear()


def test_database_doctor_json_and_schema_verify_exit_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "doctor")
    initialize_database(get_settings())
    runner = CliRunner()
    schema = runner.invoke(app, ["database", "schema-verify"])
    assert schema.exit_code == 0, schema.output
    assert _json_output(schema.output)["matches"] is True

    doctor = runner.invoke(
        app,
        [
            "database",
            "intelligence-doctor",
            "--json",
            "--skip-media-files",
        ],
    )
    assert doctor.exit_code == 0, doctor.output
    payload = _json_output(doctor.output)
    assert payload["status"] == "passed"
    assert payload["counts"]["critical"] == 0


def test_schema_status_is_read_only_and_never_runs_migrations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "read-only-schema"
    _configure_data_dir(monkeypatch, data_dir)
    runner = CliRunner()
    missing = runner.invoke(app, ["database", "schema-status"])
    assert missing.exit_code == 2
    assert not (data_dir / "runway.db").exists()

    database = initialize_database(get_settings())
    with database.engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE alembic_version SET version_num='0009_editorial_diversity'"
        )
    database.engine.dispose()

    observed = runner.invoke(app, ["database", "schema-status"])
    assert observed.exit_code == 0, observed.output
    assert _json_output(observed.output)["migration"] == "0009_editorial_diversity"
    with sqlite3.connect(data_dir / "runway.db") as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    assert revision == ("0009_editorial_diversity",)


def test_provider_status_is_no_download_and_representation_plan_is_inactive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "providers")
    runner = CliRunner()
    providers = runner.invoke(app, ["intelligence", "provider-status"])
    assert providers.exit_code == 0, providers.output
    status = json.loads(providers.output)
    assert status["automatic_downloads"] is False
    assert status["implicit_activation"] is False

    planned = runner.invoke(
        app,
        [
            "intelligence",
            "representations",
            "plan",
            "--modality",
            "text",
        ],
    )
    assert planned.exit_code == 0, planned.output
    result = _json_output(planned.output)
    assert result["active"] is False
    assert result["expected"] == 0


def test_intelligence_doctor_returns_nonzero_for_critical_findings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "critical-doctor")
    settings = get_settings()
    database = initialize_database(settings)
    with database.session() as session:
        channel_id = get_channel(session, settings.channel_handle).id
        for index in range(2):
            session.add(
                RepresentationSet(
                    channel_id=channel_id,
                    scope="historical_text",
                    purpose="historical_caption_semantics",
                    modality="text",
                    provider="runway-local",
                    model="fixture",
                    model_version="1",
                    configuration_json="{}",
                    configuration_hash=f"{index + 1:064x}",
                    plan_hash=f"{index + 10:064x}",
                    status="active",
                    expected_count=0,
                    completed_count=0,
                    failed_count=0,
                    stale_count=0,
                    active=True,
                )
            )

    result = CliRunner().invoke(
        app,
        [
            "database",
            "intelligence-doctor",
            "--json",
            "--skip-media-files",
        ],
    )
    assert result.exit_code == 1
    payload = _json_output(result.output)
    assert payload["status"] == "failed"
    assert payload["counts"]["critical"] >= 1


def _patch_backfill(monkeypatch: pytest.MonkeyPatch, behavior):
    from runway.intelligence.representation_sets import RepresentationSetService

    calls = {"count": 0}

    def fake_backfill(self, representation_set_id: int, *, batch_size: int = 100):
        calls["count"] += 1
        return behavior(calls["count"])

    monkeypatch.setattr(RepresentationSetService, "backfill", fake_backfill)
    return calls


def test_representations_until_complete_bounds_zero_progress_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "poisoned-backfill")

    def poisoned(call: int) -> dict[str, object]:
        if call > 5:
            raise AssertionError("unbounded poisoned retry loop")
        return {
            "complete": 0,
            "expected": 1,
            "failed": 1,
            "batch_attempted": 1,
            "batch_completed": 0,
            "batch_failed": 1,
        }

    calls = _patch_backfill(monkeypatch, poisoned)
    result = CliRunner().invoke(
        app,
        ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"],
    )
    assert result.exit_code == 1
    assert calls["count"] == 3
    assert _json_output(result.output)["failed"] == 1


def test_representations_until_complete_preserves_transient_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "transient-backfill")

    def transient(call: int) -> dict[str, object]:
        if call < 3:
            return {
                "complete": 0,
                "expected": 1,
                "failed": 1,
                "batch_attempted": 1,
                "batch_completed": 0,
                "batch_failed": 1,
            }
        return {
            "complete": 1,
            "expected": 1,
            "failed": 0,
            "batch_attempted": 1,
            "batch_completed": 1,
            "batch_failed": 0,
        }

    calls = _patch_backfill(monkeypatch, transient)
    result = CliRunner().invoke(
        app,
        ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"],
    )
    assert result.exit_code == 0, result.output
    assert calls["count"] == 3
    assert _json_output(result.output)["complete"] == 1


def test_representations_until_complete_resets_zero_progress_after_mixed_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "mixed-backfill")

    def mixed(call: int) -> dict[str, object]:
        if call == 1:
            return {
                "complete": 1,
                "expected": 2,
                "failed": 1,
                "batch_attempted": 2,
                "batch_completed": 1,
                "batch_failed": 1,
            }
        return {
            "complete": 1,
            "expected": 2,
            "failed": 1,
            "batch_attempted": 1,
            "batch_completed": 0,
            "batch_failed": 1,
        }

    calls = _patch_backfill(monkeypatch, mixed)
    result = CliRunner().invoke(
        app,
        ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"],
    )
    assert result.exit_code == 1
    assert calls["count"] == 4


def test_representations_until_complete_can_retry_after_repair(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "repair-backfill")
    state = {"repaired": False}

    def repairable(call: int) -> dict[str, object]:
        if not state["repaired"]:
            return {
                "complete": 0,
                "expected": 1,
                "failed": 1,
                "batch_attempted": 1,
                "batch_completed": 0,
                "batch_failed": 1,
            }
        return {
            "complete": 1,
            "expected": 1,
            "failed": 0,
            "batch_attempted": 1,
            "batch_completed": 1,
            "batch_failed": 0,
        }

    calls = _patch_backfill(monkeypatch, repairable)
    runner = CliRunner()
    command = ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"]
    assert runner.invoke(app, command).exit_code == 1
    assert calls["count"] == 3
    state["repaired"] = True
    repaired = runner.invoke(app, command)
    assert repaired.exit_code == 0, repaired.output
    assert _json_output(repaired.output)["complete"] == 1


def test_representations_until_complete_empty_batch_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "empty-backfill")

    def empty(call: int) -> dict[str, object]:
        return {
            "complete": 0,
            "expected": 0,
            "failed": 0,
            "batch_attempted": 0,
            "batch_completed": 0,
            "batch_failed": 0,
        }

    calls = _patch_backfill(monkeypatch, empty)
    result = CliRunner().invoke(
        app,
        ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"],
    )
    assert result.exit_code == 0, result.output
    assert calls["count"] == 1


def test_representations_until_complete_incomplete_without_failure_is_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_data_dir(monkeypatch, tmp_path / "leased-backfill")

    def leased(call: int) -> dict[str, object]:
        return {
            "complete": 0,
            "expected": 1,
            "failed": 0,
            "batch_attempted": 0,
            "batch_completed": 0,
            "batch_failed": 0,
        }

    calls = _patch_backfill(monkeypatch, leased)
    result = CliRunner().invoke(
        app,
        ["intelligence", "representations", "backfill", "--set-id", "1", "--until-complete"],
    )
    assert result.exit_code == 1
    assert calls["count"] == 1


@pytest.mark.parametrize("bound", [0, 101])
def test_representations_until_complete_zero_progress_bound_is_validated(bound: int) -> None:
    result = CliRunner().invoke(
        app,
        [
            "intelligence",
            "representations",
            "backfill",
            "--set-id",
            "1",
            "--until-complete",
            "--max-zero-progress-batches",
            str(bound),
        ],
    )
    assert result.exit_code == 2


@pytest.mark.parametrize("batch_size", [0, 10001])
def test_representations_backfill_batch_size_bounds_are_rejected(batch_size: int) -> None:
    result = CliRunner().invoke(
        app,
        [
            "intelligence",
            "representations",
            "backfill",
            "--set-id",
            "1",
            "--batch-size",
            str(batch_size),
        ],
    )
    assert result.exit_code == 2

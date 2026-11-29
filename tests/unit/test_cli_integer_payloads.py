from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import runway.cli.main as cli_main
from runway.cli.main import app

SQLITE_INT64_MAX = 9223372036854775807
MAX_PLUS_ONE = SQLITE_INT64_MAX + 1
HUGE_ID = 10**100


def _study_case(media_asset_id: int) -> dict[str, object]:
    return {
        "case_key": "case-1",
        "media_asset_id": media_asset_id,
        "candidate_image_id": None,
        "group_key": "group-1",
        "split": "development",
        "baseline_caption": "baseline",
        "challenger_caption": "challenger",
        "baseline_candidate_id": None,
        "challenger_candidate_id": None,
        "metadata": {},
        "selection_rationale": {},
    }


def _active_learning_case(entity_id: int) -> dict[str, object]:
    return {
        "entity_type": "caption_slate",
        "entity_id": entity_id,
        "group_key": "group-1",
        "split": "development",
        "target": "caption",
        "uncertainty_score": 0.5,
        "disagreement_score": 0.0,
        "information_gain_score": 0.0,
        "diversity_cluster": "cluster-1",
        "reasons": [],
        "metadata": {},
    }


def _arena_case(media_asset_id: int) -> dict[str, object]:
    arm = {
        "caption": "caption",
        "caption_candidate_id": None,
        "provider": "mock",
        "model": "model",
        "prompt_version": "v1",
        "cost_usd": None,
        "latency_ms": None,
        "grounding_problems": [],
    }
    return {
        "case_key": "case-1",
        "media_asset_id": media_asset_id,
        "candidate_image_id": None,
        "split": "development",
        "group_key": "group-1",
        "raw_frontier": arm,
        "runway_frontier": arm | {"caption": "caption two"},
        "runway_weaker": arm | {"caption": "caption three"},
    }


def _write_cases(path: Path, case: dict[str, object]) -> Path:
    path.write_text(json.dumps({"cases": [case]}), encoding="utf-8")
    return path


def _commands(tmp_path: Path, value: int) -> list[tuple[str, list[str]]]:
    study = _write_cases(tmp_path / "study.json", _study_case(value))
    active = _write_cases(tmp_path / "active.json", _active_learning_case(value))
    arena = _write_cases(tmp_path / "arena.json", _arena_case(value))
    return [
        (
            "study plan media id",
            [
                "intelligence",
                "study",
                "plan",
                "--cases",
                str(study),
                "--baseline-identity",
                "baseline",
                "--challenger-identity",
                "challenger",
            ],
        ),
        (
            "active-learning case entity id",
            [
                "intelligence",
                "active-learning",
                "select",
                "--cases",
                str(active),
            ],
        ),
        (
            "arena plan media id",
            [
                "intelligence",
                "arena",
                "plan",
                "--cases",
                str(arena),
                "--study-key",
                "arena-test",
            ],
        ),
    ]


@pytest.fixture()
def database_boundary(monkeypatch: pytest.MonkeyPatch) -> RuntimeError:
    sentinel = RuntimeError("database boundary reached")

    def fail_initialize_database(settings: object) -> object:
        raise sentinel

    monkeypatch.setattr(cli_main, "initialize_database", fail_initialize_database)
    return sentinel


@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_cli_json_database_ids_reject_values_outside_sqlite_int64(
    database_boundary: RuntimeError,
    tmp_path: Path,
    value: int,
) -> None:
    runner = CliRunner()
    for name, args in _commands(tmp_path, value):
        result = runner.invoke(app, args)
        assert result.exit_code == 2, (name, value, result.output, result.exception)
        assert result.exception is not database_boundary, (name, value)
        assert "ValidationError" not in result.output, (name, value, result.output)


def test_cli_json_database_ids_accept_exact_sqlite_int64_max(
    database_boundary: RuntimeError,
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    for name, args in _commands(tmp_path, SQLITE_INT64_MAX):
        result = runner.invoke(app, args)
        assert result.exception is database_boundary, (name, result.output, result.exception)


@pytest.mark.parametrize(
    "field",
    ["media_asset_id", "candidate_image_id", "baseline_candidate_id", "challenger_candidate_id"],
)
@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_study_case_schema_rejects_database_ids_outside_sqlite_int64(
    field: str,
    value: int,
) -> None:
    from pydantic import ValidationError

    from runway.intelligence.studies import BlindStudyCasePlan

    payload = _study_case(1)
    payload[field] = value
    with pytest.raises(ValidationError):
        BlindStudyCasePlan.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    ["media_asset_id", "candidate_image_id", "baseline_candidate_id", "challenger_candidate_id"],
)
def test_study_case_schema_accepts_exact_sqlite_int64_max(field: str) -> None:
    from runway.intelligence.studies import BlindStudyCasePlan

    payload = _study_case(1)
    payload[field] = SQLITE_INT64_MAX
    assert getattr(BlindStudyCasePlan.model_validate(payload), field) == SQLITE_INT64_MAX


@pytest.mark.parametrize("field", ["media_asset_id", "candidate_image_id"])
@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_arena_case_schema_rejects_database_ids_outside_sqlite_int64(
    field: str,
    value: int,
) -> None:
    from pydantic import ValidationError

    from runway.intelligence.frontier_arena import ArenaCasePlan

    payload = _arena_case(1)
    payload[field] = value
    with pytest.raises(ValidationError):
        ArenaCasePlan.model_validate(payload)


@pytest.mark.parametrize("field", ["media_asset_id", "candidate_image_id"])
def test_arena_case_schema_accepts_exact_sqlite_int64_max(field: str) -> None:
    from runway.intelligence.frontier_arena import ArenaCasePlan

    payload = _arena_case(1)
    payload[field] = SQLITE_INT64_MAX
    assert getattr(ArenaCasePlan.model_validate(payload), field) == SQLITE_INT64_MAX


@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_arena_caption_candidate_schema_rejects_ids_outside_sqlite_int64(value: int) -> None:
    from pydantic import ValidationError

    from runway.intelligence.frontier_arena import ArenaArmOutput

    payload = _arena_case(1)["raw_frontier"]
    assert isinstance(payload, dict)
    payload["caption_candidate_id"] = value
    with pytest.raises(ValidationError):
        ArenaArmOutput.model_validate(payload)


def test_arena_caption_candidate_schema_accepts_exact_sqlite_int64_max() -> None:
    from runway.intelligence.frontier_arena import ArenaArmOutput

    payload = _arena_case(1)["raw_frontier"]
    assert isinstance(payload, dict)
    payload["caption_candidate_id"] = SQLITE_INT64_MAX
    assert ArenaArmOutput.model_validate(payload).caption_candidate_id == SQLITE_INT64_MAX

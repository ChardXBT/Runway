from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

SQLITE_INT64_MAX = 9223372036854775807
MAX_PLUS_ONE = SQLITE_INT64_MAX + 1
HUGE_ID = 10**100


def _load_module():
    path = Path(__file__).parents[2] / "scripts" / "editorial_contact_sheet.py"
    spec = importlib.util.spec_from_file_location("editorial_contact_sheet", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE candidate_images (
            id INTEGER PRIMARY KEY,
            search_run_id INTEGER,
            media_asset_id INTEGER,
            search_query TEXT,
            source_domain TEXT,
            final_rank_score REAL,
            detected_topic_json TEXT,
            hard_rejection_reason TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE media_assets (
            id INTEGER PRIMARY KEY,
            local_path TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE proposals (
            id INTEGER PRIMARY KEY,
            status TEXT,
            recommended_caption TEXT,
            alternative_captions_json TEXT,
            factual_uncertainty_warning TEXT,
            candidate_image_id INTEGER
        )
        """
    )
    return connection


def _args(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "candidate_run": None,
        "candidate_ids": None,
        "proposal_min_id": None,
        "proposal_max_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_contact_sheet_candidate_run_rejects_ids_outside_sqlite_int64(value: int) -> None:
    module = _load_module()
    with _connection() as connection, pytest.raises(SystemExit, match="signed 64-bit"):
        module.load_rows(connection, _args(candidate_run=value))


@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_contact_sheet_candidate_id_lists_reject_ids_outside_sqlite_int64(value: int) -> None:
    module = _load_module()
    with _connection() as connection, pytest.raises(SystemExit, match="signed 64-bit"):
        module.load_rows(connection, _args(candidate_ids=f"1,{value}"))


@pytest.mark.parametrize("field", ["proposal_min_id", "proposal_max_id"])
@pytest.mark.parametrize("value", [0, -1, MAX_PLUS_ONE, HUGE_ID])
def test_contact_sheet_proposal_ids_reject_values_outside_sqlite_int64(
    field: str,
    value: int,
) -> None:
    module = _load_module()
    overrides: dict[str, object] = {"proposal_min_id": 1, field: value}
    with _connection() as connection, pytest.raises(SystemExit, match="signed 64-bit"):
        module.load_rows(connection, _args(**overrides))


@pytest.mark.parametrize(
    "args",
    [
        {"candidate_run": SQLITE_INT64_MAX},
        {"candidate_ids": str(SQLITE_INT64_MAX)},
        {"proposal_min_id": SQLITE_INT64_MAX},
        {"proposal_min_id": 1, "proposal_max_id": SQLITE_INT64_MAX},
    ],
)
def test_contact_sheet_accepts_exact_sqlite_int64_max(args: dict[str, object]) -> None:
    module = _load_module()
    with _connection() as connection:
        assert module.load_rows(connection, _args(**args)) == []


def test_contact_sheet_valid_ids_still_load_rows() -> None:
    module = _load_module()
    with _connection() as connection:
        connection.execute(
            """
            INSERT INTO candidate_images (
                id, search_run_id, media_asset_id, search_query, source_domain,
                final_rank_score, detected_topic_json, hard_rejection_reason
            ) VALUES (1, 1, 1, 'query', 'example.test', 0.5, '{}', NULL)
            """
        )
        connection.execute("INSERT INTO media_assets (id, local_path) VALUES (1, 'image.png')")
        rows = module.load_rows(connection, _args(candidate_ids="1"))
    assert [row["id"] for row in rows] == [1]

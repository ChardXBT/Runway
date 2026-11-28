from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from runway.api.app import create_app
from runway.capture.service import CaptureService
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import AuditEvent

MAX_INT64 = 9223372036854775807
OVER_INT64 = MAX_INT64 + 1
HUGE_INT = 10**30
PAGINATED_PATHS = ["/api/catalog", "/api/content", "/api/inbox", "/api/activity"]


@pytest.fixture()
def mock_client(tmp_path: Path) -> Iterator[tuple[Database, TestClient]]:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="mock",
        platform_sync_interval_minutes=0,
    )
    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield app.state.database, client


def forbid_database_sessions(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden_session() -> Any:
        raise AssertionError("invalid offset reached the database layer")

    monkeypatch.setattr(database, "session", forbidden_session)


@pytest.mark.parametrize("path", PAGINATED_PATHS)
@pytest.mark.parametrize("offset", [-1, OVER_INT64, HUGE_INT])
def test_pagination_rejects_offsets_outside_sqlite_int64_before_database(
    mock_client: tuple[Database, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    offset: int,
) -> None:
    database, client = mock_client
    forbid_database_sessions(database, monkeypatch)

    response = client.get(path, params={"offset": offset})

    assert response.status_code == 422
    assert "OverflowError" not in response.text
    assert "too large to convert" not in response.text
    errors = response.json()["detail"]
    assert any(error["loc"][-1] == "offset" for error in errors)


@pytest.mark.parametrize("path", PAGINATED_PATHS)
@pytest.mark.parametrize("offset", [0, MAX_INT64])
def test_pagination_accepts_zero_and_exact_max_int64_offsets(
    mock_client: tuple[Database, TestClient], path: str, offset: int
) -> None:
    _database, client = mock_client

    response = client.get(path, params={"offset": offset})

    assert response.status_code == 200
    assert "OverflowError" not in response.text


def test_valid_offsets_still_page_catalog_results(
    mock_client: tuple[Database, TestClient],
) -> None:
    database, client = mock_client
    CaptureService(database, database.settings).run_fixture()

    first = client.get("/api/catalog", params={"limit": 1, "offset": 0})
    second = client.get("/api/catalog", params={"limit": 1, "offset": 1})

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(first.json()) == 1
    assert len(second.json()) == 1
    assert first.json()[0]["id"] != second.json()[0]["id"]


@pytest.mark.parametrize("path", ["/api/content", "/api/inbox"])
def test_valid_offsets_still_page_platform_results(
    mock_client: tuple[Database, TestClient], path: str
) -> None:
    _database, client = mock_client
    assert client.get("/api/platforms/accounts").status_code == 200

    first = client.get(path, params={"limit": 1, "offset": 0})
    second = client.get(path, params={"limit": 1, "offset": 1})

    assert first.status_code == 200
    assert second.status_code == 200
    first_items = first.json()["items"]
    second_items = second.json()["items"]
    assert len(first_items) == 1
    assert len(second_items) == 1
    assert first_items[0]["id"] != second_items[0]["id"]


def test_valid_offsets_still_page_activity_results(
    mock_client: tuple[Database, TestClient],
) -> None:
    database, client = mock_client
    with database.session() as session:
        session.add_all(
            [
                AuditEvent(
                    event_type="pagination_test_first",
                    entity_type="system",
                    entity_id=None,
                    details_json="{}",
                ),
                AuditEvent(
                    event_type="pagination_test_second",
                    entity_type="system",
                    entity_id=None,
                    details_json="{}",
                ),
            ]
        )

    first = client.get("/api/activity", params={"limit": 1, "offset": 0})
    second = client.get("/api/activity", params={"limit": 1, "offset": 1})

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(first.json()) == 1
    assert len(second.json()) == 1
    assert first.json()[0]["id"] != second.json()[0]["id"]

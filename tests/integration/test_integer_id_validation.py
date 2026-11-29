from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from runway.api.app import create_app
from runway.config import Settings
from runway.db.base import Database
from runway.proposals.service import ProposalService
from runway.publishing.internal import InternalPublisher
from runway.publishing.youtube import YouTubeBrowserPublisher

MAX_INT64 = 9223372036854775807
OVER_INT64 = MAX_INT64 + 1
HUGE_INT = 10**30
INVALID_DATABASE_IDS = [0, -1, OVER_INT64, HUGE_INT]


def forbid_database_sessions(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden_session() -> Any:
        raise AssertionError("invalid ID reached the database layer")

    monkeypatch.setattr(database, "session", forbidden_session)


@pytest.fixture()
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000") as test_client:
        yield test_client


@pytest.mark.parametrize(
    "path_template",
    [
        "/api/generation-runs/{id}",
        "/api/proposals/{id}",
        "/api/publisher/attempts/{id}",
        "/api/catalog/{id}",
        "/api/search-runs/{id}",
        "/api/candidates/{id}",
        "/api/annotations/{id}",
        "/api/catalog/{id}/similar",
        "/api/profiles/{id}",
        "/api/platforms/sync-runs/{id}",
        "/api/platforms/accounts/{id}/sync-runs",
        "/api/content/{id}",
        "/api/analytics/accounts/{id}",
        "/api/inbox/{id}",
    ],
)
@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
def test_api_rejects_invalid_database_ids_before_database_lookup(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path_template: str,
    value: int,
) -> None:
    database = client.app.state.database

    forbid_database_sessions(database, monkeypatch)

    response = client.get(path_template.format(id=value))

    assert response.status_code == 422
    assert "OverflowError" not in response.text
    assert "too large to convert" not in response.text


@pytest.mark.parametrize(
    "path_template",
    [
        "/api/generation-runs/{id}",
        "/api/proposals/{id}",
        "/api/publisher/attempts/{id}",
        "/api/catalog/{id}",
        "/api/search-runs/{id}",
        "/api/candidates/{id}",
        "/api/annotations/{id}",
        "/api/catalog/{id}/similar",
        "/api/profiles/{id}",
        "/api/platforms/sync-runs/{id}",
        "/api/platforms/accounts/{id}/sync-runs",
        "/api/content/{id}",
        "/api/analytics/accounts/{id}",
        "/api/inbox/{id}",
    ],
)
def test_api_exact_max_int64_reaches_a_clean_not_found(
    client: TestClient, path_template: str
) -> None:
    response = client.get(path_template.format(id=MAX_INT64))

    assert response.status_code == 404
    assert "OverflowError" not in response.text


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
def test_api_rejects_invalid_ids_in_queries_and_bodies(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, value: int
) -> None:
    forbid_database_sessions(client.app.state.database, monkeypatch)
    responses = [
        client.get(f"/api/editorial/next?proposal_id={value}"),
        client.get(f"/api/content?account_id={value}"),
        client.get(f"/api/inbox?content_id={value}"),
        client.post("/api/proposals/1/replace", json={"candidate_id": value}),
        client.post(
            "/api/lineup/push",
            json={"confirmed": True, "mode": "assisted", "proposal_ids": [value]},
        ),
        client.post("/api/content/groups", json={"title": "group", "content_ids": [value]}),
    ]

    assert all(response.status_code == 422 for response in responses)
    assert all("too large to convert" not in response.text for response in responses)


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
def test_proposal_service_rejects_invalid_ids_before_database_lookup(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    value: int,
) -> None:
    service = ProposalService(database, database.settings)

    forbid_database_sessions(database, monkeypatch)
    operations: list[Callable[[], object]] = [
        lambda: service.detail(value),
        lambda: service.generation_status(value),
        lambda: service.next_for_review(proposal_id=value),
        lambda: service.next_for_review(exclude_id=value),
        lambda: service.next_available_slot(exclude_proposal_id=value),
        lambda: service.edit_caption(value, "caption"),
        lambda: service.select_alternative(value, 0),
        lambda: service.approve(value),
        lambda: service.accept_to_lineup(value, "caption"),
        lambda: service.reject(value, "not a fit"),
        lambda: service.record_feedback(value, verdict="rejected"),
        lambda: service.review_rights(value, "blocked"),
        lambda: service.reschedule(value, date(2099, 1, 1)),
        lambda: service.correct_candidate_metadata(value, {"franchise": "test"}),
    ]

    for operation in operations:
        with pytest.raises(ValueError, match="signed 64-bit integer range"):
            operation()


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
async def test_proposal_service_async_entry_points_reject_invalid_ids(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    value: int,
) -> None:
    service = ProposalService(database, database.settings)

    forbid_database_sessions(database, monkeypatch)

    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await service.regenerate_captions(value)
    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await service.replace_image(value, candidate_id=1)
    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await service.replace_image(1, candidate_id=value)


def test_proposal_service_exact_max_int64_is_a_clean_lookup_miss(database: Database) -> None:
    service = ProposalService(database, database.settings)

    with pytest.raises(LookupError, match="not found"):
        service.detail(MAX_INT64)
    with pytest.raises(LookupError, match="not found"):
        service.generation_status(MAX_INT64)
    assert service.next_for_review(proposal_id=MAX_INT64) is None


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
def test_youtube_publisher_sync_entry_points_reject_invalid_ids_before_database_lookup(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    value: int,
) -> None:
    publisher = YouTubeBrowserPublisher(database, database.settings)

    forbid_database_sessions(database, monkeypatch)
    operations: list[Callable[[], object]] = [
        lambda: publisher.prepare_assisted_batch([value]),
        lambda: publisher.queue_attempt(value),
        lambda: publisher.queue_attempts([value]),
        lambda: publisher.attempt_status(value),
        lambda: publisher.latest_attempt(value),
    ]

    for operation in operations:
        with pytest.raises(ValueError, match="signed 64-bit integer range"):
            operation()


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
async def test_youtube_publisher_async_entry_points_reject_invalid_ids_before_database_lookup(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    value: int,
) -> None:
    publisher = YouTubeBrowserPublisher(database, database.settings)

    forbid_database_sessions(database, monkeypatch)

    async_operations = [
        publisher.prepare_attempt(value),
        publisher.confirm_schedule(
            value,
            confirmation_token="x" * 20,
            confirmation_phrase=YouTubeBrowserPublisher.confirmation_phrase(1),
        ),
        publisher.process_queued_attempt(value),
        publisher.update_lineup(value, final_caption="caption"),
        publisher.remove_from_lineup(value),
        publisher.verify_scheduled_post(value),
    ]
    for operation in async_operations:
        with pytest.raises(ValueError, match="signed 64-bit integer range"):
            await operation


@pytest.mark.parametrize("value", INVALID_DATABASE_IDS)
async def test_internal_publisher_rejects_invalid_ids_before_database_lookup(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    value: int,
) -> None:
    publisher = InternalPublisher(database, database.settings)

    forbid_database_sessions(database, monkeypatch)

    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await publisher.prepare_post(value)
    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await publisher.schedule_post(value)
    with pytest.raises(ValueError, match="signed 64-bit integer range"):
        await publisher.verify_scheduled_post(value)


async def test_publisher_exact_max_int64_is_a_clean_lookup_miss(database: Database) -> None:
    youtube = YouTubeBrowserPublisher(database, database.settings)
    internal = InternalPublisher(database, database.settings)

    with pytest.raises(LookupError, match="not found"):
        youtube.attempt_status(MAX_INT64)
    assert youtube.latest_attempt(MAX_INT64) is None
    with pytest.raises(LookupError, match="not found"):
        await internal.prepare_post(MAX_INT64)

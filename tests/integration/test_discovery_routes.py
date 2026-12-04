from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import runway.api.discovery_routes as discovery_routes
from runway.api.discovery_routes import (
    CandidateRejectRequest,
    SearchRunRequest,
    build_discovery_router,
)

MAX_INT64 = 9223372036854775807
OVER_INT64 = MAX_INT64 + 1
HUGE_INT = 10**30


class _Dumpable:
    def __init__(self, payload: dict[str, object]):
        self.payload = payload

    def model_dump(self) -> dict[str, object]:
        return dict(self.payload)


@pytest.fixture()
def dependencies() -> tuple[object, object]:
    return object(), object()


@pytest.fixture()
def client(dependencies: tuple[object, object]) -> Iterator[TestClient]:
    database, settings = dependencies
    application = FastAPI()
    application.include_router(build_discovery_router(database, settings))
    with TestClient(
        application,
        base_url="http://127.0.0.1:8000",
        raise_server_exceptions=False,
    ) as test_client:
        yield test_client


@pytest.fixture()
def discovery_service(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    service = Mock()
    service.discover = AsyncMock(return_value={"run_id": 1, "status": "completed"})
    service.run_status = Mock(return_value={"id": 1, "status": "completed"})
    service.list_candidates = Mock(return_value=[{"id": 2, "title": "candidate"}])
    service.detail = Mock(return_value={"id": 3, "source_domain": "example.com"})
    service.reject_candidate = Mock(
        return_value={"id": 3, "hard_rejection_reason": "user_rejected"}
    )
    service.block_domain = Mock(return_value={"id": 3, "source_domain": "example.com"})
    factory = Mock(return_value=service)
    monkeypatch.setattr(discovery_routes, "DiscoveryService", factory)
    return factory, service


@pytest.fixture()
def caption_service(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    service = Mock()
    service.generate = AsyncMock(
        return_value=_Dumpable(
            {
                "recommended": "What is happening here?",
                "alternatives": ["Why is this happening?"],
            }
        )
    )
    factory = Mock(return_value=service)
    monkeypatch.setattr(discovery_routes, "CaptionService", factory)
    return factory, service


def test_build_discovery_router_registers_expected_surface(
    dependencies: tuple[object, object],
) -> None:
    database, settings = dependencies
    router = build_discovery_router(database, settings)

    assert router.prefix == "/api"
    assert router.tags == ["discovery"]
    assert len(router.routes) == 7
    methods = {
        (route.path, method) for route in router.routes for method in (route.methods or set())
    }
    assert methods == {
        ("/api/search-runs", "POST"),
        ("/api/search-runs/{run_id}", "GET"),
        ("/api/search-runs/{run_id}/results", "GET"),
        ("/api/candidates/{candidate_id}", "GET"),
        ("/api/candidates/{candidate_id}/captions", "POST"),
        ("/api/candidates/{candidate_id}/reject", "POST"),
        ("/api/candidates/{candidate_id}/block-domain", "POST"),
    }


def test_search_run_request_defaults_are_independent() -> None:
    first = SearchRunRequest()
    second = SearchRunRequest()

    assert first.days == 10
    assert first.provider == "fixture"
    assert first.manual_urls == []
    assert first.dry_run is False
    assert first.live is False
    first.manual_urls.append("https://example.com/one.png")
    assert second.manual_urls == []


@pytest.mark.parametrize("days", [1, 30])
def test_search_run_request_accepts_day_boundaries(days: int) -> None:
    assert SearchRunRequest(days=days).days == days


@pytest.mark.parametrize("days", [None, "", 0, -1, 31, OVER_INT64, HUGE_INT])
def test_search_run_request_rejects_days_outside_contract(days: object) -> None:
    with pytest.raises(ValidationError):
        SearchRunRequest(days=days)  # type: ignore[arg-type]


def test_search_run_request_preserves_unicode_and_duplicate_manual_urls() -> None:
    urls = [
        "https://example.com/ümlaut-😀.png",
        "https://example.com/ümlaut-😀.png",
    ]

    model = SearchRunRequest(provider="😀", manual_urls=urls, dry_run=True, live=True)

    assert model.provider == "😀"
    assert model.manual_urls == urls
    assert model.dry_run is True
    assert model.live is True


def test_candidate_reject_request_defaults_and_unicode_reason() -> None:
    assert CandidateRejectRequest().reason == "user_rejected"
    assert CandidateRejectRequest(reason="unicode 😀 reason").reason == "unicode 😀 reason"


@pytest.mark.parametrize("reason", [None, ""])
def test_candidate_reject_request_rejects_null_or_empty_reason(reason: object) -> None:
    with pytest.raises(ValidationError):
        CandidateRejectRequest(reason=reason)  # type: ignore[arg-type]


def test_create_search_run_passes_normal_input_to_service(
    client: TestClient,
    dependencies: tuple[object, object],
    discovery_service: tuple[Mock, Mock],
) -> None:
    database, settings = dependencies
    factory, service = discovery_service
    service.discover.return_value = {
        "run_id": 42,
        "status": "completed",
        "summary": "héllo 😀",
    }
    urls = [
        "https://example.com/ümlaut-😀.png",
        "https://example.com/ümlaut-😀.png",
    ]

    response = client.post(
        "/api/search-runs",
        json={
            "days": 1,
            "provider": "manual",
            "manual_urls": urls,
            "dry_run": True,
            "live": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"run_id": 42, "status": "completed", "summary": "héllo 😀"}
    factory.assert_called_once_with(database, settings)
    service.discover.assert_awaited_once_with(
        days=1,
        provider_name="manual",
        manual_urls=urls,
        dry_run=True,
        live=True,
    )


def test_create_search_run_empty_object_uses_defaults(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service

    response = client.post("/api/search-runs", json={})

    assert response.status_code == 200
    service.discover.assert_awaited_once_with(
        days=10,
        provider_name="fixture",
        manual_urls=[],
        dry_run=False,
        live=False,
    )


def test_create_search_run_requires_a_json_body(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    factory, service = discovery_service

    response = client.post("/api/search-runs")

    assert response.status_code == 422
    factory.assert_not_called()
    service.discover.assert_not_called()


def test_create_search_run_rejects_malformed_json(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    factory, service = discovery_service

    response = client.post(
        "/api/search-runs",
        content=b'{"days":',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422
    factory.assert_not_called()
    service.discover.assert_not_called()


@pytest.mark.parametrize("days", [None, "", 0, -1, 31, OVER_INT64, HUGE_INT])
def test_create_search_run_rejects_invalid_days_before_service(
    client: TestClient, discovery_service: tuple[Mock, Mock], days: object
) -> None:
    factory, service = discovery_service

    response = client.post("/api/search-runs", json={"days": days})

    assert response.status_code == 422
    factory.assert_not_called()
    service.discover.assert_not_called()


@pytest.mark.parametrize(
    "manual_urls",
    [None, "https://example.com/one.png", [None], [1], [{}]],
)
def test_create_search_run_rejects_malformed_manual_urls_before_service(
    client: TestClient, discovery_service: tuple[Mock, Mock], manual_urls: object
) -> None:
    factory, service = discovery_service

    response = client.post("/api/search-runs", json={"manual_urls": manual_urls})

    assert response.status_code == 422
    factory.assert_not_called()
    service.discover.assert_not_called()


@pytest.mark.parametrize("provider", [None, 1, [], {}])
def test_create_search_run_rejects_non_string_provider_before_service(
    client: TestClient, discovery_service: tuple[Mock, Mock], provider: object
) -> None:
    factory, service = discovery_service

    response = client.post("/api/search-runs", json={"provider": provider})

    assert response.status_code == 422
    factory.assert_not_called()
    service.discover.assert_not_called()


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (LookupError, "provider is not configured"),
        (ValueError, "manual image URLs must use HTTP or HTTPS"),
    ],
)
def test_create_search_run_maps_domain_errors_to_422(
    client: TestClient,
    discovery_service: tuple[Mock, Mock],
    error: type[Exception],
    message: str,
) -> None:
    _factory, service = discovery_service
    service.discover.side_effect = error(message)

    response = client.post("/api/search-runs", json={})

    assert response.status_code == 422
    assert response.json() == {"detail": message}


def test_create_search_run_timeout_does_not_report_success(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.discover.side_effect = TimeoutError("provider timed out")

    response = client.post("/api/search-runs", json={})

    assert response.status_code == 500
    assert response.text == "Internal Server Error"


def test_search_status_returns_service_payload(
    client: TestClient,
    dependencies: tuple[object, object],
    discovery_service: tuple[Mock, Mock],
) -> None:
    database, settings = dependencies
    factory, service = discovery_service
    service.run_status.return_value = {
        "id": 9,
        "status": "completed",
        "completed_at": "2026-01-02T03:04:05+00:00",
    }

    response = client.get("/api/search-runs/9")

    assert response.status_code == 200
    assert response.json() == {
        "id": 9,
        "status": "completed",
        "completed_at": "2026-01-02T03:04:05+00:00",
    }
    factory.assert_called_once_with(database, settings)
    service.run_status.assert_called_once_with(9)


def test_search_status_missing_run_is_404(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.run_status.side_effect = LookupError("search run 9 not found")

    response = client.get("/api/search-runs/9")

    assert response.status_code == 404
    assert response.json() == {"detail": "search run 9 not found"}


def test_search_results_returns_candidate_list(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.list_candidates.return_value = [
        {"id": 2, "source_page_url": "https://example.com/ümlaut-😀.png"}
    ]

    response = client.get("/api/search-runs/8/results")

    assert response.status_code == 200
    assert response.json() == [{"id": 2, "source_page_url": "https://example.com/ümlaut-😀.png"}]
    service.list_candidates.assert_called_once_with(run_id=8)


def test_search_results_can_be_empty(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.list_candidates.return_value = []

    response = client.get("/api/search-runs/8/results")

    assert response.status_code == 200
    assert response.json() == []


def test_candidate_detail_returns_service_payload(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.detail.return_value = {"id": 7, "source_domain": "example.com"}

    response = client.get("/api/candidates/7")

    assert response.status_code == 200
    assert response.json() == {"id": 7, "source_domain": "example.com"}
    service.detail.assert_called_once_with(7)


def test_candidate_detail_missing_candidate_is_404(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.detail.side_effect = LookupError("candidate 7 not found")

    response = client.get("/api/candidates/7")

    assert response.status_code == 404
    assert response.json() == {"detail": "candidate 7 not found"}


def test_candidate_captions_returns_model_dump(
    client: TestClient,
    dependencies: tuple[object, object],
    caption_service: tuple[Mock, Mock],
) -> None:
    database, settings = dependencies
    factory, service = caption_service

    response = client.post("/api/candidates/6/captions")

    assert response.status_code == 200
    assert response.json() == {
        "recommended": "What is happening here?",
        "alternatives": ["Why is this happening?"],
    }
    factory.assert_called_once_with(database, settings)
    service.generate.assert_awaited_once_with(6)


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (LookupError, 404, "candidate 6 not found"),
        (ValueError, 422, "captions cannot be generated for a hard-rejected candidate"),
    ],
)
def test_candidate_captions_maps_domain_errors(
    client: TestClient,
    caption_service: tuple[Mock, Mock],
    error: type[Exception],
    status: int,
    message: str,
) -> None:
    _factory, service = caption_service
    service.generate.side_effect = error(message)

    response = client.post("/api/candidates/6/captions")

    assert response.status_code == status
    assert response.json() == {"detail": message}


def test_reject_candidate_empty_object_uses_default_reason(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service

    response = client.post("/api/candidates/5/reject", json={})

    assert response.status_code == 200
    assert response.json() == {"id": 3, "hard_rejection_reason": "user_rejected"}
    service.reject_candidate.assert_called_once_with(5, "user_rejected")


def test_reject_candidate_passes_unicode_reason(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    reason = "unicode 😀 reason"

    response = client.post("/api/candidates/5/reject", json={"reason": reason})

    assert response.status_code == 200
    service.reject_candidate.assert_called_once_with(5, reason)


def test_reject_candidate_rejects_empty_reason_before_service(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    factory, service = discovery_service

    response = client.post("/api/candidates/5/reject", json={"reason": ""})

    assert response.status_code == 422
    factory.assert_not_called()
    service.reject_candidate.assert_not_called()


def test_reject_candidate_exact_max_int64_reaches_service(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service

    response = client.post(f"/api/candidates/{MAX_INT64}/reject", json={})

    assert response.status_code == 200
    service.reject_candidate.assert_called_once_with(MAX_INT64, "user_rejected")


def test_reject_candidate_missing_candidate_is_404(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.reject_candidate.side_effect = LookupError("candidate 5 not found")

    response = client.post("/api/candidates/5/reject", json={})

    assert response.status_code == 404
    assert response.json() == {"detail": "candidate 5 not found"}


def test_block_domain_returns_service_payload(
    client: TestClient, discovery_service: tuple[Mock, Mock]
) -> None:
    _factory, service = discovery_service
    service.block_domain.return_value = {"id": 4, "source_domain": "example.com"}

    response = client.post("/api/candidates/4/block-domain")

    assert response.status_code == 200
    assert response.json() == {"id": 4, "source_domain": "example.com"}
    service.block_domain.assert_called_once_with(4)


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (LookupError, 404, "candidate 4 not found"),
        (ValueError, 422, "candidate has no source domain"),
    ],
)
def test_block_domain_maps_domain_errors(
    client: TestClient,
    discovery_service: tuple[Mock, Mock],
    error: type[Exception],
    status: int,
    message: str,
) -> None:
    _factory, service = discovery_service
    service.block_domain.side_effect = error(message)

    response = client.post("/api/candidates/4/block-domain")

    assert response.status_code == status
    assert response.json() == {"detail": message}


@pytest.mark.parametrize(
    ("method", "path_template"),
    [
        ("GET", "/api/search-runs/{id}"),
        ("GET", "/api/search-runs/{id}/results"),
        ("GET", "/api/candidates/{id}"),
        ("POST", "/api/candidates/{id}/captions"),
        ("POST", "/api/candidates/{id}/reject"),
        ("POST", "/api/candidates/{id}/block-domain"),
    ],
)
@pytest.mark.parametrize("raw_id", [0, -1, OVER_INT64, HUGE_INT, "not-an-int"])
def test_invalid_database_ids_are_rejected_before_service(
    client: TestClient,
    discovery_service: tuple[Mock, Mock],
    caption_service: tuple[Mock, Mock],
    method: str,
    path_template: str,
    raw_id: object,
) -> None:
    discovery_factory, discovery = discovery_service
    caption_factory, captions = caption_service
    path = path_template.format(id=raw_id)

    response = client.post(path, json={}) if method == "POST" else client.get(path)

    assert response.status_code == 422
    discovery_factory.assert_not_called()
    caption_factory.assert_not_called()
    discovery.run_status.assert_not_called()
    discovery.list_candidates.assert_not_called()
    discovery.detail.assert_not_called()
    discovery.reject_candidate.assert_not_called()
    discovery.block_domain.assert_not_called()
    captions.generate.assert_not_called()

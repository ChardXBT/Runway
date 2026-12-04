from __future__ import annotations

import importlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import runway.api.catalog_routes as catalog_routes
from runway.api.app import create_app
from runway.api.catalog_routes import (
    BrowserCheckpointRequest,
    EligibilityRequest,
    FixtureCaptureRequest,
    build_catalog_router,
)
from runway.capture.schemas import BrowserDomSnapshot
from runway.capture.service import CaptureResult
from runway.config import Settings
from runway.db.base import Database

MAX_INT64 = 2**63 - 1
OVER_INT64 = MAX_INT64 + 1
HUGE_INT = 10**30
BROWSER_CHECKPOINT_BYTE_LIMIT = 4 * 1024 * 1024
OBSERVED_AT = "2026-07-17T12:00:00+00:00"
CHECKPOINT_CHANNEL_URL = "https://www.youtube.com/channel/test/posts"
BROWSER_SOURCE_HEADER = {"x-runway-capture-source": "browser-agent"}


def snapshot_payload(
    html: str = "<ytd-backstage-post-thread-renderer />",
    observed_at: str = OBSERVED_AT,
) -> dict[str, str]:
    return {"html": html, "observed_at": observed_at}


def checkpoint_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "channel_url": CHECKPOINT_CHANNEL_URL,
        "records": [snapshot_payload()],
        "surface_card_count": 1,
        "surface_tail_key": "UgkxTail",
        "finalize": False,
        "expected_total": None,
    }
    payload.update(overrides)
    return payload


def checkpoint_model_kwargs() -> dict[str, Any]:
    return {
        "channel_url": CHECKPOINT_CHANNEL_URL,
        "records": [BrowserDomSnapshot(html="<html />", observed_at=OBSERVED_AT)],
        "surface_card_count": 1,
        "surface_tail_key": "tail",
    }


def checkpoint_html(post_id: str, caption: str = "Browser checkpoint caption.") -> str:
    return f"""
    <ytd-backstage-post-thread-renderer>
      <a href="/post/{post_id}">permalink</a>
      <yt-formatted-string id="content-text">{caption}</yt-formatted-string>
      <yt-formatted-string id="published-time-text">1 day ago</yt-formatted-string>
      <ytd-backstage-image-renderer>
        <img src="fixture://history-01">
      </ytd-backstage-image-renderer>
    </ytd-backstage-post-thread-renderer>
    """


class FakeCaptureService:
    def __init__(self) -> None:
        self.latest: dict[str, object] | None = None
        self.fixture_calls: list[dict[str, object]] = []
        self.checkpoint_calls: list[dict[str, object]] = []
        self.checkpoint_error: str | None = None

    def latest_status(self) -> dict[str, object] | None:
        return self.latest

    def run_fixture(
        self,
        *,
        resume: bool,
        max_posts: int | None,
        dry_run: bool,
    ) -> CaptureResult:
        self.fixture_calls.append({"resume": resume, "max_posts": max_posts, "dry_run": dry_run})
        return CaptureResult(
            run_id=7,
            status="completed",
            posts_seen=12,
            posts_created=12,
            posts_updated=0,
            media_downloaded=12,
            diagnostics=1,
            cursor=12,
        )

    def append_dom_checkpoint(
        self,
        records: list[BrowserDomSnapshot],
        *,
        channel_url: str,
        surface_card_count: int,
        surface_tail_key: str,
        finalize: bool,
        expected_total: int | None,
    ) -> CaptureResult:
        self.checkpoint_calls.append(
            {
                "records": records,
                "channel_url": channel_url,
                "surface_card_count": surface_card_count,
                "surface_tail_key": surface_tail_key,
                "finalize": finalize,
                "expected_total": expected_total,
            }
        )
        if self.checkpoint_error is not None:
            raise ValueError(self.checkpoint_error)
        return CaptureResult(
            run_id=8,
            status="paused",
            posts_seen=len(records),
            posts_created=len(records),
            posts_updated=0,
            media_downloaded=0,
            diagnostics=0,
            cursor=len(records),
        )


class FakeCatalogService:
    def __init__(self) -> None:
        self.status_payload: dict[str, object] = {"total_posts": 2}
        self.verify_payload: dict[str, Any] = {"total_posts": 2}
        self.list_payload: list[dict[str, object]] = [{"id": 1}]
        self.detail_payload: dict[str, object] = {"id": 1, "is_training_eligible": True}
        self.verify_calls: list[dict[str, object]] = []
        self.list_calls: list[dict[str, object]] = []
        self.detail_calls: list[int] = []
        self.eligibility_calls: list[tuple[int, bool]] = []
        self.missing_post_ids: set[int] = set()

    def status(self) -> dict[str, object]:
        return self.status_payload

    def verify(self, *, write_reports: bool) -> dict[str, Any]:
        self.verify_calls.append({"write_reports": write_reports})
        return self.verify_payload

    def list_posts(self, **kwargs: object) -> list[dict[str, object]]:
        self.list_calls.append(kwargs)
        return self.list_payload

    def detail(self, post_id: int) -> dict[str, object]:
        self.detail_calls.append(post_id)
        if post_id in self.missing_post_ids:
            raise LookupError(f"post {post_id} not found")
        return self.detail_payload

    def set_training_eligibility(self, post_id: int, eligible: bool) -> dict[str, object]:
        self.eligibility_calls.append((post_id, eligible))
        if post_id in self.missing_post_ids:
            raise LookupError(f"post {post_id} not found")
        return {**self.detail_payload, "id": post_id, "is_training_eligible": eligible}


@pytest.fixture()
def route_client(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, FakeCaptureService, FakeCatalogService]]:
    capture = FakeCaptureService()
    catalog = FakeCatalogService()
    monkeypatch.setattr(
        catalog_routes,
        "CaptureService",
        lambda _database, _settings: capture,
    )
    monkeypatch.setattr(
        catalog_routes,
        "CatalogService",
        lambda _database, _settings: catalog,
    )
    application = FastAPI()
    application.include_router(build_catalog_router(cast(Database, None), settings))
    with TestClient(application) as client:
        yield client, capture, catalog


@pytest.fixture()
def api_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, Settings]]:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="mock",
        platform_sync_interval_minutes=0,
    )

    def forbidden_download(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("catalog route tests must not download network media")

    monkeypatch.setattr("runway.capture.service.download_image", forbidden_download)
    api_app_module = importlib.import_module("runway.api.app")
    monkeypatch.setattr(api_app_module, "_checkout_revision", lambda: "test-revision")
    application = create_app(settings)
    with TestClient(application, base_url="http://127.0.0.1:8000") as client:
        yield client, settings
    application.state.database.engine.dispose()


def test_fixture_capture_request_defaults_and_integer_boundaries() -> None:
    assert FixtureCaptureRequest().model_dump() == {
        "resume": True,
        "max_posts": None,
        "dry_run": False,
    }
    assert FixtureCaptureRequest(max_posts=1).max_posts == 1
    assert FixtureCaptureRequest(max_posts=HUGE_INT).max_posts == HUGE_INT
    assert FixtureCaptureRequest(max_posts=None).max_posts is None

    for invalid in (0, -1, -HUGE_INT):
        with pytest.raises(ValidationError):
            FixtureCaptureRequest(max_posts=invalid)


def test_eligibility_request_requires_a_boolean() -> None:
    assert EligibilityRequest(is_training_eligible=True).is_training_eligible is True
    assert EligibilityRequest(is_training_eligible=False).is_training_eligible is False

    for payload in ({}, {"is_training_eligible": None}):
        with pytest.raises(ValidationError):
            EligibilityRequest.model_validate(payload)


def test_browser_checkpoint_request_count_text_and_numeric_boundaries() -> None:
    for count in (1, 10):
        kwargs = checkpoint_model_kwargs() | {
            "records": [
                BrowserDomSnapshot(html=f"<html>{index}</html>", observed_at=OBSERVED_AT)
                for index in range(count)
            ]
        }
        assert len(BrowserCheckpointRequest.model_validate(kwargs).records) == count

    for count in (0, 11):
        kwargs = checkpoint_model_kwargs() | {
            "records": [
                BrowserDomSnapshot(html=f"<html>{index}</html>", observed_at=OBSERVED_AT)
                for index in range(count)
            ]
        }
        with pytest.raises(ValidationError):
            BrowserCheckpointRequest.model_validate(kwargs)

    for value in (0, -1):
        with pytest.raises(ValidationError):
            BrowserCheckpointRequest.model_validate(
                checkpoint_model_kwargs() | {"surface_card_count": value}
            )
        with pytest.raises(ValidationError):
            BrowserCheckpointRequest.model_validate(
                checkpoint_model_kwargs() | {"expected_total": value}
            )

    huge = checkpoint_model_kwargs() | {
        "surface_card_count": HUGE_INT,
        "expected_total": HUGE_INT,
    }
    assert BrowserCheckpointRequest.model_validate(huge).expected_total == HUGE_INT

    unicode_tail = "\u754c" * 200
    unicode_kwargs = checkpoint_model_kwargs() | {"surface_tail_key": unicode_tail}
    assert BrowserCheckpointRequest.model_validate(unicode_kwargs).surface_tail_key == unicode_tail
    with pytest.raises(ValidationError):
        BrowserCheckpointRequest.model_validate(
            checkpoint_model_kwargs() | {"surface_tail_key": "\u754c" * 201}
        )
    with pytest.raises(ValidationError):
        BrowserCheckpointRequest.model_validate(
            checkpoint_model_kwargs() | {"surface_tail_key": ""}
        )


def test_browser_snapshot_html_and_observed_at_boundaries() -> None:
    snapshot = BrowserDomSnapshot(html="x", observed_at="2026-07-17T12:00:00+05:30")
    assert snapshot.observed_at.utcoffset() is not None
    assert snapshot.observed_at.isoformat() == "2026-07-17T12:00:00+05:30"
    assert BrowserDomSnapshot(html="x" * 1_000_000, observed_at=OBSERVED_AT)

    for kwargs in (
        {"html": "", "observed_at": OBSERVED_AT},
        {"html": "x" * 1_000_001, "observed_at": OBSERVED_AT},
        {"html": "x", "observed_at": "not-a-datetime"},
        {"html": "x", "observed_at": None},
    ):
        with pytest.raises(ValidationError):
            BrowserDomSnapshot.model_validate(kwargs)


def test_build_catalog_router_registers_the_public_catalog_surface(settings: Settings) -> None:
    router = build_catalog_router(cast(Database, None), settings)
    routes = {
        (getattr(route, "path", ""), frozenset(getattr(route, "methods", set())))
        for route in router.routes
    }

    assert router.prefix == "/api"
    assert routes == {
        ("/api/capture/runs", frozenset({"GET"})),
        ("/api/capture/fixture", frozenset({"POST"})),
        ("/api/capture/browser-checkpoint", frozenset({"POST"})),
        ("/api/catalog/status", frozenset({"GET"})),
        ("/api/catalog/verify", frozenset({"GET"})),
        ("/api/catalog", frozenset({"GET"})),
        ("/api/catalog/{post_id}/eligibility", frozenset({"PATCH"})),
        ("/api/catalog/{post_id}", frozenset({"GET"})),
    }


def test_capture_runs_returns_latest_status_or_none(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client

    assert client.get("/api/capture/runs").json() == {"latest": None}

    capture.latest = {"run_id": 3, "status": "paused", "posts_seen": 4}
    response = client.get("/api/capture/runs")

    assert response.status_code == 200
    assert response.json() == {"latest": capture.latest}


def test_fixture_route_uses_request_defaults_and_returns_capture_result(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client

    response = client.post("/api/capture/fixture", json={})

    assert response.status_code == 200
    assert response.json() == {
        "run_id": 7,
        "status": "completed",
        "posts_seen": 12,
        "posts_created": 12,
        "posts_updated": 0,
        "media_downloaded": 12,
        "diagnostics": 1,
        "cursor": 12,
    }
    assert capture.fixture_calls == [{"resume": True, "max_posts": None, "dry_run": False}]


@pytest.mark.parametrize("max_posts", [1, HUGE_INT, None])
def test_fixture_route_accepts_positive_none_and_unbounded_large_max_posts(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    max_posts: int | None,
) -> None:
    client, capture, _catalog = route_client

    response = client.post(
        "/api/capture/fixture",
        json={"resume": False, "max_posts": max_posts, "dry_run": True},
    )

    assert response.status_code == 200
    assert capture.fixture_calls == [{"resume": False, "max_posts": max_posts, "dry_run": True}]


@pytest.mark.parametrize("max_posts", [0, -1, -HUGE_INT])
def test_fixture_route_rejects_zero_and_negative_max_posts_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    max_posts: int,
) -> None:
    client, capture, _catalog = route_client

    response = client.post("/api/capture/fixture", json={"max_posts": max_posts})

    assert response.status_code == 422
    assert capture.fixture_calls == []


def test_browser_checkpoint_route_passes_valid_input_to_capture_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client
    payload = checkpoint_payload(
        records=[
            snapshot_payload(
                html="<html>Unicode café \u661f\u7a7a</html>",
                observed_at="2026-07-17T12:00:00+05:30",
            )
        ],
        surface_card_count=9,
        surface_tail_key="\u754c" * 200,
        finalize=True,
        expected_total=9,
    )

    response = client.post(
        "/api/capture/browser-checkpoint", json=payload, headers=BROWSER_SOURCE_HEADER
    )

    assert response.status_code == 200
    assert response.json()["posts_seen"] == 1
    assert len(capture.checkpoint_calls) == 1
    call = capture.checkpoint_calls[0]
    assert call["channel_url"] == CHECKPOINT_CHANNEL_URL
    assert call["surface_card_count"] == 9
    assert call["surface_tail_key"] == "\u754c" * 200
    assert call["finalize"] is True
    assert call["expected_total"] == 9
    records = call["records"]
    assert isinstance(records, list)
    assert records[0].html == "<html>Unicode café \u661f\u7a7a</html>"
    assert records[0].observed_at.isoformat() == "2026-07-17T06:30:00+00:00"


def test_browser_checkpoint_requires_the_browser_agent_header(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client

    missing = client.post("/api/capture/browser-checkpoint", json=checkpoint_payload())
    wrong = client.post(
        "/api/capture/browser-checkpoint",
        json=checkpoint_payload(),
        headers={"x-runway-capture-source": "curl"},
    )

    assert missing.status_code == 422
    assert wrong.status_code == 400
    assert wrong.json() == {"detail": "invalid browser capture source"}
    assert capture.checkpoint_calls == []


def test_browser_checkpoint_maps_service_validation_errors_to_422(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client
    capture.checkpoint_error = "browser checkpoint requires an HTTPS youtube.com channel URL"

    response = client.post(
        "/api/capture/browser-checkpoint", json=checkpoint_payload(), headers=BROWSER_SOURCE_HEADER
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "browser checkpoint requires an HTTPS youtube.com channel URL"
    }


def test_browser_checkpoint_rejects_malformed_json_and_missing_keys_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client

    malformed = client.post(
        "/api/capture/browser-checkpoint",
        content=b"{not-json",
        headers={"content-type": "application/json", **BROWSER_SOURCE_HEADER},
    )
    missing = client.post("/api/capture/browser-checkpoint", json={}, headers=BROWSER_SOURCE_HEADER)

    assert malformed.status_code == 422
    assert missing.status_code == 422
    missing_locations = {tuple(error["loc"]) for error in missing.json()["detail"]}
    assert ("body", "channel_url") in missing_locations
    assert ("body", "records") in missing_locations
    assert ("body", "surface_card_count") in missing_locations
    assert ("body", "surface_tail_key") in missing_locations
    assert capture.checkpoint_calls == []


@pytest.mark.parametrize(
    "override",
    [
        {"records": None},
        {"channel_url": None},
        {"surface_card_count": None},
        {"surface_tail_key": None},
        {"finalize": None},
        {"records": []},
        {"surface_card_count": 0},
        {"surface_card_count": -1},
        {"surface_tail_key": ""},
        {"surface_tail_key": "x" * 201},
        {"expected_total": 0},
        {"expected_total": -1},
    ],
)
def test_browser_checkpoint_rejects_invalid_model_boundaries_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    override: dict[str, Any],
) -> None:
    client, capture, _catalog = route_client

    response = client.post(
        "/api/capture/browser-checkpoint",
        json=checkpoint_payload(**override),
        headers=BROWSER_SOURCE_HEADER,
    )

    assert response.status_code == 422
    assert capture.checkpoint_calls == []


def test_browser_checkpoint_size_uses_utf8_bytes_and_enforces_exact_4_mib_boundary(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, capture, _catalog = route_client
    # 999,999 + 999,999 + 97,154 copies of the two-byte character "é" are exactly 4 MiB.
    exact_records = [
        snapshot_payload(html="é" * 999_999),
        snapshot_payload(html="é" * 999_999),
        snapshot_payload(html="é" * 97_154),
    ]
    exact = client.post(
        "/api/capture/browser-checkpoint",
        json=checkpoint_payload(records=exact_records),
        headers=BROWSER_SOURCE_HEADER,
    )

    assert sum(len(record["html"].encode("utf-8")) for record in exact_records) == (
        BROWSER_CHECKPOINT_BYTE_LIMIT
    )
    assert exact.status_code == 200
    assert len(capture.checkpoint_calls) == 1

    oversized_records = exact_records.copy()
    oversized_records[-1] = snapshot_payload(html=("é" * 97_154) + "x")
    oversized = client.post(
        "/api/capture/browser-checkpoint",
        json=checkpoint_payload(records=oversized_records),
        headers=BROWSER_SOURCE_HEADER,
    )

    assert sum(len(record["html"].encode("utf-8")) for record in oversized_records) == (
        BROWSER_CHECKPOINT_BYTE_LIMIT + 1
    )
    assert oversized.status_code == 413
    assert oversized.json() == {"detail": "browser checkpoint exceeds 4 MiB"}
    assert len(capture.checkpoint_calls) == 1


def test_catalog_status_and_verify_return_service_payloads(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, _capture, catalog = route_client
    catalog.status_payload = {"total_posts": 5, "training_eligible": 4}
    catalog.verify_payload = {"total_posts": 5, "duplicate_external_ids": []}

    status_response = client.get("/api/catalog/status")
    verify_response = client.get("/api/catalog/verify")

    assert status_response.status_code == 200
    assert status_response.json() == catalog.status_payload
    assert verify_response.status_code == 200
    assert verify_response.json() == catalog.verify_payload
    assert catalog.verify_calls == [{"write_reports": True}]


def test_catalog_list_uses_defaults_and_passes_all_filters_verbatim(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, _capture, catalog = route_client

    default_response = client.get("/api/catalog")
    filtered_response = client.get(
        "/api/catalog",
        params={
            "limit": 500,
            "offset": MAX_INT64,
            "search": "café \u661f\u7a7a",
            "post_type": "multi_image",
            "training_eligible": "false",
            "franchise": "A/B testing",
            "character": "",
        },
    )
    empty_search_response = client.get("/api/catalog", params={"search": ""})

    assert default_response.status_code == 200
    assert filtered_response.status_code == 200
    assert empty_search_response.status_code == 200
    assert default_response.json() == catalog.list_payload
    assert catalog.list_calls[0] == {
        "limit": 50,
        "offset": 0,
        "search": None,
        "post_type": None,
        "training_eligible": None,
        "franchise": None,
        "character": None,
    }
    assert catalog.list_calls[1] == {
        "limit": 500,
        "offset": MAX_INT64,
        "search": "café \u661f\u7a7a",
        "post_type": "multi_image",
        "training_eligible": False,
        "franchise": "A/B testing",
        "character": "",
    }
    assert catalog.list_calls[2]["search"] == ""


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": -1},
        {"limit": 501},
        {"limit": HUGE_INT},
        {"offset": -1},
        {"offset": OVER_INT64},
        {"offset": HUGE_INT},
    ],
)
def test_catalog_list_rejects_invalid_pagination_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    params: dict[str, int],
) -> None:
    client, _capture, catalog = route_client

    response = client.get("/api/catalog", params=params)

    assert response.status_code == 422
    assert catalog.list_calls == []


def test_catalog_detail_returns_payload_and_maps_missing_posts_to_404(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, _capture, catalog = route_client
    catalog.detail_payload = {"id": 3, "caption": "detail"}
    catalog.missing_post_ids.add(99)

    found = client.get("/api/catalog/3")
    missing = client.get("/api/catalog/99")

    assert found.status_code == 200
    assert found.json() == catalog.detail_payload
    assert missing.status_code == 404
    assert missing.json() == {"detail": "post 99 not found"}
    assert catalog.detail_calls == [3, 99]


@pytest.mark.parametrize("post_id", [0, -1, OVER_INT64, HUGE_INT])
def test_catalog_detail_rejects_invalid_database_ids_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    post_id: int,
) -> None:
    client, _capture, catalog = route_client

    response = client.get(f"/api/catalog/{post_id}")

    assert response.status_code == 422
    assert catalog.detail_calls == []


def test_eligibility_patch_updates_and_maps_missing_posts_to_404(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
) -> None:
    client, _capture, catalog = route_client
    catalog.missing_post_ids.add(99)

    updated = client.patch("/api/catalog/3/eligibility", json={"is_training_eligible": False})
    missing = client.patch("/api/catalog/99/eligibility", json={"is_training_eligible": True})

    assert updated.status_code == 200
    assert updated.json()["is_training_eligible"] is False
    assert missing.status_code == 404
    assert missing.json() == {"detail": "post 99 not found"}
    assert catalog.eligibility_calls == [(3, False), (99, True)]


@pytest.mark.parametrize("payload", [{}, {"is_training_eligible": None}])
def test_eligibility_patch_rejects_missing_and_null_boolean_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    payload: dict[str, object],
) -> None:
    client, _capture, catalog = route_client

    response = client.patch("/api/catalog/1/eligibility", json=payload)

    assert response.status_code == 422
    assert catalog.eligibility_calls == []


@pytest.mark.parametrize("post_id", [0, -1, OVER_INT64, HUGE_INT])
def test_eligibility_patch_rejects_invalid_database_ids_before_service(
    route_client: tuple[TestClient, FakeCaptureService, FakeCatalogService],
    post_id: int,
) -> None:
    client, _capture, catalog = route_client

    response = client.patch(
        f"/api/catalog/{post_id}/eligibility", json={"is_training_eligible": True}
    )

    assert response.status_code == 422
    assert catalog.eligibility_calls == []


def test_fixture_catalog_and_eligibility_end_to_end_through_normal_api_entrypoint(
    api_client: tuple[TestClient, Settings],
) -> None:
    client, settings = api_client

    assert client.get("/api/capture/runs").json() == {"latest": None}
    assert client.get("/api/catalog/status").json()["total_posts"] == 0

    dry_run = client.post("/api/capture/fixture", json={"dry_run": True})
    assert dry_run.status_code == 200
    assert dry_run.json()["run_id"] is None
    assert dry_run.json()["status"] == "dry_run"
    assert dry_run.json()["posts_created"] == 0
    assert client.get("/api/catalog/status").json()["total_posts"] == 0

    paused = client.post("/api/capture/fixture", json={"max_posts": 4})
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert paused.json()["posts_seen"] == 4
    assert paused.json()["cursor"] == 4

    latest = client.get("/api/capture/runs")
    assert latest.status_code == 200
    assert latest.json()["latest"]["run_id"] == paused.json()["run_id"]
    assert latest.json()["latest"]["status"] == "paused"

    completed = client.post("/api/capture/fixture", json={})
    assert completed.status_code == 200
    assert completed.json()["run_id"] == paused.json()["run_id"]
    assert completed.json()["status"] == "completed"
    assert completed.json()["posts_seen"] == 12

    status = client.get("/api/catalog/status")
    assert status.status_code == 200
    assert status.json()["total_posts"] == 12
    assert status.json()["training_eligible"] == 9
    assert status.json()["media_assets"] > 0

    verification = client.get("/api/catalog/verify")
    assert verification.status_code == 200
    assert verification.json()["total_posts"] == 12
    assert (settings.resolved_data_dir / "reports" / "catalog-verification.json").is_file()
    assert (settings.resolved_data_dir / "reports" / "catalog-verification.md").is_file()

    listed = client.get("/api/catalog", params={"limit": 500})
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 12
    post_id = rows[0]["id"]

    detail = client.get(f"/api/catalog/{post_id}")
    assert detail.status_code == 200
    assert detail.json()["id"] == post_id
    assert detail.json()["is_training_eligible"] in {True, False}

    updated = client.patch(
        f"/api/catalog/{post_id}/eligibility", json={"is_training_eligible": False}
    )
    assert updated.status_code == 200
    assert updated.json()["is_training_eligible"] is False
    assert client.get(f"/api/catalog/{post_id}").json()["is_training_eligible"] is False
    ineligible = client.get("/api/catalog", params={"training_eligible": "false"})
    assert post_id in {row["id"] for row in ineligible.json()}

    assert client.get("/api/catalog/999999").status_code == 404
    assert client.get("/api/catalog/0").status_code == 422


def test_browser_checkpoint_end_to_end_dedupes_unicode_and_finalizes(
    api_client: tuple[TestClient, Settings],
) -> None:
    client, settings = api_client
    post_id = "UgkxRouteBrowser"
    caption = "Unicode café \u661f\u7a7a \u2728"
    payload = checkpoint_payload(
        records=[
            snapshot_payload(
                html=checkpoint_html(post_id, caption),
                observed_at="2026-07-17T12:00:00+00:00",
            )
        ],
        surface_card_count=1,
        surface_tail_key=post_id,
    )

    first = client.post(
        "/api/capture/browser-checkpoint", json=payload, headers=BROWSER_SOURCE_HEADER
    )
    duplicate_payload = payload | {"records": payload["records"] * 2}
    duplicate = client.post(
        "/api/capture/browser-checkpoint", json=duplicate_payload, headers=BROWSER_SOURCE_HEADER
    )

    assert first.status_code == 200
    assert first.json()["status"] == "paused"
    assert first.json()["posts_seen"] == 1
    assert duplicate.status_code == 200
    assert duplicate.json()["posts_seen"] == 1
    assert client.get("/api/catalog/status").json()["total_posts"] == 1

    finalized = client.post(
        "/api/capture/browser-checkpoint",
        json=payload | {"finalize": True, "expected_total": 1},
        headers=BROWSER_SOURCE_HEADER,
    )

    assert finalized.status_code == 200
    assert finalized.json()["run_id"] == first.json()["run_id"]
    assert finalized.json()["status"] == "completed"
    assert (settings.resolved_data_dir / "captures" / "posts" / f"{post_id}.html").is_file()

    rows = client.get("/api/catalog").json()
    assert rows[0]["caption"] == caption
    detail = client.get(f"/api/catalog/{rows[0]['id']}").json()
    assert detail["displayed_date_text"] == "1 day ago"
    assert detail["date_precision"] == "relative"
    assert detail["published_at"] == "2026-07-16T12:00:00"


def test_browser_checkpoint_end_to_end_normalizes_non_utc_observation_times(
    api_client: tuple[TestClient, Settings],
) -> None:
    client, _settings = api_client
    post_id = "UgkxRouteTimezone"
    payload = checkpoint_payload(
        records=[
            snapshot_payload(
                html=checkpoint_html(post_id),
                observed_at="2026-07-17T12:00:00+05:30",
            )
        ],
        surface_card_count=1,
        surface_tail_key=post_id,
    )

    response = client.post(
        "/api/capture/browser-checkpoint", json=payload, headers=BROWSER_SOURCE_HEADER
    )

    assert response.status_code == 200
    row = client.get("/api/catalog").json()[0]
    detail = client.get(f"/api/catalog/{row['id']}").json()
    assert detail["published_at"] == "2026-07-16T06:30:00"


def test_browser_checkpoint_malformed_dom_is_recorded_as_a_nonfatal_diagnostic(
    api_client: tuple[TestClient, Settings],
) -> None:
    client, _settings = api_client
    payload = checkpoint_payload(
        records=[snapshot_payload(html="<html><body>not a community post</body></html>")],
        surface_card_count=1,
        surface_tail_key="missing-tail",
    )

    response = client.post(
        "/api/capture/browser-checkpoint", json=payload, headers=BROWSER_SOURCE_HEADER
    )

    assert response.status_code == 200
    assert response.json()["status"] == "paused"
    assert response.json()["posts_seen"] == 0
    assert response.json()["diagnostics"] == 1
    assert client.get("/api/catalog/status").json()["total_posts"] == 0


def test_browser_checkpoint_end_to_end_maps_invalid_channel_url_to_422(
    api_client: tuple[TestClient, Settings],
) -> None:
    client, _settings = api_client
    payload = checkpoint_payload(
        records=[snapshot_payload(html=checkpoint_html("UgkxInvalidChannel"))],
        channel_url="https://example.com/posts",
    )

    response = client.post(
        "/api/capture/browser-checkpoint", json=payload, headers=BROWSER_SOURCE_HEADER
    )

    assert response.status_code == 422
    assert "youtube.com" in response.json()["detail"]
    assert client.get("/api/catalog/status").json()["total_posts"] == 0

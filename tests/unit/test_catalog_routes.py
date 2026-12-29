from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from runway.api import catalog_routes
from runway.api.catalog_routes import (
    BrowserCheckpointRequest,
    EligibilityRequest,
    FixtureCaptureRequest,
    build_catalog_router,
)


class _DummyResult(BaseModel):
    status: str = "ok"
    count: int = 1


class _FakeCaptureService:
    def __init__(self, database: Any, settings: Any) -> None:
        self.database = database
        self.settings = settings
        self.fixture_calls: list[dict[str, Any]] = []
        self.checkpoint_calls: list[dict[str, Any]] = []
        self.checkpoint_error: Exception | None = None

    def latest_status(self) -> dict[str, object]:
        return {"run_id": 7, "state": "completed"}

    def run_fixture(self, *, resume: bool, max_posts: int | None, dry_run: bool) -> _DummyResult:
        self.fixture_calls.append({"resume": resume, "max_posts": max_posts, "dry_run": dry_run})
        return _DummyResult(status="fixture_ok", count=max_posts or 0)

    def append_dom_checkpoint(
        self,
        records: list[Any],
        *,
        channel_url: str,
        surface_card_count: int,
        surface_tail_key: str,
        finalize: bool,
        expected_total: int | None,
    ) -> _DummyResult:
        if self.checkpoint_error is not None:
            raise self.checkpoint_error
        self.checkpoint_calls.append(
            {
                "record_count": len(records),
                "channel_url": channel_url,
                "surface_card_count": surface_card_count,
                "surface_tail_key": surface_tail_key,
                "finalize": finalize,
                "expected_total": expected_total,
            }
        )
        return _DummyResult(status="checkpoint_ok", count=len(records))


class _FakeCatalogService:
    def __init__(self, database: Any, settings: Any) -> None:
        self.database = database
        self.settings = settings
        self.verify_calls: list[bool] = []
        self.list_calls: list[dict[str, Any]] = []
        self.raise_lookup = False

    def status(self) -> dict[str, object]:
        return {"total_posts": 42}

    def verify(self, *, write_reports: bool) -> dict[str, Any]:
        self.verify_calls.append(write_reports)
        return {"verified": True, "write_reports": write_reports}

    def list_posts(self, **kwargs: Any) -> list[dict[str, object]]:
        self.list_calls.append(kwargs)
        return [{"id": 1, "franchise": kwargs.get("franchise")}]

    def set_training_eligibility(self, post_id: int, eligible: bool) -> dict[str, object]:
        if self.raise_lookup:
            raise LookupError(f"post {post_id} not found")
        return {"post_id": post_id, "is_training_eligible": eligible}

    def detail(self, post_id: int) -> dict[str, object]:
        if self.raise_lookup:
            raise LookupError(f"post {post_id} not found")
        return {"post_id": post_id, "title": "sample"}


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, _FakeCaptureService, _FakeCatalogService]:
    created: dict[str, Any] = {}

    def _capture_factory(db: Any, settings: Any) -> _FakeCaptureService:
        svc = _FakeCaptureService(db, settings)
        created["capture"] = svc
        return svc

    def _catalog_factory(db: Any, settings: Any) -> _FakeCatalogService:
        svc = _FakeCatalogService(db, settings)
        created["catalog"] = svc
        return svc

    monkeypatch.setattr(catalog_routes, "CaptureService", _capture_factory)
    monkeypatch.setattr(catalog_routes, "CatalogService", _catalog_factory)

    app = FastAPI()
    app.include_router(build_catalog_router(SimpleNamespace(), SimpleNamespace()))
    return TestClient(app), created["capture"], created["catalog"]


def test_request_model_validation() -> None:
    req = FixtureCaptureRequest()
    assert req.resume is True
    assert req.max_posts is None
    assert req.dry_run is False

    with pytest.raises(ValidationError):
        FixtureCaptureRequest(max_posts=0)

    assert EligibilityRequest(is_training_eligible=False).is_training_eligible is False

    now = datetime(2026, 12, 23, tzinfo=UTC)
    with pytest.raises(ValidationError):
        BrowserCheckpointRequest(
            channel_url="https://example.com",
            records=[],
            surface_card_count=1,
            surface_tail_key="tail",
        )
    with pytest.raises(ValidationError):
        BrowserCheckpointRequest(
            channel_url="https://example.com",
            records=[{"html": "<div>x</div>", "observed_at": now}],
            surface_card_count=0,
            surface_tail_key="tail",
        )
    with pytest.raises(ValidationError):
        BrowserCheckpointRequest(
            channel_url="https://example.com",
            records=[{"html": "<div>x</div>", "observed_at": now}],
            surface_card_count=1,
            surface_tail_key="",
        )


def test_capture_runs_and_fixture_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    client, capture, _ = _make_client(monkeypatch)

    resp = client.get("/api/capture/runs")
    assert resp.status_code == 200
    assert resp.json() == {"latest": {"run_id": 7, "state": "completed"}}

    resp2 = client.post(
        "/api/capture/fixture", json={"resume": False, "max_posts": 5, "dry_run": True}
    )
    assert resp2.status_code == 200
    assert resp2.json() == {"status": "fixture_ok", "count": 5}
    assert capture.fixture_calls == [{"resume": False, "max_posts": 5, "dry_run": True}]


def test_browser_checkpoint_header_size_error_and_success(monkeypatch: pytest.MonkeyPatch) -> None:
    client, capture, _ = _make_client(monkeypatch)
    now = "2026-12-23T12:00:00Z"
    payload = {
        "channel_url": "https://example.com/ch",
        "records": [{"html": "<div>ok</div>", "observed_at": now}],
        "surface_card_count": 3,
        "surface_tail_key": "card-3",
        "finalize": True,
        "expected_total": 10,
    }

    # Missing required header
    assert client.post("/api/capture/browser-checkpoint", json=payload).status_code == 422

    # Wrong capture source header
    bad_hdr = client.post(
        "/api/capture/browser-checkpoint",
        json=payload,
        headers={"x-runway-capture-source": "manual"},
    )
    assert bad_hdr.status_code == 400
    assert "invalid browser capture source" in bad_hdr.json()["detail"]

    # Exceeds 4 MiB total encoded HTML
    oversized = {
        **payload,
        "records": [{"html": "a" * 900_000, "observed_at": now} for _ in range(5)],
    }
    too_big = client.post(
        "/api/capture/browser-checkpoint",
        json=oversized,
        headers={"x-runway-capture-source": "browser-agent"},
    )
    assert too_big.status_code == 413

    # Service ValueError -> 422
    capture.checkpoint_error = ValueError("bad checkpoint sequence")
    val_err = client.post(
        "/api/capture/browser-checkpoint",
        json=payload,
        headers={"x-runway-capture-source": "browser-agent"},
    )
    assert val_err.status_code == 422
    assert val_err.json()["detail"] == "bad checkpoint sequence"

    # Success
    capture.checkpoint_error = None
    ok = client.post(
        "/api/capture/browser-checkpoint",
        json=payload,
        headers={"x-runway-capture-source": "browser-agent"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"status": "checkpoint_ok", "count": 1}
    assert capture.checkpoint_calls == [
        {
            "record_count": 1,
            "channel_url": "https://example.com/ch",
            "surface_card_count": 3,
            "surface_tail_key": "card-3",
            "finalize": True,
            "expected_total": 10,
        }
    ]


def test_catalog_status_verify_list_eligibility_and_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, catalog = _make_client(monkeypatch)

    assert client.get("/api/catalog/status").json() == {"total_posts": 42}

    verify_resp = client.get("/api/catalog/verify")
    assert verify_resp.status_code == 200
    assert verify_resp.json() == {"verified": True, "write_reports": True}
    assert catalog.verify_calls == [True]

    list_resp = client.get(
        "/api/catalog",
        params={
            "limit": 25,
            "offset": 10,
            "search": "cat",
            "post_type": "reel",
            "training_eligible": "true",
            "franchise": "demo",
            "character": "hero",
        },
    )
    assert list_resp.status_code == 200
    assert list_resp.json() == [{"id": 1, "franchise": "demo"}]
    assert catalog.list_calls[-1] == {
        "limit": 25,
        "offset": 10,
        "search": "cat",
        "post_type": "reel",
        "training_eligible": True,
        "franchise": "demo",
        "character": "hero",
    }

    # Query boundary validation
    assert client.get("/api/catalog", params={"limit": 0}).status_code == 422
    assert client.get("/api/catalog", params={"limit": 501}).status_code == 422
    assert client.get("/api/catalog", params={"offset": -1}).status_code == 422

    # Eligibility & detail happy paths
    patch_resp = client.patch("/api/catalog/12/eligibility", json={"is_training_eligible": True})
    assert patch_resp.status_code == 200
    assert patch_resp.json() == {"post_id": 12, "is_training_eligible": True}

    detail_resp = client.get("/api/catalog/12")
    assert detail_resp.status_code == 200
    assert detail_resp.json() == {"post_id": 12, "title": "sample"}

    # LookupError -> 404
    catalog.raise_lookup = True
    assert (
        client.patch(
            "/api/catalog/99/eligibility", json={"is_training_eligible": False}
        ).status_code
        == 404
    )
    assert client.get("/api/catalog/99").status_code == 404

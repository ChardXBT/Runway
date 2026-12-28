from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from runway.api import discovery_routes
from runway.api.discovery_routes import (
    CandidateRejectRequest,
    SearchRunRequest,
    build_discovery_router,
)


class _DummyCaptionResult(BaseModel):
    candidate_id: int
    captions: list[str]


class _FakeDiscoveryService:
    error: Exception | None = None
    discover_calls: list[dict[str, Any]] = []
    reject_calls: list[tuple[int, str]] = []

    def __init__(self, database: Any, settings: Any) -> None:
        self.database = database
        self.settings = settings

    async def discover(
        self,
        *,
        days: int,
        provider_name: str,
        manual_urls: list[str],
        dry_run: bool,
        live: bool,
    ) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        self.discover_calls.append(
            {
                "days": days,
                "provider_name": provider_name,
                "manual_urls": manual_urls,
                "dry_run": dry_run,
                "live": live,
            }
        )
        return {"run_id": 3, "provider": provider_name}

    def run_status(self, run_id: int) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        return {"run_id": run_id, "status": "done"}

    def list_candidates(self, *, run_id: int) -> list[dict[str, object]]:
        return [{"candidate_id": 10, "run_id": run_id}]

    def detail(self, candidate_id: int) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        return {"candidate_id": candidate_id, "url": "https://example.com/item"}

    def reject_candidate(self, candidate_id: int, reason: str) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        self.reject_calls.append((candidate_id, reason))
        return {"candidate_id": candidate_id, "rejected": True, "reason": reason}

    def block_domain(self, candidate_id: int) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        return {"candidate_id": candidate_id, "domain_blocked": True}


class _FakeCaptionService:
    error: Exception | None = None

    def __init__(self, database: Any, settings: Any) -> None:
        self.database = database
        self.settings = settings

    async def generate(self, candidate_id: int) -> _DummyCaptionResult:
        if self.error is not None:
            raise self.error
        return _DummyCaptionResult(candidate_id=candidate_id, captions=["cap-1", "cap-2"])


def _make_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _FakeDiscoveryService.error = None
    _FakeDiscoveryService.discover_calls = []
    _FakeDiscoveryService.reject_calls = []
    _FakeCaptionService.error = None
    monkeypatch.setattr(discovery_routes, "DiscoveryService", _FakeDiscoveryService)
    monkeypatch.setattr(discovery_routes, "CaptionService", _FakeCaptionService)

    app = FastAPI()
    app.include_router(build_discovery_router(SimpleNamespace(), SimpleNamespace()))
    return TestClient(app)


def test_request_models_validation() -> None:
    req = SearchRunRequest()
    assert req.days == 10
    assert req.provider == "fixture"
    assert req.manual_urls == []
    assert req.dry_run is False
    assert req.live is False

    with pytest.raises(ValidationError):
        SearchRunRequest(days=0)
    with pytest.raises(ValidationError):
        SearchRunRequest(days=31)

    assert CandidateRejectRequest().reason == "user_rejected"
    assert CandidateRejectRequest(reason="duplicate").reason == "duplicate"


def test_search_runs_routes_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client(monkeypatch)

    resp = client.post(
        "/api/search-runs",
        json={
            "days": 14,
            "provider": "manual",
            "manual_urls": ["https://example.com/a"],
            "dry_run": True,
            "live": False,
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"run_id": 3, "provider": "manual"}
    assert _FakeDiscoveryService.discover_calls == [
        {
            "days": 14,
            "provider_name": "manual",
            "manual_urls": ["https://example.com/a"],
            "dry_run": True,
            "live": False,
        }
    ]

    _FakeDiscoveryService.error = LookupError("unknown provider")
    assert client.post("/api/search-runs", json={}).status_code == 422

    _FakeDiscoveryService.error = ValueError("invalid manual url")
    assert client.post("/api/search-runs", json={}).status_code == 422

    _FakeDiscoveryService.error = None
    assert client.get("/api/search-runs/5").json() == {"run_id": 5, "status": "done"}
    assert client.get("/api/search-runs/5/results").json() == [{"candidate_id": 10, "run_id": 5}]

    _FakeDiscoveryService.error = LookupError("missing run")
    assert client.get("/api/search-runs/5").status_code == 404


def test_candidate_detail_captions_reject_and_block_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client(monkeypatch)

    assert client.get("/api/candidates/7").json() == {
        "candidate_id": 7,
        "url": "https://example.com/item",
    }

    cap_ok = client.post("/api/candidates/7/captions")
    assert cap_ok.status_code == 200
    assert cap_ok.json() == {"candidate_id": 7, "captions": ["cap-1", "cap-2"]}

    _FakeCaptionService.error = LookupError("candidate not found")
    assert client.post("/api/candidates/7/captions").status_code == 404

    _FakeCaptionService.error = ValueError("no image attached")
    assert client.post("/api/candidates/7/captions").status_code == 422
    _FakeCaptionService.error = None

    rej_default = client.post("/api/candidates/7/reject", json={})
    assert rej_default.status_code == 200
    assert rej_default.json() == {"candidate_id": 7, "rejected": True, "reason": "user_rejected"}

    rej_custom = client.post("/api/candidates/7/reject", json={"reason": "off_topic_日本語"})
    assert rej_custom.status_code == 200
    assert _FakeDiscoveryService.reject_calls[-1] == (7, "off_topic_日本語")

    blk_ok = client.post("/api/candidates/7/block-domain")
    assert blk_ok.status_code == 200
    assert blk_ok.json() == {"candidate_id": 7, "domain_blocked": True}

    _FakeDiscoveryService.error = LookupError("missing candidate")
    assert client.get("/api/candidates/99").status_code == 404
    assert client.post("/api/candidates/99/reject", json={}).status_code == 404
    assert client.post("/api/candidates/99/block-domain").status_code == 404

    _FakeDiscoveryService.error = ValueError("invalid domain")
    assert client.post("/api/candidates/99/block-domain").status_code == 422

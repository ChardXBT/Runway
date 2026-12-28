from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

from runway.analysis.service import AnalysisService
from runway.api.intelligence_routes import AnnotationCorrectionRequest, build_intelligence_router
from runway.captions.preference_models import (
    ENGINEERING_MINIMUM_LABELS,
    PRODUCT_CHALLENGER_MINIMUM_LABELS,
)
from runway.config import Settings
from runway.db.base import Database
from runway.db.identifiers import SQLITE_INT64_MAX
from runway.db.models import (
    BlindStudy,
    Channel,
    FeedbackSignal,
    PairwisePreference,
    PreferenceDataset,
    PreferenceModelVersion,
)
from runway.db.repositories import get_channel
from runway.intelligence.profile import StyleProfileService


@pytest.fixture()
def route_database(settings: Settings) -> Iterator[Database]:
    database = Database(settings)
    yield database
    database.engine.dispose()


@pytest.fixture()
def client(route_database: Database, settings: Settings) -> Iterator[TestClient]:
    application = FastAPI()
    application.include_router(build_intelligence_router(route_database, settings))
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture()
def database_client(database: Database, settings: Settings) -> Iterator[TestClient]:
    application = FastAPI()
    application.include_router(build_intelligence_router(database, settings))
    with TestClient(application) as test_client:
        yield test_client


def _channel_id(database: Database, settings: Settings) -> int:
    with database.session() as session:
        return get_channel(session, settings.channel_handle).id


def _add_channel(session: Session, *, handle: str = "other-channel") -> int:
    channel = Channel(
        name="Other channel",
        handle=handle,
        timezone="UTC",
        default_post_time="10:00",
        planning_horizon_days=0,
        duplicate_window_days=180,
    )
    session.add(channel)
    session.flush()
    return channel.id


def _add_feedback_signals(
    session: Session,
    channel_id: int,
    target: str,
    count: int,
) -> None:
    session.add_all(
        FeedbackSignal(channel_id=channel_id, target=target, verdict="accepted")
        for _ in range(count)
    )


def _add_pairwise_preferences(
    session: Session,
    channel_id: int,
    target: str,
    count: int,
    *,
    label_source: str = "human",
    learning_split: str = "development",
    key_prefix: str,
) -> None:
    session.add_all(
        PairwisePreference(
            channel_id=channel_id,
            preferred_text=f"{key_prefix}-{index}-preferred",
            dispreferred_text=f"{key_prefix}-{index}-dispreferred",
            preference_source="intelligence-route-test",
            label_source=label_source,
            target=target,
            learning_split=learning_split,
        )
        for index in range(count)
    )


def _add_dataset(
    session: Session,
    channel_id: int,
    key: str,
    *,
    target: str = "caption",
) -> str:
    dataset_id = f"dataset-{channel_id}-{key}"
    session.add(
        PreferenceDataset(
            dataset_id=dataset_id,
            channel_id=channel_id,
            target=target,
            status="frozen",
            feature_schema_version="route-test-schema",
            taxonomy_version="route-test-taxonomy",
            split_seed=1,
            configuration_json="{}",
            configuration_hash=f"config-{channel_id}-{key}",
            content_hash=f"content-{channel_id}-{key}",
            row_count=0,
        )
    )
    return dataset_id


def _add_model(
    session: Session,
    channel_id: int,
    dataset_id: str,
    key: str,
    *,
    target: str,
    label_count: int,
    active: bool,
) -> int:
    model = PreferenceModelVersion(
        channel_id=channel_id,
        target=target,
        algorithm="pairwise_logistic",
        status="trained",
        dataset_id=dataset_id,
        feature_schema_version="route-test-schema",
        feature_names_json="[]",
        parameters_json="{}",
        training_configuration_json="{}",
        metrics_json="{}",
        calibration_json="{}",
        label_count=label_count,
        minimum_label_count=1,
        configuration_hash=f"model-config-{channel_id}-{key}",
        artifact_hash=f"model-artifact-{channel_id}-{key}",
        active=active,
    )
    session.add(model)
    session.flush()
    return model.id


def _add_blind_study(
    session: Session,
    channel_id: int,
    key: str,
    *,
    response_count: int,
) -> None:
    session.add(
        BlindStudy(
            channel_id=channel_id,
            study_key=f"study-{channel_id}-{key}",
            target="caption",
            baseline_identity="baseline",
            challenger_identity="challenger",
            seed=1,
            response_count=response_count,
        )
    )


def _forbid_service_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(_self: object, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("invalid input reached a service method")

    for method in ("effective_annotation", "review_annotation", "similar_posts"):
        monkeypatch.setattr(AnalysisService, method, forbidden)
    for method in ("active", "evaluate", "latest_evaluation", "detail"):
        monkeypatch.setattr(StyleProfileService, method, forbidden)


def test_annotation_correction_request_accepts_edge_values_at_validation_limits() -> None:
    fields = {
        "franchise": "héllo 世界",
        "show_name": None,
        "characters": [],
        "visible_character_count": 0,
        "scene_description": "",
        "text_in_image": False,
    }
    note = "界" * 1000

    request = AnnotationCorrectionRequest(fields=fields, review_note=note)

    assert request.fields == fields
    assert request.review_note == note
    assert len(request.review_note) == 1000
    assert AnnotationCorrectionRequest(fields={"franchise": "minimal"}).review_note is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"fields": {}},
        {"fields": None},
        {"fields": []},
        {"fields": "not-a-dict"},
        {"fields": {"franchise": "x"}, "review_note": "x" * 1001},
        {"fields": {"franchise": "x"}, "review_note": 123},
    ],
)
def test_annotation_correction_request_rejects_missing_empty_and_wrong_shapes(
    payload: object,
) -> None:
    with pytest.raises(ValidationError):
        AnnotationCorrectionRequest.model_validate(payload)


def test_analysis_history_route_passes_resume_and_returns_counts(
    client: TestClient,
    route_database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bool] = []

    async def fake_analyze_history(self: AnalysisService, *, resume: bool = True) -> dict[str, int]:
        assert self.database is route_database
        assert self.settings is settings
        calls.append(resume)
        return {"completed": 2, "deferred": 1, "edges": 3}

    monkeypatch.setattr(AnalysisService, "analyze_history", fake_analyze_history)

    for query in ("", "?resume=true", "?resume=1", "?resume=false", "?resume=0"):
        response = client.post(f"/api/analysis/history{query}")
        assert response.status_code == 200
        assert response.json() == {"completed": 2, "deferred": 1, "edges": 3}

    assert calls == [True, True, True, False, False]


def test_analysis_history_route_rejects_malformed_resume_before_service(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(_self: AnalysisService, **_kwargs: object) -> dict[str, int]:
        raise AssertionError("malformed resume reached the analysis service")

    monkeypatch.setattr(AnalysisService, "analyze_history", forbidden)

    response = client.post("/api/analysis/history?resume=not-a-boolean")

    assert response.status_code == 422


def test_get_annotation_returns_service_payload(
    client: TestClient,
    route_database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    payload = {
        "post_id": 1,
        "effective": {"franchise": "héllo 世界", "nested": {"zero": 0, "empty": []}},
    }

    def fake_effective_annotation(self: AnalysisService, post_id: int) -> dict[str, object]:
        assert self.database is route_database
        assert self.settings is settings
        calls.append(post_id)
        return payload

    monkeypatch.setattr(AnalysisService, "effective_annotation", fake_effective_annotation)

    response = client.get("/api/annotations/1")

    assert response.status_code == 200
    assert response.json() == payload
    assert calls == [1]


@pytest.mark.parametrize(
    ("path", "method_name"),
    [
        ("/api/annotations/1", "effective_annotation"),
        ("/api/catalog/1/similar", "similar_posts"),
    ],
)
def test_analysis_lookup_errors_become_404(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    method_name: str,
) -> None:
    def missing(_self: AnalysisService, _post_id: int) -> object:
        raise LookupError("missing object 世界")

    monkeypatch.setattr(AnalysisService, method_name, missing)

    response = client.get(path)

    assert response.status_code == 404
    assert response.json() == {"detail": "missing object 世界"}


def test_correct_annotation_passes_edge_payload_and_review_note(
    client: TestClient,
    route_database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fields = {
        "franchise": "héllo 世界",
        "show_name": None,
        "characters": [],
        "visible_character_count": 0,
        "scene_description": "",
        "text_in_image": False,
    }
    note = "界" * 1000
    calls: list[tuple[int, dict[str, object], str | None]] = []

    def fake_review_annotation(
        self: AnalysisService,
        post_id: int,
        fields_payload: dict[str, object],
        *,
        review_note: str | None = None,
    ) -> dict[str, object]:
        assert self.database is route_database
        assert self.settings is settings
        calls.append((post_id, fields_payload, review_note))
        return {"post_id": post_id, "effective": fields_payload, "review_note": review_note}

    monkeypatch.setattr(AnalysisService, "review_annotation", fake_review_annotation)

    first = client.patch(
        f"/api/annotations/{SQLITE_INT64_MAX}",
        json={"fields": fields, "review_note": note},
    )
    second = client.patch("/api/annotations/1", json={"fields": {"franchise": "minimal"}})
    third = client.patch(
        "/api/annotations/1",
        json={"fields": {"franchise": "empty-note"}, "review_note": ""},
    )

    assert first.status_code == 200
    assert first.json()["review_note"] == note
    assert second.status_code == 200
    assert third.status_code == 200
    assert calls == [
        (SQLITE_INT64_MAX, fields, note),
        (1, {"franchise": "minimal"}, None),
        (1, {"franchise": "empty-note"}, ""),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"fields": {}},
        {"fields": None},
        {"fields": []},
        {"fields": "not-a-dict"},
        {"fields": {"franchise": "x"}, "review_note": "x" * 1001},
        {"fields": {"franchise": "x"}, "review_note": 123},
    ],
)
def test_correct_annotation_rejects_invalid_bodies_before_service(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
) -> None:
    def forbidden(_self: AnalysisService, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("invalid body reached the analysis service")

    monkeypatch.setattr(AnalysisService, "review_annotation", forbidden)

    response = client.patch("/api/annotations/1", json=payload)

    assert response.status_code == 422


def test_correct_annotation_rejects_missing_and_malformed_json_before_service(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(_self: AnalysisService, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("malformed body reached the analysis service")

    monkeypatch.setattr(AnalysisService, "review_annotation", forbidden)

    missing = client.patch("/api/annotations/1")
    malformed = client.patch(
        "/api/annotations/1",
        content=b'{"fields":',
        headers={"content-type": "application/json"},
    )

    assert missing.status_code == 422
    assert malformed.status_code == 422


@pytest.mark.parametrize(
    ("error", "status_code"),
    [(LookupError("missing annotation"), 404), (ValueError("unsupported correction"), 422)],
)
def test_correct_annotation_maps_service_errors(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    def fail(_self: AnalysisService, *_args: object, **_kwargs: object) -> object:
        raise error

    monkeypatch.setattr(AnalysisService, "review_annotation", fail)

    response = client.patch("/api/annotations/1", json={"fields": {"franchise": "x"}})

    assert response.status_code == status_code
    assert response.json() == {"detail": str(error)}


def test_similar_posts_returns_service_list_including_empty_and_duplicate_rows(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    duplicate_payload = [
        {"post_id": 2, "caption": "héllo 世界", "score": 0.9},
        {"post_id": 2, "caption": "héllo 世界", "score": 0.9},
    ]
    results = [duplicate_payload, []]
    calls: list[int] = []

    def fake_similar_posts(self: AnalysisService, post_id: int) -> list[dict[str, object]]:
        assert isinstance(self, AnalysisService)
        calls.append(post_id)
        return results.pop(0)

    monkeypatch.setattr(AnalysisService, "similar_posts", fake_similar_posts)

    first = client.get("/api/catalog/1/similar")
    second = client.get("/api/catalog/2/similar")

    assert first.status_code == 200
    assert first.json() == duplicate_payload
    assert second.status_code == 200
    assert second.json() == []
    assert calls == [1, 2]


@pytest.mark.parametrize(
    "value",
    [0, -1, SQLITE_INT64_MAX + 1, 10**30, "not-an-int", "一二三四五", "1.5"],
)
@pytest.mark.parametrize(
    ("method", "path_template"),
    [
        ("GET", "/api/annotations/{value}"),
        ("PATCH", "/api/annotations/{value}"),
        ("GET", "/api/catalog/{value}/similar"),
        ("GET", "/api/profiles/{value}"),
    ],
)
def test_routes_reject_invalid_database_ids_before_service(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path_template: str,
    value: object,
) -> None:
    _forbid_service_calls(monkeypatch)
    path = path_template.format(value=value)

    if method == "PATCH":
        response = client.request(method, path, json={"fields": {"franchise": "x"}})
    else:
        response = client.request(method, path)

    assert response.status_code == 422
    assert "OverflowError" not in response.text
    assert "too large to convert" not in response.text


def test_database_id_upper_boundary_reaches_all_id_route_services(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_effective_annotation(_self: AnalysisService, post_id: int) -> dict[str, object]:
        calls.append(post_id)
        return {"post_id": post_id}

    def fake_review_annotation(
        _self: AnalysisService,
        post_id: int,
        _fields: dict[str, object],
        *,
        review_note: str | None = None,
    ) -> dict[str, object]:
        assert review_note is None
        calls.append(post_id)
        return {"post_id": post_id}

    def fake_similar_posts(_self: AnalysisService, post_id: int) -> list[dict[str, object]]:
        calls.append(post_id)
        return []

    def fake_detail(_self: StyleProfileService, profile_id: int) -> dict[str, object]:
        calls.append(profile_id)
        return {"id": profile_id}

    monkeypatch.setattr(AnalysisService, "effective_annotation", fake_effective_annotation)
    monkeypatch.setattr(AnalysisService, "review_annotation", fake_review_annotation)
    monkeypatch.setattr(AnalysisService, "similar_posts", fake_similar_posts)
    monkeypatch.setattr(StyleProfileService, "detail", fake_detail)

    responses = [
        client.get(f"/api/annotations/{SQLITE_INT64_MAX}"),
        client.patch(
            f"/api/annotations/{SQLITE_INT64_MAX}",
            json={"fields": {"franchise": "x"}},
        ),
        client.get(f"/api/catalog/{SQLITE_INT64_MAX}/similar"),
        client.get(f"/api/profiles/{SQLITE_INT64_MAX}"),
    ]

    assert [response.status_code for response in responses] == [200, 200, 200, 200]
    assert calls == [SQLITE_INT64_MAX] * 4


def test_profiles_route_returns_service_list_and_empty_list(
    client: TestClient,
    route_database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = {"id": 1, "version": 2, "is_active": True, "name": "héllo 世界"}
    results = [[profile], []]

    def fake_list_profiles(self: StyleProfileService) -> list[dict[str, object]]:
        assert self.database is route_database
        assert self.settings is settings
        return results.pop(0)

    monkeypatch.setattr(StyleProfileService, "list_profiles", fake_list_profiles)

    first = client.get("/api/profiles")
    second = client.get("/api/profiles")

    assert first.status_code == 200
    assert first.json() == [profile]
    assert second.status_code == 200
    assert second.json() == []


def test_static_profile_routes_return_service_payloads_instead_of_profile_detail(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_payload = {"id": 4, "version": 2, "style": "héllo 世界"}
    evaluation_payload = {"accuracy": 0.5, "empty": [], "zero": 0}

    def fake_active(_self: StyleProfileService) -> dict[str, object]:
        return active_payload

    def fake_latest_evaluation(_self: StyleProfileService) -> dict[str, object]:
        return evaluation_payload

    def forbidden_detail(_self: StyleProfileService, _profile_id: int) -> object:
        raise AssertionError("static profile route reached profile detail")

    monkeypatch.setattr(StyleProfileService, "active", fake_active)
    monkeypatch.setattr(StyleProfileService, "latest_evaluation", fake_latest_evaluation)
    monkeypatch.setattr(StyleProfileService, "detail", forbidden_detail)

    active = client.get("/api/profiles/active")
    evaluation = client.get("/api/profiles/evaluation")

    assert active.status_code == 200
    assert active.json() == active_payload
    assert evaluation.status_code == 200
    assert evaluation.json() == evaluation_payload


def test_build_profile_route_runs_async_service_build(
    client: TestClient,
    route_database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def fake_build(self: StyleProfileService) -> dict[str, object]:
        nonlocal calls
        assert self.database is route_database
        assert self.settings is settings
        calls += 1
        return {"version": 3, "training_post_ids": [], "holdout_post_ids": []}

    monkeypatch.setattr(StyleProfileService, "build", fake_build)

    response = client.post("/api/profiles/build")

    assert response.status_code == 200
    assert response.json() == {"version": 3, "training_post_ids": [], "holdout_post_ids": []}
    assert calls == 1


def test_build_profile_maps_value_error_to_422(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(_self: StyleProfileService) -> dict[str, object]:
        raise ValueError("at least three training-eligible posts are required")

    monkeypatch.setattr(StyleProfileService, "build", fail)

    response = client.post("/api/profiles/build")

    assert response.status_code == 422
    assert response.json() == {"detail": "at least three training-eligible posts are required"}


def test_evaluate_and_detail_profile_routes_return_service_payloads(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evaluation = {"training_samples": 0, "holdout_samples": 0, "label": "héllo 世界"}
    detail = {"id": 9, "is_active": False, "nested": {"none": None}}

    def fake_evaluate(_self: StyleProfileService) -> dict[str, object]:
        return evaluation

    def fake_detail(_self: StyleProfileService, profile_id: int) -> dict[str, object]:
        assert profile_id == 9
        return detail

    monkeypatch.setattr(StyleProfileService, "evaluate", fake_evaluate)
    monkeypatch.setattr(StyleProfileService, "detail", fake_detail)

    evaluate_response = client.post("/api/profiles/evaluate")
    detail_response = client.get("/api/profiles/9")

    assert evaluate_response.status_code == 200
    assert evaluate_response.json() == evaluation
    assert detail_response.status_code == 200
    assert detail_response.json() == detail


@pytest.mark.parametrize(
    ("method", "path", "method_name"),
    [
        ("GET", "/api/profiles/active", "active"),
        ("POST", "/api/profiles/evaluate", "evaluate"),
        ("GET", "/api/profiles/evaluation", "latest_evaluation"),
        ("GET", "/api/profiles/1", "detail"),
    ],
)
def test_profile_lookup_errors_become_404(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    method_name: str,
) -> None:
    def missing(_self: StyleProfileService, *_args: object) -> object:
        raise LookupError("missing profile 世界")

    monkeypatch.setattr(StyleProfileService, method_name, missing)

    response = client.request(method, path)

    assert response.status_code == 404
    assert response.json() == {"detail": "missing profile 世界"}


def test_intelligence_status_empty_database_is_normalized(database_client: TestClient) -> None:
    response = database_client.get("/api/intelligence/status")

    assert response.status_code == 200
    assert response.json() == {
        "feedback_signals": {"caption": 0, "image": 0, "pairing": 0, "total": 0},
        "human_pairwise_labels": 0,
        "human_pairwise_labels_by_target": {"caption": 0, "image": 0, "pairing": 0},
        "training_pairwise_labels_by_target": {"caption": 0, "image": 0, "pairing": 0},
        "preference_datasets": 0,
        "active_models": [],
        "active_model_targets": [],
        "engineering_minimum_labels_by_target": ENGINEERING_MINIMUM_LABELS,
        "product_challenger_minimum_labels_by_target": PRODUCT_CHALLENGER_MINIMUM_LABELS,
        "training_minimum_labels_by_target": PRODUCT_CHALLENGER_MINIMUM_LABELS,
        "training_minimum_labels_per_target": min(PRODUCT_CHALLENGER_MINIMUM_LABELS.values()),
        "engineering_trainable_targets": [],
        "product_challenger_targets": [],
        "trainable_targets": [],
        "blind_study_responses": 0,
        "blind_study_target": 50,
        "state": "collecting_creator_labels",
    }


def test_intelligence_status_threshold_boundaries_and_state_priority(
    database_client: TestClient,
    database: Database,
    settings: Settings,
) -> None:
    channel_id = _channel_id(database, settings)

    def status() -> dict[str, Any]:
        response = database_client.get("/api/intelligence/status")
        assert response.status_code == 200
        return response.json()

    with database.session() as session:
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            7,
            key_prefix="caption-first-seven",
        )
    payload = status()
    assert payload["training_pairwise_labels_by_target"]["caption"] == 7
    assert payload["engineering_trainable_targets"] == []
    assert payload["state"] == "collecting_creator_labels"

    with database.session() as session:
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            1,
            key_prefix="caption-engineering-boundary",
        )
    payload = status()
    assert payload["training_pairwise_labels_by_target"]["caption"] == 8
    assert payload["engineering_trainable_targets"] == ["caption"]
    assert payload["product_challenger_targets"] == []
    assert payload["state"] == "engineering_data_available"

    with database.session() as session:
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            91,
            key_prefix="caption-through-ninety-nine",
        )
    payload = status()
    assert payload["training_pairwise_labels_by_target"]["caption"] == 99
    assert payload["product_challenger_targets"] == []
    assert payload["state"] == "engineering_data_available"

    with database.session() as session:
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            1,
            key_prefix="caption-product-boundary",
        )
    payload = status()
    assert payload["training_pairwise_labels_by_target"]["caption"] == 100
    assert payload["engineering_trainable_targets"] == ["caption"]
    assert payload["product_challenger_targets"] == ["caption"]
    assert payload["trainable_targets"] == ["caption"]
    assert payload["state"] == "ready_for_product_challenger_training"

    with database.session() as session:
        dataset_id = _add_dataset(session, channel_id, "active-priority")
        _add_model(
            session,
            channel_id,
            dataset_id,
            "active-priority",
            target="caption",
            label_count=100,
            active=True,
        )
    payload = status()
    assert payload["state"] == "active"


def test_intelligence_status_counts_are_channel_source_split_and_target_scoped(
    database_client: TestClient,
    database: Database,
    settings: Settings,
) -> None:
    channel_id = _channel_id(database, settings)
    with database.session() as session:
        other_channel_id = _add_channel(session)
        for target, count in (("caption", 2), ("image", 1), ("pairing", 1), ("unknown", 4)):
            _add_feedback_signals(session, channel_id, target, count)
        _add_feedback_signals(session, other_channel_id, "caption", 10)

        _add_pairwise_preferences(
            session, channel_id, "caption", 2, key_prefix="caption-development"
        )
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            3,
            learning_split="final_holdout",
            key_prefix="caption-final-holdout",
        )
        _add_pairwise_preferences(
            session,
            channel_id,
            "caption",
            4,
            label_source="synthetic",
            key_prefix="caption-synthetic",
        )
        _add_pairwise_preferences(
            session,
            channel_id,
            "image",
            5,
            learning_split="tuning",
            key_prefix="image-tuning",
        )
        _add_pairwise_preferences(
            session, channel_id, "pairing", 6, key_prefix="pairing-development"
        )
        _add_pairwise_preferences(session, channel_id, "unknown", 8, key_prefix="unknown-target")
        _add_pairwise_preferences(
            session, other_channel_id, "caption", 9, key_prefix="other-channel"
        )

    response = database_client.get("/api/intelligence/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["feedback_signals"] == {
        "caption": 2,
        "image": 1,
        "pairing": 1,
        "total": 4,
    }
    assert payload["human_pairwise_labels_by_target"] == {
        "caption": 5,
        "image": 5,
        "pairing": 6,
    }
    assert payload["human_pairwise_labels"] == 16
    assert payload["training_pairwise_labels_by_target"] == {
        "caption": 2,
        "image": 5,
        "pairing": 6,
    }


def test_intelligence_status_reports_scoped_models_datasets_and_blind_studies(
    database_client: TestClient,
    database: Database,
    settings: Settings,
) -> None:
    channel_id = _channel_id(database, settings)
    with database.session() as session:
        other_channel_id = _add_channel(session)
        caption_dataset = _add_dataset(session, channel_id, "caption", target="caption")
        image_dataset = _add_dataset(session, channel_id, "image", target="image")
        _add_model(
            session,
            channel_id,
            caption_dataset,
            "inactive-caption",
            target="caption",
            label_count=17,
            active=False,
        )
        image_model_id = _add_model(
            session,
            channel_id,
            image_dataset,
            "active-image",
            target="image",
            label_count=23,
            active=True,
        )
        caption_model_id = _add_model(
            session,
            channel_id,
            caption_dataset,
            "active-caption",
            target="caption",
            label_count=42,
            active=True,
        )
        other_dataset = _add_dataset(session, other_channel_id, "other", target="pairing")
        _add_model(
            session,
            other_channel_id,
            other_dataset,
            "other-active",
            target="pairing",
            label_count=99,
            active=True,
        )
        _add_blind_study(session, channel_id, "one", response_count=7)
        _add_blind_study(session, channel_id, "two", response_count=5)
        _add_blind_study(session, other_channel_id, "other", response_count=100)

    response = database_client.get("/api/intelligence/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["preference_datasets"] == 2
    assert payload["active_models"] == [
        {"id": caption_model_id, "target": "caption", "label_count": 42},
        {"id": image_model_id, "target": "image", "label_count": 23},
    ]
    assert payload["active_model_targets"] == ["caption", "image"]
    assert payload["blind_study_responses"] == 12
    assert payload["state"] == "active"

    with database.session() as session:
        duplicate_caption_model_id = _add_model(
            session,
            channel_id,
            caption_dataset,
            "duplicate-active-caption",
            target="caption",
            label_count=43,
            active=True,
        )

    duplicate_response = database_client.get("/api/intelligence/status")

    assert duplicate_response.status_code == 200
    duplicate_payload = duplicate_response.json()
    assert len(duplicate_payload["active_models"]) == 3
    assert {
        row["id"] for row in duplicate_payload["active_models"] if row["target"] == "caption"
    } == {caption_model_id, duplicate_caption_model_id}
    assert duplicate_payload["active_model_targets"] == ["caption", "image"]

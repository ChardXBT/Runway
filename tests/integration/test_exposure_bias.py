from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import cast

import pytest
from sqlalchemy import select

from runway.config import Settings
from runway.db.base import Database
from runway.db.models import (
    AuditEvent,
    CandidateExposure,
    CandidateImage,
    CaptionSlate,
    Channel,
    GenerationRun,
    MediaAsset,
    Proposal,
    SearchRun,
)
from runway.intelligence.embeddings import ActiveRepresentationResolver
from runway.intelligence.exposure_bias import CandidateExposureService


@dataclass(frozen=True)
class ExposureFixture:
    channel_id: int
    search_run_id: int
    candidate_ids: tuple[int, ...]
    proposal_id: int
    caption_slate_id: int


class RecordingResolver:
    def __init__(self) -> None:
        self.snapshot_value: dict[str, object] = {
            "text": {
                "modality": "text",
                "resolution": "deterministic_baseline",
                "representation_set_id": None,
            },
            "image": {
                "modality": "image",
                "resolution": "deterministic_baseline",
                "representation_set_id": None,
            },
            "multimodal": {
                "modality": "multimodal",
                "resolution": "deterministic_baseline",
                "representation_set_id": None,
            },
        }
        self.calls: list[int] = []

    def snapshot(self, channel_id: int) -> dict[str, object]:
        self.calls.append(channel_id)
        return self.snapshot_value


@pytest.fixture()
def resolver() -> RecordingResolver:
    return RecordingResolver()


@pytest.fixture()
def service(
    database: Database,
    settings: Settings,
    resolver: RecordingResolver,
) -> CandidateExposureService:
    return CandidateExposureService(
        database,
        settings,
        resolver=cast(ActiveRepresentationResolver, resolver),
    )


def _media_asset(label: str) -> MediaAsset:
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()
    return MediaAsset(
        kind="candidate",
        local_path=f"fixture://media/{label}",
        mime_type="image/png",
        width=640,
        height=640,
        file_size=128,
        sha256=digest,
        perceptual_hash=digest,
        quality_metrics_json="{}",
        rights_status="creator_owned",
    )


def _seed_graph(
    database: Database,
    settings: Settings,
    *,
    channel_handle: str | None = None,
    label: str = "exposure-fixture",
    cluster_keys: Sequence[str | None] = ("cluster-π", "cluster-β", None),
) -> ExposureFixture:
    handle = channel_handle or settings.channel_handle
    with database.session() as session:
        channel = session.scalar(select(Channel).where(Channel.handle == handle))
        if channel is None:
            channel = Channel(
                name=f"Fixture {handle}",
                handle=handle,
                youtube_channel_id=None,
                timezone=settings.timezone,
                default_post_time=settings.default_post_time,
                planning_horizon_days=0,
                duplicate_window_days=settings.duplicate_window_days,
            )
            session.add(channel)
            session.flush()

        search_run = SearchRun(
            channel_id=channel.id,
            style_profile_id=None,
            query_plan_json="{}",
            provider="fixture",
            status="completed",
            result_count=len(cluster_keys),
        )
        session.add(search_run)
        session.flush()

        candidates: list[CandidateImage] = []
        for index, cluster_key in enumerate(cluster_keys, 1):
            media = _media_asset(f"{label}-{index}")
            session.add(media)
            session.flush()
            candidate = CandidateImage(
                search_run_id=search_run.id,
                media_asset_id=media.id,
                preview_asset_id=None,
                search_query=f"fixture query {index} Ω",
                result_rank=index,
                source_page_url=f"https://fixture.invalid/page-{index}",
                direct_image_url=f"https://fixture.invalid/image-{index}.png",
                source_domain="fixture.invalid",
                rights_status="creator_owned",
                provider_result_json="{}",
                detected_topic_json="{}",
                quality_score=0.8 + index / 100,
                style_score=0.7 + index / 100,
                novelty_score=0.6 + index / 100,
                caption_potential_score=0.9,
                source_risk_score=0.0,
                final_rank_score=1.0 - index / 100,
                diversity_cluster_key=cluster_key,
                diversity_fingerprint_json="{}",
            )
            session.add(candidate)
            candidates.append(candidate)
        session.flush()

        generation_run = GenerationRun(
            channel_id=channel.id,
            style_profile_id=None,
            start_date=date(2030, 1, 1),
            days=1,
            status="completed",
        )
        session.add(generation_run)
        session.flush()
        caption_slate = CaptionSlate(
            channel_id=channel.id,
            candidate_image_id=candidates[0].id,
            proposal_id=None,
            retrieval_run_id=None,
            model_run_id=None,
            editorial_brief_json="{}",
            raw_output_json="{}",
            generation_configuration_json="{}",
            configuration_hash=hashlib.sha256(f"slate-{label}".encode()).hexdigest(),
            status="completed",
        )
        session.add(caption_slate)
        session.flush()
        proposal = Proposal(
            generation_run_id=generation_run.id,
            channel_id=channel.id,
            candidate_image_id=candidates[0].id,
            caption_slate_id=caption_slate.id,
            planned_publish_at="2030-01-01T10:00:00-05:00",
            scheduled_publish_at=None,
            recommended_caption="Fixture caption?",
            alternative_captions_json="[]",
            final_caption="Fixture caption?",
            status="needs_review",
            selection_reason="fixture selection",
            style_score=0.8,
            novelty_score=0.7,
            quality_score=0.9,
        )
        session.add(proposal)
        session.flush()
        return ExposureFixture(
            channel_id=channel.id,
            search_run_id=search_run.id,
            candidate_ids=tuple(candidate.id for candidate in candidates),
            proposal_id=proposal.id,
            caption_slate_id=caption_slate.id,
        )


def _exposures(database: Database) -> list[CandidateExposure]:
    with database.session() as session:
        return list(session.scalars(select(CandidateExposure).order_by(CandidateExposure.id)).all())


def _audits(database: Database, event_type: str) -> list[AuditEvent]:
    with database.session() as session:
        return list(
            session.scalars(
                select(AuditEvent)
                .where(AuditEvent.event_type == event_type)
                .order_by(AuditEvent.id)
            ).all()
        )


def test_constructor_uses_database_settings_and_default_resolver(database: Database) -> None:
    constructed = CandidateExposureService(database)

    assert constructed.database is database
    assert constructed.settings is database.settings
    assert isinstance(constructed.representations, ActiveRepresentationResolver)


def test_record_selection_pool_records_selected_and_withheld_exposures(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    resolver: RecordingResolver,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, third = fixture.candidate_ids
    first_detail = {
        "selection_reason": "  strongest Unicode fit λ Ω  ",
        "extra": {"nested": True},
    }
    third_detail = {"suppression_reasons": ["franchise repeat Ω", "", 7]}

    result = service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[first, second, first, third],
        selected_ids=[second, first],
        session_key="generation:unicode-π-Ω",
        diagnostics={
            "candidate_diagnostics": {
                str(first): first_detail,
                str(second): "malformed detail",
                str(third): third_detail,
            }
        },
        exploration_policy="policy-π",
        randomized=False,
    )

    assert result == {
        "created": 3,
        "eligible_pool_size": 3,
        "selected_count": 2,
        "randomized": False,
        "exploration_policy": "policy-π",
    }
    assert resolver.calls == [fixture.channel_id]
    rows = {row.candidate_image_id: row for row in _exposures(database)}
    assert set(rows) == {first, second, third}

    first_row = rows[first]
    assert first_row.event_type == "eligible_selected"
    assert first_row.session_key == "generation:unicode-π-Ω"
    assert first_row.cluster_key == "cluster-π"
    assert first_row.pre_display_score == pytest.approx(0.99)
    assert first_row.final_display_probability == 1.0
    assert first_row.display_position == 2
    assert first_row.exploration_policy == "policy-π"
    assert first_row.randomized is False
    assert first_row.eligible_pool_size == 3
    assert first_row.selected_reason == "strongest Unicode fit λ Ω"
    assert first_row.withheld_reason is None
    assert json.loads(first_row.representation_sets_json) == resolver.snapshot_value

    second_row = rows[second]
    assert second_row.event_type == "eligible_selected"
    assert second_row.display_position == 1
    assert second_row.selected_reason is None

    third_row = rows[third]
    assert third_row.event_type == "eligible_withheld"
    assert third_row.final_display_probability == 0.0
    assert third_row.display_position is None
    assert third_row.selected_reason is None
    assert third_row.withheld_reason == "franchise repeat Ω, 7"

    with database.session() as session:
        candidate = session.get(CandidateImage, first)
        assert candidate is not None
        metadata = json.loads(candidate.exploration_metadata_json)
    assert metadata["version"] == "candidate-exposure-v1"
    assert metadata["session_key"] == "generation:unicode-π-Ω"
    assert metadata["event_type"] == "eligible_selected"
    assert metadata["display_position"] == 2
    assert metadata["selection_diagnostics"] == first_detail
    assert metadata["representation_sets"] == resolver.snapshot_value

    audits = _audits(database, "candidate_selection_exposure_recorded")
    assert len(audits) == 1
    details = json.loads(audits[0].details_json)
    assert details == {
        "session_key": "generation:unicode-π-Ω",
        "eligible_pool_size": 3,
        "selected_ids": [second, first],
        "created": 3,
        "randomized": False,
        "exploration_policy": "policy-π",
    }


def test_record_selection_pool_preserves_randomized_boundary_probabilities(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, third = fixture.candidate_ids

    result = service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[first, second, third],
        selected_ids=[first],
        session_key="generation:probabilities",
        diagnostics={},
        randomized=True,
        display_probabilities={first: 1, second: 0, third: 0.25},
    )

    assert result["created"] == 3
    assert result["randomized"] is True
    rows = {row.candidate_image_id: row for row in _exposures(database)}
    assert rows[first].final_display_probability == 1.0
    assert rows[second].final_display_probability == 0.0
    assert rows[third].final_display_probability == 0.25
    assert all(row.randomized is True for row in rows.values())


def test_record_selection_pool_is_idempotent_for_same_session_and_event(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, _third = fixture.candidate_ids

    def record() -> dict[str, object]:
        return service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[first, second],
            selected_ids=[first],
            session_key="generation:idempotent",
            diagnostics={},
        )

    first_result = record()
    second_result = record()

    assert first_result["created"] == 2
    assert second_result["created"] == 0
    assert len(_exposures(database)) == 2
    assert len(_audits(database, "candidate_selection_exposure_recorded")) == 2


def test_record_selection_pool_ignores_malformed_diagnostics(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, _third = fixture.candidate_ids

    result = service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[first, second],
        selected_ids=[first],
        session_key="generation:malformed-diagnostics",
        diagnostics={"candidate_diagnostics": ["not", "a", "mapping"]},
    )

    assert result["created"] == 2
    rows = _exposures(database)
    assert all(row.selected_reason is None for row in rows)
    assert all(row.withheld_reason is None for row in rows)


def test_record_selection_pool_accepts_an_empty_pool_without_inventing_exposures(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)

    result = service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[],
        selected_ids=[],
        session_key="generation:empty",
        diagnostics={},
    )

    assert result == {
        "created": 0,
        "eligible_pool_size": 0,
        "selected_count": 0,
        "randomized": False,
        "exploration_policy": "deterministic_slate_v5",
    }
    assert _exposures(database) == []
    audits = _audits(database, "candidate_selection_exposure_recorded")
    assert len(audits) == 1
    assert json.loads(audits[0].details_json)["eligible_pool_size"] == 0


def test_record_selection_pool_records_zero_selected_as_all_withheld(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)

    result = service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=list(fixture.candidate_ids),
        selected_ids=[],
        session_key="generation:zero-selected",
        diagnostics={},
    )

    assert result["created"] == 3
    assert result["eligible_pool_size"] == 3
    assert result["selected_count"] == 0
    rows = _exposures(database)
    assert len(rows) == 3
    assert {row.event_type for row in rows} == {"eligible_withheld"}
    assert all(row.display_position is None for row in rows)
    assert all(row.final_display_probability == 0.0 for row in rows)
    report = service.report()
    assert report["largest_cluster_share"] is None
    assert report["cluster_count"] == 0
    assert report["propensity_ready"] is True


@pytest.mark.parametrize("session_key", ["", " \t\n", "\u2003"])
def test_record_selection_pool_rejects_blank_session_keys(
    database: Database,
    service: CandidateExposureService,
    resolver: RecordingResolver,
    session_key: str,
) -> None:
    with pytest.raises(ValueError, match="session key is required"):
        service.record_selection_pool(
            channel_id=1,
            candidate_ids=[],
            selected_ids=[],
            session_key=session_key,
            diagnostics={},
        )

    assert resolver.calls == []
    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []


@pytest.mark.parametrize("outside_id", [0, -1, 2**62])
def test_record_selection_pool_rejects_selected_ids_outside_the_pool(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    resolver: RecordingResolver,
    outside_id: int,
) -> None:
    fixture = _seed_graph(database, settings)

    with pytest.raises(ValueError, match="selected candidates must belong"):
        service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[fixture.candidate_ids[0]],
            selected_ids=[outside_id],
            session_key="generation:outside-pool",
            diagnostics={},
        )

    assert resolver.calls == []
    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []


def test_record_selection_pool_rejects_duplicate_selected_ids(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, _third = fixture.candidate_ids

    with pytest.raises(ValueError, match="duplicate selected"):
        service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[first, second],
            selected_ids=[first, first],
            session_key="generation:duplicate-selected",
            diagnostics={},
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []


@pytest.mark.parametrize("missing_id", [0, -1, 2**62])
def test_record_selection_pool_rejects_missing_candidate_ids(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    missing_id: int,
) -> None:
    fixture = _seed_graph(database, settings)

    with pytest.raises(ValueError, match="missing or cross-channel IDs"):
        service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[fixture.candidate_ids[0], missing_id],
            selected_ids=[fixture.candidate_ids[0]],
            session_key=f"generation:missing-{missing_id}",
            diagnostics={},
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []


def test_record_selection_pool_rejects_cross_channel_candidate_ids(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    other = _seed_graph(
        database,
        settings,
        channel_handle="other-channel",
        label="other-exposure-fixture",
    )

    with pytest.raises(ValueError, match="missing or cross-channel IDs"):
        service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[other.candidate_ids[0]],
            selected_ids=[other.candidate_ids[0]],
            session_key="generation:cross-channel",
            diagnostics={},
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []


@pytest.mark.parametrize(
    "bad_probability",
    [True, False, "0.5", None, -0.000001, 1.000001, 10**100, math.nan, math.inf, -math.inf],
)
def test_record_selection_pool_rejects_invalid_probabilities_and_rolls_back(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    bad_probability: object,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, _third = fixture.candidate_ids

    with pytest.raises(ValueError, match="display probability"):
        service.record_selection_pool(
            channel_id=fixture.channel_id,
            candidate_ids=[first, second],
            selected_ids=[first],
            session_key="generation:invalid-probability",
            diagnostics={},
            display_probabilities={second: bad_probability},  # type: ignore[dict-item]
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_selection_exposure_recorded") == []
    with database.session() as session:
        first_candidate = session.get(CandidateImage, first)
        second_candidate = session.get(CandidateImage, second)
        assert first_candidate is not None
        assert second_candidate is not None
        assert json.loads(first_candidate.exploration_metadata_json) == {}
        assert json.loads(second_candidate.exploration_metadata_json) == {}


def test_record_proposal_event_records_default_review_session(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    resolver: RecordingResolver,
) -> None:
    fixture = _seed_graph(database, settings)

    assert (
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="shown",
            reason="creator saw λ Ω",
        )
        is True
    )

    rows = _exposures(database)
    assert len(rows) == 1
    row = rows[0]
    assert row.channel_id == fixture.channel_id
    assert row.candidate_image_id == fixture.candidate_ids[0]
    assert row.search_run_id == fixture.search_run_id
    assert row.caption_slate_id == fixture.caption_slate_id
    assert row.session_key == f"review:proposal:{fixture.proposal_id}"
    assert row.event_type == "shown"
    assert row.cluster_key == "cluster-π"
    assert row.pre_display_score == pytest.approx(0.99)
    assert row.final_display_probability == 1.0
    assert row.display_position == 1
    assert row.exploration_policy == "review_event"
    assert row.randomized is False
    assert row.eligible_pool_size == 1
    assert row.selected_reason == "creator saw λ Ω"
    assert row.withheld_reason is None
    assert json.loads(row.representation_sets_json) == resolver.snapshot_value
    assert resolver.calls == [fixture.channel_id]

    audits = _audits(database, "candidate_review_exposure_recorded")
    assert len(audits) == 1
    assert json.loads(audits[0].details_json) == {
        "event_type": "shown",
        "candidate_image_id": fixture.candidate_ids[0],
        "session_key": f"review:proposal:{fixture.proposal_id}",
    }

    report = service.report()
    assert report["event_count"] == 1
    assert report["events"] == {"shown": 1}
    assert report["propensity_ready"] is False


def test_record_proposal_event_accepts_every_supported_event_type(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)

    for event_type in sorted(CandidateExposureService.review_events):
        assert (
            service.record_proposal_event(
                fixture.proposal_id,
                event_type=event_type,
                session_key=f"review:{event_type}",
            )
            is True
        )

    rows = _exposures(database)
    assert len(rows) == len(CandidateExposureService.review_events)
    assert {row.event_type for row in rows} == set(CandidateExposureService.review_events)


def test_record_proposal_event_is_idempotent_per_candidate_session_and_event(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)

    assert (
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="skipped",
            session_key="review:idempotent",
        )
        is True
    )
    assert (
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="skipped",
            session_key="review:idempotent",
        )
        is False
    )

    assert len(_exposures(database)) == 1
    assert len(_audits(database, "candidate_review_exposure_recorded")) == 1


def test_record_proposal_event_records_replacement_candidate_override(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    replacement_id = fixture.candidate_ids[1]

    assert (
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="replaced",
            reason="creator chose a different image",
            session_key="review:replacement-π",
            candidate_image_id=replacement_id,
        )
        is True
    )

    row = _exposures(database)[0]
    assert row.candidate_image_id == replacement_id
    assert row.cluster_key == "cluster-β"
    assert row.session_key == "review:replacement-π"


def test_record_proposal_event_inherits_latest_selection_metadata(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    first, second, _third = fixture.candidate_ids
    service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[first, second],
        selected_ids=[first],
        session_key="generation:old-selection",
        diagnostics={},
        exploration_policy="old-policy",
        randomized=False,
    )
    service.record_selection_pool(
        channel_id=fixture.channel_id,
        candidate_ids=[first],
        selected_ids=[first],
        session_key="generation:new-selection",
        diagnostics={},
        exploration_policy="new-policy",
        randomized=True,
        display_probabilities={first: 0.125},
    )

    assert service.record_proposal_event(fixture.proposal_id, event_type="accepted") is True

    row = next(row for row in _exposures(database) if row.event_type == "accepted")
    assert row.exploration_policy == "new-policy"
    assert row.randomized is True
    assert row.eligible_pool_size == 1


@pytest.mark.parametrize("reason", [None, ""])
def test_record_proposal_event_uses_event_type_when_reason_is_absent(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    reason: str | None,
) -> None:
    fixture = _seed_graph(database, settings)

    assert (
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="skipped",
            reason=reason,
        )
        is True
    )

    assert _exposures(database)[0].selected_reason == "skipped"


def test_record_proposal_event_rejects_unsupported_event_type_before_io(
    database: Database,
    service: CandidateExposureService,
    resolver: RecordingResolver,
) -> None:
    with pytest.raises(ValueError, match="unsupported candidate review exposure event"):
        service.record_proposal_event(1, event_type="malformed")

    assert resolver.calls == []
    assert _exposures(database) == []
    assert _audits(database, "candidate_review_exposure_recorded") == []


@pytest.mark.parametrize("proposal_id", [0, -1, 2**62])
def test_record_proposal_event_rejects_missing_proposals(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    proposal_id: int,
) -> None:
    _seed_graph(database, settings)

    with pytest.raises(LookupError, match="was not found"):
        service.record_proposal_event(proposal_id, event_type="shown")

    assert _exposures(database) == []
    assert _audits(database, "candidate_review_exposure_recorded") == []


def test_record_proposal_event_rejects_cross_channel_proposal(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    _seed_graph(database, settings)
    other = _seed_graph(
        database,
        settings,
        channel_handle="other-channel",
        label="other-exposure-fixture",
    )

    with pytest.raises(LookupError, match="was not found"):
        service.record_proposal_event(other.proposal_id, event_type="shown")

    assert _exposures(database) == []
    assert _audits(database, "candidate_review_exposure_recorded") == []


@pytest.mark.parametrize("candidate_image_id", [0, -1, 2**62])
def test_record_proposal_event_rejects_invalid_candidate_override(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
    candidate_image_id: int,
) -> None:
    fixture = _seed_graph(database, settings)

    with pytest.raises(LookupError, match="was not found in the proposal channel"):
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="replaced",
            candidate_image_id=candidate_image_id,
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_review_exposure_recorded") == []


def test_record_proposal_event_rejects_cross_channel_candidate_override(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    other = _seed_graph(
        database,
        settings,
        channel_handle="other-channel",
        label="other-exposure-fixture",
    )

    with pytest.raises(LookupError, match="was not found in the proposal channel"):
        service.record_proposal_event(
            fixture.proposal_id,
            event_type="replaced",
            candidate_image_id=other.candidate_ids[0],
        )

    assert _exposures(database) == []
    assert _audits(database, "candidate_review_exposure_recorded") == []


def test_report_empty_channel_exact_shape(
    service: CandidateExposureService,
) -> None:
    assert service.report() == {
        "version": "candidate-exposure-report-v1",
        "event_count": 0,
        "events": {},
        "largest_cluster_share": None,
        "cluster_count": 0,
        "propensity_ready": False,
        "off_policy_estimators": {
            "inverse_propensity_weighting": "evaluation_ready",
            "doubly_robust": "evaluation_ready_requires_outcome_model",
        },
    }


def test_report_counts_events_clusters_and_isolates_channels(
    database: Database,
    settings: Settings,
    service: CandidateExposureService,
) -> None:
    fixture = _seed_graph(database, settings)
    rows_to_insert = [
        ("eligible_selected", "alpha", 0),
        ("eligible_withheld", "beta", 1),
        ("shown", "alpha", 0),
        ("shown", "alpha", 1),
        ("skipped", "beta", 2),
        ("replaced", None, 0),
        ("fewer_like_this", "gamma", 1),
    ]
    with database.session() as session:
        for index, (event_type, cluster_key, candidate_index) in enumerate(rows_to_insert):
            session.add(
                CandidateExposure(
                    channel_id=fixture.channel_id,
                    candidate_image_id=fixture.candidate_ids[candidate_index],
                    search_run_id=fixture.search_run_id,
                    caption_slate_id=None,
                    session_key=f"report-fixture-{index}",
                    event_type=event_type,
                    cluster_key=cluster_key,
                    pre_display_score=0.5,
                    final_display_probability=1.0,
                    display_position=1,
                    exploration_policy="report-fixture",
                    randomized=False,
                    eligible_pool_size=1,
                    selected_reason=None,
                    withheld_reason=None,
                    representation_sets_json="{}",
                )
            )

    other = _seed_graph(
        database,
        settings,
        channel_handle="other-channel",
        label="other-exposure-fixture",
    )
    service.record_selection_pool(
        channel_id=other.channel_id,
        candidate_ids=[other.candidate_ids[0]],
        selected_ids=[other.candidate_ids[0]],
        session_key="generation:other-channel",
        diagnostics={},
    )

    report = service.report()

    assert report["event_count"] == len(rows_to_insert)
    assert report["events"] == {
        "eligible_selected": 1,
        "eligible_withheld": 1,
        "fewer_like_this": 1,
        "replaced": 1,
        "shown": 2,
        "skipped": 1,
    }
    events = report["events"]
    assert isinstance(events, dict)
    assert list(events) == sorted(events)
    assert report["largest_cluster_share"] == pytest.approx(0.5)
    assert report["cluster_count"] == 3
    assert report["propensity_ready"] is True

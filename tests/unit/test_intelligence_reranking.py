from __future__ import annotations

import hashlib
import json

import pytest
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import select

from runway.config import Settings
from runway.db.base import Database
from runway.db.models import (
    CandidateExposure,
    CandidateImage,
    CaptionCandidateRecord,
    CaptionSlate,
    MediaAsset,
    MultimodalRerankRun,
    SearchRun,
)
from runway.db.repositories import get_channel
from runway.intelligence.reranking import (
    JointMultimodalReranker,
    JointRerankScores,
    cast_dict,
)


def _make_media(rel_path: str, tag: str) -> MediaAsset:
    digest = hashlib.sha256(tag.encode()).hexdigest()
    return MediaAsset(
        kind="candidate",
        local_path=rel_path,
        mime_type="image/png",
        width=1,
        height=1,
        file_size=67,
        sha256=digest,
        perceptual_hash=digest,
        quality_metrics_json="{}",
        rights_status="creator_owned",
    )


def _seed_slate(
    database: Database,
    settings: Settings,
    *,
    num_eligible: int = 4,
    media_rel_path: str = "images/rerank_fixture.png",
    create_file: bool = True,
    add_fatigue: int = 0,
) -> tuple[int, list[int]]:
    img_path = settings.resolved_data_dir / media_rel_path
    if create_file:
        img_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (120, 140, 160)).save(img_path)
    with database.session() as session:
        channel = get_channel(session, settings.channel_handle)
        media = _make_media(media_rel_path, f"rerank-{num_eligible}-{add_fatigue}")
        session.add(media)
        session.flush()
        search_run = SearchRun(
            channel_id=channel.id,
            style_profile_id=None,
            query_plan_json="{}",
            provider="fixture",
            status="completed",
            result_count=1,
        )
        session.add(search_run)
        session.flush()
        candidate = CandidateImage(
            search_run_id=search_run.id,
            media_asset_id=media.id,
            preview_asset_id=None,
            search_query="rerank fixture",
            result_rank=1,
            source_page_url="https://fixture.invalid/page-1",
            direct_image_url="https://fixture.invalid/image-1.png",
            source_domain="fixture.invalid",
            rights_status="creator_owned",
            provider_result_json="{}",
            detected_topic_json="{}",
            quality_score=0.85,
            style_score=0.75,
            novelty_score=0.70,
            caption_potential_score=0.90,
            source_risk_score=0.0,
            final_rank_score=0.88,
            diversity_cluster_key="cluster-a",
            diversity_fingerprint_json="{}",
        )
        session.add(candidate)
        session.flush()
        for fat_i in range(add_fatigue):
            session.add(
                CandidateExposure(
                    channel_id=channel.id,
                    session_key=f"rerank-sess-{fat_i}",
                    pre_display_score=0.5,
                    final_display_probability=0.5,
                    display_position=1,
                    eligible_pool_size=4,
                    candidate_image_id=candidate.id,
                    cluster_key="cluster-a",
                    event_type="shown",
                )
            )
        slate = CaptionSlate(
            channel_id=channel.id,
            candidate_image_id=candidate.id,
            proposal_id=None,
            retrieval_run_id=None,
            model_run_id=None,
            editorial_brief_json=json.dumps({"content_mode": "poll"}),
            raw_output_json="{}",
            generation_configuration_json="{}",
            configuration_hash=hashlib.sha256(
                f"rerank-{num_eligible}-{add_fatigue}".encode()
            ).hexdigest(),
            status="completed",
        )
        session.add(slate)
        session.flush()
        angles = ["question", "story", "hot_take", "behind_the_scenes"]
        texts = [
            "Which edit would you ship first for Friday?",
            "Behind the lens: three lighting tweaks that changed this frame.",
            "Unpopular opinion: clean framing beats heavy color grading.",
            "Quick studio recap before we lock the next episode.",
        ]
        row_ids: list[int] = []
        for idx in range(num_eligible):
            rec = CaptionCandidateRecord(
                channel_id=channel.id,
                caption_slate_id=slate.id,
                rank=idx + 1,
                text=texts[idx % len(texts)],
                structure="single_line",
                editorial_angle=angles[idx % len(angles)],
                eligible=True,
                grounding_score=0.6 + 0.08 * idx,
                style_score=0.55 + 0.09 * idx,
                policy_score=0.9,
                preference_score=0.5 + 0.1 * idx,
                pairing_score=0.6 + 0.07 * idx,
                novelty_score=0.65 + 0.05 * idx,
                rotation_score=0.7,
                generator_confidence=0.8,
            )
            session.add(rec)
            session.flush()
            row_ids.append(rec.id)
        return slate.id, row_ids


def test_cast_dict_and_scores_validation() -> None:
    assert cast_dict({"a": 1}) == {"a": 1}
    assert cast_dict(["not", "a", "dict"]) == {}
    assert cast_dict(None) == {}

    valid = JointRerankScores(
        factual_grounding=0.8,
        caption_quality=0.7,
        image_quality=0.9,
        image_caption_compatibility=0.75,
        creator_preference=0.6,
        style_fit=0.8,
        novelty=0.7,
        rotation_fit=0.65,
        session_fit=0.9,
        uncertainty=0.2,
        final_score=0.72,
    )
    assert valid.final_score == pytest.approx(0.72)

    with pytest.raises(ValidationError):
        JointRerankScores(**{**valid.model_dump(), "final_score": 1.5})

    with pytest.raises(ValidationError):
        JointRerankScores(**{**valid.model_dump(), "unexpected": 0.1})


def test_content_mode_and_config_helpers(database: Database, settings: Settings) -> None:
    assert JointMultimodalReranker._content_mode('{"content_mode": "poll"}') == "poll"
    assert JointMultimodalReranker._content_mode("[1, 2]") is None
    assert JointMultimodalReranker._content_mode("{bad-json") is None

    reranker = JointMultimodalReranker(database, settings=settings)
    assert "factual_grounding" in reranker._weights()
    assert reranker._configuration_float("angle_repeat_penalty") == pytest.approx(0.08)

    reranker.configuration = {**reranker.configuration, "weights": "bad"}
    with pytest.raises(RuntimeError, match="weights are malformed"):
        reranker._weights()

    reranker.configuration = {**reranker.configuration, "angle_repeat_penalty": True}
    with pytest.raises(RuntimeError, match="not numeric"):
        reranker._configuration_float("angle_repeat_penalty")


def test_media_path_guard_rejects_escape_and_missing(
    database: Database, settings: Settings
) -> None:
    reranker = JointMultimodalReranker(database, settings=settings)
    escaped = _make_media("../../etc/passwd", "escaped")
    with pytest.raises(ValueError, match="escapes the configured data root"):
        reranker._media_path(escaped)

    missing = _make_media("images/does_not_exist.png", "missing")
    with pytest.raises(FileNotFoundError):
        reranker._media_path(missing)


def test_shadow_evaluate_missing_slate_and_too_few_candidates(
    database: Database,
    settings: Settings,
) -> None:
    reranker = JointMultimodalReranker(database, settings=settings)
    with pytest.raises(LookupError, match="was not found"):
        reranker.shadow_evaluate(999999)

    slate_id, _ = _seed_slate(database, settings, num_eligible=2)
    with pytest.raises(ValueError, match="at least three eligible captions"):
        reranker.shadow_evaluate(slate_id)


def test_shadow_evaluate_persists_run_and_updates_candidates(
    database: Database,
    settings: Settings,
) -> None:
    slate_id, row_ids = _seed_slate(database, settings, num_eligible=4, add_fatigue=3)
    reranker = JointMultimodalReranker(database, settings=settings)

    result = reranker.shadow_evaluate(slate_id)

    assert result["status"] == "shadow_completed"
    assert result["activated"] is False
    assert result["baseline_order"] == row_ids
    final_order = result["final_order"]
    assert isinstance(final_order, list)
    assert len(final_order) == 3
    assert set(final_order).issubset(set(row_ids))
    scores = result["scores"]
    assert isinstance(scores, dict)
    assert set(scores.keys()) == set(row_ids)
    for row_score in scores.values():
        assert row_score["session_fit"] == pytest.approx(0.7)

    with database.session() as session:
        run = session.get(MultimodalRerankRun, result["run_id"])
        assert run is not None
        assert run.status == "shadow_completed"
        assert json.loads(run.final_order_json) == final_order
        rows = session.scalars(
            select(CaptionCandidateRecord).where(
                CaptionCandidateRecord.caption_slate_id == slate_id
            )
        ).all()
        for row in rows:
            payload = json.loads(row.reranker_result_json)
            assert payload["run_id"] == result["run_id"]
            assert payload["activated"] is False
            assert payload["selected_for_shadow_slate"] is (row.id in final_order)

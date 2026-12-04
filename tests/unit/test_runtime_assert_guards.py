from __future__ import annotations

import numpy as np
import pytest

from runway.captions.preference_models import (
    InsufficientPreferenceData,
    PreferenceDatasetService,
    PreferenceModelService,
)
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import CaptionCandidateRecord
from runway.intelligence.reranking import JointMultimodalReranker, JointRerankScores


class _StaticTextRepresentations:
    def text_vector(
        self,
        channel_id: int,
        text: str,
        *,
        score_purpose: str,
    ) -> tuple[np.ndarray, None]:
        del channel_id, text, score_purpose
        return np.asarray([1.0, 0.0], dtype=np.float32), None


def _score(final_score: float) -> JointRerankScores:
    components = {
        name: 0.5
        for name in (
            "factual_grounding",
            "caption_quality",
            "image_quality",
            "image_caption_compatibility",
            "creator_preference",
            "style_fit",
            "novelty",
            "rotation_fit",
            "session_fit",
            "uncertainty",
        )
    }
    return JointRerankScores(**components, final_score=final_score)


def _caption_row(row_id: int) -> CaptionCandidateRecord:
    return CaptionCandidateRecord(
        id=row_id,
        text=f"fixture caption {row_id}",
        editorial_angle="fixture-angle",
    )


def test_empty_preference_dataset_raises_typed_error_before_schema_use(
    database: Database,
    settings: Settings,
) -> None:
    dataset = PreferenceDatasetService(database, settings).build(
        "caption",
        label_sources=frozenset({"engineering_fixture"}),
        engineering_test=True,
    )
    assert dataset["row_count"] == 0

    with pytest.raises(InsufficientPreferenceData, match="has no feature rows"):
        PreferenceModelService(database, settings).train(
            "caption",
            dataset_id=str(dataset["dataset_id"]),
            minimum_label_count=-1,
        )


def test_optimize_slate_selects_three_highest_scoring_captions(
    database: Database,
    settings: Settings,
) -> None:
    reranker = JointMultimodalReranker(database, settings)
    reranker.representations = _StaticTextRepresentations()
    rows = [_caption_row(row_id) for row_id in range(1, 5)]
    scores = {
        1: _score(0.4),
        2: _score(0.9),
        3: _score(0.8),
        4: _score(0.7),
    }

    assert reranker._optimize_slate(1, rows, scores) == [2, 3, 4]


@pytest.mark.parametrize("bad_penalty", [float("nan"), float("inf"), float("-inf")])
def test_optimize_slate_rejects_nonfinite_utility_configuration(
    database: Database,
    settings: Settings,
    bad_penalty: float,
) -> None:
    reranker = JointMultimodalReranker(database, settings)
    reranker.representations = _StaticTextRepresentations()
    reranker.configuration = {
        **reranker.configuration,
        "slate_pairwise_similarity_penalty": bad_penalty,
    }
    rows = [_caption_row(row_id) for row_id in range(1, 4)]
    scores = {row_id: _score(0.5) for row_id in range(1, 4)}

    with pytest.raises(RuntimeError, match="could not select a candidate"):
        reranker._optimize_slate(1, rows, scores)

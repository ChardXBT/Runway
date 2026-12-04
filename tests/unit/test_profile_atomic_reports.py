from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, cast

import pytest

from runway.config import Settings
from runway.db.base import Database
from runway.intelligence.profile import StyleProfileService


class InterruptedWriter:
    def __init__(self, descriptor: int) -> None:
        self.descriptor = descriptor
        self.closed = False

    def __enter__(self) -> InterruptedWriter:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def write(self, content: str) -> int:
        os.write(self.descriptor, content.encode("utf-8")[:8])
        raise OSError("simulated report write interruption")

    def close(self) -> None:
        if not self.closed:
            os.close(self.descriptor)
            self.closed = True


def profile_payload() -> dict[str, Any]:
    return {
        "channel": "fixture-channel",
        "summary": "A fixture profile summary.",
        "training_post_ids": [1, 2, 3],
        "holdout_post_ids": [4],
        "caption_statistics": {
            "median_words": 5,
            "question_frequency": 0.25,
            "exclamation_frequency": 0.5,
        },
        "summary_cited_post_ids": [1],
        "explicit_channel_policy": {"version": "fixture-policy-v1"},
    }


def evaluation_payload() -> dict[str, Any]:
    return {
        "profile_version": 7,
        "training_samples": 3,
        "holdout_samples": 1,
        "current_pipeline": {
            "representation_sets": [],
            "raw_frontier_arena": {"human_response_count": 0},
        },
        "duplicate_detection": {"transformed_true_positive_rate": 1.0},
        "image_caption_matching": {"accuracy": 0.5},
        "channel_caption_ranking_accuracy": 0.75,
        "retrieval_top3_topic_relevance": 0.25,
        "limitations": ["fixture limitation"],
    }


def install_interrupted_fdopen(monkeypatch: pytest.MonkeyPatch, failing_call: int) -> list[int]:
    calls: list[int] = []
    real_fdopen = os.fdopen

    def sometimes_interrupted_fdopen(
        descriptor: int,
        *args: object,
        **kwargs: object,
    ) -> object:
        calls.append(descriptor)
        if len(calls) == failing_call:
            return InterruptedWriter(descriptor)
        return real_fdopen(descriptor, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", sometimes_interrupted_fdopen)
    return calls


def report_directory_files(reports: Path) -> list[str]:
    return sorted(path.name for path in reports.iterdir() if path.is_file())


@pytest.mark.parametrize("failing_call", [1, 2])
def test_profile_report_write_interruption_preserves_target_and_cleans_temporary(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    failing_call: int,
) -> None:
    service = StyleProfileService(cast(Database, None), settings)
    reports = settings.resolved_data_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    json_path = reports / "style-profile-v7.json"
    markdown_path = reports / "style-profile-v7.md"
    old_json = b'{"old": "complete profile"}\n'
    old_markdown = b"old complete profile markdown\n"
    json_path.write_bytes(old_json)
    markdown_path.write_bytes(old_markdown)
    payload = profile_payload()
    install_interrupted_fdopen(monkeypatch, failing_call)

    with pytest.raises(OSError, match="simulated report write interruption"):
        service._write_profile_reports(7, payload)

    if failing_call == 1:
        assert json_path.read_bytes() == old_json
    else:
        expected_json = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        assert json_path.read_bytes() == expected_json
    assert markdown_path.read_bytes() == old_markdown
    assert report_directory_files(reports) == [json_path.name, markdown_path.name]


@pytest.mark.parametrize("failing_call", [1, 2])
def test_evaluation_write_interruption_preserves_target_and_cleans_temporary(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    failing_call: int,
) -> None:
    service = StyleProfileService(cast(Database, None), settings)
    reports = settings.resolved_data_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    json_path = reports / "profile-evaluation.json"
    markdown_path = reports / "profile-evaluation.md"
    old_json = b'{"old": "complete evaluation"}\n'
    old_markdown = b"old complete evaluation markdown\n"
    json_path.write_bytes(old_json)
    markdown_path.write_bytes(old_markdown)
    payload = evaluation_payload()
    install_interrupted_fdopen(monkeypatch, failing_call)

    with pytest.raises(OSError, match="simulated report write interruption"):
        service._write_evaluation(payload)

    if failing_call == 1:
        assert json_path.read_bytes() == old_json
    else:
        expected_json = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        assert json_path.read_bytes() == expected_json
    assert markdown_path.read_bytes() == old_markdown
    assert report_directory_files(reports) == [json_path.name, markdown_path.name]


def test_profile_and_evaluation_report_writes_round_trip_byte_exact_json(
    settings: Settings,
) -> None:
    service = StyleProfileService(cast(Database, None), settings)
    reports = settings.resolved_data_dir / "reports"
    profile = profile_payload()
    evaluation = evaluation_payload()

    service._write_profile_reports(7, profile)
    service._write_evaluation(evaluation)

    profile_json_path = reports / "style-profile-v7.json"
    evaluation_json_path = reports / "profile-evaluation.json"
    assert profile_json_path.read_bytes() == json.dumps(
        profile,
        indent=2,
        sort_keys=True,
    ).encode("utf-8")
    assert evaluation_json_path.read_bytes() == json.dumps(
        evaluation,
        indent=2,
        sort_keys=True,
    ).encode("utf-8")
    assert json.loads(profile_json_path.read_text(encoding="utf-8")) == profile
    assert json.loads(evaluation_json_path.read_text(encoding="utf-8")) == evaluation
    assert (reports / "style-profile-v7.md").read_text(encoding="utf-8").endswith("\n")
    assert (reports / "profile-evaluation.md").read_text(encoding="utf-8").endswith("\n")
    assert report_directory_files(reports) == [
        "profile-evaluation.json",
        "profile-evaluation.md",
        "style-profile-v7.json",
        "style-profile-v7.md",
    ]

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, TextIO, cast

import pytest

from runway.analysis.runtime import AgentRuntime
from runway.config import Settings
from runway.db.base import Database
from runway.intelligence.profile import StyleProfileService


def profile_payload() -> dict[str, Any]:
    return {
        "channel": "fixture-channel",
        "summary": "A fixture café profile.",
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
        "limitations": ["Unicode fixture — résumé"],
    }


def service_for(root: Path) -> StyleProfileService:
    settings = cast(Settings, SimpleNamespace(resolved_data_dir=root))
    return StyleProfileService(cast(Database, None), settings, runtime=cast(AgentRuntime, object()))


class InterruptedWriter:
    def __init__(self, handle: TextIO) -> None:
        self.handle = handle

    def __enter__(self) -> InterruptedWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def write(self, content: str) -> int:
        self.handle.write(content[:8])
        self.handle.flush()
        raise OSError("interrupted report write")

    def close(self) -> None:
        self.handle.close()


@pytest.mark.parametrize("kind", ["profile", "evaluation"])
@pytest.mark.parametrize("extension", ["json", "md"])
@pytest.mark.parametrize("prior", [False, True])
def test_interrupted_report_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    extension: str,
    prior: bool,
) -> None:
    service = service_for(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    stem = "style-profile-v7" if kind == "profile" else "profile-evaluation"
    target = reports / f"{stem}.{extension}"
    previous = b"complete previous report"
    if prior:
        target.write_bytes(previous)

    real_open = Path.open
    real_fdopen = os.fdopen
    matched: list[InterruptedWriter] = []
    fd_calls = 0

    def interrupt_path(path: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, *args, **kwargs)
        if path == target and (args[0] if args else kwargs.get("mode")) == "w":
            writer = InterruptedWriter(handle)
            matched.append(writer)
            return writer
        return handle

    def interrupt_fd(*args: Any, **kwargs: Any) -> Any:
        nonlocal fd_calls
        handle = real_fdopen(*args, **kwargs)
        fd_calls += 1
        if fd_calls == (1 if extension == "json" else 2):
            writer = InterruptedWriter(handle)
            matched.append(writer)
            return writer
        return handle

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", interrupt_path)
        mp.setattr(os, "fdopen", interrupt_fd)
        with pytest.raises(OSError, match="interrupted report write"):
            if kind == "profile":
                service._write_profile_reports(7, profile_payload())
            else:
                service._write_evaluation(evaluation_payload())

    assert len(matched) == 1 and matched[0].handle.closed
    assert not list(reports.glob("*.tmp"))
    if prior:
        assert target.read_bytes() == previous
    else:
        assert not target.exists()
    if extension == "md":
        payload = profile_payload() if kind == "profile" else evaluation_payload()
        assert json.loads((reports / f"{stem}.json").read_bytes()) == payload
    else:
        assert not (reports / f"{stem}.md").exists()


def test_both_reports_keep_legacy_bytes_and_reader(tmp_path: Path) -> None:
    service = service_for(tmp_path)
    profile, evaluation = profile_payload(), evaluation_payload()
    service._write_profile_reports(7, profile)
    service._write_evaluation(evaluation)
    r = tmp_path / "reports"
    for path, payload in (
        (r / "style-profile-v7.json", profile),
        (r / "profile-evaluation.json", evaluation),
    ):
        assert (
            path.read_bytes()
            == json.dumps(payload, indent=2, sort_keys=True).replace("\n", os.linesep).encode()
        )
    assert service.latest_evaluation() == evaluation
    profile_text = (
        "# fixture-channel channel profile v7\n\nA fixture café profile.\n\n"
        "- Training records: 3\n- Holdout records: 1\n- Median words: 5\n"
        "- Question frequency: 25.0%\n- Exclamation frequency: 50.0%\n"
        "- Representative post IDs: [1]\n- Policy version: fixture-policy-v1\n\n"
        "This is a reproducible retrieval/style profile, not model-weight fine-tuning.\n"
    )
    evaluation_text = (
        "# Style profile v7 current intelligence evaluation\n\n"
        "- Train / holdout: 3 / 1\n- Active representation sets: 0\n"
        "- Human frontier-arena responses: 0\n- Transformed duplicate recall: 100.0%\n\n"
        "## Historical diagnostics (not definitive current quality scores)\n\n"
        "- Legacy image-caption projection: 50.0%\n- Generic-vs-channel caption ranking: 75.0%\n"
        "- Legacy visual top-3 topic relevance: 25.0%\n\n"
        "## Limitations\n\n- Unicode fixture — résumé\n"
    )
    assert (r / "style-profile-v7.md").read_bytes() == profile_text.replace(
        "\n", os.linesep
    ).encode()
    assert (r / "profile-evaluation.md").read_bytes() == evaluation_text.replace(
        "\n", os.linesep
    ).encode()


def test_existing_evaluation_missing_and_corrupt_semantics_are_unchanged(tmp_path: Path) -> None:
    service = service_for(tmp_path)
    with pytest.raises(LookupError, match="no profile evaluation report exists"):
        service.latest_evaluation()

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "profile-evaluation.json").write_bytes(b'{"incomplete":')
    with pytest.raises(json.JSONDecodeError):
        service.latest_evaluation()

    payload = evaluation_payload()
    service._write_evaluation(payload)
    assert service.latest_evaluation() == payload


@pytest.mark.parametrize("kind", ["profile", "evaluation"])
def test_concurrent_reader_only_sees_complete_report_files(tmp_path: Path, kind: str) -> None:
    service = service_for(tmp_path)
    if kind == "profile":
        stem = "style-profile-v7"

        def publish(pattern: str) -> None:
            service._write_profile_reports(7, {**profile_payload(), "summary": pattern})
    else:
        stem = "profile-evaluation"

        def publish(pattern: str) -> None:
            service._write_evaluation({**evaluation_payload(), "limitations": [pattern]})

    reports = tmp_path / "reports"
    reports.mkdir()
    payloads = ["A" * 8192, "B" * 8192]
    expected: dict[str, set[bytes]] = {e: set() for e in ("json", "md")}
    for pattern in payloads:
        publish(pattern)
        for ext in expected:
            expected[ext].add((reports / f"{stem}.{ext}").read_bytes())

    observed = Event()
    stop = Event()

    def read_loop() -> None:
        while not stop.is_set():
            for ext, valid_outputs in expected.items():
                assert (reports / f"{stem}.{ext}").read_bytes() in valid_outputs
            observed.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(read_loop)
        try:
            assert observed.wait(5)
            for j in range(40):
                publish(payloads[j % 2])
        finally:
            stop.set()
            reader.result(timeout=5)
    assert not list(reports.glob("*.tmp"))

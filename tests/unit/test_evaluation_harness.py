from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from runway.evaluation.checksums import canonical_text_sha256
from runway.evaluation.datasets import DatasetRepository
from runway.evaluation.experiments import ExperimentRunner
from runway.evaluation.scoring import DEFAULT_WEIGHTS


def _candidate_artifact(
    repository: DatasetRepository,
    split: str,
) -> dict[str, Any]:
    labels = repository.labels(
        split,  # type: ignore[arg-type]
        purpose="holdout_release" if split == "locked_holdout" else "tuning",
    )
    return {
        "dataset_version": repository.canonical().dataset_version,
        "splits": [split],
        "cases": [
            {
                "case_id": label.case_id,
                "generated_pool": [
                    {
                        "text": (f"{label.expected_terms[0]} {label.expected_terms[-1]}?"),
                        "structure": label.preferred_structures[0],
                        "eligible": True,
                        "verification": {
                            "passed": True,
                            "grounding_score": 1.0,
                            "unsupported_claims": [],
                        },
                        "components": {
                            "preference": 0.7,
                            "grounding": 1.0,
                            "policy": 1.0,
                            "style": 0.7,
                            "novelty": 0.8,
                            "rotation": 0.8,
                            "positive_feedback": 0.0,
                            "negative_feedback_risk": 0.0,
                            "pairing": 0.8,
                            "structure_fit": 1.0,
                            "length_fit": 1.0,
                        },
                        "generic_penalty": 0.0,
                    }
                ],
            }
            for label in labels
        ],
    }


def test_dataset_boundaries_cluster_integrity_and_blind_order_are_deterministic() -> None:
    repository = DatasetRepository()
    assert repository.validate_split_integrity()["passed"] is True
    with pytest.raises(PermissionError, match="locked holdout"):
        repository.labels("locked_holdout", purpose="tuning")
    with pytest.raises(PermissionError, match="only tuning"):
        repository.labels("development", purpose="tuning")

    first = repository.randomized_blind_preferences(seed=20260718)
    second = repository.randomized_blind_preferences(seed=20260718)
    assert first == second
    assert {row["order_token"] for row in first} <= {"original", "swapped"}


def test_frozen_baseline_checksums_are_immutable() -> None:
    root = DatasetRepository().root.parent / "baseline-876fe5f"
    for line in (root / "checksums.sha256").read_text(encoding="utf-8").splitlines():
        expected, filename = line.split(maxsplit=1)
        actual = canonical_text_sha256(root / filename)
        assert actual == expected
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["baseline_commit"] == "876fe5f814b1a58f0d11b9eaf29f4c508f20595d"
    assert manifest["paid_provider_calls"] == 0
    assert manifest["publishing_enabled"] is False


def test_frozen_baseline_checksum_is_line_ending_independent(tmp_path: Path) -> None:
    lf_path = tmp_path / "lf.json"
    crlf_path = tmp_path / "crlf.json"
    lf_path.write_bytes(b'{\n  "status": "frozen"\n}\n')
    crlf_path.write_bytes(b'{\r\n  "status": "frozen"\r\n}\r\n')

    assert canonical_text_sha256(lf_path) == canonical_text_sha256(crlf_path)


def test_tuning_is_reproducible_and_holdout_can_run_only_once(
    tmp_path: Path,
) -> None:
    repository = DatasetRepository()
    runner = ExperimentRunner(
        datasets=repository,
        artifact_root=tmp_path / "experiments",
        seed=20260718,
    )
    tuning = _candidate_artifact(repository, "tuning")
    first = runner.tune(tuning)
    second = runner.tune(tuning)
    assert first["winner"]["configuration_hash"] == second["winner"]["configuration_hash"]
    assert first["configuration_count"] == 6
    assert all(
        experiment["metrics"] == repeated["metrics"]
        for experiment, repeated in zip(
            first["experiments"],
            second["experiments"],
            strict=True,
        )
    )
    changed = deepcopy(tuning)
    changed["cases"][0]["generated_pool"][0]["components"]["style"] = 0.1
    changed_run = runner.tune(changed)
    original_ids = {experiment["experiment_id"] for experiment in first["experiments"]}
    changed_ids = {experiment["experiment_id"] for experiment in changed_run["experiments"]}
    assert original_ids.isdisjoint(changed_ids)
    assert all(
        (tmp_path / "experiments" / experiment_id / "experiment.json").is_file()
        for experiment_id in original_ids | changed_ids
    )

    holdout = _candidate_artifact(repository, "locked_holdout")
    result = runner.evaluate_holdout(
        holdout,
        winning_weights=DEFAULT_WEIGHTS,
    )
    assert result["use_count"] == 1
    with pytest.raises(RuntimeError, match="already been evaluated"):
        runner.evaluate_holdout(
            holdout,
            winning_weights=DEFAULT_WEIGHTS,
        )


def test_legacy_blind_export_uses_atomic_sibling_and_overwrites_deterministically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    repository = DatasetRepository()
    output = tmp_path / "legacy-blind.json"
    replacements: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(source: object, destination: object) -> None:
        replacements.append((Path(source), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", recording_replace)
    repository.export_blind_review(output, seed=20260718)
    first = output.read_bytes()
    output.write_text("stale partial export\n", encoding="utf-8")
    repository.export_blind_review(output, seed=20260718)

    assert output.read_bytes() == first
    assert json.loads(first.decode("utf-8"))["seed"] == 20260718
    assert replacements
    for temporary, destination in replacements:
        assert temporary.parent == output.parent
        assert temporary != output
        assert destination == output
        assert not temporary.exists()
    leftovers = [path for path in tmp_path.iterdir() if path != output]
    assert leftovers == []


@pytest.mark.parametrize("has_existing_export", [False, True])
def test_legacy_blind_export_interruption_preserves_final_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_existing_export: bool,
) -> None:
    import os

    repository = DatasetRepository()
    output = tmp_path / "legacy-blind.json"
    if has_existing_export:
        output.write_text("complete prior export\n", encoding="utf-8")

    def interrupted_replace(source: object, destination: object) -> None:
        raise OSError("simulated interruption")

    monkeypatch.setattr(os, "replace", interrupted_replace)
    with pytest.raises(OSError, match="simulated interruption"):
        repository.export_blind_review(output, seed=20260718)

    if has_existing_export:
        assert output.read_text(encoding="utf-8") == "complete prior export\n"
    else:
        assert not output.exists()
    assert [path for path in tmp_path.iterdir() if path != output] == []


@pytest.mark.parametrize("has_existing_export", [False, True])
def test_legacy_blind_export_write_interruption_cleans_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_existing_export: bool,
) -> None:
    import os

    repository = DatasetRepository()
    output = tmp_path / "legacy-blind.json"
    if has_existing_export:
        output.write_text("complete prior export\n", encoding="utf-8")

    class InterruptedWriter:
        def __init__(self, descriptor: int) -> None:
            self.descriptor = descriptor
            self.closed = False

        def __enter__(self) -> InterruptedWriter:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

        def write(self, content: str) -> int:
            raise OSError("simulated write interruption")

        def close(self) -> None:
            if not self.closed:
                os.close(self.descriptor)
                self.closed = True

    def interrupted_fdopen(descriptor: int, *args: object, **kwargs: object) -> InterruptedWriter:
        return InterruptedWriter(descriptor)

    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(OSError, match="simulated write interruption"):
        repository.export_blind_review(output, seed=20260718)

    if has_existing_export:
        assert output.read_text(encoding="utf-8") == "complete prior export\n"
    else:
        assert not output.exists()
    assert [path for path in tmp_path.iterdir() if path != output] == []

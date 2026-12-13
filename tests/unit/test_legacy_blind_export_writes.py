from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, TextIO

import pytest

from runway.evaluation.datasets import DatasetRepository


@pytest.fixture
def repository(tmp_path: Path) -> DatasetRepository:
    root = tmp_path / "fixtures"
    root.mkdir()
    rows = [
        {
            "case_id": name,
            "split": "blind_creator_preference",
            "cluster_id": f"cluster-{name}",
            "left": "Synthetic café question?",
            "right": "Synthetic alternate",
            "preferred": "tie",
        }
        for name in ("second", "first")
    ]
    (root / "canonical-v1.json").write_text(
        json.dumps(
            {
                "dataset_version": "synthetic-v1",
                "baseline_id": "fixture",
                "case_labels": [],
                "blind_preferences": rows,
                "critical_regressions": [],
            }
        ),
        encoding="utf-8",
    )
    return DatasetRepository(root=root)


def expected_bytes(repository: DatasetRepository, seed: int) -> bytes:
    payload = {
        "dataset_version": "synthetic-v1",
        "seed": seed,
        "cases": repository.randomized_blind_preferences(seed=seed),
        "instructions": "Record first, second, or tie for each case_id.",
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").replace("\n", os.linesep).encode()


def test_overwrite_preserves_legacy_format_and_deterministic_order(
    repository: DatasetRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "nested" / "blind.json"
    staged: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def record(source: Path, destination: Path) -> None:
        staged.append((Path(source), Path(destination)))
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", record)
    assert repository.export_blind_review(output, seed=19) == output
    first = output.read_bytes()
    output.write_bytes(b"old corrupt output")
    repository.export_blind_review(output, seed=19)
    assert output.read_bytes() == first == expected_bytes(repository, 19)
    assert [item["case_id"] for item in json.loads(first)["cases"]] == ["second", "first"]
    assert len(staged) == 2
    assert all(p.parent == output.parent and p != output and dest == output for p, dest in staged)
    assert list(output.parent.iterdir()) == [output]


@pytest.mark.parametrize("existing", [False, True])
def test_failed_replace_preserves_final_path(
    repository: DatasetRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    parent = tmp_path / "export"
    output = parent / "blind.json"
    if existing:
        parent.mkdir()
        output.write_bytes(b"complete earlier export")

    def blocked_replace(source: Path, destination: Path) -> None:
        assert Path(source).parent == parent and Path(destination) == output
        assert Path(source).read_bytes() == expected_bytes(repository, 19)
        raise OSError("synthetic interruption at replace")

    monkeypatch.setattr(os, "replace", blocked_replace)
    with pytest.raises(OSError, match="synthetic interruption at replace"):
        repository.export_blind_review(output, seed=19)
    assert list(parent.iterdir()) == ([output] if existing else [])
    if existing:
        assert output.read_bytes() == b"complete earlier export"


class PartlyWritten:
    def __init__(self, handle: TextIO) -> None:
        self.handle = handle

    def __enter__(self) -> PartlyWritten:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.handle.close()

    def write(self, content: str) -> int:
        self.handle.write(content[:8])
        self.handle.flush()
        raise OSError("synthetic partial write")


@pytest.mark.parametrize("existing", [False, True])
def test_partial_write_is_never_exposed(
    repository: DatasetRepository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    parent = tmp_path / "export"
    output = parent / "blind.json"
    if existing:
        parent.mkdir()
        output.write_bytes(b"complete earlier export")
    picked: list[PartlyWritten] = []
    real_open, real_fdopen = Path.open, os.fdopen

    def interrupt(handle: TextIO) -> PartlyWritten:
        wrapped = PartlyWritten(handle)
        picked.append(wrapped)
        return wrapped

    def interrupt_path(path: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, *args, **kwargs)
        if path == output and (args[0] if args else kwargs.get("mode")) == "w":
            return interrupt(handle)
        return handle

    def interrupt_fd(*args: Any, **kwargs: Any) -> PartlyWritten:
        return interrupt(real_fdopen(*args, **kwargs))

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", interrupt_path)
        mp.setattr(os, "fdopen", interrupt_fd)
        with pytest.raises(OSError, match="synthetic partial write"):
            repository.export_blind_review(output, seed=19)

    assert len(picked) == 1 and picked[0].handle.closed
    assert list(parent.iterdir()) == ([output] if existing else [])
    if existing:
        assert output.read_bytes() == b"complete earlier export"

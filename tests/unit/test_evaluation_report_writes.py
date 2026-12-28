from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from runway.evaluation.experiments import ExperimentRunner
from runway.evaluation.neural_challengers import NeuralChallengerEvaluator
from runway.evaluation.reports import write_json, write_markdown


class InterruptedWriter:
    def __init__(self, descriptor: int) -> None:
        self.descriptor = descriptor
        self.closed = False

    def write(self, content: str) -> int:
        os.write(self.descriptor, content.encode("utf-8")[:8])
        raise OSError("simulated write interruption")

    def close(self) -> None:
        if not self.closed:
            os.close(self.descriptor)
            self.closed = True


def payload(index: int) -> dict[str, object]:
    return {
        "iteration": index,
        "note": "café",
        "options": {"zeta": False, "alpha": "x" * 4096},
        "generic": Path("synthetic.bin"),
    }


def challenger(path: Path, data: dict[str, object]) -> Path:
    return NeuralChallengerEvaluator.write_report(data, path)


def markdown(path: Path, data: dict[str, object]) -> Path:
    return write_markdown(path, "Synthetic evaluation", data)


ReportWriter = Callable[[Path, dict[str, object]], Path]
WRITERS: tuple[ReportWriter, ...] = (write_json, markdown, challenger)


def legacy_content(writer: ReportWriter, index: int) -> str:
    data = payload(index)
    if writer is not markdown:
        return json.dumps(data, indent=2, sort_keys=True, default=str) + "\n"
    fence = chr(96) * 3
    options = json.dumps(data["options"], indent=2, sort_keys=True, default=str)
    return (
        f"# Synthetic evaluation\n\n- **Iteration:** {index}\n\n- **Note:** café\n\n"
        f"## Options\n\n{fence}json\n{options}\n{fence}\n\n- **Generic:** synthetic.bin\n"
    )


@pytest.mark.parametrize("write", WRITERS)
@pytest.mark.parametrize("has_existing", [False, True])
def test_interrupted_report_write_preserves_old_bytes_and_removes_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: ReportWriter, has_existing: bool
) -> None:
    destination = tmp_path / "report"
    old = b"prior complete report\r\n"
    if has_existing:
        destination.write_bytes(old)
    writers: list[InterruptedWriter] = []

    def interrupted_fdopen(descriptor: int, *args: object, **kwargs: object) -> InterruptedWriter:
        handle = InterruptedWriter(descriptor)
        writers.append(handle)
        return handle

    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(OSError, match="simulated write interruption"):
        write(destination, payload(0))
    if has_existing:
        assert destination.read_bytes() == old
        assert list(tmp_path.iterdir()) == [destination]
    else:
        assert not list(tmp_path.iterdir())
    assert len(writers) == 1 and writers[0].closed


@pytest.mark.parametrize("write", WRITERS)
def test_success_never_opens_the_live_report_for_an_in_place_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: ReportWriter
) -> None:
    destination = tmp_path / "report"
    destination.write_bytes(b"prior complete report\n")
    reference = tmp_path / "legacy"
    reference.write_text(legacy_content(write, 4), encoding="utf-8")
    expected = reference.read_bytes()
    write_text = Path.write_text

    def fail_direct_write(path: Path, data: str, *args: object, **kwargs: object) -> int:
        if path == destination:
            with path.open("w", encoding="utf-8") as handle:
                handle.write(data[:8])
            raise OSError("in-place report interrupted")
        return write_text(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_direct_write)
    assert write(destination, payload(4)) == destination
    assert destination.read_bytes() == expected


@pytest.mark.parametrize("write", WRITERS)
def test_reports_match_legacy_bytes_and_make_missing_parents(
    tmp_path: Path, write: ReportWriter
) -> None:
    output = tmp_path / "missing" / "nested" / "report"
    reference = tmp_path / "legacy"
    reference.write_text(legacy_content(write, 7), encoding="utf-8")
    assert write(output, payload(7)) == output
    assert output.read_bytes() == reference.read_bytes()
    assert list(output.parent.iterdir()) == [output]
    if write is not markdown:
        parsed = json.loads(output.read_bytes())
        assert parsed["iteration"] == 7
        assert parsed["generic"] == "synthetic.bin"
        assert parsed["note"] == "café"


@pytest.mark.parametrize("write", WRITERS)
def test_concurrent_reader_observes_only_complete_report_generations(
    tmp_path: Path, write: ReportWriter
) -> None:
    destination = tmp_path / "report"
    reference = tmp_path / "legacy"
    iterations = 24
    expected = []
    for index in range(iterations):
        reference.write_text(legacy_content(write, index), encoding="utf-8")
        expected.append(reference.read_bytes())
    reference.unlink()

    first_read = threading.Event()
    new_generation_read = threading.Event()
    finished = threading.Event()
    snapshots: list[int] = []
    write(destination, payload(0))

    def reader() -> None:
        while not finished.is_set():
            try:
                data = destination.read_bytes()
            except PermissionError:
                if sys.platform != "win32":
                    raise
            else:
                assert data in expected, f"observed an incomplete {len(data)}-byte report"
                index = expected.index(data)
                snapshots.append(index)
                first_read.set()
                if index:
                    new_generation_read.set()
            time.sleep(0.001)

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(reader)
        try:
            assert first_read.wait(5), "reader did not start"
            write(destination, payload(1))
            assert new_generation_read.wait(5), "reader did not observe a replacement"
            for index in range(2, iterations):
                write(destination, payload(index))
        finally:
            finished.set()
            worker.result(timeout=5)

    assert len(snapshots) >= 2
    assert destination.read_bytes() == expected[-1]
    assert list(tmp_path.iterdir()) == [destination]


def test_failed_holdout_marker_write_still_blocks_a_second_scoring_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = object.__new__(ExperimentRunner)
    runner.artifact_root = tmp_path
    monkeypatch.setattr(
        runner, "datasets", SimpleNamespace(labels=lambda *args, **kwargs: []), raising=False
    )
    calls = []

    def score(*args, **kwargs):
        calls.append("scored")
        return {"synthetic": True}

    monkeypatch.setattr(runner, "_score_artifact", score)
    marker = tmp_path / "HOLDOUT_EVALUATED.json"
    real_write = Path.write_text

    def interrupted_marker(path: Path, data: str, *args: object, **kwargs: object) -> int:
        if path == marker:
            with path.open("w", encoding="utf-8") as handle:
                handle.write("{")
            raise OSError("synthetic marker write failed")
        return real_write(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", interrupted_marker)
    fixture = {"splits": ["locked_holdout"], "dataset_version": "synthetic"}
    with pytest.raises(OSError, match="synthetic marker write failed"):
        runner.evaluate_holdout(fixture, winning_weights={})
    assert marker.read_bytes() == b"{"
    with pytest.raises(RuntimeError, match="already been evaluated"):
        runner.evaluate_holdout(fixture, winning_weights={})
    assert calls == ["scored"]

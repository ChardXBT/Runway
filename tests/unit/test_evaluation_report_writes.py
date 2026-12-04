from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from runway.evaluation.neural_challengers import NeuralChallengerEvaluator
from runway.evaluation.reports import write_json, write_markdown


class InterruptedWriter:
    """``os.fdopen`` stand-in that stores a partial file and then fails."""

    def __init__(self, descriptor: int) -> None:
        self.descriptor = descriptor
        self.closed = False

    def __enter__(self) -> InterruptedWriter:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def write(self, content: str) -> int:
        os.write(self.descriptor, content.encode("utf-8")[:8])
        raise OSError("simulated write interruption")

    def flush(self) -> None:
        return None

    def fileno(self) -> int:
        return self.descriptor

    def close(self) -> None:
        if not self.closed:
            os.close(self.descriptor)
            self.closed = True


def _write_state_json(destination: Path) -> None:
    write_json(
        destination,
        {"state": "complete", "nested": {"values": [1, 2, 3]}, "note": "café"},
    )


def _write_state_markdown(destination: Path) -> None:
    write_markdown(
        destination,
        "Evaluation Report",
        {"state": "complete", "count": 3},
    )


def _write_challenger_report(destination: Path) -> None:
    NeuralChallengerEvaluator.write_report(
        {"evaluation_version": "runway-test-v1", "case_count": 3},
        destination,
    )


ReportWriter = Callable[[Path], None]


@pytest.mark.parametrize(
    "write",
    [_write_state_json, _write_state_markdown, _write_challenger_report],
    ids=["write_json", "write_markdown", "write_report"],
)
@pytest.mark.parametrize("has_existing", [False, True])
def test_interrupted_report_write_preserves_destination_and_cleans_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write: ReportWriter,
    has_existing: bool,
) -> None:
    destination = tmp_path / "report.json"
    if has_existing:
        destination.write_text("prior complete content\n", encoding="utf-8")

    writers: list[InterruptedWriter] = []

    def interrupted_fdopen(descriptor: int, *args: object, **kwargs: object) -> InterruptedWriter:
        writer = InterruptedWriter(descriptor)
        writers.append(writer)
        return writer

    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(OSError, match="simulated write interruption"):
        write(destination)

    if has_existing:
        assert destination.read_text(encoding="utf-8") == "prior complete content\n"
    else:
        assert not destination.exists()
    assert writers and writers[0].closed
    leftovers = [path for path in tmp_path.iterdir() if path != destination]
    assert leftovers == []


def test_write_json_round_trips_byte_compatible_format(tmp_path: Path) -> None:
    payload = {
        "zeta": [3, 1, 2],
        "alpha": {"nested": "café", "flag": True, "missing": None},
        "count": 7,
    }
    destination = write_json(tmp_path / "state.json", payload)

    expected = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    assert destination.read_text(encoding="utf-8") == expected
    assert json.loads(destination.read_text(encoding="utf-8")) == payload


def test_write_report_round_trips_byte_compatible_format(tmp_path: Path) -> None:
    report = {
        "evaluation_version": "runway-test-v1",
        "challenger": {"key": "qwen3-embedding-0.6b"},
        "rows": [{"metric": "mrr", "value": 0.5}],
    }
    destination = NeuralChallengerEvaluator.write_report(report, tmp_path / "report.json")

    expected = json.dumps(report, indent=2, sort_keys=True, default=str) + "\n"
    assert destination.read_text(encoding="utf-8") == expected
    assert json.loads(destination.read_text(encoding="utf-8")) == report


def test_write_json_creates_missing_parent_directories(tmp_path: Path) -> None:
    destination = write_json(tmp_path / "missing" / "nested" / "state.json", {"ok": True})

    assert json.loads(destination.read_text(encoding="utf-8")) == {"ok": True}
    leftovers = [
        path for path in destination.parent.iterdir() if path != destination and path.is_file()
    ]
    assert leftovers == []


@pytest.mark.parametrize("writer_kind", ["write_json", "write_markdown", "write_report"])
def test_concurrent_readers_never_observe_partial_report(
    tmp_path: Path,
    writer_kind: str,
) -> None:
    destination = tmp_path / "state.json"
    iterations = 300
    observed_iterations: list[int] = []
    observed_reads = 0
    decode_errors: list[json.JSONDecodeError] = []
    malformed_reads: list[str] = []
    writer_finished = threading.Event()

    def payload(index: int) -> dict[str, object]:
        return {"iteration": index, "padding": "x" * 4096}

    def write(index: int) -> None:
        if writer_kind == "write_json":
            write_json(destination, payload(index))
        elif writer_kind == "write_markdown":
            write_markdown(destination, "Report", payload(index))
        else:
            NeuralChallengerEvaluator.write_report(payload(index), destination)

    expected_markdown: set[str] | None = None
    if writer_kind == "write_markdown":
        expected_dir = tmp_path / "expected"
        expected_dir.mkdir()
        for index in range(iterations):
            write_markdown(expected_dir / f"{index}.md", "Report", payload(index))
        expected_markdown = {path.read_text(encoding="utf-8") for path in expected_dir.iterdir()}

    def writer() -> None:
        for index in range(iterations):
            write(index)
        writer_finished.set()

    def reader() -> None:
        nonlocal observed_reads
        while True:
            try:
                text = destination.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = None
            if text is not None:
                observed_reads += 1
                if expected_markdown is not None:
                    if text not in expected_markdown:
                        malformed_reads.append(text[:80])
                else:
                    try:
                        loaded = json.loads(text)
                    except json.JSONDecodeError as exc:
                        decode_errors.append(exc)
                    else:
                        observed_iterations.append(int(loaded["iteration"]))
            if writer_finished.is_set():
                break

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer_future = pool.submit(writer)
        reader_future = pool.submit(reader)
        writer_future.result()
        writer_finished.set()
        reader_future.result()

    assert decode_errors == []
    assert malformed_reads == []
    assert observed_reads > 0
    if expected_markdown is None:
        assert observed_iterations
        assert all(0 <= index < iterations for index in observed_iterations)
    assert not [path for path in tmp_path.iterdir() if path != destination and path.is_file()]

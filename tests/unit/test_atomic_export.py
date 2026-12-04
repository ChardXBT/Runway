from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from runway.intelligence import atomic_export
from runway.intelligence.atomic_export import write_text_atomically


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
        raise OSError("simulated write interruption")

    def close(self) -> None:
        if not self.closed:
            os.close(self.descriptor)
            self.closed = True


@pytest.mark.parametrize("has_existing_export", [False, True])
def test_export_write_interruption_preserves_final_path_and_cleans_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_existing_export: bool,
) -> None:
    output = tmp_path / "review.json"
    if has_existing_export:
        output.write_text("complete prior export\n", encoding="utf-8")

    writers: list[InterruptedWriter] = []

    def interrupted_fdopen(descriptor: int, *args: object, **kwargs: object) -> InterruptedWriter:
        writer = InterruptedWriter(descriptor)
        writers.append(writer)
        return writer

    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(OSError, match="simulated write interruption"):
        write_text_atomically(output, '{"partial":', temporary_prefix="reviewer-export-")

    if has_existing_export:
        assert output.read_text(encoding="utf-8") == "complete prior export\n"
    else:
        assert not output.exists()
    assert writers[0].closed
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_fdopen_failure_closes_descriptor_and_cleans_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    closed_descriptors: list[int] = []
    real_close = os.close

    def recording_close(descriptor: int) -> None:
        closed_descriptors.append(descriptor)
        real_close(descriptor)

    def interrupted_fdopen(descriptor: int, *args: object, **kwargs: object) -> object:
        raise OSError("simulated fdopen interruption")

    monkeypatch.setattr(os, "close", recording_close)
    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    with pytest.raises(OSError, match="simulated fdopen interruption"):
        write_text_atomically(output, '{"complete": true}\n', temporary_prefix="reviewer-export-")

    assert not output.exists()
    assert len(closed_descriptors) == 1
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_replaces_corrupt_unicode_output_with_empty_content(tmp_path: Path) -> None:
    output = tmp_path / "missing" / "nested" / "review-ü.json"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"\xff\xfe corrupt partial export")

    write_text_atomically(output, "", temporary_prefix="reviewer-export-")

    assert output.read_bytes() == b""
    temporary_leftovers = [path for path in output.parent.iterdir() if path != output]
    assert temporary_leftovers == []


def test_export_creates_missing_parent_for_new_output(tmp_path: Path) -> None:
    output = tmp_path / "missing" / "nested" / "review.json"

    write_text_atomically(output, '{"complete": true}\n', temporary_prefix="reviewer-export-")

    assert output.read_text(encoding="utf-8") == '{"complete": true}\n'
    temporary_leftovers = [path for path in output.parent.iterdir() if path != output]
    assert temporary_leftovers == []


def test_export_replace_failure_allows_complete_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_bytes(b"\x00 corrupt partial export")
    real_replace = os.replace
    failures = 0

    def fail_once_replace(source: object, destination: object) -> None:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise TimeoutError("simulated replace timeout")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_once_replace)
    with pytest.raises(TimeoutError, match="simulated replace timeout"):
        write_text_atomically(output, '{"attempt": 1}\n', temporary_prefix="reviewer-export-")

    write_text_atomically(
        output, '{"attempt": 2, "unicode": "ü"}\n', temporary_prefix="reviewer-export-"
    )

    assert output.read_text(encoding="utf-8") == '{"attempt": 2, "unicode": "ü"}\n'
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_flushes_and_fsyncs_complete_content_before_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    content = '{"small": true}\n'
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def checked_fsync(descriptor: int) -> None:
        temporary_files = list(tmp_path.iterdir())
        assert len(temporary_files) == 1
        assert temporary_files[0].read_text(encoding="utf-8") == content
        events.append("fsync")
        real_fsync(descriptor)

    def checked_replace(source: object, destination: object) -> None:
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", checked_fsync)
    monkeypatch.setattr(os, "replace", checked_replace)

    write_text_atomically(output, content, temporary_prefix="reviewer-export-")

    assert events == ["fsync", "replace"]
    assert output.read_text(encoding="utf-8") == content


def test_export_replace_permission_error_retries_with_capped_backoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_text("complete prior export\n", encoding="utf-8")
    attempts = 0
    sleeps: list[float] = []
    real_replace = os.replace

    def locked_then_available_replace(source: object, destination: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 6:
            raise PermissionError("simulated Windows destination lock")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", locked_then_available_replace)
    monkeypatch.setattr(atomic_export.time, "sleep", sleeps.append)

    write_text_atomically(output, '{"complete": true}\n', temporary_prefix="reviewer-export-")

    assert attempts == 7
    assert sleeps == [0.01, 0.02, 0.04, 0.08, 0.16, 0.25]
    assert output.read_text(encoding="utf-8") == '{"complete": true}\n'
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_replace_permission_error_retries_then_raises_and_cleans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_text("complete prior export\n", encoding="utf-8")
    attempts = 0
    sleeps: list[float] = []

    def locked_replace(source: object, destination: object) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError("simulated persistent Windows destination lock")

    monkeypatch.setattr(os, "replace", locked_replace)
    monkeypatch.setattr(atomic_export.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError, match="persistent Windows destination lock"):
        write_text_atomically(output, '{"complete": true}\n', temporary_prefix="reviewer-export-")

    assert attempts == 8
    assert sleeps == [0.01, 0.02, 0.04, 0.08, 0.16, 0.25, 0.25]
    assert output.read_text(encoding="utf-8") == "complete prior export\n"
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_huge_unicode_content_is_complete(tmp_path: Path) -> None:
    output = tmp_path / "review.json"
    content = '{"rows": "' + ("ü0" * 350000) + '"}\n'

    write_text_atomically(output, content, temporary_prefix="reviewer-export-")

    assert output.read_text(encoding="utf-8") == content
    assert len(output.read_bytes()) > 1024 * 1024
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_concurrent_readers_never_see_partial_output(tmp_path: Path) -> None:
    output = tmp_path / "review.json"
    contents = [
        json.dumps({"version": index, "padding": "ü" * 8192}, indent=2) for index in range(16)
    ]
    write_text_atomically(output, contents[0], temporary_prefix="reviewer-export-")
    valid_contents = set(contents)
    stop_reading = threading.Event()
    read_errors: list[str] = []

    def read_loop() -> None:
        while not stop_reading.is_set():
            try:
                value = output.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                read_errors.append(f"read failed with {type(exc).__name__}")
                continue
            try:
                json.loads(value)
            except json.JSONDecodeError as exc:
                read_errors.append(f"invalid JSON: {exc.msg}")
                continue
            if value not in valid_contents:
                read_errors.append("reader saw mixed write contents")
            time.sleep(0)

    write_errors: list[Exception] = []

    def write_loop() -> None:
        try:
            for content in contents[1:]:
                write_text_atomically(output, content, temporary_prefix="reviewer-export-")
        except Exception as exc:
            write_errors.append(exc)

    readers = [threading.Thread(target=read_loop) for _ in range(3)]
    writer = threading.Thread(target=write_loop)
    for reader in readers:
        reader.start()
    writer.start()
    try:
        writer.join()
    finally:
        stop_reading.set()
        for reader in readers:
            reader.join()

    assert write_errors == []
    assert read_errors == []
    assert output.read_text(encoding="utf-8") == contents[-1]
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_concurrent_exports_never_leave_partial_or_temporary_output(tmp_path: Path) -> None:
    output = tmp_path / "review.json"
    contents = [f'{{"writer": {index}, "padding": "{"ü" * 2048}"}}\n' for index in range(12)]

    with ThreadPoolExecutor(max_workers=6) as executor:
        list(
            executor.map(
                lambda content: write_text_atomically(
                    output,
                    content,
                    temporary_prefix="reviewer-export-",
                ),
                contents,
            )
        )

    assert output.read_text(encoding="utf-8") in contents
    assert json.loads(output.read_text(encoding="utf-8"))["writer"] in range(12)
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []

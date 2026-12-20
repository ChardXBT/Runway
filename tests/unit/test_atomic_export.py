from __future__ import annotations

import json
import os
import sys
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


def test_export_fsyncs_file_before_replace_and_directory_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def recording_fsync(descriptor: int) -> None:
        events.append("fsync")
        real_fsync(descriptor)

    def recording_replace(source: object, destination: object) -> None:
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_replace)
    write_text_atomically(
        output,
        '{"complete": true}\n',
        temporary_prefix="reviewer-export-",
        sync_directory=True,
    )

    replace_index = events.index("replace")
    assert "fsync" in events[:replace_index]
    if sys.platform != "win32":
        assert "fsync" in events[replace_index + 1 :]
    assert output.read_text(encoding="utf-8") == '{"complete": true}\n'


def test_existing_exports_do_not_depend_on_directory_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_directory_sync(path: Path) -> None:
        raise OSError("filesystem does not support directory sync")

    monkeypatch.setattr(atomic_export, "_fsync_directory", fail_directory_sync)
    output = tmp_path / "review.json"
    write_text_atomically(output, "complete export", temporary_prefix="reviewer-export-")
    assert output.read_text(encoding="utf-8") == "complete export"


def test_export_fsync_failure_preserves_final_path_and_cleans_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_text("complete prior export\n", encoding="utf-8")

    def interrupted_fsync(descriptor: int) -> None:
        raise OSError("simulated fsync interruption")

    monkeypatch.setattr(os, "fsync", interrupted_fsync)
    with pytest.raises(OSError, match="simulated fsync interruption"):
        write_text_atomically(output, '{"partial":', temporary_prefix="reviewer-export-")

    assert output.read_text(encoding="utf-8") == "complete prior export\n"
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_temp_cleanup_failure_keeps_the_original_write_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_text("previous complete export\n", encoding="utf-8")
    primary = OSError("simulated write failure")
    real_unlink = Path.unlink

    def fail_fsync(descriptor: int) -> None:
        raise primary

    def fail_temp_unlink(path: Path, missing_ok: bool = False) -> None:
        if path.parent == tmp_path and path.name.startswith("reviewer-export-"):
            raise PermissionError("simulated cleanup lock")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_temp_unlink)
        with pytest.raises(OSError) as caught:
            write_text_atomically(output, "new export\n", temporary_prefix="reviewer-export-")

    assert caught.value is primary
    assert caught.value.__notes__ == ["Could not remove the temporary export file."]
    assert output.read_text(encoding="utf-8") == "previous complete export\n"
    for leftover in tmp_path.glob("reviewer-export-*.tmp"):
        leftover.unlink()


def test_directory_sync_failure_reports_file_was_already_replaced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "review.json"
    output.write_text("previous complete export\n", encoding="utf-8")

    def fail_directory_sync(path: Path) -> None:
        raise OSError("simulated directory sync failure")

    monkeypatch.setattr(atomic_export, "_fsync_directory", fail_directory_sync)
    with pytest.raises(OSError, match="simulated directory sync failure") as caught:
        write_text_atomically(
            output,
            "new complete export\n",
            temporary_prefix="reviewer-export-",
            sync_directory=True,
        )

    assert caught.value.__notes__ == [
        "The export was replaced; directory durability could not be confirmed."
    ]
    assert output.read_text(encoding="utf-8") == "new complete export\n"
    assert list(tmp_path.iterdir()) == [output]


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


def test_export_windows_replace_permission_error_retries_until_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    output = tmp_path / "review.json"
    real_replace = os.replace
    attempts = 0
    sleep_delays: list[float] = []

    def locked_twice_replace(source: object, destination: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError("simulated reader lock")
        real_replace(source, destination)

    def recording_sleep(seconds: float) -> None:
        sleep_delays.append(seconds)

    monkeypatch.setattr(os, "replace", locked_twice_replace)
    monkeypatch.setattr(time, "sleep", recording_sleep)
    write_text_atomically(output, '{"complete": true}\n', temporary_prefix="reviewer-export-")

    assert attempts == 3
    assert len(sleep_delays) == 2
    assert 0 < sleep_delays[0] < sleep_delays[1]
    assert output.read_text(encoding="utf-8") == '{"complete": true}\n'
    temporary_leftovers = [path for path in tmp_path.iterdir() if path != output and path.is_file()]
    assert temporary_leftovers == []


def test_export_windows_replace_permission_error_is_raised_after_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    output = tmp_path / "review.json"
    output.write_text("complete prior export\n", encoding="utf-8")
    attempts = 0
    sleep_delays: list[float] = []

    def locked_replace(source: object, destination: object) -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError("simulated persistent reader lock")

    def recording_sleep(seconds: float) -> None:
        sleep_delays.append(seconds)

    monkeypatch.setattr(os, "replace", locked_replace)
    monkeypatch.setattr(time, "sleep", recording_sleep)
    with pytest.raises(PermissionError, match="simulated persistent reader lock"):
        write_text_atomically(output, '{"partial":', temporary_prefix="reviewer-export-")

    assert attempts == 5
    assert len(sleep_delays) == 4
    assert sleep_delays[0] < sleep_delays[-1]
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


def test_concurrent_reader_never_sees_partial_export(tmp_path: Path) -> None:
    output = tmp_path / "review.json"
    padding = "ü0" * 65536
    contents = [
        json.dumps(
            {"writer": index, "padding": padding},
            ensure_ascii=False,
            sort_keys=True,
        )
        + "\n"
        for index in range(16)
    ]
    output.write_text(contents[0], encoding="utf-8")
    errors: list[str] = []
    start = threading.Barrier(2)
    writer_done = threading.Event()

    def reader() -> None:
        start.wait()
        while not writer_done.is_set():
            try:
                content = output.read_text(encoding="utf-8")
            except PermissionError:
                continue
            if content not in contents:
                errors.append(f"reader saw unknown content of {len(content)} characters")
                return

    def writer() -> None:
        start.wait()
        try:
            for content in contents[1:]:
                write_text_atomically(
                    output,
                    content,
                    temporary_prefix="reviewer-export-",
                )
        except Exception as exc:
            errors.append(f"writer failed: {exc!r}")
        finally:
            writer_done.set()

    reader_thread = threading.Thread(target=reader)
    writer_thread = threading.Thread(target=writer)
    reader_thread.start()
    writer_thread.start()
    writer_thread.join()
    reader_thread.join()

    assert errors == []
    assert output.read_text(encoding="utf-8") == contents[-1]
    assert json.loads(output.read_text(encoding="utf-8"))["writer"] == 15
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

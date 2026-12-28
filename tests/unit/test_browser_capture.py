from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

import pytest
from playwright.sync_api import Page

from runway.capture import browser as browser_module
from runway.capture.browser import BrowserCaptureService
from runway.capture.service import CaptureService
from runway.config import Settings


class DiagnosticPage:
    def __init__(self) -> None:
        self.html = "<html><body>diagnostic café</body></html>"
        self.screenshots: list[tuple[str, bool]] = []

    def screenshot(self, *, path: str, full_page: bool) -> None:
        self.screenshots.append((path, full_page))
        Path(path).write_bytes(b"fake png")

    def content(self) -> str:
        return self.html


class FixedDatetime:
    @staticmethod
    def now(_timezone: object) -> datetime:
        return datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class PartialThenFailWriter:
    def __init__(self, handle: TextIO) -> None:
        self.handle = handle

    def close(self) -> None:
        self.handle.close()

    def write(self, content: str) -> int:
        self.handle.write(content[:8])
        raise OSError("simulated diagnostic write interruption")


def test_surface_growth_ignores_layout_height_jitter() -> None:
    previous = (200, 131_429, "UgkxTail")

    assert not BrowserCaptureService._surface_advanced(
        previous,
        (200, 131_612, "UgkxTail"),
    )
    assert BrowserCaptureService._surface_advanced(
        previous,
        (210, 137_200, "UgkxNewTail"),
    )
    assert BrowserCaptureService._surface_advanced(
        previous,
        (200, 131_429, "UgkxVirtualizedTail"),
    )
    assert BrowserCaptureService._surface_advanced(None, previous)


def test_save_diagnostics_uses_atomic_replace_and_preserves_formats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    snapshots = settings.resolved_data_dir / "snapshots"
    snapshots.mkdir(parents=True)
    service = BrowserCaptureService(cast(CaptureService, None), settings)
    page = DiagnosticPage()
    replacements: list[str] = []
    real_replace = os.replace

    def record_replace(source: object, destination: object) -> None:
        replacements.append(Path(str(destination)).suffix)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", record_replace)
    monkeypatch.setattr(browser_module, "datetime", FixedDatetime)
    details: dict[str, object] = {
        "z-last": {"unicode": "café"},
        "a-first": [{"code": "card_parse_count", "message": "one parsed post expected"}],
    }

    service._save_diagnostics(cast(Page, page), 7, 3, details, True)

    base = snapshots / "capture-7-3-20260102T030405Z"
    expected_json = json.dumps(details, indent=2, default=str)
    assert replacements == [".json", ".html"]
    assert base.with_suffix(".json").read_bytes() == expected_json.encode("utf-8")
    assert base.with_suffix(".html").read_bytes() == page.html.encode("utf-8")
    assert base.with_suffix(".png").read_bytes() == b"fake png"
    assert page.screenshots == [(str(base.with_suffix(".png")), False)]
    assert list(snapshots.glob("*.tmp")) == []


@pytest.mark.parametrize(("failure_call", "failed_suffix"), [(1, ".json"), (2, ".html")])
def test_save_diagnostics_interrupted_write_preserves_existing_file_and_cleans_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_call: int,
    failed_suffix: str,
) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    snapshots = settings.resolved_data_dir / "snapshots"
    snapshots.mkdir(parents=True)
    base = snapshots / "capture-7-3-20260102T030405Z"
    old_json = '{"old": true}\n'
    old_html = "<html>old complete diagnostic</html>"
    base.with_suffix(".json").write_text(old_json, encoding="utf-8")
    base.with_suffix(".html").write_text(old_html, encoding="utf-8")
    service = BrowserCaptureService(cast(CaptureService, None), settings)
    page = DiagnosticPage()
    fdopen_calls = 0
    real_fdopen = os.fdopen

    def interrupted_fdopen(descriptor: int, *args: Any, **kwargs: Any) -> Any:
        nonlocal fdopen_calls
        fdopen_calls += 1
        handle = real_fdopen(descriptor, *args, **kwargs)
        if fdopen_calls == failure_call:
            return PartialThenFailWriter(handle)
        return handle

    monkeypatch.setattr(os, "fdopen", interrupted_fdopen)
    monkeypatch.setattr(browser_module, "datetime", FixedDatetime)
    details = {"diagnostics": [{"code": "card_parse_count", "message": "new complete write"}]}

    with pytest.raises(OSError, match="simulated diagnostic write interruption"):
        service._save_diagnostics(cast(Page, page), 7, 3, details, True)

    if failed_suffix == ".json":
        assert base.with_suffix(".json").read_text(encoding="utf-8") == old_json
    else:
        expected_json = json.dumps(details, indent=2, default=str)
        assert base.with_suffix(".json").read_bytes() == expected_json.encode("utf-8")
    assert base.with_suffix(failed_suffix).read_text(encoding="utf-8") == (
        old_json if failed_suffix == ".json" else old_html
    )
    assert base.with_suffix(".html").read_text(encoding="utf-8") == old_html
    assert list(snapshots.glob("*.tmp")) == []


def test_capture_error_is_preserved_when_saving_diagnostics_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    service = BrowserCaptureService(cast(CaptureService, None), settings)
    closed = False

    class FailingPage:
        url = "https://www.youtube.com/@example/posts"

        def goto(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("navigation failed")

    class FakeContext:
        pages = [FailingPage()]

        def close(self) -> None:
            nonlocal closed
            closed = True

    class FakePlaywrightManager:
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        @property
        def chromium(self) -> Any:
            return self

        def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
            return FakeContext()

    def fail_diagnostics(*args: Any, **kwargs: Any) -> None:
        raise OSError("diagnostic write failed")

    monkeypatch.setattr(browser_module, "sync_playwright", FakePlaywrightManager)
    monkeypatch.setattr(service, "_save_diagnostics", fail_diagnostics)

    with pytest.raises(RuntimeError, match="navigation failed") as excinfo:
        service.run(channel_url="https://www.youtube.com/@example/posts")

    assert closed
    assert "capture diagnostics could not be saved" in getattr(excinfo.value, "__notes__", [])

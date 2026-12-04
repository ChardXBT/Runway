import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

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

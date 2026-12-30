from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from runway.config import Settings
from runway.publishing import youtube as youtube_module
from runway.publishing.base import PreparedPost
from runway.publishing.youtube import BrowserScheduleReceipt, PlaywrightYouTubeAdapter


def _settings(tmp_path: Path, chrome: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        publisher_chrome_path=chrome,
        publisher_browser_channel="chrome",
    )


def test_publisher_login_opens_normal_chrome_with_isolated_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chrome = tmp_path / "chrome.exe"
    chrome.write_bytes(b"fixture")
    adapter = PlaywrightYouTubeAdapter(_settings(tmp_path, chrome))
    calls: list[list[str]] = []

    monkeypatch.setattr(
        youtube_module.subprocess,
        "Popen",
        lambda command: calls.append(command),
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: "")

    adapter.login_interactive()

    assert len(calls) == 1
    command = calls[0]
    assert command[0] == str(chrome.resolve())
    assert f"--user-data-dir={adapter.settings.publisher_profile_dir}" in command
    assert "--remote-debugging-port" not in " ".join(command)
    assert command[-1] == adapter.settings.publisher_channel_url


def test_guarded_publisher_reopens_the_profile_with_installed_chrome(
    tmp_path: Path,
) -> None:
    chrome = tmp_path / "chrome.exe"
    chrome.write_bytes(b"fixture")
    adapter = PlaywrightYouTubeAdapter(_settings(tmp_path, chrome))
    captured: dict[str, Any] = {}

    class Chromium:
        def launch_persistent_context(self, **kwargs: Any) -> object:
            captured.update(kwargs)
            return object()

    class Playwright:
        chromium = Chromium()

    adapter._launch_publisher_context(Playwright())

    assert captured["channel"] == "chrome"
    assert captured["user_data_dir"] == str(adapter.settings.publisher_profile_dir)
    assert captured["headless"] is False


def test_publisher_selects_the_only_visible_control_from_responsive_duplicates() -> None:
    class Item:
        def __init__(self, visible: bool) -> None:
            self.visible = visible

        def is_visible(self) -> bool:
            return self.visible

    class Locator:
        def __init__(self, items: list[Item]) -> None:
            self.items = items

        def count(self) -> int:
            return len(self.items)

        def nth(self, index: int) -> Item:
            return self.items[index]

    hidden = Item(False)
    visible = Item(True)

    selected = PlaywrightYouTubeAdapter._one_visible(
        Locator([hidden, visible]),
        "schedule action menu",
    )

    assert selected is visible


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "https://www.youtube.com/@creator/videos",
            "https://www.youtube.com/@creator/posts",
        ),
        (
            "@creator",
            "https://www.youtube.com/@creator/posts",
        ),
        (
            "UCxxxxxxxxxxxxxxxxxxxxxx",
            "https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx/posts",
        ),
    ],
)
def test_connector_channel_url_is_restricted_to_youtube(
    value: str,
    expected: str,
) -> None:
    assert PlaywrightYouTubeAdapter._normalize_connector_channel_url(value) == expected


def test_connector_channel_url_rejects_external_hosts() -> None:
    with pytest.raises(ValueError, match="youtube.com"):
        PlaywrightYouTubeAdapter._normalize_connector_channel_url("https://example.com/@creator")


class _FixtureControl:
    def __init__(self, count: int = 1) -> None:
        self._count = count

    def count(self) -> int:
        return self._count

    def nth(self, _index: int) -> _FixtureControl:
        return self

    @property
    def first(self) -> _FixtureControl:
        return self

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def wait_for(self, **_kwargs: Any) -> None:
        return None

    def click(self) -> None:
        return None

    def fill(self, _value: str) -> None:
        return None

    def set_input_files(self, _path: str) -> None:
        return None

    def locator(self, _selector: str) -> _FixtureControl:
        return _FixtureControl()

    def get_by_role(self, *_args: Any, **_kwargs: Any) -> _FixtureControl:
        return _FixtureControl()

    def get_by_text(self, *_args: Any, **_kwargs: Any) -> _FixtureControl:
        return _FixtureControl()

    def inner_text(self, **_kwargs: Any) -> str:
        return "ordinary fixture page"


class _FixturePage:
    url = "https://www.youtube.com/@creator/posts"

    def __init__(self) -> None:
        self.composer = _FixtureControl()

    def title(self) -> str:
        return "YouTube"

    def goto(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def wait_for_timeout(self, _milliseconds: int) -> None:
        return None

    def screenshot(self, **_kwargs: Any) -> None:
        return None

    def locator(self, selector: str) -> _FixtureControl:
        if selector == "ytd-date-time-picker-renderer:visible":
            return _FixtureControl()
        return self.composer

    def get_by_role(self, *_args: Any, **_kwargs: Any) -> _FixtureControl:
        return _FixtureControl()

    def get_by_text(self, *_args: Any, **_kwargs: Any) -> _FixtureControl:
        return _FixtureControl()


class _CloseFailingContext:
    def __init__(self, page: _FixturePage) -> None:
        self.pages = [page]

    def new_page(self) -> _FixturePage:
        return self.pages[0]

    def close(self) -> None:
        raise RuntimeError("fixture browser cleanup failed")


class _PlaywrightContext:
    def __enter__(self) -> object:
        return object()

    def __exit__(self, *_args: Any) -> bool:
        return False


def _schedule_fixture_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    verify,
) -> PlaywrightYouTubeAdapter:
    chrome = tmp_path / "chrome.exe"
    chrome.write_bytes(b"fixture")
    adapter = PlaywrightYouTubeAdapter(_settings(tmp_path, chrome))
    page = _FixturePage()
    context = _CloseFailingContext(page)
    monkeypatch.setattr(adapter, "_launch_publisher_context", lambda _playwright: context)
    monkeypatch.setattr(adapter, "_stop_on_challenge", lambda _page: None)
    monkeypatch.setattr(
        adapter,
        "_session_contract_valid",
        lambda _page, open_composer=True: True,
    )
    monkeypatch.setattr(adapter, "_fill_inline_schedule_picker", lambda _picker, _post: None)
    monkeypatch.setattr(adapter, "_verify_on_page", verify)
    import playwright.sync_api as playwright_sync_api

    monkeypatch.setattr(playwright_sync_api, "sync_playwright", lambda: _PlaywrightContext())
    return adapter


def _fixture_post(tmp_path: Path) -> PreparedPost:
    return PreparedPost(
        proposal_id=1,
        planned_publish_at="2030-01-01T12:00:00+00:00",
        caption="fixture caption",
        local_image_path=str(tmp_path / "image.png"),
    )


def test_schedule_cleanup_failure_keeps_a_verified_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup error after verification must not discard the verified receipt."""

    def verify(_page: Any, _post: PreparedPost, screenshots: list[str]) -> BrowserScheduleReceipt:
        return BrowserScheduleReceipt(
            submitted=True,
            verified=True,
            external_id="Ugcleanup-fixture",
            screenshot_paths=list(screenshots),
            detail="Fixture post was verified before cleanup failed.",
        )

    adapter = _schedule_fixture_adapter(tmp_path, monkeypatch, verify=verify)
    receipt = adapter._schedule_sync(_fixture_post(tmp_path))

    assert receipt.submitted is True
    assert receipt.verified is True
    assert receipt.external_id == "Ugcleanup-fixture"
    assert "cleanup failed" in receipt.detail


def test_schedule_cleanup_failure_after_unverified_submit_stays_submitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cleanup error after an inconclusive submit must not look like a pre-send failure."""

    def verify(_page: Any, _post: PreparedPost, screenshots: list[str]) -> BrowserScheduleReceipt:
        raise RuntimeError("fixture verification failed")

    adapter = _schedule_fixture_adapter(tmp_path, monkeypatch, verify=verify)
    receipt = adapter._schedule_sync(_fixture_post(tmp_path))

    assert receipt.submitted is True
    assert receipt.verified is False
    assert "inconclusive" in receipt.detail
    assert "cleanup failed" in receipt.detail

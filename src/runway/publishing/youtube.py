from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast
from urllib.parse import urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import Float, delete, desc, func, or_, select, update
from sqlalchemy import cast as sqla_cast
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from runway.config import Settings
from runway.db.base import Database
from runway.db.identifiers import validate_database_id
from runway.db.models import (
    AuditEvent,
    CandidateImage,
    CaptionFeedback,
    MediaAsset,
    Proposal,
    ProposalEvent,
    PublishAttempt,
    PublisherBrowserLease,
)
from runway.db.repositories import audit, get_channel, publish_attempt_may_be_unsettled
from runway.domain.enums import ProposalStatus, PublishAttemptStatus
from runway.domain.state_machine import (
    ATTEMPT_ACTIVE_STATUSES,
    ATTEMPT_COMPLETED_STATUSES,
    ATTEMPT_PRE_SUBMISSION_STATUSES,
    ATTEMPT_REACHED_SUBMISSION_STATUSES,
    attempt_blocks_new_work,
    attempt_status_of,
    require_attempt_transition,
    require_transition,
    transition_attempt,
)
from runway.proposals.schedule_slots import (
    RESERVING_PROPOSAL_STATUSES,
    release_lineup_slot_claim,
    replace_lineup_slot_claims,
    synchronize_lineup_slot_claims,
)
from runway.publishing.base import (
    AssistedPost,
    AssistedPreparation,
    PreparedPost,
    PublisherSessionStatus,
    PublishPreparation,
    PublishResult,
    VerificationResult,
)


def normalize_connector_channel_url(value: str) -> str:
    candidate = value.strip()
    if not candidate:
        raise ValueError("channel URL is required")
    if candidate.startswith("@"):
        candidate = f"https://www.youtube.com/{candidate}"
    elif candidate.startswith("UC") and "/" not in candidate:
        candidate = f"https://www.youtube.com/channel/{candidate}"
    elif "://" not in candidate:
        candidate = f"https://{candidate}"

    parsed = urlparse(candidate)
    hostname = (parsed.hostname or "").casefold()
    if parsed.scheme != "https" or hostname not in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    }:
        raise ValueError("Use a secure youtube.com channel URL, @handle, or channel ID.")

    parts = [part for part in parsed.path.split("/") if part]
    if not parts:
        raise ValueError("YouTube channel path is missing")
    if parts[0] == "channel":
        if len(parts) < 2 or not parts[1].startswith("UC"):
            raise ValueError("YouTube channel ID is invalid")
        channel_path = f"/channel/{parts[1]}"
    elif parts[0].startswith("@") and len(parts[0]) > 1:
        channel_path = f"/{parts[0]}"
    else:
        raise ValueError("Use a youtube.com/@handle URL or a youtube.com/channel/UC… URL.")

    return urlunparse(("https", "www.youtube.com", f"{channel_path}/posts", "", "", ""))


class BrowserScheduleReceipt(BaseModel):
    submitted: bool
    verified: bool
    external_id: str | None = None
    external_url: str | None = None
    screenshot_paths: list[str] = Field(default_factory=list)
    detail: str


class BrowserMutationReceipt(BaseModel):
    applied: bool
    verified: bool
    screenshot_paths: list[str] = Field(default_factory=list)
    detail: str


class PublishingPreflight(BaseModel):
    post: PreparedPost
    payload_hash: str
    image_url: str
    rights_status: str
    warnings: list[str] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class VerificationLineage:
    """The attempt and payload a read-only verification actually checked."""

    attempt_id: int
    attempt_payload_hash: str
    attempt_status: str
    checked_payload_hash: str | None


class StalePublishAttempt(ValueError):
    """A queued attempt was superseded before the browser touched YouTube."""


class QueuedAttemptInvalidated(StalePublishAttempt):
    """A queued attempt failed its own preflight and was settled as `invalidated`.

    Nothing was sent to YouTube, and the outcome is persisted on that attempt
    only, so the serialized queue may continue with the next attempt.
    """


logger = logging.getLogger(__name__)
T = TypeVar("T")

# A `submitting` row younger than this could still belong to a live submission
# in another process (the CLI and the app share the database); older rows are
# provably leftovers a crash can never finish.
INTERRUPTED_SUBMISSION_GRACE = timedelta(minutes=15)
INTERRUPTED_SUBMISSION_ERROR = (
    "Submission was interrupted before a result was recorded; "
    "verify the post on YouTube before retrying."
)
PUBLISHER_BROWSER_LEASE_TTL_SECONDS = 120.0
PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS = 5.0
PUBLISHER_BROWSER_LEASE_RETRY_SECONDS = 0.1
PUBLISHER_BROWSER_LEASE_CLOCK_TOLERANCE_SECONDS = 1.0
BROWSER_OPERATION_DRAIN_SECONDS = 0.01
CONFIRM_LOCK_RETRY_SECONDS = 0.05


async def _drain_asyncio_task(task: asyncio.Task[Any]) -> None:
    """Wait for a shielded task without letting cancellation stop its work."""
    while not task.done():
        # The underlying browser thread cannot be cancelled. Keep draining so
        # callers can account for its result before releasing their lease.
        with suppress(asyncio.CancelledError):
            await asyncio.sleep(BROWSER_OPERATION_DRAIN_SECONDS)


def _completed_task_outcome(task: asyncio.Task[Any]) -> tuple[Any | None, BaseException | None]:
    if task.cancelled():
        return None, asyncio.CancelledError()
    error = task.exception()
    if error is not None:
        return None, error
    return task.result(), None


class _BrowserLeaseHolder:
    """Mutable lease ownership handoff between the caller and a detached operation."""

    def __init__(self, lease: BrowserPublishingLease) -> None:
        self._lease: BrowserPublishingLease | None = lease

    def peek(self) -> BrowserPublishingLease | None:
        return self._lease

    def detach(self) -> BrowserPublishingLease | None:
        lease = self._lease
        self._lease = None
        return lease

    def release(self) -> None:
        lease = self._lease
        self._lease = None
        if lease is not None:
            lease.release()


_TRACKED_BROWSER_OPERATIONS: set[asyncio.Task[Any]] = set()
_TRACKED_BROWSER_OPERATIONS_LOCK = threading.Lock()


def _track_detached_browser_operation(
    task: asyncio.Task[Any],
    lease: BrowserPublishingLease,
    settle: Callable[[Any | None, BaseException | None], None],
) -> None:
    """Keep lease ownership attached to browser work after its caller is cancelled."""

    def finish(result: Any | None, error: BaseException | None) -> None:
        try:
            settle(result, error)
        except BaseException:
            logger.warning("cancelled publisher browser operation settlement failed", exc_info=True)
        finally:
            lease.release()

    def done_callback(done_task: asyncio.Task[Any]) -> None:
        with _TRACKED_BROWSER_OPERATIONS_LOCK:
            _TRACKED_BROWSER_OPERATIONS.discard(done_task)
        result, error = _completed_task_outcome(done_task)
        settlement = threading.Thread(
            target=finish,
            args=(result, error),
            name="runway-publisher-browser-settlement",
            daemon=True,
        )
        try:
            settlement.start()
        except BaseException:
            logger.warning("could not start publisher browser settlement thread", exc_info=True)
            lease.release()

    with _TRACKED_BROWSER_OPERATIONS_LOCK:
        _TRACKED_BROWSER_OPERATIONS.add(task)
    task.add_done_callback(done_callback)


async def _browser_operation_outcome(
    operation: Coroutine[Any, Any, T],
    *,
    lease_holder: _BrowserLeaseHolder | None = None,
    settle_detached: Callable[[T | None, BaseException | None], None] | None = None,
) -> tuple[bool, T | None, BaseException | None, bool]:
    """Run browser work cancellation-safely.

    The returned tuple is `(cancelled, result, error, detached)`. A shielded
    operation is never cancelled just because its caller is cancelled: if it has
    already finished, its outcome is returned for synchronous accounting; if it
    is still running under a lease, ownership is detached and tracked until the
    operation finishes. Without a lease the caller drains it before continuing.
    """
    task = asyncio.create_task(operation)
    try:
        return False, await asyncio.shield(task), None, False
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        return False, None, exc, False

    if task.done():
        result, error = _completed_task_outcome(task)
        return True, cast(T | None, result), error, False

    if lease_holder is not None and settle_detached is not None:
        lease = lease_holder.peek()
        if lease is not None:

            def settle(result: Any | None, error: BaseException | None) -> None:
                settle_detached(cast(T | None, result), error)

            _track_detached_browser_operation(task, lease, settle)
            lease_holder.detach()
            return True, None, None, True

    await _drain_asyncio_task(task)
    result, error = _completed_task_outcome(task)
    return True, cast(T | None, result), error, False


def _browser_lease_expiry_upper_bound(heartbeat_at_epoch: float) -> float:
    return (
        heartbeat_at_epoch
        + PUBLISHER_BROWSER_LEASE_TTL_SECONDS
        + PUBLISHER_BROWSER_LEASE_CLOCK_TOLERANCE_SECONDS
    )


def _live_browser_lease_expiry(
    value: object,
    now_epoch: float,
    heartbeat_at: object,
) -> bool:
    """Return whether a database expiry can represent a live lease.

    SQLite type affinity does not enforce the REAL column type, so a corrupt row can
    contain text. A live row also cannot expire more than one TTL after its own
    heartbeat; checking that relationship, rather than only the wall clock, keeps the
    corruption guard safe across system-clock adjustments.
    """
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return False
    if not isinstance(heartbeat_at, datetime):
        return False
    aware_heartbeat = (
        heartbeat_at if heartbeat_at.tzinfo is not None else heartbeat_at.replace(tzinfo=UTC)
    )
    expiry = float(value)
    return now_epoch < expiry <= _browser_lease_expiry_upper_bound(aware_heartbeat.timestamp())


VERIFIABLE_ATTEMPT_STATUSES = frozenset(
    {
        PublishAttemptStatus.SUBMITTING,
        PublishAttemptStatus.SUBMITTED_UNVERIFIED,
        PublishAttemptStatus.VERIFIED,
    }
)
VERIFIABLE_PROPOSAL_STATUSES = frozenset(
    {
        ProposalStatus.PUBLISHING.value,
        ProposalStatus.PUBLISH_UNVERIFIED.value,
        ProposalStatus.EXTERNALLY_SCHEDULED.value,
    }
)


class YouTubeBrowserAdapter(Protocol):
    async def validate_session(self) -> PublisherSessionStatus: ...

    async def validate_channel_access(
        self,
        channel_url: str,
    ) -> PublisherSessionStatus: ...

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt: ...

    async def verify(self, post: PreparedPost) -> BrowserScheduleReceipt: ...

    async def edit(
        self,
        current: PreparedPost,
        updated: PreparedPost,
    ) -> BrowserMutationReceipt: ...

    async def remove(self, post: PreparedPost) -> BrowserMutationReceipt: ...


@dataclass
class _ScheduleSyncProgress:
    submitted: bool = False
    screenshots: list[str] = field(default_factory=list)
    receipt: BrowserScheduleReceipt | None = None


class PlaywrightYouTubeAdapter:
    """Visible, persistent-profile YouTube adapter with no challenge bypass."""

    # Retain the previous private entry point for tests and diagnostic callers while
    # sharing one normalized implementation across connector and publisher checks.
    _normalize_connector_channel_url = staticmethod(normalize_connector_channel_url)
    _browser_lock = threading.Lock()
    _challenge_markers = (
        "captcha",
        "verify you are human",
        "unusual traffic",
        "challenge",
    )

    def __init__(self, settings: Settings):
        self.settings = settings
        self.capture_dir = settings.resolved_data_dir / "captures" / "publisher"
        self.capture_dir.mkdir(parents=True, exist_ok=True)

    async def validate_session(self) -> PublisherSessionStatus:
        return await asyncio.to_thread(self._validate_session_sync)

    async def validate_channel_access(
        self,
        channel_url: str,
    ) -> PublisherSessionStatus:
        normalized = normalize_connector_channel_url(channel_url)
        return await asyncio.to_thread(
            self._validate_channel_access_sync,
            normalized,
        )

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        return await asyncio.to_thread(self._schedule_sync, post)

    async def verify(self, post: PreparedPost) -> BrowserScheduleReceipt:
        return await asyncio.to_thread(self._verify_sync, post)

    async def edit(
        self,
        current: PreparedPost,
        updated: PreparedPost,
    ) -> BrowserMutationReceipt:
        return await asyncio.to_thread(self._edit_sync, current, updated)

    async def remove(self, post: PreparedPost) -> BrowserMutationReceipt:
        return await asyncio.to_thread(self._remove_sync, post)

    def login_interactive(self) -> None:
        """Open ordinary Google Chrome for manual sign-in without browser automation."""
        chrome = self.chrome_executable()
        self.settings.publisher_profile_dir.mkdir(parents=True, exist_ok=True)
        command = [
            str(chrome),
            f"--user-data-dir={self.settings.publisher_profile_dir}",
            "--profile-directory=Default",
            "--no-first-run",
            "--no-default-browser-check",
            "--new-window",
            self.settings.publisher_channel_url,
        ]
        subprocess.Popen(command)
        input(
            "A normal Google Chrome window opened with Runway's isolated profile. "
            f"Sign into the owner-declared {self.settings.channel_name} publisher account, "
            "confirm the "
            f"{self.settings.channel_name} Posts page is visible, "
            "then CLOSE that Chrome window and press Enter here..."
        )

    def chrome_executable(self) -> Path:
        configured = self.settings.publisher_chrome_path
        if configured is not None:
            resolved = configured.expanduser().resolve()
            if not resolved.is_file():
                raise RuntimeError(f"configured Google Chrome was not found: {resolved}")
            return resolved

        candidates: list[Path] = []
        if os.name == "nt":
            for root_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                root = os.environ.get(root_name)
                if root:
                    candidates.append(
                        Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
                    )
        else:
            for name in ("google-chrome", "google-chrome-stable", "chrome"):
                found = shutil.which(name)
                if found:
                    candidates.append(Path(found))
            candidates.extend(
                [
                    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                    Path("/usr/bin/google-chrome"),
                    Path("/usr/bin/google-chrome-stable"),
                ]
            )
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
        raise RuntimeError(
            "Google Chrome is required for publisher sign-in. Install Chrome or set "
            "RUNWAY_PUBLISHER_CHROME_PATH."
        )

    def _launch_publisher_context(self, playwright: Any) -> Any:
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.settings.publisher_profile_dir),
            channel=self.settings.publisher_browser_channel,
            headless=False,
            timezone_id=self.settings.timezone,
            viewport={"width": 1440, "height": 1000},
        )

    def _validate_session_sync(self) -> PublisherSessionStatus:
        from playwright.sync_api import sync_playwright

        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    self.settings.publisher_channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)
                checks = self._session_contract_checks(page)
                valid = all(checks.values())
                missing = [label for label, matched in checks.items() if not matched]
                if not valid:
                    diagnostic = self.capture_dir / (
                        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-session-not-ready.png"
                    )
                    page.screenshot(path=str(diagnostic), full_page=True)
                return PublisherSessionStatus(
                    valid=valid,
                    publisher="youtube-visible-browser",
                    checks=checks,
                    detail=(
                        f"{self.settings.channel_name} channel identity and Community posting "
                        "capability verified. Runway observed the controls; it did not read an "
                        "exact delegated role from an API."
                        if valid
                        else f"{self.settings.channel_name} publishing session is not "
                        "ready; missing "
                        + ", ".join(missing)
                        + f". Reconnect the declared {self.settings.channel_name} "
                        "publisher identity."
                    ),
                )
            finally:
                context.close()

    def _validate_channel_access_sync(
        self,
        channel_url: str,
    ) -> PublisherSessionStatus:
        from playwright.sync_api import sync_playwright

        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)

                checks = self._session_contract_checks(page)
                valid = all(checks.values())
                missing = [label for label, matched in checks.items() if not matched]
                if not valid:
                    diagnostic = self.capture_dir / (
                        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-connector-not-ready.png"
                    )
                    page.screenshot(path=str(diagnostic), full_page=True)
                return PublisherSessionStatus(
                    valid=valid,
                    publisher="youtube-visible-browser",
                    checks=checks,
                    detail=(
                        "Community posting capability verified. Runway observed the configured "
                        "channel controls; it did not verify an exact delegated role. No post "
                        "was created."
                        if valid
                        else "The invitation is not ready yet; missing "
                        + ", ".join(missing)
                        + ". Confirm that the owner-declared invitation was accepted, then retry."
                    ),
                )
            finally:
                context.close()

    def _schedule_sync(self, post: PreparedPost) -> BrowserScheduleReceipt:
        progress = _ScheduleSyncProgress()
        try:
            receipt = self._schedule_sync_in_browser(post, progress)
        except Exception as exc:
            if progress.receipt is not None:
                return progress.receipt.model_copy(
                    update={
                        "detail": (
                            f"{progress.receipt.detail} Browser cleanup failed after the "
                            f"schedule receipt was recorded: {type(exc).__name__}: {exc}"
                        )
                    }
                )
            if progress.submitted:
                return BrowserScheduleReceipt(
                    submitted=True,
                    verified=False,
                    screenshot_paths=list(progress.screenshots),
                    detail=(
                        "YouTube submission occurred but browser completion was inconclusive: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                )
            raise
        progress.receipt = receipt
        return receipt

    def _schedule_sync_in_browser(
        self,
        post: PreparedPost,
        progress: _ScheduleSyncProgress,
    ) -> BrowserScheduleReceipt:
        from playwright.sync_api import sync_playwright

        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        screenshots = progress.screenshots
        submitted = False
        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    self.settings.publisher_channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)
                if not self._session_contract_valid(page):
                    raise RuntimeError(
                        f"{self.settings.channel_name} publishing capability check failed"
                    )

                composer = page.locator("ytd-backstage-post-dialog-renderer:visible")
                editor = composer.locator('#contenteditable-root[contenteditable="true"]')
                self._require_one_visible(editor, "caption editor")
                editor.fill(post.caption)

                image_button = self._one_visible(
                    composer.get_by_role("button", name="Add an image", exact=True),
                    "Add an image button",
                )
                image_button.click()
                image_selector = composer.locator(
                    "ytd-backstage-multi-image-select-renderer:visible"
                )
                image_selector.wait_for(state="visible", timeout=10_000)
                upload = image_selector.locator('input[type="file"][accept="image/*"][multiple]')
                if upload.count() != 1:
                    raise RuntimeError(
                        f"expected one multi-image upload input; found {upload.count()}"
                    )
                upload.set_input_files(post.local_image_path)
                preview = image_selector.locator("#thumbnail-images-container img")
                preview.first.wait_for(state="visible", timeout=20_000)

                action_menu_locator = composer.locator('button[aria-label="Action menu"]:visible')
                action_menu_locator.first.wait_for(state="visible", timeout=20_000)
                action_menu = self._one_visible(
                    action_menu_locator,
                    "schedule action menu",
                )
                if not action_menu.is_enabled():
                    raise RuntimeError("YouTube schedule action menu did not become enabled")
                action_menu.click()

                schedule_item = self._first_visible_named(
                    page,
                    ("Schedule post", "Schedule Post"),
                    "Schedule post menu item",
                )
                schedule_item.click()

                picker = page.locator("ytd-date-time-picker-renderer:visible")
                with suppress(Exception):
                    picker.wait_for(state="visible", timeout=5_000)
                if picker.count() == 1:
                    self._fill_inline_schedule_picker(picker, post)
                    schedule_root = composer
                else:
                    dialog = page.locator(
                        "ytd-backstage-post-schedule-dialog-renderer, "
                        "tp-yt-paper-dialog:has-text('Schedule post')"
                    )
                    self._require_one_visible(dialog, "schedule dialog")
                    self._fill_schedule_inputs(dialog, post)
                    schedule_root = dialog

                before = self.capture_dir / f"{timestamp}-before-schedule.png"
                page.screenshot(path=str(before), full_page=True)
                screenshots.append(str(before))

                schedule_button = self._one_visible(
                    schedule_root.get_by_role("button", name="Schedule", exact=True),
                    "final Schedule button",
                )
                if not schedule_button.is_enabled():
                    raise RuntimeError("final Schedule button is disabled")
                # From this point onward a browser/process failure is ambiguous. Mark it as
                # possibly submitted before clicking so Runway never offers an unsafe retry.
                submitted = True
                progress.submitted = True
                schedule_button.click()
                page.wait_for_timeout(1800)
                self._stop_on_challenge(page)

                after = self.capture_dir / f"{timestamp}-after-schedule.png"
                page.screenshot(path=str(after), full_page=True)
                screenshots.append(str(after))
                receipt = self._verify_on_page(page, post, screenshots)
                receipt = receipt.model_copy(update={"submitted": True})
                progress.receipt = receipt
                return receipt
            except Exception as exc:
                failure = self.capture_dir / f"{timestamp}-failure.png"
                try:
                    page.screenshot(path=str(failure), full_page=True)
                    screenshots.append(str(failure))
                except Exception:
                    pass
                if submitted:
                    receipt = BrowserScheduleReceipt(
                        submitted=True,
                        verified=False,
                        screenshot_paths=screenshots,
                        detail=(
                            "YouTube submission occurred but verification was inconclusive: "
                            f"{type(exc).__name__}: {exc}"
                        ),
                    )
                    progress.receipt = receipt
                    return receipt
                raise
            finally:
                context.close()

    def _verify_sync(self, post: PreparedPost) -> BrowserScheduleReceipt:
        from playwright.sync_api import sync_playwright

        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    self.settings.publisher_channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)
                receipt = self._verify_on_page(page, post, [])
                screenshot = self.capture_dir / (
                    datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-scheduled-verification.png"
                )
                page.screenshot(path=str(screenshot), full_page=True)
                return receipt.model_copy(update={"screenshot_paths": [str(screenshot)]})
            finally:
                context.close()

    def _edit_sync(
        self,
        current: PreparedPost,
        updated: PreparedPost,
    ) -> BrowserMutationReceipt:
        from playwright.sync_api import sync_playwright

        if current.proposal_id != updated.proposal_id:
            raise ValueError("a YouTube edit cannot change proposal identity")
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        screenshots: list[str] = []
        applied = False
        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    self.settings.publisher_channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)
                if not self._session_contract_valid(page, open_composer=False):
                    raise RuntimeError(
                        f"{self.settings.channel_name} publishing capability check failed"
                    )

                card = self._scheduled_card(page, current)
                menu = self._first_visible(
                    card,
                    (
                        'button[aria-label*="Action menu"]',
                        'button[aria-label*="More actions"]',
                        'button[aria-label*="More"]',
                    ),
                    "scheduled-post action menu",
                )
                menu.click()
                edit_item = self._first_visible_named(
                    page,
                    ("Edit post", "Edit"),
                    "scheduled-post Edit action",
                )
                edit_item.click()
                page.wait_for_timeout(800)

                composer = page.locator("ytd-backstage-post-dialog-renderer")
                self._require_one_visible(composer, "post editor")
                editor = composer.locator('#contenteditable-root[contenteditable="true"]')
                self._require_one_visible(editor, "caption editor")
                editor.fill(updated.caption)

                action_menu_locator = composer.locator('button[aria-label="Action menu"]:visible')
                action_menu_locator.first.wait_for(state="visible", timeout=20_000)
                action_menu = self._one_visible(
                    action_menu_locator,
                    "schedule action menu",
                )
                action_menu.click()
                schedule_item = self._first_visible_named(
                    page,
                    ("Edit scheduled time", "Change scheduled time", "Schedule post"),
                    "scheduled-time action",
                )
                schedule_item.click()

                picker = page.locator("ytd-date-time-picker-renderer:visible")
                with suppress(Exception):
                    picker.wait_for(state="visible", timeout=5_000)
                if picker.count() == 1:
                    self._fill_inline_schedule_picker(picker, updated)
                    schedule_root = composer
                else:
                    dialog = page.locator(
                        "ytd-backstage-post-schedule-dialog-renderer, "
                        "tp-yt-paper-dialog:has-text('Schedule post')"
                    )
                    self._require_one_visible(dialog, "schedule dialog")
                    self._fill_schedule_inputs(dialog, updated)
                    schedule_root = dialog

                before = self.capture_dir / f"{timestamp}-before-lineup-edit.png"
                page.screenshot(path=str(before), full_page=True)
                screenshots.append(str(before))

                save_button = self._first_visible_named(
                    schedule_root,
                    ("Save", "Schedule"),
                    "final scheduled-post save button",
                )
                if not save_button.is_enabled():
                    raise RuntimeError("final scheduled-post save button is disabled")
                applied = True
                save_button.click()
                page.wait_for_timeout(1800)
                self._stop_on_challenge(page)

                after = self.capture_dir / f"{timestamp}-after-lineup-edit.png"
                page.screenshot(path=str(after), full_page=True)
                screenshots.append(str(after))
                receipt = self._verify_on_page(page, updated, screenshots)
                return BrowserMutationReceipt(
                    applied=True,
                    verified=receipt.verified,
                    screenshot_paths=screenshots,
                    detail=(
                        f"Scheduled {self.settings.channel_name} post was edited and verified."
                        if receipt.verified
                        else receipt.detail
                    ),
                )
            except Exception as exc:
                failure = self.capture_dir / f"{timestamp}-lineup-edit-failure.png"
                try:
                    page.screenshot(path=str(failure), full_page=True)
                    screenshots.append(str(failure))
                except Exception:
                    pass
                if applied:
                    return BrowserMutationReceipt(
                        applied=True,
                        verified=False,
                        screenshot_paths=screenshots,
                        detail=(
                            "YouTube accepted the edit action, but verification was "
                            f"inconclusive: {type(exc).__name__}: {exc}"
                        ),
                    )
                raise
            finally:
                context.close()

    def _remove_sync(self, post: PreparedPost) -> BrowserMutationReceipt:
        from playwright.sync_api import sync_playwright

        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        screenshots: list[str] = []
        applied = False
        with self._browser_lock, sync_playwright() as playwright:
            context = self._launch_publisher_context(playwright)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(
                    self.settings.publisher_channel_url,
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )
                page.wait_for_timeout(1500)
                self._stop_on_challenge(page)
                if not self._session_contract_valid(page, open_composer=False):
                    raise RuntimeError(
                        f"{self.settings.channel_name} publishing capability check failed"
                    )

                card = self._scheduled_card(page, post)
                menu = self._first_visible(
                    card,
                    (
                        'button[aria-label*="Action menu"]',
                        'button[aria-label*="More actions"]',
                        'button[aria-label*="More"]',
                    ),
                    "scheduled-post action menu",
                )
                menu.click()
                delete_item = self._first_visible_named(
                    page,
                    ("Delete post", "Delete"),
                    "scheduled-post Delete action",
                )
                delete_item.click()
                page.wait_for_timeout(500)

                confirmation = page.locator(
                    "tp-yt-paper-dialog:has-text('Delete'), "
                    "yt-confirm-dialog-renderer:has-text('Delete')"
                )
                self._require_one_visible(confirmation, "Delete confirmation")
                before = self.capture_dir / f"{timestamp}-before-lineup-remove.png"
                page.screenshot(path=str(before), full_page=True)
                screenshots.append(str(before))
                confirm_delete = self._first_visible_named(
                    confirmation,
                    ("Delete", "Delete post"),
                    "final Delete button",
                )
                if not confirm_delete.is_enabled():
                    raise RuntimeError("final Delete button is disabled")
                applied = True
                confirm_delete.click()
                page.wait_for_timeout(1800)
                self._stop_on_challenge(page)

                after = self.capture_dir / f"{timestamp}-after-lineup-remove.png"
                page.screenshot(path=str(after), full_page=True)
                screenshots.append(str(after))
                removed = not self._scheduled_cards(page, post)
                return BrowserMutationReceipt(
                    applied=True,
                    verified=removed,
                    screenshot_paths=screenshots,
                    detail=(
                        f"Scheduled {self.settings.channel_name} post was removed and "
                        "its absence verified."
                        if removed
                        else "Delete was submitted, but the matching scheduled post remains."
                    ),
                )
            except Exception as exc:
                failure = self.capture_dir / f"{timestamp}-lineup-remove-failure.png"
                try:
                    page.screenshot(path=str(failure), full_page=True)
                    screenshots.append(str(failure))
                except Exception:
                    pass
                if applied:
                    return BrowserMutationReceipt(
                        applied=True,
                        verified=False,
                        screenshot_paths=screenshots,
                        detail=(
                            "YouTube accepted the delete action, but verification was "
                            f"inconclusive: {type(exc).__name__}: {exc}"
                        ),
                    )
                raise
            finally:
                context.close()

    @staticmethod
    def _perceptual_image_hash(data: bytes) -> tuple[int, tuple[float, float, float]] | None:
        try:
            with Image.open(BytesIO(data)) as raw_image:
                image = ImageOps.exif_transpose(raw_image)
                gray = list(image.convert("L").resize((32, 32)).tobytes())
                rgb = list(image.convert("RGB").resize((16, 16)).tobytes())
        except Exception:
            return None
        average = sum(gray) / len(gray)
        result = 0
        for pixel in gray:
            result = (result << 1) | int(pixel >= average)
        channels = cast(
            tuple[float, float, float],
            tuple(sum(rgb[offset::3]) / (len(rgb) // 3) for offset in range(3)),
        )
        return result, channels

    @classmethod
    def _image_identity_match(cls, images: Any, image_path: str) -> bool:
        """Return true only for one visible thumbnail perceptually matching the local image.

        A visible `img` alone proves only that some image exists. Screenshot bytes are compared
        with the submitted file using a strict 32x32 average-hash distance plus mean RGB distance;
        unreadable, wrong, missing, duplicate or ambiguous evidence fails closed.
        """
        try:
            expected = cls._perceptual_image_hash(Path(image_path).read_bytes())
        except OSError:
            return False
        if expected is None:
            return False
        try:
            count = images.count()
        except Exception:
            return False
        if count > 50:
            return False
        visible = []
        for index in range(count):
            try:
                image = images.nth(index)
                if image.is_visible():
                    visible.append(image)
            except Exception:
                return False
        if len(visible) != 1:
            return False
        try:
            actual = cls._perceptual_image_hash(visible[0].screenshot(timeout=5_000))
        except Exception:
            return False
        if actual is None:
            return False
        distance = (actual[0] ^ expected[0]).bit_count()
        channel_distance = max(abs(a - b) for a, b in zip(actual[1], expected[1], strict=True))
        return distance <= 32 and channel_distance <= 8

    def _verify_on_page(
        self,
        page: Any,
        post: PreparedPost,
        screenshots: list[str],
    ) -> BrowserScheduleReceipt:
        cards = self._scheduled_cards(page, post)
        caption = page.get_by_text(post.caption, exact=True)
        visible_caption = any(
            caption.nth(index).is_visible() for index in range(min(caption.count(), 100))
        )
        external_url = None
        external_id = None
        unique_card = len(cards) == 1
        date_match = bool(cards)
        time_match = bool(cards)
        image_match = False
        if unique_card:
            card = cards[0]
            image_match = self._image_identity_match(card.locator("img"), post.local_image_path)
            links = card.locator('a[href*="/post/"]')
            if links.count() > 0:
                raw_url = links.first.get_attribute("href")
                external_url = urljoin("https://www.youtube.com", raw_url) if raw_url else None
                if external_url and "/post/" in external_url:
                    external_id = external_url.split("/post/", 1)[1].split("?", 1)[0]
        verified = visible_caption and unique_card and date_match and time_match and image_match
        missing = [
            label
            for label, matched in (
                ("exact caption", visible_caption),
                ("unique matching scheduled post", unique_card),
                ("scheduled date", date_match),
                ("scheduled time", time_match),
                ("image identity evidence", image_match),
            )
            if not matched
        ]
        return BrowserScheduleReceipt(
            submitted=True,
            verified=verified,
            external_id=external_id,
            external_url=external_url,
            screenshot_paths=screenshots,
            detail=(
                "Scheduled post with matching caption, date, time, and image found "
                f"in {self.settings.channel_name}'s Scheduled tab."
                if verified
                else f"{self.settings.channel_name} Scheduled-tab verification was "
                "incomplete; missing " + ", ".join(missing) + ". Do not submit again."
            ),
        )

    def _scheduled_card(self, page: Any, post: PreparedPost) -> Any:
        cards = self._scheduled_cards(page, post)
        if len(cards) != 1:
            raise RuntimeError(
                f"expected one scheduled {self.settings.channel_name} post matching "
                "the exact caption, date, "
                f"and time; found {len(cards)}"
            )
        return cards[0]

    def _scheduled_cards(self, page: Any, post: PreparedPost) -> list[Any]:
        scheduled_tab = page.get_by_role("tab", name="Scheduled", exact=True)
        self._require_one_visible(scheduled_tab, "Scheduled posts tab")
        scheduled_tab.click()
        page.wait_for_timeout(1200)

        date_markers, time_markers = self._schedule_markers(post)
        captions = page.get_by_text(post.caption, exact=True)
        cards: list[Any] = []
        seen: set[str] = set()
        for index in range(min(captions.count(), 100)):
            caption = captions.nth(index)
            if not caption.is_visible():
                continue
            card = caption.locator(
                "xpath=ancestor::*[self::ytd-backstage-post-thread-renderer "
                "or self::ytd-post-renderer][1]"
            )
            if card.count() != 1:
                continue
            card_text = " ".join(card.inner_text().lower().split())
            if not any(marker in card_text for marker in date_markers):
                continue
            if not any(marker in card_text for marker in time_markers):
                continue
            key = str(
                card.evaluate(
                    """
                    element => {
                      if (!element.__runwayLocatorKey) {
                        element.__runwayLocatorKey =
                          `runway-${Date.now()}-${Math.random().toString(36).slice(2)}`;
                      }
                      return element.__runwayLocatorKey;
                    }
                    """
                )
            )
            if key not in seen:
                seen.add(key)
                cards.append(card)
        return cards

    def _schedule_markers(self, post: PreparedPost) -> tuple[set[str], set[str]]:
        planned = datetime.fromisoformat(post.planned_publish_at)
        if planned.tzinfo is None:
            raise RuntimeError("the Runway slot does not include a timezone")
        month_short = planned.strftime("%b").lower()
        month_long = planned.strftime("%B").lower()
        date_markers = {
            f"{month_short} {planned.day}",
            f"{month_long} {planned.day}",
            planned.date().isoformat(),
            f"{planned.month}/{planned.day}/{planned.year}",
        }
        hour_12 = planned.strftime("%I").lstrip("0") or "12"
        time_markers = {
            f"{hour_12}:{planned.strftime('%M')} {planned.strftime('%p').lower()}",
            planned.strftime("%H:%M"),
        }
        return date_markers, time_markers

    def _fill_schedule_inputs(self, dialog: Any, post: PreparedPost) -> None:
        planned = self._planned_time_in_system_timezone(post)
        date_input = self._first_visible(
            dialog,
            (
                'input[aria-label*="Date"]',
                'input[type="date"]',
                "#datepicker input",
            ),
            "schedule date",
        )
        time_input = self._first_visible(
            dialog,
            (
                'input[aria-label*="Time"]',
                'input[type="time"]',
                "#time-input input",
            ),
            "schedule time",
        )
        date_input.fill(
            planned.date().isoformat()
            if date_input.get_attribute("type") == "date"
            else planned.strftime("%b %d, %Y")
        )
        time_input.fill(
            planned.strftime("%H:%M")
            if time_input.get_attribute("type") == "time"
            else planned.strftime("%I:%M %p").lstrip("0")
        )

    def _fill_inline_schedule_picker(self, picker: Any, post: PreparedPost) -> None:
        planned = self._planned_time_in_system_timezone(post)
        expected_date = f"{planned.strftime('%b')} {planned.day}, {planned.year}"
        date_label = picker.locator("#date-label-text")
        date_label.wait_for(state="visible", timeout=10_000)
        if self._normalized_text(date_label.inner_text()) != expected_date:
            date_picker = picker.locator("#date-picker")
            self._require_one_visible(date_picker, "schedule date picker")
            date_picker.click()
            calendar = picker.locator("#calendar-dialog:visible")
            calendar.wait_for(state="visible", timeout=10_000)
            textbox = calendar.locator("#textbox")
            self._require_one_visible(textbox, "schedule date textbox")
            textbox.fill(expected_date)
            textbox.press("Enter")
            date_label.wait_for(state="visible", timeout=10_000)
        if self._normalized_text(date_label.inner_text()) != expected_date:
            raise RuntimeError("YouTube did not retain the requested schedule date")

        expected_time = planned.strftime("%I:%M %p").lstrip("0")
        time_label = picker.locator("#time-label-text")
        time_label.wait_for(state="visible", timeout=10_000)
        if self._normalized_text(time_label.inner_text()) != expected_time:
            time_picker = picker.locator("#time-picker")
            self._require_one_visible(time_picker, "schedule time picker")
            time_picker.click()
            options = picker.locator('tp-yt-paper-item[role="option"]:visible')
            options.first.wait_for(state="visible", timeout=10_000)
            matches = [
                options.nth(index)
                for index in range(options.count())
                if self._normalized_text(options.nth(index).inner_text()) == expected_time
            ]
            if len(matches) != 1:
                raise RuntimeError(f"could not locate one visible {expected_time} schedule option")
            matches[0].click()
        if self._normalized_text(time_label.inner_text()) != expected_time:
            raise RuntimeError("YouTube did not retain the requested schedule time")

        timezone_label = picker.locator("#timezone-label-text")
        timezone_label.wait_for(state="visible", timeout=10_000)
        expected_offset = planned.strftime("%z")
        if f"GMT{expected_offset}" not in self._normalized_text(timezone_label.inner_text()):
            raise RuntimeError("YouTube's visible schedule timezone does not match Runway")

    @staticmethod
    def _planned_time_in_system_timezone(post: PreparedPost) -> datetime:
        planned = datetime.fromisoformat(post.planned_publish_at)
        if planned.tzinfo is None:
            raise RuntimeError("the Runway slot does not include a timezone")
        system_time = planned.astimezone()
        if (
            planned.replace(tzinfo=None) != system_time.replace(tzinfo=None)
            or planned.utcoffset() != system_time.utcoffset()
        ):
            raise RuntimeError(
                "the visible browser's system timezone does not match the timezone "
                "encoded in the Runway slot"
            )
        return planned

    @staticmethod
    def _normalized_text(value: str) -> str:
        return " ".join(value.split())

    @staticmethod
    def _first_visible_named(root: Any, names: tuple[str, ...], label: str) -> Any:
        for role in ("button", "menuitem"):
            for name in names:
                locator = root.get_by_role(role, name=name, exact=True)
                visible = [
                    locator.nth(index)
                    for index in range(locator.count())
                    if locator.nth(index).is_visible()
                ]
                if len(visible) == 1:
                    return visible[0]
        for name in names:
            locator = root.get_by_text(name, exact=True)
            visible = [
                locator.nth(index)
                for index in range(locator.count())
                if locator.nth(index).is_visible()
            ]
            if len(visible) == 1:
                return visible[0]
        raise RuntimeError(f"could not locate one visible {label}")

    def _session_contract_valid(
        self,
        page: Any,
        *,
        open_composer: bool = True,
    ) -> bool:
        return all(self._session_contract_checks(page, open_composer=open_composer).values())

    def _session_contract_checks(
        self,
        page: Any,
        *,
        open_composer: bool = True,
    ) -> dict[str, bool]:
        channel_loaded = self._configured_channel_loaded(page)
        management_access = self._management_controls_visible(page)
        posting_access = False
        composer_ready = False
        if channel_loaded and management_access:
            composer = page.locator("ytd-backstage-post-dialog-renderer:visible")
            with suppress(Exception):
                composer.wait_for(state="visible", timeout=10_000)
            editor = composer.locator('#contenteditable-root[contenteditable="true"]')
            if composer.count() == 1 and editor.count() == 1 and not editor.is_visible():
                placeholder = composer.locator("#placeholder-area")
                if placeholder.count() == 1 and placeholder.is_visible():
                    placeholder.click()
                    page.wait_for_timeout(300)
            if composer.count() == 1 and editor.count() == 1 and editor.is_visible():
                posting_access = True
                composer_ready = True
            else:
                try:
                    create_button = page.get_by_role("button", name="Create", exact=True)
                    self._require_one_visible(create_button, "YouTube Create button")
                    create_button.click()
                    create_post = page.get_by_text("Create post", exact=True)
                    self._require_one_visible(create_post, "Create post action")
                    posting_access = True
                    if open_composer:
                        create_post.click()
                        composer = page.locator("ytd-backstage-post-dialog-renderer:visible")
                        composer.wait_for(state="visible", timeout=10_000)
                        editor = composer.locator('#contenteditable-root[contenteditable="true"]')
                        composer_ready = editor.count() == 1 and editor.is_visible()
                    else:
                        page.keyboard.press("Escape")
                except Exception:
                    page.keyboard.press("Escape")
        checks = {
            "configured channel": channel_loaded,
            "channel management controls": management_access,
            "Community post controls": posting_access,
        }
        if open_composer:
            checks["Community composer"] = composer_ready
        return checks

    def _configured_channel_loaded(self, page: Any) -> bool:
        current = urlparse(page.url)
        if (current.hostname or "").casefold() not in {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
        }:
            return False
        parts = [part.casefold() for part in current.path.split("/") if part]
        channel_id = self.settings.publisher_channel_id.casefold()
        handle = self.settings.channel_handle.strip().lstrip("@").casefold()
        return bool(
            (len(parts) >= 2 and parts[0] == "channel" and parts[1] == channel_id)
            or (parts and bool(handle) and parts[0] == f"@{handle}")
        )

    @staticmethod
    def _management_controls_visible(page: Any) -> bool:
        try:
            manage_videos = page.get_by_text("Manage videos", exact=True)
            manage_videos.wait_for(state="visible", timeout=10_000)
            return bool(manage_videos.count() == 1 and manage_videos.is_visible())
        except Exception:
            return False

    def _stop_on_challenge(self, page: Any) -> None:
        sample = f"{page.url} {page.title()}".lower()
        body = page.locator("body").inner_text(timeout=10_000)[:2500].lower()
        if any(marker in sample + body for marker in self._challenge_markers):
            raise RuntimeError("Google/YouTube challenge detected; resolve it manually and retry")

    @staticmethod
    def _require_one_visible(locator: Any, label: str) -> None:
        count = locator.count()
        if count != 1 or not locator.is_visible():
            raise RuntimeError(f"expected one visible {label}; found {count}")

    @staticmethod
    def _one_visible(locator: Any, label: str) -> Any:
        visible = [
            locator.nth(index)
            for index in range(locator.count())
            if locator.nth(index).is_visible()
        ]
        if len(visible) != 1:
            raise RuntimeError(
                f"expected one visible {label}; found {locator.count()} total, "
                f"{len(visible)} visible"
            )
        return visible[0]

    @classmethod
    def _first_visible(
        cls,
        root: Any,
        selectors: tuple[str, ...],
        label: str,
    ) -> Any:
        for selector in selectors:
            locator = root.locator(selector)
            count = locator.count()
            if count == 1 and locator.is_visible():
                return locator
        raise RuntimeError(f"could not locate a unique visible {label} input")


class BrowserLeaseAcquisitionCancelled(RuntimeError):
    """A waiting caller cancelled before it received the browser lease."""


class BrowserPublishingLease:
    """A heartbeat-owned database lease for the singleton publisher browser."""

    def __init__(
        self,
        database: Database,
        *,
        publisher: str,
        owner_token: str,
        ttl_seconds: float,
    ) -> None:
        self.database = database
        self.publisher = publisher
        self.owner_token = owner_token
        self.ttl_seconds = ttl_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._heartbeat_loop,
            name=f"runway-publisher-lease-{publisher}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS):
            self._heartbeat_once()

    def _heartbeat_once(self) -> None:
        try:
            with self.database.session() as session:
                now_epoch = time.time()
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(PublisherBrowserLease)
                        .where(
                            PublisherBrowserLease.publisher == self.publisher,
                            PublisherBrowserLease.owner_token == self.owner_token,
                        )
                        .values(
                            heartbeat_at=datetime.fromtimestamp(now_epoch, UTC),
                            expires_at_epoch=now_epoch + self.ttl_seconds,
                        )
                    ),
                )
                if result.rowcount != 1:
                    self._stop.set()
        except Exception:
            # A transient database failure must not release the exclusion early:
            # the row remains fail-closed until its expiry if heartbeats do not resume.
            logger.warning("publisher browser lease heartbeat failed", exc_info=True)

    def release(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS + 1)
        try:
            with self.database.session() as session:
                session.execute(
                    delete(PublisherBrowserLease).where(
                        PublisherBrowserLease.publisher == self.publisher,
                        PublisherBrowserLease.owner_token == self.owner_token,
                    )
                )
        except Exception:
            # Leaving the row to expire is safer than masking the publish outcome or
            # deleting another owner's replacement lease.
            logger.warning("publisher browser lease release failed", exc_info=True)


class YouTubeBrowserPublisher:
    """Visible-browser publisher for explicit confirmed Lineup actions."""

    publisher_name = "youtube-visible-browser-v1"

    def __init__(
        self,
        database: Database,
        settings: Settings,
        adapter: YouTubeBrowserAdapter | None = None,
    ):
        self.database = database
        self.settings = settings
        self.adapter = adapter or PlaywrightYouTubeAdapter(settings)
        self._confirm_lock = threading.Lock()
        self._browser_lease_cleanup_tasks: set[asyncio.Task[None]] = set()

    def _acquire_browser_publishing_lease(
        self,
        attempt_id: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BrowserPublishingLease:
        """Wait for and take the database-owned singleton browser lease.

        The publisher primary key makes the database arbiter independent of process
        identity. Expired rows are removed only by the transaction that inserts their
        replacement; competing replacements conflict on that primary key, so exactly
        one owner can believe it holds the browser at a time. Mutating publish work
        passes its attempt ID so crash recovery can recognize a live submission;
        read-only validation and verification pass no attempt and never suppress
        recovery of a submission owned by another process.
        """
        owner_token = secrets.token_urlsafe(48)
        if attempt_id is not None:
            with self.database.session() as session:
                if session.get(PublishAttempt, attempt_id) is None:
                    raise LookupError(f"publish attempt {attempt_id} not found")
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise BrowserLeaseAcquisitionCancelled("browser lease wait was cancelled")
            try:
                with self.database.session() as session:
                    now_epoch = time.time()
                    heartbeat_epoch = sqla_cast(
                        func.strftime("%s", PublisherBrowserLease.heartbeat_at),
                        Float,
                    )
                    session.execute(
                        delete(PublisherBrowserLease).where(
                            PublisherBrowserLease.publisher == self.publisher_name,
                            or_(
                                PublisherBrowserLease.expires_at_epoch <= now_epoch,
                                func.typeof(PublisherBrowserLease.expires_at_epoch).not_in(
                                    ("integer", "real")
                                ),
                                heartbeat_epoch.is_(None),
                                PublisherBrowserLease.expires_at_epoch
                                > heartbeat_epoch + _browser_lease_expiry_upper_bound(0.0),
                            ),
                        )
                    )
                    now = datetime.fromtimestamp(now_epoch, UTC)
                    session.add(
                        PublisherBrowserLease(
                            publisher=self.publisher_name,
                            owner_token=owner_token,
                            attempt_id=attempt_id,
                            acquired_at=now,
                            heartbeat_at=now,
                            expires_at_epoch=(now_epoch + PUBLISHER_BROWSER_LEASE_TTL_SECONDS),
                        )
                    )
                    session.flush()
                break
            except IntegrityError as exc:
                if (
                    "unique constraint failed: publisher_browser_leases.publisher"
                    not in str(exc).lower()
                ):
                    raise
                if cancel_event is None:
                    time.sleep(PUBLISHER_BROWSER_LEASE_RETRY_SECONDS)
                elif cancel_event.wait(PUBLISHER_BROWSER_LEASE_RETRY_SECONDS):
                    raise BrowserLeaseAcquisitionCancelled(
                        "browser lease wait was cancelled"
                    ) from exc
            except OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise
                if cancel_event is None:
                    time.sleep(PUBLISHER_BROWSER_LEASE_RETRY_SECONDS)
                elif cancel_event.wait(PUBLISHER_BROWSER_LEASE_RETRY_SECONDS):
                    raise BrowserLeaseAcquisitionCancelled(
                        "browser lease wait was cancelled"
                    ) from exc
        if cancel_event is not None and cancel_event.is_set():
            # The row is not heartbeated yet, so even a cleanup failure is bounded
            # by its original expiry. Delete only this exact owner token.
            with self.database.session() as session:
                session.execute(
                    delete(PublisherBrowserLease).where(
                        PublisherBrowserLease.publisher == self.publisher_name,
                        PublisherBrowserLease.owner_token == owner_token,
                    )
                )
            raise BrowserLeaseAcquisitionCancelled("browser lease wait was cancelled")
        lease = BrowserPublishingLease(
            self.database,
            publisher=self.publisher_name,
            owner_token=owner_token,
            ttl_seconds=PUBLISHER_BROWSER_LEASE_TTL_SECONDS,
        )
        lease.start()
        return lease

    async def _acquire_browser_lease_async(
        self,
        attempt_id: int | None = None,
    ) -> BrowserPublishingLease:
        """Acquire the synchronous database lease without orphaning it on cancellation."""
        cancel_event = threading.Event()
        acquire_task = asyncio.create_task(
            asyncio.to_thread(
                self._acquire_browser_publishing_lease,
                attempt_id,
                cancel_event,
            )
        )
        try:
            return await asyncio.shield(acquire_task)
        except asyncio.CancelledError:
            cancel_event.set()

            async def release_when_acquired() -> None:
                try:
                    lease = await acquire_task
                except Exception:
                    return
                lease.release()

            cleanup = asyncio.create_task(release_when_acquired())
            self._browser_lease_cleanup_tasks.add(cleanup)
            cleanup.add_done_callback(self._browser_lease_cleanup_tasks.discard)
            raise

    async def _acquire_confirm_lock(self) -> None:
        while not self._confirm_lock.acquire(blocking=False):
            await asyncio.sleep(CONFIRM_LOCK_RETRY_SECONDS)

    async def _with_browser_lease(
        self,
        operation: Callable[[], Coroutine[Any, Any, T]],
        *,
        attempt_id: int | None = None,
    ) -> T:
        lease_holder = _BrowserLeaseHolder(await self._acquire_browser_lease_async(attempt_id))

        def settle_detached(_result: T | None, _error: BaseException | None) -> None:
            pass

        try:
            cancelled, result, error, detached = await _browser_operation_outcome(
                operation(),
                lease_holder=lease_holder,
                settle_detached=settle_detached,
            )
            if detached or cancelled:
                raise asyncio.CancelledError()
            if error is not None:
                raise error
            return cast(T, result)
        finally:
            lease_holder.release()

    async def validate_session(self) -> PublisherSessionStatus:
        if not self.settings.authorized_browser_ready:
            return PublisherSessionStatus(
                valid=False,
                publisher=self.publisher_name,
                detail=(
                    "Authorized browser publishing is disabled. Assisted preparation remains "
                    "available and does not require a saved YouTube session."
                ),
            )
        return await self._validated_adapter_session(source="manual_connection_check")

    async def validate_channel_access(
        self,
        channel_url: str,
    ) -> PublisherSessionStatus:
        normalized = normalize_connector_channel_url(channel_url)
        target = urlparse(normalized)
        parts = [part for part in target.path.split("/") if part]
        expected_handle = self.settings.channel_handle.strip().lstrip("@").casefold()
        matches_configured = False
        if len(parts) >= 2 and parts[0] == "channel":
            matches_configured = (
                parts[1].casefold() == self.settings.publisher_channel_id.casefold()
            )
        elif parts and parts[0].startswith("@"):
            matches_configured = parts[0][1:].casefold() == expected_handle
        if not matches_configured:
            raise ValueError(
                f"Runway is pinned to {self.settings.channel_name}; verify the configured "
                "channel ID or handle rather than another managed channel"
            )

        async def check_access() -> PublisherSessionStatus:
            try:
                status = await self.adapter.validate_channel_access(
                    self.settings.publisher_channel_url
                )
            except Exception as exc:
                self._record_connector_status(
                    PublisherSessionStatus(
                        valid=False,
                        publisher=self.publisher_name,
                        detail=f"{type(exc).__name__}: {exc}",
                    ),
                    source="connector_access_check",
                    error_type=type(exc).__name__,
                )
                raise
            self._record_connector_status(status, source="connector_access_check")
            return status

        return await self._with_browser_lease(check_access)

    def _record_connector_status(
        self,
        status: PublisherSessionStatus,
        *,
        source: str,
        error_type: str | None = None,
    ) -> None:
        with self.database.session() as session:
            audit(
                session,
                (
                    "youtube_connector_validated"
                    if status.valid
                    else "youtube_connector_validation_failed"
                ),
                "publisher",
                None,
                {
                    "valid": status.valid,
                    "publisher": status.publisher,
                    "detail": status.detail,
                    "checks": status.checks,
                    "source": source,
                    "error_type": error_type,
                    "checked_channel_id": self.settings.publisher_channel_id,
                },
            )

    def _record_adapter_session_outcome(
        self,
        status: PublisherSessionStatus | None,
        error: BaseException | None,
        *,
        source: str,
    ) -> PublisherSessionStatus:
        if error is not None:
            self._record_session_status(
                PublisherSessionStatus(
                    valid=False,
                    publisher=self.publisher_name,
                    detail=f"{type(error).__name__}: {error}",
                ),
                source=source,
                error_type=type(error).__name__,
            )
            raise error
        if status is None:
            raise RuntimeError("publisher session validation returned no status")
        self._record_session_status(status, source=source)
        return status

    async def _validated_adapter_session(
        self,
        *,
        source: str,
        serialize_browser: bool = True,
        lease_holder: _BrowserLeaseHolder | None = None,
        detached_settlement: Callable[
            [PublisherSessionStatus | None, BaseException | None],
            None,
        ]
        | None = None,
    ) -> PublisherSessionStatus:
        if serialize_browser:
            return await self._with_browser_lease(
                lambda: self._validated_adapter_session(
                    source=source,
                    serialize_browser=False,
                )
            )

        def settle_detached(
            result: PublisherSessionStatus | None,
            outcome_error: BaseException | None,
        ) -> None:
            self._record_adapter_session_outcome(result, outcome_error, source=source)

        cancelled, status, error, detached = await _browser_operation_outcome(
            self.adapter.validate_session(),
            lease_holder=lease_holder,
            settle_detached=detached_settlement or settle_detached,
        )
        if detached:
            raise asyncio.CancelledError()
        try:
            settled = self._record_adapter_session_outcome(status, error, source=source)
        except BaseException as exc:
            if cancelled:
                raise asyncio.CancelledError() from exc
            raise
        if cancelled:
            raise asyncio.CancelledError()
        return settled

    def _record_session_status(
        self,
        status: PublisherSessionStatus,
        *,
        source: str,
        error_type: str | None = None,
    ) -> None:
        with self.database.session() as session:
            audit(
                session,
                (
                    "youtube_session_validated"
                    if status.valid
                    else "youtube_session_validation_failed"
                ),
                "publisher",
                None,
                {
                    "valid": status.valid,
                    "publisher": status.publisher,
                    "detail": status.detail,
                    "checks": status.checks,
                    "source": source,
                    "error_type": error_type,
                    "checked_channel_id": self.settings.publisher_channel_id,
                },
            )

    def connection_status(self) -> dict[str, object]:
        """Return the last durable read-only publisher check without opening Chrome."""
        stale_after = timedelta(hours=24)
        if not self.settings.authorized_browser_ready:
            return {
                "state": "disabled",
                "valid": None,
                "detail": (
                    "Assisted publishing is ready without a browser connection. Switch to the "
                    "separately authorized browser mode before checking a saved session."
                ),
                "publisher": self.publisher_name,
                "checked_at": None,
                "stale": False,
                "stale_after_hours": 24,
                "checks": {},
                "last_verified_publish_at": None,
            }

        with self.database.session() as session:
            validations = session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.event_type.in_(
                        [
                            "youtube_session_validated",
                            "youtube_session_validation_failed",
                        ]
                    )
                )
                .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
                .limit(100)
            ).all()
            last_verified = session.scalar(
                select(AuditEvent)
                .where(AuditEvent.event_type == "youtube_schedule_verified")
                .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
                .limit(1)
            )

        validation = None
        for candidate in validations:
            try:
                candidate_details = json.loads(candidate.details_json)
            except (TypeError, ValueError):
                continue
            if candidate_details.get("checked_channel_id") == (self.settings.publisher_channel_id):
                validation = candidate
                break

        last_verified_at = (
            last_verified.created_at.isoformat() if last_verified is not None else None
        )
        if validation is None:
            return {
                "state": "unchecked",
                "valid": None,
                "detail": "No saved-session check has been recorded yet.",
                "publisher": self.publisher_name,
                "checked_at": None,
                "stale": False,
                "stale_after_hours": 24,
                "checks": {},
                "last_verified_publish_at": last_verified_at,
            }

        details = json.loads(validation.details_json)
        valid = bool(details.get("valid"))
        checked_at = validation.created_at
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        stale = valid and datetime.now(UTC) - checked_at > stale_after
        raw_checks = details.get("checks")
        checks = (
            {
                str(label): bool(passed)
                for label, passed in raw_checks.items()
                if isinstance(label, str) and isinstance(passed, bool)
            }
            if isinstance(raw_checks, dict)
            else {}
        )
        return {
            "state": "stale" if stale else ("connected" if valid else "needs_attention"),
            "valid": valid,
            "detail": str(details.get("detail") or "Publisher connection status recorded."),
            "publisher": str(details.get("publisher") or self.publisher_name),
            "checked_at": checked_at.isoformat(),
            "stale": stale,
            "stale_after_hours": 24,
            "checks": checks,
            "last_verified_publish_at": last_verified_at,
        }

    def prepare_assisted_batch(self, proposal_ids: list[int]) -> AssistedPreparation:
        """Validate exact Lineup payloads without creating queue or browser work."""
        for proposal_id in proposal_ids:
            validate_database_id(proposal_id, name="proposal_id")
        unique_ids = list(dict.fromkeys(proposal_ids))
        if not unique_ids:
            raise ValueError("select at least one Lineup post to prepare")
        preflights = [self._publishing_preflight(proposal_id) for proposal_id in unique_ids]
        preflights.sort(key=lambda result: datetime.fromisoformat(result.post.planned_publish_at))
        with self.database.session() as session:
            audit(
                session,
                "assisted_workspace_prepared",
                "publisher",
                None,
                {
                    "proposal_ids": [result.post.proposal_id for result in preflights],
                    "network_action": False,
                    "queue_action": False,
                },
            )
        return AssistedPreparation(
            channel_name=self.settings.channel_name,
            channel_id=self.settings.publisher_channel_id,
            timezone=self.settings.timezone,
            youtube_url=self.settings.publisher_channel_url,
            items=[
                AssistedPost(
                    proposal_id=result.post.proposal_id,
                    planned_publish_at=result.post.planned_publish_at,
                    caption=result.post.caption,
                    image_url=result.image_url,
                    rights_status=result.rights_status,
                    warnings=result.warnings,
                )
                for result in preflights
            ],
        )

    async def prepare_attempt(self, proposal_id: int) -> PublishPreparation:
        validate_database_id(proposal_id, name="proposal_id")
        self._require_enabled()
        status = await self._validated_adapter_session(source="publish_preparation")
        if not status.valid:
            raise ValueError(status.detail)
        post, payload_hash = self._prepared_post(proposal_id)
        token = secrets.token_urlsafe(32)
        token_hash = self._token_hash(token)
        now = datetime.now(UTC)
        expires = now + timedelta(minutes=self.settings.publisher_confirmation_ttl_minutes)

        def insert_preparation() -> int:
            with self.database.session() as session:
                unsettled = self._unsettled_attempts(session, proposal_id)
                unknown = next(
                    (
                        attempt
                        for attempt in unsettled
                        if attempt_status_of(attempt) is PublishAttemptStatus.UNKNOWN
                    ),
                    None,
                )
                if unknown is not None:
                    raise ValueError(
                        f"publish attempt {unknown.id} for proposal {proposal_id} is in an "
                        "unknown state; verify the post on YouTube and resolve that attempt "
                        "before scheduling it again"
                    )
                active = next(
                    (
                        attempt
                        for attempt in unsettled
                        if attempt_status_of(attempt) in ATTEMPT_ACTIVE_STATUSES
                    ),
                    None,
                )
                if active is not None:
                    raise ValueError(
                        f"publish attempt {active.id} for proposal {proposal_id} is already "
                        f"{attempt_status_of(active).value}; finish or resolve that attempt "
                        "before preparing another scheduling confirmation"
                    )
                for attempt in unsettled:
                    if attempt_status_of(attempt) is not PublishAttemptStatus.PREPARED:
                        continue
                    self._supersede_pre_submission_attempt(session, attempt, now=now)
                attempt = PublishAttempt(
                    proposal_id=proposal_id,
                    publisher=self.publisher_name,
                    status=PublishAttemptStatus.PREPARED.value,
                    confirmation_token_hash=token_hash,
                    payload_hash=payload_hash,
                    planned_publish_at=post.planned_publish_at,
                    expires_at=expires,
                )
                session.add(attempt)
                session.flush()
                attempt_id = attempt.id
                audit(
                    session,
                    "youtube_publish_prepared",
                    "proposal",
                    proposal_id,
                    {
                        "attempt_id": attempt.id,
                        "expires_at": expires.isoformat(),
                        "network_submission": False,
                    },
                )
                return attempt_id

        attempt_id = self._with_live_attempt_conflict_retry(insert_preparation)
        return PublishPreparation(
            attempt_id=attempt_id,
            proposal_id=proposal_id,
            status=PublishAttemptStatus.PREPARED.value,
            confirmation_token=token,
            confirmation_phrase=self.confirmation_phrase(proposal_id),
            expires_at=expires,
            planned_publish_at=post.planned_publish_at,
            caption=post.caption,
            local_image_path=post.local_image_path,
            channel_name=self.settings.channel_name,
        )

    def _record_browser_schedule_outcome(
        self,
        attempt_id: int,
        receipt: BrowserScheduleReceipt | None,
        error: BaseException | None,
    ) -> PublishResult:
        if error is not None:
            self._record_failure(attempt_id, str(error))
            raise error
        if receipt is None:
            detail = "publisher browser operation returned no receipt"
            self._record_failure(attempt_id, detail)
            raise RuntimeError(detail)
        if not receipt.submitted:
            detail = "publisher adapter returned without a confirmed submission attempt"
            self._record_failure(attempt_id, detail)
            raise RuntimeError(detail)
        return self._record_receipt(attempt_id, receipt)

    async def confirm_schedule(
        self,
        attempt_id: int,
        *,
        confirmation_token: str,
        confirmation_phrase: str,
    ) -> PublishResult:
        validate_database_id(attempt_id, name="attempt_id")
        self._require_enabled()
        if not self._confirm_lock.acquire(blocking=False):
            raise ValueError("another YouTube scheduling confirmation is already running")
        lease_holder: _BrowserLeaseHolder | None = None
        try:
            lease_holder = _BrowserLeaseHolder(await self._acquire_browser_lease_async(attempt_id))
            post = self._consume_confirmation(
                attempt_id,
                confirmation_token=confirmation_token,
                confirmation_phrase=confirmation_phrase,
            )

            def settle_detached(
                receipt: BrowserScheduleReceipt | None,
                outcome_error: BaseException | None,
            ) -> None:
                self._record_browser_schedule_outcome(attempt_id, receipt, outcome_error)

            cancelled, receipt, error, detached = await _browser_operation_outcome(
                self.adapter.schedule(post),
                lease_holder=lease_holder,
                settle_detached=settle_detached,
            )
            if detached:
                raise asyncio.CancelledError()
            try:
                result = self._record_browser_schedule_outcome(attempt_id, receipt, error)
            except BaseException as exc:
                if cancelled:
                    raise asyncio.CancelledError() from exc
                raise
            if cancelled:
                raise asyncio.CancelledError()
            return result
        finally:
            if lease_holder is not None:
                lease_holder.release()
            self._confirm_lock.release()

    def queue_attempt(
        self,
        proposal_id: int,
        *,
        trigger: str = "explicit_lineup_action",
    ) -> dict[str, object]:
        """Persist an explicit Lineup scheduling request without waiting for the browser."""
        validate_database_id(proposal_id, name="proposal_id")
        self._require_enabled()
        preflight = self._publishing_preflight(proposal_id)
        now = datetime.now(UTC)

        def insert_attempt() -> dict[str, object]:
            with self.database.session() as session:
                attempt = self._queue_preflight_in_session(
                    session,
                    preflight,
                    trigger=trigger,
                    now=now,
                )
                return self._attempt_dict(attempt)

        return self._with_live_attempt_conflict_retry(insert_attempt)

    def queue_attempts(self, proposal_ids: list[int]) -> list[dict[str, object]]:
        """Validate an ordered Lineup batch before persisting any queue requests."""
        for proposal_id in proposal_ids:
            validate_database_id(proposal_id, name="proposal_id")
        unique_ids = list(dict.fromkeys(proposal_ids))
        self._require_enabled()
        preflights = [self._publishing_preflight(proposal_id) for proposal_id in unique_ids]
        now = datetime.now(UTC)

        def insert_attempts() -> list[dict[str, object]]:
            with self.database.session() as session:
                attempts = [
                    self._queue_preflight_in_session(
                        session,
                        preflight,
                        trigger="human_lineup_push",
                        now=now,
                    )
                    for preflight in preflights
                ]
                return [self._attempt_dict(attempt) for attempt in attempts]

        return self._with_live_attempt_conflict_retry(insert_attempts)

    @staticmethod
    def _supersede_pre_submission_attempt(
        session: Session,
        attempt: PublishAttempt,
        *,
        now: datetime,
    ) -> None:
        """Supersede only if the live row still matches this worker's read.

        The conditional UPDATE must reach SQLite before this transaction's first
        flush. Otherwise a worker that read `prepared` before another process
        claimed submission could overwrite `submitting` with its stale ORM row.
        """
        current = attempt_status_of(attempt)
        if current not in ATTEMPT_PRE_SUBMISSION_STATUSES:
            raise StalePublishAttempt(
                f"publish attempt {attempt.id} changed before it could be superseded"
            )
        require_attempt_transition(current, PublishAttemptStatus.SUPERSEDED)
        row_matches = [
            PublishAttempt.id == attempt.id,
            PublishAttempt.status == current.value,
            PublishAttempt.submitted_at.is_(None),
        ]
        if current is PublishAttemptStatus.BLOCKED_SESSION:
            row_matches.append(PublishAttempt.completed_at.is_not(None))
        else:
            row_matches.append(PublishAttempt.completed_at.is_(None))
        with session.no_autoflush:
            transition_attempt(attempt, PublishAttemptStatus.SUPERSEDED, now=now)
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(PublishAttempt)
                    .where(*row_matches)
                    .values(
                        status=PublishAttemptStatus.SUPERSEDED.value,
                        completed_at=now,
                    )
                ),
            )
        if result.rowcount != 1:
            raise StalePublishAttempt(
                f"publish attempt {attempt.id} changed before it could be superseded"
            )

    def _with_live_attempt_conflict_retry(self, operation: Callable[[], T]) -> T:
        """Re-read the winner after losing the database live-slot race.

        SQLite partial unique indexes serialize competing INSERTs even when both
        transactions read an empty slot before either one wrote. The losing
        transaction must be rolled back before it can see the winner, so the
        retry is the whole small queue/prepare transaction rather than a repeat
        of only the INSERT.
        """
        for conflict_retry in range(3):
            try:
                return operation()
            except IntegrityError as exc:
                if not self._is_live_attempt_conflict(exc) or conflict_retry == 2:
                    raise
                logger.info("retrying publish attempt insert after live-slot conflict")
        raise RuntimeError("publish attempt conflict retry did not run")

    @staticmethod
    def _is_live_attempt_conflict(exc: IntegrityError) -> bool:
        message = str(exc.orig or exc)
        return "uq_publish_attempts_live_proposal_publisher" in message or (
            "publish_attempts.proposal_id" in message and "publish_attempts.publisher" in message
        )

    def _conditional_attempt_transition(
        self,
        session: Session,
        attempt_id: int,
        expected: PublishAttemptStatus,
        new: PublishAttemptStatus,
        *,
        now: datetime,
        values: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically move one well-formed attempt row, or lose without writing.

        The expected-state predicates are part of the UPDATE itself, so a worker
        that validated an older read cannot overwrite a newer committed state in
        another Runway process. Corrupt rows do not match the derived timestamp
        predicates and remain fail-closed UNKNOWN rows.
        """
        require_attempt_transition(expected, new)
        where = [
            PublishAttempt.id == attempt_id,
            PublishAttempt.publisher == self.publisher_name,
            PublishAttempt.status == expected.value,
        ]
        if expected in ATTEMPT_REACHED_SUBMISSION_STATUSES:
            where.append(PublishAttempt.submitted_at.is_not(None))
        else:
            where.append(PublishAttempt.submitted_at.is_(None))
        if expected in ATTEMPT_COMPLETED_STATUSES:
            where.append(PublishAttempt.completed_at.is_not(None))
        else:
            where.append(PublishAttempt.completed_at.is_(None))

        assignments: dict[str, Any] = {
            "status": new.value,
            "completed_at": now if new in ATTEMPT_COMPLETED_STATUSES else None,
        }
        if new is PublishAttemptStatus.SUBMITTING:
            assignments["submitted_at"] = now
        if values:
            assignments.update(values)
        result = cast(
            CursorResult[Any],
            session.execute(
                update(PublishAttempt)
                .where(*where)
                .values(**assignments)
                .execution_options(synchronize_session=False)
            ),
        )
        return result.rowcount == 1

    @staticmethod
    def _refresh_attempt(session: Session, attempt: PublishAttempt) -> None:
        session.refresh(attempt)

    @staticmethod
    def _proposal_evidence_assignments(
        receipt: BrowserScheduleReceipt,
        *,
        verified: bool,
        now: datetime,
    ) -> dict[str, Any]:
        """Evidence a submission outcome may add without replacing committed evidence."""
        assignments: dict[str, Any] = {}
        if receipt.external_id:
            assignments["external_post_id"] = func.coalesce(
                Proposal.external_post_id,
                receipt.external_id,
            )
        if receipt.external_url:
            assignments["external_post_url"] = func.coalesce(
                Proposal.external_post_url,
                receipt.external_url,
            )
        if verified:
            assignments["scheduled_verified_at"] = func.coalesce(
                Proposal.scheduled_verified_at,
                now,
            )
        return assignments

    @staticmethod
    def _conditional_proposal_transition(
        session: Session,
        proposal_id: int,
        expected: ProposalStatus,
        new: ProposalStatus,
        *,
        values: dict[str, Any],
    ) -> bool:
        """Move a proposal only while its committed status still matches."""
        require_transition(expected, new)
        assignments = {"status": new.value, **values}
        result = cast(
            CursorResult[Any],
            session.execute(
                update(Proposal)
                .where(
                    Proposal.id == proposal_id,
                    Proposal.status == expected.value,
                )
                .values(**assignments)
                .execution_options(synchronize_session=False)
            ),
        )
        return result.rowcount == 1

    def _apply_submission_outcome_to_proposal(
        self,
        session: Session,
        proposal_id: int,
        receipt: BrowserScheduleReceipt,
        *,
        attempt_id: int | None,
        now: datetime,
        source: str,
        evidence_details: dict[str, object] | None = None,
    ) -> tuple[str, str]:
        """Apply a verified/unverified outcome without overwriting a newer state.

        Proposal status writes are compare-and-set UPDATEs rather than writes of
        an ORM object read before the external browser/verification wait. A
        positive outcome may still complete the normal publish-unverified ->
        externally-scheduled verification path, while a negative outcome never
        regresses already confirmed external state. Conflicting or late evidence
        is audited instead of being lost.
        """
        target = (
            ProposalStatus.EXTERNALLY_SCHEDULED
            if receipt.verified
            else ProposalStatus.PUBLISH_UNVERIFIED
        )
        transition_sources = (
            (
                ProposalStatus.PUBLISHING,
                ProposalStatus.PUBLISH_UNVERIFIED,
            )
            if receipt.verified
            else (ProposalStatus.PUBLISHING,)
        )
        evidence_assignments = self._proposal_evidence_assignments(
            receipt,
            verified=receipt.verified,
            now=now,
        )
        old_status: ProposalStatus | None = None
        for expected in transition_sources:
            if self._conditional_proposal_transition(
                session,
                proposal_id,
                expected,
                target,
                values=evidence_assignments,
            ):
                old_status = expected
                break

        proposal = session.get(Proposal, proposal_id)
        if proposal is None:
            raise LookupError(f"proposal {proposal_id} not found")
        resolution = "conflicting"
        if old_status is not None:
            session.refresh(proposal)
            resolution = "transitioned"
            session.add(
                ProposalEvent(
                    proposal_id=proposal.id,
                    event_type=(
                        "youtube_schedule_verified"
                        if receipt.verified
                        else "youtube_submission_unverified"
                    ),
                    old_value_json=json.dumps({"status": old_status.value}),
                    new_value_json=json.dumps(
                        {
                            "status": target.value,
                            "attempt_id": attempt_id,
                            "external_id": receipt.external_id,
                            "source": source,
                            **(evidence_details or {}),
                        }
                    ),
                )
            )
        elif proposal.status == target.value:
            resolution = "confirmed"
            if evidence_assignments:
                evidence_result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(Proposal)
                        .where(
                            Proposal.id == proposal_id,
                            Proposal.status == target.value,
                        )
                        .values(**evidence_assignments)
                        .execution_options(synchronize_session=False)
                    ),
                )
                if evidence_result.rowcount == 1:
                    session.refresh(proposal)
                else:
                    session.refresh(proposal)
                    if proposal.status != target.value:
                        resolution = "conflicting"

        details: dict[str, object] = {
            "attempt_id": attempt_id,
            "source": source,
            "resolution": resolution,
            "verified": receipt.verified,
            "external_id": receipt.external_id,
            "external_url": receipt.external_url,
            "screenshots": receipt.screenshot_paths,
            "detail": receipt.detail[:2000],
        }
        if source == "verification":
            details["recovery_check"] = True
        if evidence_details:
            details.update(evidence_details)
        if resolution == "conflicting":
            details["committed_status"] = proposal.status
            event_type = f"youtube_conflicting_{source}"
        else:
            event_type = (
                "youtube_schedule_verified" if receipt.verified else "youtube_submission_unverified"
            )
        audit(
            session,
            event_type,
            "proposal",
            proposal.id,
            details,
        )
        return proposal.status, resolution

    def _unsettled_attempts(self, session: Session, proposal_id: int) -> list[PublishAttempt]:
        return list(
            session.scalars(
                select(PublishAttempt)
                .where(
                    PublishAttempt.proposal_id == proposal_id,
                    PublishAttempt.publisher == self.publisher_name,
                    publish_attempt_may_be_unsettled(),
                )
                .order_by(desc(PublishAttempt.id))
            ).all()
        )

    def _queue_preflight_in_session(
        self,
        session: Session,
        preflight: PublishingPreflight,
        *,
        trigger: str,
        now: datetime,
    ) -> PublishAttempt:
        proposal_id = preflight.post.proposal_id
        self.recover_interrupted_attempts(session)
        unsettled = self._unsettled_attempts(session, proposal_id)
        # Fail closed: a row resolving to UNKNOWN may be a corrupt pending or
        # in-flight submission; queueing a fresh attempt beside it could
        # double-schedule the post on YouTube.
        unknown = next(
            (
                attempt
                for attempt in unsettled
                if attempt_status_of(attempt) is PublishAttemptStatus.UNKNOWN
            ),
            None,
        )
        if unknown is not None:
            raise ValueError(
                f"publish attempt {unknown.id} for proposal {proposal_id} is in an "
                "unknown state; verify the post on YouTube and resolve that attempt "
                "before scheduling it again"
            )
        # Queued and submitting rows occupy the submission slot. A session-
        # blocked row does too: returning it is idempotent and keeps the queue
        # paused instead of creating a second live row beside it.
        existing = next(
            (
                attempt
                for attempt in unsettled
                if attempt_status_of(attempt) in ATTEMPT_ACTIVE_STATUSES
            ),
            None,
        )
        if existing is not None:
            return existing
        for prepared in session.scalars(
            select(PublishAttempt).where(
                PublishAttempt.proposal_id == proposal_id,
                PublishAttempt.publisher == self.publisher_name,
                PublishAttempt.status == PublishAttemptStatus.PREPARED.value,
            )
        ):
            if attempt_status_of(prepared) is not PublishAttemptStatus.PREPARED:
                continue
            self._supersede_pre_submission_attempt(session, prepared, now=now)
        attempt = PublishAttempt(
            proposal_id=proposal_id,
            publisher=self.publisher_name,
            status=PublishAttemptStatus.QUEUED.value,
            confirmation_token_hash=self._token_hash(secrets.token_urlsafe(32)),
            payload_hash=preflight.payload_hash,
            planned_publish_at=preflight.post.planned_publish_at,
            expires_at=now + timedelta(days=1),
        )
        session.add(attempt)
        session.flush()
        audit(
            session,
            "youtube_publish_queued",
            "proposal",
            proposal_id,
            {
                "attempt_id": attempt.id,
                "planned_publish_at": preflight.post.planned_publish_at,
                "trigger": trigger,
            },
        )
        return attempt

    def next_queued_attempt_id(self) -> int | None:
        with self.database.session() as session:
            return session.scalar(
                select(PublishAttempt.id)
                .where(
                    PublishAttempt.publisher == self.publisher_name,
                    PublishAttempt.status == PublishAttemptStatus.QUEUED.value,
                    PublishAttempt.submitted_at.is_(None),
                    PublishAttempt.completed_at.is_(None),
                )
                .order_by(PublishAttempt.id)
                .limit(1)
            )

    def blocked_session_pause_reason(self, session: Session) -> str | None:
        blocked = next(
            (
                attempt
                for attempt in session.scalars(
                    select(PublishAttempt)
                    .join(Proposal, Proposal.id == PublishAttempt.proposal_id)
                    .where(
                        PublishAttempt.publisher == self.publisher_name,
                        PublishAttempt.status == PublishAttemptStatus.BLOCKED_SESSION.value,
                        Proposal.status == ProposalStatus.INTERNALLY_SCHEDULED.value,
                    )
                    .order_by(PublishAttempt.id.desc())
                ).all()
                if attempt_status_of(attempt) is PublishAttemptStatus.BLOCKED_SESSION
            ),
            None,
        )
        if blocked is None:
            return None
        return (
            blocked.error_summary
            or "The publisher session needs attention before scheduling can continue."
        )

    def requeue_blocked_session_attempts(self) -> int:
        """Retry only attempts that stopped before the YouTube composer was touched."""
        self._require_enabled()
        now = datetime.now(UTC)
        requeued = 0
        with self.database.session() as session:
            attempts = session.scalars(
                select(PublishAttempt)
                .where(
                    PublishAttempt.publisher == self.publisher_name,
                    PublishAttempt.status == PublishAttemptStatus.BLOCKED_SESSION.value,
                )
                .order_by(PublishAttempt.id)
            ).all()
            for attempt in attempts:
                if attempt_status_of(attempt) is not PublishAttemptStatus.BLOCKED_SESSION:
                    continue
                proposal = session.get(Proposal, attempt.proposal_id)
                newer_attempts = session.scalars(
                    select(PublishAttempt).where(
                        PublishAttempt.proposal_id == attempt.proposal_id,
                        PublishAttempt.publisher == self.publisher_name,
                        PublishAttempt.id > attempt.id,
                    )
                ).all()
                # Terminal legacy duplicates are history, not active retry work;
                # only a newer unfinished or corrupt row keeps the resume closed.
                newer_blocking_work = any(
                    attempt_blocks_new_work(newer_attempt) for newer_attempt in newer_attempts
                )
                if (
                    proposal is None
                    or proposal.status != ProposalStatus.INTERNALLY_SCHEDULED.value
                    or newer_blocking_work
                ):
                    continue
                claimed = self._conditional_attempt_transition(
                    session,
                    attempt.id,
                    PublishAttemptStatus.BLOCKED_SESSION,
                    PublishAttemptStatus.QUEUED,
                    now=now,
                    values={
                        "error_summary": None,
                        "expires_at": now + timedelta(days=1),
                    },
                )
                if not claimed:
                    continue
                self._refresh_attempt(session, attempt)
                requeued += 1
                audit(
                    session,
                    "youtube_queue_resumed",
                    "proposal",
                    proposal.id,
                    {"attempt_id": attempt.id, "trigger": "human_resume_after_sign_in"},
                )
        return requeued

    def recover_interrupted_attempts(self, session: Session) -> int:
        """Settle `submitting` rows a crash left behind as `submitted_unverified`.

        A live submission keeps the row `submitting` for seconds to a few
        minutes, so only rows older than INTERRUPTED_SUBMISSION_GRACE are
        touched; `_confirm_lock` (held for the whole in-process submission
        window) additionally excludes work this process is still finishing.
        The leftover's outcome is unknowable — the same uncertainty a
        `submitted_unverified` receipt records — so it is never re-executed
        (that could double-schedule the post on YouTube) and it no longer
        counts as queue work, which keeps the lineup moving; only the human
        verify path can move the proposal forward.
        """
        if not self._confirm_lock.acquire(blocking=False):
            return 0
        try:
            now = datetime.now(UTC)
            stale_before = now - INTERRUPTED_SUBMISSION_GRACE
            active_lease = session.get(PublisherBrowserLease, self.publisher_name)
            leased_attempt_id = (
                active_lease.attempt_id
                if active_lease is not None
                and _live_browser_lease_expiry(
                    active_lease.expires_at_epoch,
                    time.time(),
                    active_lease.heartbeat_at,
                )
                else None
            )
            attempts = session.scalars(
                select(PublishAttempt)
                .where(
                    PublishAttempt.publisher == self.publisher_name,
                    PublishAttempt.status == PublishAttemptStatus.SUBMITTING.value,
                    PublishAttempt.submitted_at <= stale_before,
                )
                .order_by(PublishAttempt.id)
            ).all()
            recovered = 0
            for attempt in attempts:
                if attempt_status_of(attempt) is not PublishAttemptStatus.SUBMITTING:
                    continue
                if leased_attempt_id == attempt.id:
                    # A fresh cross-process lease heartbeat proves the browser worker is
                    # still alive even when a slow submission is older than the crash
                    # recovery grace. Treating it as interrupted would be a false positive.
                    continue
                proposal = session.get(Proposal, attempt.proposal_id)
                claimed = self._conditional_attempt_transition(
                    session,
                    attempt.id,
                    PublishAttemptStatus.SUBMITTING,
                    PublishAttemptStatus.SUBMITTED_UNVERIFIED,
                    now=now,
                    values={"error_summary": INTERRUPTED_SUBMISSION_ERROR},
                )
                if not claimed:
                    continue
                self._refresh_attempt(session, attempt)
                recovered += 1
                if proposal is not None and proposal.status == ProposalStatus.PUBLISHING.value:
                    require_transition(proposal.status, ProposalStatus.PUBLISH_UNVERIFIED)
                    proposal.status = ProposalStatus.PUBLISH_UNVERIFIED.value
                    session.add(
                        ProposalEvent(
                            proposal_id=proposal.id,
                            event_type="youtube_submission_interrupted",
                            old_value_json=json.dumps({"status": ProposalStatus.PUBLISHING.value}),
                            new_value_json=json.dumps(
                                {
                                    "status": ProposalStatus.PUBLISH_UNVERIFIED.value,
                                    "attempt_id": attempt.id,
                                }
                            ),
                        )
                    )
                audit(
                    session,
                    "youtube_submission_interrupted",
                    "proposal",
                    attempt.proposal_id,
                    {"attempt_id": attempt.id},
                )
            if recovered:
                session.flush()
            return recovered
        finally:
            self._confirm_lock.release()

    async def process_queued_attempt(self, attempt_id: int) -> PublishResult:
        """Schedule one explicitly queued Lineup item; callers serialize the queue."""
        validate_database_id(attempt_id, name="attempt_id")
        self._require_enabled()
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                raise LookupError(f"publish attempt {attempt_id} not found")
            if attempt_status_of(attempt) is not PublishAttemptStatus.QUEUED:
                raise StalePublishAttempt(
                    f"publish attempt {attempt_id} was superseded before submission"
                )
        await self._acquire_confirm_lock()
        lease_holder: _BrowserLeaseHolder | None = None
        try:
            lease_holder = _BrowserLeaseHolder(await self._acquire_browser_lease_async(attempt_id))
            with self.database.session() as session:
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt is None:
                    raise LookupError(f"publish attempt {attempt_id} not found")
                if attempt_status_of(attempt) is not PublishAttemptStatus.QUEUED:
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was superseded before submission"
                    )
                blocked_reason = self.blocked_session_pause_reason(session)
                if blocked_reason is not None:
                    raise ValueError(blocked_reason)

            def settle_detached_validation(
                result: PublisherSessionStatus | None,
                outcome_error: BaseException | None,
            ) -> None:
                try:
                    status = self._record_adapter_session_outcome(
                        result,
                        outcome_error,
                        source="queue_preflight",
                    )
                except BaseException as exc:
                    self._record_preflight_failure(
                        attempt_id,
                        f"{type(exc).__name__}: {exc}",
                    )
                    raise
                if not status.valid:
                    self._record_preflight_failure(attempt_id, status.detail)

            try:
                session_status = await self._validated_adapter_session(
                    source="queue_preflight",
                    serialize_browser=False,
                    lease_holder=lease_holder,
                    detached_settlement=settle_detached_validation,
                )
            except Exception as exc:
                # A failed session check (including a Google challenge, which
                # Runway never handles itself) happens before the composer is
                # touched. Persist it as a session block so the queue stays
                # paused until a human resolves it and explicitly resumes.
                if not self._record_preflight_failure(
                    attempt_id,
                    f"{type(exc).__name__}: {exc}",
                ):
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was claimed before preflight failed"
                    ) from exc
                raise
            if not session_status.valid:
                if not self._record_preflight_failure(attempt_id, session_status.detail):
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was claimed before preflight failed"
                    )
                raise ValueError(session_status.detail)
            post = self._consume_queued_attempt(attempt_id)

            def settle_detached_schedule(
                receipt: BrowserScheduleReceipt | None,
                outcome_error: BaseException | None,
            ) -> None:
                self._record_browser_schedule_outcome(attempt_id, receipt, outcome_error)

            cancelled, receipt, error, detached = await _browser_operation_outcome(
                self.adapter.schedule(post),
                lease_holder=lease_holder,
                settle_detached=settle_detached_schedule,
            )
            if detached:
                raise asyncio.CancelledError()
            try:
                result = self._record_browser_schedule_outcome(attempt_id, receipt, error)
            except BaseException as exc:
                if cancelled:
                    raise asyncio.CancelledError() from exc
                raise
            if cancelled:
                raise asyncio.CancelledError()
            return result
        finally:
            if lease_holder is not None:
                lease_holder.release()
            self._confirm_lock.release()

    async def update_lineup(
        self,
        proposal_id: int,
        *,
        final_caption: str | None,
        new_scheduled_publish_at: datetime | None = None,
        new_date: date | None = None,
    ) -> dict[str, object]:
        """Edit local desired state only, swapping occupied daily slots when needed."""
        validate_database_id(proposal_id, name="proposal_id")
        if not self._confirm_lock.acquire(blocking=False):
            raise ValueError("another YouTube or Lineup operation is already running")
        try:
            with self.database.session() as session:
                proposal = session.get(Proposal, proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {proposal_id} not found")
                self._require_lineup_mutable(
                    proposal,
                    allow_overdue_internal=(
                        new_scheduled_publish_at is not None or new_date is not None
                    ),
                )
                current = self._lineup_post(session, proposal)
                old_caption = proposal.final_caption
                cleaned_caption = (
                    final_caption.strip() if final_caption is not None else old_caption
                )
                if not cleaned_caption:
                    raise ValueError("caption cannot be empty")

                current_slot = datetime.fromisoformat(current.planned_publish_at)
                channel = get_channel(session, self.settings.channel_handle)
                channel_id = channel.id
                timezone_name = channel.timezone
                timezone = ZoneInfo(timezone_name)
                target_slot = current_slot
                if new_scheduled_publish_at is not None and new_date is not None:
                    raise ValueError("send either a full timestamp or legacy new_date, not both")
                if new_scheduled_publish_at is not None:
                    target_slot = self._validate_channel_timestamp(
                        new_scheduled_publish_at,
                        timezone,
                    )
                elif new_date is not None:
                    current_local = current_slot.astimezone(timezone)
                    target_slot = datetime(
                        new_date.year,
                        new_date.month,
                        new_date.day,
                        current_local.hour,
                        current_local.minute,
                        current_local.second,
                        tzinfo=timezone,
                    )
                    target_slot = self._validate_channel_timestamp(target_slot, timezone)
                if target_slot.astimezone(UTC) <= datetime.now(UTC) + timedelta(minutes=5):
                    raise ValueError("Lineup times must be at least five minutes in the future")

                target_date = target_slot.astimezone(timezone).date()
                occupant = None
                if target_slot.isoformat() != current.planned_publish_at:
                    possible_occupants = session.scalars(
                        select(Proposal).where(
                            Proposal.id != proposal.id,
                            Proposal.channel_id == proposal.channel_id,
                            Proposal.scheduled_publish_at.is_not(None),
                            Proposal.status.in_(sorted(RESERVING_PROPOSAL_STATUSES)),
                        )
                    ).all()
                    target_occupants = [
                        item
                        for item in possible_occupants
                        if item.scheduled_publish_at
                        and datetime.fromisoformat(item.scheduled_publish_at)
                        .astimezone(timezone)
                        .date()
                        == target_date
                    ]
                    if len(target_occupants) > 1:
                        raise ValueError(
                            "the target date contains multiple active RunWay posts; "
                            "resolve the Lineup conflict before moving another post"
                        )
                    occupant = target_occupants[0] if target_occupants else None
                if occupant is not None:
                    if current_slot.astimezone(UTC) <= datetime.now(UTC) + timedelta(minutes=5):
                        raise ValueError(
                            "an overdue Lineup post can only move to an empty future date"
                        )
                    self._require_lineup_mutable(occupant)

                if (
                    cleaned_caption == old_caption
                    and target_slot.isoformat() == current.planned_publish_at
                ):
                    raise ValueError("nothing changed")

                records: list[dict[str, object]] = [
                    {
                        "id": proposal.id,
                        "status": proposal.status,
                        "current": current,
                        "updated": current.model_copy(
                            update={
                                "caption": cleaned_caption,
                                "planned_publish_at": target_slot.isoformat(),
                            }
                        ),
                    }
                ]
                if occupant is not None:
                    occupant_current = self._lineup_post(session, occupant)
                    records.append(
                        {
                            "id": occupant.id,
                            "status": occupant.status,
                            "current": occupant_current,
                            "updated": occupant_current.model_copy(
                                update={"planned_publish_at": current.planned_publish_at}
                            ),
                        }
                    )

            now = datetime.now(UTC)
            with self.database.immediate_session() as session:
                active_slots = synchronize_lineup_slot_claims(
                    session,
                    channel_id,
                    timezone_name,
                )
                affected_ids = {cast(int, record["id"]) for record in records}
                target_conflicts = [
                    proposal_id
                    for proposal_id, (slot_date, _timestamp) in active_slots.items()
                    if slot_date == target_date and proposal_id not in affected_ids
                ]
                if target_conflicts:
                    raise RuntimeError("Lineup changed concurrently; refresh before trying again")
                moved_entries: list[tuple[Proposal, str]] = []
                for record in records:
                    record_id = cast(int, record["id"])
                    loaded = session.get(Proposal, record_id)
                    current_post = record["current"]
                    updated_post = record["updated"]
                    if loaded is None:
                        raise LookupError(f"proposal {record_id} not found")
                    if not isinstance(current_post, PreparedPost) or not isinstance(
                        updated_post, PreparedPost
                    ):
                        raise RuntimeError("Lineup mutation payload is invalid")
                    if (
                        loaded.status != record["status"]
                        or loaded.scheduled_publish_at != current_post.planned_publish_at
                        or loaded.final_caption != current_post.caption
                    ):
                        raise RuntimeError(
                            "Lineup changed concurrently; refresh before trying again"
                        )

                    old_values = {
                        "final_caption": loaded.final_caption,
                        "scheduled_publish_at": loaded.scheduled_publish_at,
                    }
                    loaded.final_caption = updated_post.caption
                    loaded.scheduled_publish_at = updated_post.planned_publish_at
                    moved_entries.append((loaded, updated_post.planned_publish_at))
                    invalidated = self._invalidate_active_attempts(session, loaded.id, now)
                    session.add(
                        ProposalEvent(
                            proposal_id=loaded.id,
                            event_type=(
                                "lineup_slot_swapped" if len(records) > 1 else "lineup_updated"
                            ),
                            old_value_json=json.dumps(old_values, sort_keys=True),
                            new_value_json=json.dumps(
                                {
                                    "final_caption": loaded.final_caption,
                                    "scheduled_publish_at": loaded.scheduled_publish_at,
                                    "externally_synced": False,
                                },
                                sort_keys=True,
                            ),
                        )
                    )
                    audit(
                        session,
                        "lineup_post_updated",
                        "proposal",
                        loaded.id,
                        {
                            "externally_synced": False,
                            "invalidated_attempts": invalidated,
                            "swapped": len(records) > 1,
                        },
                    )

                replace_lineup_slot_claims(
                    session,
                    moved_entries,
                    timezone_name=timezone_name,
                )

                if cleaned_caption != old_caption:
                    selected = session.get(Proposal, proposal_id)
                    if selected is None:
                        raise LookupError(f"proposal {proposal_id} not found")
                    session.add(
                        CaptionFeedback(
                            proposal_id=selected.id,
                            candidate_image_id=selected.candidate_image_id,
                            verdict="edited",
                            generated_caption=old_caption,
                            preferred_caption=cleaned_caption,
                            preferred_structure=None,
                            reason_codes_json=json.dumps(["human_lineup_edit"]),
                            image_verdict="good",
                            note="Edited after acceptance in Lineup.",
                        )
                    )

            return {
                "proposal_id": proposal_id,
                "affected_proposal_ids": [cast(int, record["id"]) for record in records],
                "swapped_with": cast(int, records[1]["id"]) if len(records) > 1 else None,
                "externally_synced": False,
                "ready_for_explicit_action": True,
                "requeue_proposal_ids": [],
            }
        finally:
            self._confirm_lock.release()

    async def remove_from_lineup(self, proposal_id: int) -> dict[str, object]:
        """Cancel one unsubmitted local Lineup slot without touching YouTube."""
        validate_database_id(proposal_id, name="proposal_id")
        if not self._confirm_lock.acquire(blocking=False):
            raise ValueError("another YouTube or Lineup operation is already running")
        try:
            with self.database.session() as session:
                proposal = session.get(Proposal, proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {proposal_id} not found")
                self._require_lineup_mutable(proposal, allow_overdue_internal=True)
                current = self._lineup_post(session, proposal)
                original_status = proposal.status

            now = datetime.now(UTC)
            with self.database.immediate_session() as session:
                proposal = session.get(Proposal, proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {proposal_id} not found")
                if (
                    proposal.status != original_status
                    or proposal.scheduled_publish_at != current.planned_publish_at
                    or proposal.final_caption != current.caption
                ):
                    raise RuntimeError("Lineup changed concurrently; refresh before trying again")
                old_slot = proposal.scheduled_publish_at
                require_transition(proposal.status, ProposalStatus.CANCELLED)
                proposal.status = ProposalStatus.CANCELLED.value
                release_lineup_slot_claim(session, proposal.id)
                proposal.scheduled_publish_at = None
                invalidated = self._invalidate_active_attempts(session, proposal.id, now)
                session.add(
                    ProposalEvent(
                        proposal_id=proposal.id,
                        event_type="lineup_post_removed",
                        old_value_json=json.dumps(
                            {
                                "status": original_status,
                                "scheduled_publish_at": old_slot,
                            },
                            sort_keys=True,
                        ),
                        new_value_json=json.dumps(
                            {
                                "status": ProposalStatus.CANCELLED.value,
                                "scheduled_publish_at": None,
                                "externally_synced": False,
                            },
                            sort_keys=True,
                        ),
                    )
                )
                audit(
                    session,
                    "lineup_post_removed",
                    "proposal",
                    proposal.id,
                    {
                        "externally_synced": False,
                        "invalidated_attempts": invalidated,
                    },
                )
            return {
                "proposal_id": proposal_id,
                "status": ProposalStatus.CANCELLED.value,
                "externally_synced": False,
            }
        finally:
            self._confirm_lock.release()

    async def verify_scheduled_post(self, proposal_id: int) -> VerificationResult:
        validate_database_id(proposal_id, name="proposal_id")
        self._require_enabled()
        post, lineage = self._verification_post(proposal_id)
        receipt = await self._with_browser_lease(lambda: self.adapter.verify(post))
        final_status, detail = self._record_verification_outcome(
            proposal_id,
            receipt,
            lineage,
        )
        return VerificationResult(
            proposal_id=proposal_id,
            verified=receipt.verified,
            status=final_status,
            detail=detail,
        )

    def _record_verification_outcome(
        self,
        proposal_id: int,
        receipt: BrowserScheduleReceipt,
        lineage: VerificationLineage,
    ) -> tuple[str, str]:
        """Settle verification only while its attempt/payload lineage is current.

        The first statement is a same-value UPDATE rather than a read: it starts
        SQLite's write transaction before the lineage is inspected, so a queue
        worker cannot commit a replacement between that inspection and the
        proposal write. Evidence whose lineage changed is preserved on the
        original attempt as late evidence instead of settling the replacement.
        """
        validate_database_id(proposal_id, name="proposal_id")
        now = datetime.now(UTC)
        with self.database.session() as session:
            cast(
                CursorResult[Any],
                session.execute(
                    update(PublishAttempt)
                    .where(PublishAttempt.id == lineage.attempt_id)
                    .values(payload_hash=PublishAttempt.payload_hash)
                    .execution_options(synchronize_session=False)
                ),
            )
            proposal = session.get(Proposal, proposal_id)
            if proposal is None:
                raise LookupError(f"proposal {proposal_id} not found")
            current_attempt = self._latest_attempt_in_session(session, proposal_id)
            stale_reason: str | None = None
            if current_attempt is None:
                stale_reason = "attempt_lineage_missing"
            elif current_attempt.id != lineage.attempt_id:
                stale_reason = "attempt_lineage_changed"
            elif lineage.checked_payload_hash is None:
                stale_reason = "checked_payload_unavailable"
            elif not hmac.compare_digest(
                lineage.checked_payload_hash,
                lineage.attempt_payload_hash,
            ):
                stale_reason = "checked_payload_mismatch"
            elif not hmac.compare_digest(
                current_attempt.payload_hash,
                lineage.attempt_payload_hash,
            ):
                stale_reason = "payload_hash_changed"
            elif attempt_status_of(current_attempt) is PublishAttemptStatus.UNKNOWN:
                stale_reason = "attempt_state_unknown"
            elif attempt_status_of(current_attempt) not in VERIFIABLE_ATTEMPT_STATUSES:
                stale_reason = "attempt_state_not_verifiable"
            elif proposal.status not in VERIFIABLE_PROPOSAL_STATUSES:
                stale_reason = "proposal_state_not_verifiable"
            elif not proposal.scheduled_publish_at:
                stale_reason = "checked_payload_unavailable"

            checked_payload_hash = lineage.checked_payload_hash
            current_checked_payload_hash: str | None = None
            if stale_reason is None and checked_payload_hash is not None:
                _current_post, current_checked_payload_hash = self._current_verification_payload(
                    session,
                    proposal,
                )
                if current_checked_payload_hash is None or not hmac.compare_digest(
                    current_checked_payload_hash,
                    checked_payload_hash,
                ):
                    stale_reason = "checked_payload_changed"

            if stale_reason is not None:
                current_attempt_id = current_attempt.id if current_attempt is not None else None
                current_payload_hash = (
                    current_attempt.payload_hash if current_attempt is not None else None
                )
                original_attempt = session.get(PublishAttempt, lineage.attempt_id)
                extra_details: dict[str, object] = {
                    "expected_attempt_id": lineage.attempt_id,
                    "expected_payload_hash": lineage.attempt_payload_hash,
                    "checked_payload_hash": lineage.checked_payload_hash,
                    "current_checked_payload_hash": current_checked_payload_hash,
                    "current_attempt_id": current_attempt_id,
                    "current_payload_hash": current_payload_hash,
                    "stale_reason": stale_reason,
                }
                if original_attempt is not None:
                    self._record_late_outcome(
                        session,
                        original_attempt,
                        attempt_status_of(original_attempt),
                        kind="verification",
                        detail=receipt.detail,
                        receipt=receipt,
                        extra_details=extra_details,
                    )
                else:
                    audit(
                        session,
                        "youtube_late_verification",
                        "proposal",
                        proposal_id,
                        {
                            "attempt_id": lineage.attempt_id,
                            "attempt_status": "missing",
                            "outcome": (
                                "verified receipt" if receipt.verified else "unverified receipt"
                            ),
                            "detail": receipt.detail[:2000],
                            "verified": receipt.verified,
                            "external_id": receipt.external_id,
                            "external_url": receipt.external_url,
                            "screenshots": receipt.screenshot_paths,
                            **extra_details,
                        },
                    )
                return (
                    proposal.status,
                    "Verification evidence was stale for publish attempt "
                    f"{lineage.attempt_id} and was recorded for review without "
                    f"applying it to the replacement attempt: {receipt.detail}",
                )

            assert current_attempt is not None
            current_attempt_status = attempt_status_of(current_attempt)
            if current_attempt_status is PublishAttemptStatus.SUBMITTING:
                attempt_target = (
                    PublishAttemptStatus.VERIFIED
                    if receipt.verified
                    else PublishAttemptStatus.SUBMITTED_UNVERIFIED
                )
                claimed = self._conditional_attempt_transition(
                    session,
                    lineage.attempt_id,
                    PublishAttemptStatus.SUBMITTING,
                    attempt_target,
                    now=now,
                    values={
                        "external_id": receipt.external_id,
                        "external_url": receipt.external_url,
                        "screenshot_paths_json": json.dumps(receipt.screenshot_paths),
                        "error_summary": None if receipt.verified else receipt.detail[:2000],
                    },
                )
                if not claimed:
                    session.refresh(current_attempt)
                    current_attempt_status = attempt_status_of(current_attempt)
            else:
                claimed = False
            interrupted_recovery_placeholder = (
                current_attempt_status is PublishAttemptStatus.SUBMITTED_UNVERIFIED
                and current_attempt.error_summary == INTERRUPTED_SUBMISSION_ERROR
            )
            settled_during_verification = (
                lineage.attempt_status == PublishAttemptStatus.SUBMITTING.value
                and current_attempt_status is not PublishAttemptStatus.SUBMITTING
                and not interrupted_recovery_placeholder
            )
            if not claimed and settled_during_verification:
                self._record_late_outcome(
                    session,
                    current_attempt,
                    current_attempt_status,
                    kind="verification",
                    detail=receipt.detail,
                    receipt=receipt,
                    extra_details={"payload_hash": lineage.checked_payload_hash},
                )
            final_status, _resolution = self._apply_submission_outcome_to_proposal(
                session,
                proposal_id,
                receipt,
                attempt_id=lineage.attempt_id,
                now=now,
                source="verification",
                evidence_details={"payload_hash": lineage.checked_payload_hash},
            )
            return final_status, receipt.detail

    def attempt_status(self, attempt_id: int) -> dict[str, object]:
        validate_database_id(attempt_id, name="attempt_id")
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                raise LookupError(f"publish attempt {attempt_id} not found")
            return self._attempt_dict(attempt)

    def latest_attempt(self, proposal_id: int) -> dict[str, object] | None:
        validate_database_id(proposal_id, name="proposal_id")
        with self.database.session() as session:
            attempt = session.scalar(
                select(PublishAttempt)
                .where(PublishAttempt.proposal_id == proposal_id)
                .order_by(desc(PublishAttempt.id))
                .limit(1)
            )
            return self._attempt_dict(attempt) if attempt else None

    @staticmethod
    def _require_lineup_mutable(
        proposal: Proposal,
        *,
        allow_overdue_internal: bool = False,
    ) -> None:
        allowed = {
            ProposalStatus.INTERNALLY_SCHEDULED.value,
            ProposalStatus.PUBLISH_FAILED.value,
        }
        if proposal.status not in allowed:
            if proposal.status == ProposalStatus.EXTERNALLY_SCHEDULED.value:
                raise ValueError(
                    "this post is already confirmed on YouTube and is treated as immutable; "
                    "a normal Lineup edit cannot change external content"
                )
            if proposal.status in {
                ProposalStatus.PUBLISHING.value,
                ProposalStatus.PUBLISH_UNVERIFIED.value,
            }:
                raise ValueError(
                    "this post has an in-flight or unverified YouTube action; verify it "
                    "before changing Lineup"
                )
            raise ValueError("only future internally scheduled posts can be changed in Lineup")
        if not proposal.scheduled_publish_at:
            raise ValueError("scheduled proposal has no Lineup slot")
        planned = datetime.fromisoformat(proposal.scheduled_publish_at)
        if planned.tzinfo is None:
            raise ValueError("Lineup time must include a timezone")
        overdue = planned.astimezone(UTC) <= datetime.now(UTC) + timedelta(minutes=5)
        recoverable_local_status = proposal.status in {
            ProposalStatus.INTERNALLY_SCHEDULED.value,
            ProposalStatus.PUBLISH_FAILED.value,
        }
        if overdue and not (allow_overdue_internal and recoverable_local_status):
            raise ValueError("only future Lineup posts can be changed")

    def _lineup_post(self, session: Any, proposal: Proposal) -> PreparedPost:
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        media = session.get(MediaAsset, candidate.media_asset_id) if candidate else None
        if media is None:
            raise ValueError("scheduled proposal has no local image")
        if candidate and candidate.rights_status == "blocked":
            raise ValueError("a blocked image cannot be managed in Lineup")
        path = self.settings.resolved_data_dir / media.local_path
        if not path.is_file():
            raise ValueError("scheduled proposal image is missing from local storage")
        if not proposal.scheduled_publish_at:
            raise ValueError("scheduled proposal has no Lineup slot")
        planned = datetime.fromisoformat(proposal.scheduled_publish_at)
        if planned.tzinfo is None:
            raise ValueError("Lineup time must include a timezone")
        return PreparedPost(
            proposal_id=proposal.id,
            planned_publish_at=proposal.scheduled_publish_at,
            caption=proposal.final_caption,
            local_image_path=str(path),
        )

    @staticmethod
    def _invalidate_active_attempts(session: Any, proposal_id: int, now: datetime) -> int:
        attempts = session.scalars(
            select(PublishAttempt).where(
                PublishAttempt.proposal_id == proposal_id,
                PublishAttempt.status.in_(
                    [state.value for state in ATTEMPT_PRE_SUBMISSION_STATUSES]
                ),
            )
        ).all()
        invalidated = 0
        for attempt in attempts:
            if attempt_status_of(attempt) not in ATTEMPT_PRE_SUBMISSION_STATUSES:
                continue
            YouTubeBrowserPublisher._supersede_pre_submission_attempt(session, attempt, now=now)
            attempt.error_summary = "Superseded by a confirmed Lineup change."
            invalidated += 1
        return invalidated

    def _prepared_post(
        self,
        proposal_id: int,
        *,
        allowed_statuses: set[str] | None = None,
    ) -> tuple[PreparedPost, str]:
        result = self._publishing_preflight(
            proposal_id,
            allowed_statuses=allowed_statuses,
        )
        return result.post, result.payload_hash

    def _latest_attempt_in_session(
        self,
        session: Session,
        proposal_id: int,
    ) -> PublishAttempt | None:
        return session.scalar(
            select(PublishAttempt)
            .where(
                PublishAttempt.proposal_id == proposal_id,
                PublishAttempt.publisher == self.publisher_name,
            )
            .order_by(desc(PublishAttempt.id))
            .limit(1)
        )

    def _verification_post(self, proposal_id: int) -> tuple[PreparedPost, VerificationLineage]:
        """Describe an already-submitted post for the read-only Scheduled-tab check.

        Verification writes nothing to YouTube, so the submit-only gates of
        `_publishing_preflight` (slot at least five minutes away, readable local
        image bytes) do not apply: an unverified post must stay verifiable once
        its slot is near or past. The proposal-status gate and the channel
        timestamp check that the Scheduled-tab date/time match relies on stay.
        The returned lineage binds the outcome to the attempt payload that was
        current before the external wait began.
        """
        validate_database_id(proposal_id, name="proposal_id")
        allowed_statuses = VERIFIABLE_PROPOSAL_STATUSES
        verifiable_attempt_states = VERIFIABLE_ATTEMPT_STATUSES
        with self.database.session() as session:
            proposal = session.get(Proposal, proposal_id)
            if proposal is None:
                raise LookupError(f"proposal {proposal_id} not found")
            if proposal.status not in allowed_statuses:
                raise ValueError("only a submitted YouTube action can be verified")
            attempt = self._latest_attempt_in_session(session, proposal_id)
            if attempt is None:
                raise ValueError("submitted YouTube action has no publish attempt lineage")
            if attempt_status_of(attempt) not in verifiable_attempt_states:
                raise ValueError("latest YouTube publish attempt has no submitted payload lineage")
            if not proposal.scheduled_publish_at:
                raise ValueError("proposal has no assigned daily schedule slot")
            planned = datetime.fromisoformat(proposal.scheduled_publish_at)
            channel = get_channel(session, self.settings.channel_handle)
            self._validate_channel_timestamp(planned, ZoneInfo(channel.timezone))
            post, checked_payload_hash = self._current_verification_payload(session, proposal)
            return post, VerificationLineage(
                attempt_id=attempt.id,
                attempt_payload_hash=attempt.payload_hash,
                attempt_status=attempt_status_of(attempt).value,
                checked_payload_hash=checked_payload_hash,
            )

    def _current_verification_payload(
        self,
        session: Session,
        proposal: Proposal,
    ) -> tuple[PreparedPost, str | None]:
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        media = session.get(MediaAsset, candidate.media_asset_id) if candidate else None
        local_image_path = str(self.settings.resolved_data_dir / media.local_path) if media else ""
        image_sha256: str | None = None
        if media is not None:
            try:
                relative_media = Path(media.local_path).relative_to("media")
                media_root = (self.settings.resolved_data_dir / "media").resolve()
                image_path = (media_root / relative_media).resolve()
                if image_path.is_relative_to(media_root) and image_path.is_file():
                    digest = hashlib.sha256()
                    with image_path.open("rb") as image_file:
                        for chunk in iter(lambda: image_file.read(1024 * 1024), b""):
                            digest.update(chunk)
                    image_sha256 = digest.hexdigest()
            except (OSError, ValueError):
                image_sha256 = None
        post = PreparedPost(
            proposal_id=proposal.id,
            planned_publish_at=proposal.scheduled_publish_at,
            caption=proposal.final_caption,
            local_image_path=local_image_path,
        )
        if image_sha256 is None and media is not None:
            # Verification is read-only and does not need the image bytes. When
            # the local file has been removed after submission, the content hash
            # recorded for the media asset still binds the checked caption and
            # schedule slot to the payload that was submitted. Never substitute
            # the attempt hash itself here: doing so would hide caption or slot
            # drift exactly when the file needed to recompute it is unavailable.
            image_sha256 = media.sha256
        checked_payload_hash = (
            self._payload_hash(post, image_sha256) if image_sha256 is not None else None
        )
        return post, checked_payload_hash

    def _publishing_preflight(
        self,
        proposal_id: int,
        *,
        allowed_statuses: set[str] | None = None,
    ) -> PublishingPreflight:
        validate_database_id(proposal_id, name="proposal_id")
        statuses = allowed_statuses or {
            ProposalStatus.INTERNALLY_SCHEDULED.value,
            ProposalStatus.PUBLISH_FAILED.value,
        }
        with self.database.session() as session:
            proposal = session.get(Proposal, proposal_id)
            if proposal is None:
                raise LookupError(f"proposal {proposal_id} not found")
            if proposal.status not in statuses:
                raise ValueError("external scheduling requires an internally scheduled proposal")
            candidate = session.get(CandidateImage, proposal.candidate_image_id)
            media = session.get(MediaAsset, candidate.media_asset_id) if candidate else None
            if media is None:
                raise ValueError("proposal has no local image")
            if candidate is None:
                raise ValueError("proposal has no image candidate")
            if candidate.rights_status == "blocked" or proposal.rights_decision == "blocked":
                raise ValueError("a blocked image cannot be scheduled")
            if candidate.hard_rejection_reason:
                raise ValueError(
                    "the selected image is blocked: " + candidate.hard_rejection_reason
                )
            try:
                relative_media = Path(media.local_path).relative_to("media")
            except ValueError as exc:
                raise ValueError("proposal image is outside the approved media directory") from exc
            media_root = (self.settings.resolved_data_dir / "media").resolve()
            path = (media_root / relative_media).resolve()
            if not path.is_relative_to(media_root):
                raise ValueError("proposal image is outside the approved media directory")
            if not path.is_file():
                raise ValueError("proposal image is missing from local storage")
            try:
                size = path.stat().st_size
            except OSError as exc:
                raise ValueError("proposal image cannot be read from local storage") from exc
            if size <= 0:
                raise ValueError("proposal image is empty")
            youtube_image_limit = 16 * 1024 * 1024
            if size > youtube_image_limit:
                raise ValueError("proposal image exceeds YouTube's 16 MB Community-post limit")
            supported_suffixes = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
            if path.suffix.casefold() not in supported_suffixes:
                raise ValueError("proposal image must be JPG, PNG, GIF, or WEBP")
            try:
                with Image.open(path) as image:
                    image_format = (image.format or "").upper()
                    image.verify()
            except OSError as exc:
                raise ValueError("proposal image cannot be opened as a valid image") from exc
            if image_format not in {"JPEG", "PNG", "GIF", "WEBP"}:
                raise ValueError("proposal image must be JPG, PNG, GIF, or WEBP")
            scheduled_at = proposal.scheduled_publish_at
            if not scheduled_at:
                raise ValueError("proposal has no assigned daily schedule slot")
            post = PreparedPost(
                proposal_id=proposal.id,
                planned_publish_at=scheduled_at,
                caption=proposal.final_caption,
                local_image_path=str(path),
            )
            planned = datetime.fromisoformat(post.planned_publish_at)
            channel = get_channel(session, self.settings.channel_handle)
            self._validate_channel_timestamp(planned, ZoneInfo(channel.timezone))
            if planned.astimezone(UTC) <= datetime.now(UTC) + timedelta(minutes=5):
                raise ValueError("planned publish time must be at least five minutes in the future")
            warnings: list[str] = []
            if candidate.rights_status == "unknown":
                warnings.append(
                    "Rights status is unknown. Confirm you are authorized to publish "
                    "this exact image."
                )
            for raw_warnings in (candidate.soft_warnings_json, proposal.warnings_json):
                try:
                    values = json.loads(raw_warnings or "[]")
                except json.JSONDecodeError:
                    values = []
                if isinstance(values, list):
                    warnings.extend(
                        str(value).strip()
                        for value in values
                        if isinstance(value, str) and value.strip()
                    )
            warnings = list(dict.fromkeys(warnings))
            try:
                image_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as exc:
                raise ValueError("proposal image cannot be read from local storage") from exc
            return PublishingPreflight(
                post=post,
                payload_hash=self._payload_hash(post, image_sha256),
                image_url=f"/media/{relative_media.as_posix()}",
                rights_status=candidate.rights_status,
                warnings=warnings,
            )

    def _record_failure(self, attempt_id: int, detail: str) -> None:
        now = datetime.now(UTC)
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                return
            current = attempt_status_of(attempt)
            claimed = False
            if current is PublishAttemptStatus.SUBMITTING:
                claimed = self._conditional_attempt_transition(
                    session,
                    attempt_id,
                    PublishAttemptStatus.SUBMITTING,
                    PublishAttemptStatus.FAILED_BEFORE_SUBMISSION,
                    now=now,
                    values={"error_summary": detail[:2000]},
                )
                if claimed:
                    self._refresh_attempt(session, attempt)
            if not claimed:
                if current is PublishAttemptStatus.SUBMITTING:
                    self._refresh_attempt(session, attempt)
                    current = attempt_status_of(attempt)
                # Another process (CLI vs app) already settled this attempt,
                # e.g. interrupted-submission recovery. Keep the failure detail
                # as evidence without writing an illegal state change.
                self._record_late_outcome(
                    session,
                    attempt,
                    current,
                    kind="failure",
                    detail=detail,
                )
                return
            proposal = session.get(Proposal, attempt.proposal_id)
            if proposal and proposal.status == ProposalStatus.PUBLISHING.value:
                require_transition(proposal.status, ProposalStatus.PUBLISH_FAILED)
                proposal.status = ProposalStatus.PUBLISH_FAILED.value
                session.add(
                    ProposalEvent(
                        proposal_id=proposal.id,
                        event_type="youtube_submission_failed",
                        old_value_json=json.dumps({"status": ProposalStatus.PUBLISHING.value}),
                        new_value_json=json.dumps({"status": ProposalStatus.PUBLISH_FAILED.value}),
                    )
                )
                audit(
                    session,
                    "youtube_submission_failed",
                    "proposal",
                    proposal.id,
                    {"attempt_id": attempt.id, "error": detail[:500]},
                )

    def _record_preflight_failure(self, attempt_id: int, detail: str) -> bool:
        now = datetime.now(UTC)
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None or attempt_status_of(attempt) is not PublishAttemptStatus.QUEUED:
                return False
            claimed = self._conditional_attempt_transition(
                session,
                attempt_id,
                PublishAttemptStatus.QUEUED,
                PublishAttemptStatus.BLOCKED_SESSION,
                now=now,
                values={"error_summary": detail[:2000]},
            )
            if not claimed:
                return False
            self._refresh_attempt(session, attempt)
            audit(
                session,
                "youtube_queue_blocked",
                "proposal",
                attempt.proposal_id,
                {"attempt_id": attempt.id, "error": detail[:500]},
            )
        return True

    def _consume_confirmation(
        self,
        attempt_id: int,
        *,
        confirmation_token: str,
        confirmation_phrase: str,
    ) -> PreparedPost:
        validate_database_id(attempt_id, name="attempt_id")
        now = datetime.now(UTC)
        terminal_error: str | None = None
        terminal_status: PublishAttemptStatus | None = None
        post: PreparedPost | None = None
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                raise LookupError(f"publish attempt {attempt_id} not found")
            proposal = session.get(Proposal, attempt.proposal_id)
            if proposal is None:
                raise LookupError(f"proposal {attempt.proposal_id} not found")
            expires_at = self._aware(attempt.expires_at)
            if attempt_status_of(attempt) is not PublishAttemptStatus.PREPARED:
                raise ValueError(
                    f"publish attempt is {attempt_status_of(attempt).value}, not prepared"
                )
            proposal_id = proposal.id
            expected_payload_hash = attempt.payload_hash
            expected_token_hash = attempt.confirmation_token_hash
            if expires_at <= now:
                terminal_status = PublishAttemptStatus.EXPIRED
                terminal_error = "publish confirmation expired; prepare a new attempt"
            elif not hmac.compare_digest(
                attempt.confirmation_token_hash,
                self._token_hash(confirmation_token),
            ):
                raise ValueError("publish confirmation token is invalid")
            else:
                expected_phrase = self.confirmation_phrase(proposal.id)
                if not hmac.compare_digest(
                    confirmation_phrase.strip().encode("utf-8"),
                    expected_phrase.encode("utf-8"),
                ):
                    raise ValueError(f'type the exact confirmation phrase: "{expected_phrase}"')

        if terminal_error is None:
            post, current_payload_hash = self._prepared_post(proposal_id)
            if not hmac.compare_digest(expected_payload_hash, current_payload_hash):
                terminal_status = PublishAttemptStatus.INVALIDATED
                terminal_error = "proposal changed after preparation; prepare a new attempt"

        prepared_row = (
            PublishAttempt.id == attempt_id,
            PublishAttempt.publisher == self.publisher_name,
            PublishAttempt.status == PublishAttemptStatus.PREPARED.value,
            PublishAttempt.confirmation_token_hash == expected_token_hash,
            PublishAttempt.payload_hash == expected_payload_hash,
            PublishAttempt.submitted_at.is_(None),
            PublishAttempt.completed_at.is_(None),
        )
        with self.database.session() as session:
            if terminal_status is not None:
                require_attempt_transition(
                    PublishAttemptStatus.PREPARED,
                    terminal_status,
                )
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(PublishAttempt)
                        .where(*prepared_row)
                        .values(
                            status=terminal_status.value,
                            completed_at=now,
                        )
                    ),
                )
                if result.rowcount != 1:
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was superseded before submission"
                    )
            else:
                # This conditional UPDATE is the cross-process confirmation claim. The
                # statement is the first write in a fresh transaction, so a concurrent
                # worker either waits and then matches zero rows or wins itself; both can
                # never carry the same prepared row into their browser adapters.
                require_attempt_transition(
                    PublishAttemptStatus.PREPARED,
                    PublishAttemptStatus.SUBMITTING,
                )
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(PublishAttempt)
                        .where(*prepared_row)
                        .values(
                            status=PublishAttemptStatus.SUBMITTING.value,
                            submitted_at=now,
                            completed_at=None,
                        )
                    ),
                )
                if result.rowcount != 1:
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was superseded before submission"
                    )
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt is None:
                    raise LookupError(f"publish attempt {attempt_id} not found")
                proposal = session.get(Proposal, attempt.proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {attempt.proposal_id} not found")
                require_transition(proposal.status, ProposalStatus.PUBLISHING)
                old_status = proposal.status
                proposal.status = ProposalStatus.PUBLISHING.value
                session.add(
                    ProposalEvent(
                        proposal_id=proposal.id,
                        event_type="youtube_submission_started",
                        old_value_json=json.dumps({"status": old_status}),
                        new_value_json=json.dumps(
                            {
                                "status": ProposalStatus.PUBLISHING.value,
                                "attempt_id": attempt.id,
                            }
                        ),
                    )
                )
                audit(
                    session,
                    "youtube_submission_started",
                    "proposal",
                    proposal.id,
                    {"attempt_id": attempt.id},
                )
        if terminal_error:
            raise ValueError(terminal_error)
        if post is None:
            raise RuntimeError("publish confirmation did not produce a prepared post")
        return post

    def _consume_queued_attempt(self, attempt_id: int) -> PreparedPost:
        validate_database_id(attempt_id, name="attempt_id")
        terminal_error: str | None = None
        post: PreparedPost | None = None
        with self.database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                raise LookupError(f"publish attempt {attempt_id} not found")
            proposal = session.get(Proposal, attempt.proposal_id)
            if proposal is None:
                raise LookupError(f"proposal {attempt.proposal_id} not found")
            if attempt_status_of(attempt) is not PublishAttemptStatus.QUEUED:
                raise ValueError(
                    f"publish attempt is {attempt_status_of(attempt).value}, not queued"
                )
            proposal_id = proposal.id
            expected_payload_hash = attempt.payload_hash

        current_payload_hash: str | None = None
        try:
            post, current_payload_hash = self._prepared_post(
                proposal_id,
                allowed_statuses={
                    ProposalStatus.INTERNALLY_SCHEDULED.value,
                    ProposalStatus.PUBLISH_FAILED.value,
                },
            )
        except ValueError as exc:
            # This post can no longer be submitted (slot inside the
            # five-minute window, image missing or blocked, ...). Nothing
            # was sent, so settle only this attempt instead of leaving it
            # queued behind a memory-only pause of the whole queue.
            terminal_error = str(exc)
        if current_payload_hash is not None and not hmac.compare_digest(
            expected_payload_hash, current_payload_hash
        ):
            terminal_error = "proposal changed after it entered the scheduling queue"

        now = datetime.now(UTC)
        queued_row = (
            PublishAttempt.id == attempt_id,
            PublishAttempt.publisher == self.publisher_name,
            PublishAttempt.status == PublishAttemptStatus.QUEUED.value,
            PublishAttempt.submitted_at.is_(None),
            PublishAttempt.completed_at.is_(None),
        )
        with self.database.session() as session:
            if terminal_error is not None:
                require_attempt_transition(
                    PublishAttemptStatus.QUEUED,
                    PublishAttemptStatus.INVALIDATED,
                )
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(PublishAttempt)
                        .where(*queued_row)
                        .values(
                            status=PublishAttemptStatus.INVALIDATED.value,
                            completed_at=now,
                            error_summary=terminal_error[:2000],
                        )
                    ),
                )
                if result.rowcount != 1:
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was superseded before submission"
                    )
                audit(
                    session,
                    "youtube_queue_attempt_invalidated",
                    "proposal",
                    proposal_id,
                    {"attempt_id": attempt_id, "error": terminal_error[:500]},
                )
            else:
                # This conditional UPDATE is the cross-process queue claim. The
                # statement is the first write in a fresh transaction, so a
                # concurrent worker either waits and then matches zero rows or
                # wins itself; both can never carry the same queued row into
                # their browser adapters.
                require_attempt_transition(
                    PublishAttemptStatus.QUEUED,
                    PublishAttemptStatus.SUBMITTING,
                )
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(PublishAttempt)
                        .where(*queued_row)
                        .values(
                            status=PublishAttemptStatus.SUBMITTING.value,
                            submitted_at=now,
                            completed_at=None,
                        )
                    ),
                )
                if result.rowcount != 1:
                    raise StalePublishAttempt(
                        f"publish attempt {attempt_id} was superseded before submission"
                    )
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt is None:
                    raise LookupError(f"publish attempt {attempt_id} not found")
                proposal = session.get(Proposal, attempt.proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {attempt.proposal_id} not found")
                require_transition(proposal.status, ProposalStatus.PUBLISHING)
                old_status = proposal.status
                proposal.status = ProposalStatus.PUBLISHING.value
                session.add(
                    ProposalEvent(
                        proposal_id=proposal.id,
                        event_type="youtube_submission_started",
                        old_value_json=json.dumps({"status": old_status}),
                        new_value_json=json.dumps(
                            {
                                "status": ProposalStatus.PUBLISHING.value,
                                "attempt_id": attempt.id,
                                "trigger": "explicit_lineup_action",
                            }
                        ),
                    )
                )
                audit(
                    session,
                    "youtube_submission_started",
                    "proposal",
                    proposal.id,
                    {"attempt_id": attempt.id, "trigger": "explicit_lineup_action"},
                )
        if terminal_error is not None:
            raise QueuedAttemptInvalidated(terminal_error)
        if post is None:
            raise RuntimeError("queued publish attempt did not produce a prepared post")
        return post

    def _record_receipt(
        self,
        attempt_id: int,
        receipt: BrowserScheduleReceipt,
    ) -> PublishResult:
        now = datetime.now(UTC)
        with self.database.session() as session:
            attempt_target = (
                PublishAttemptStatus.VERIFIED
                if receipt.verified
                else PublishAttemptStatus.SUBMITTED_UNVERIFIED
            )
            claimed = self._conditional_attempt_transition(
                session,
                attempt_id,
                PublishAttemptStatus.SUBMITTING,
                attempt_target,
                now=now,
                values={
                    "external_id": receipt.external_id,
                    "external_url": receipt.external_url,
                    "screenshot_paths_json": json.dumps(receipt.screenshot_paths),
                    "error_summary": None if receipt.verified else receipt.detail[:2000],
                },
            )
            if not claimed:
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt is None:
                    raise LookupError(f"publish attempt {attempt_id} not found")
                proposal = session.get(Proposal, attempt.proposal_id)
                if proposal is None:
                    raise LookupError(f"proposal {attempt.proposal_id} not found")
                current = attempt_status_of(attempt)
                # Another process (CLI vs app, or human verification) settled
                # this still-live submission first. Its committed state stays
                # authoritative here; the receipt is kept as evidence instead of
                # lost or written over that state.
                self._record_late_outcome(
                    session,
                    attempt,
                    current,
                    kind="receipt",
                    detail=receipt.detail,
                    receipt=receipt,
                )
                return PublishResult(
                    proposal_id=proposal.id,
                    status=proposal.status,
                    external_id=receipt.external_id,
                    detail=(
                        f"publish attempt {attempt.id} was already {current.value} "
                        f"when its receipt arrived; recorded for review: {receipt.detail}"
                    ),
                )

            attempt = session.get(PublishAttempt, attempt_id)
            if attempt is None:
                raise LookupError(f"publish attempt {attempt_id} not found")
            final_status, resolution = self._apply_submission_outcome_to_proposal(
                session,
                attempt.proposal_id,
                receipt,
                attempt_id=attempt.id,
                now=now,
                source="receipt",
            )
            detail = receipt.detail
            if resolution == "conflicting":
                detail = (
                    f"{receipt.detail} Committed proposal status {final_status} was "
                    "preserved; the receipt was recorded as conflicting evidence."
                )
            proposal_id = attempt.proposal_id
        return PublishResult(
            proposal_id=proposal_id,
            status=final_status,
            external_id=receipt.external_id,
            detail=detail,
        )

    def _record_late_outcome(
        self,
        session: Session,
        attempt: PublishAttempt,
        current: PublishAttemptStatus,
        *,
        kind: str,
        detail: str,
        receipt: BrowserScheduleReceipt | None = None,
        extra_details: dict[str, object] | None = None,
    ) -> None:
        """Keep a submission outcome that arrived after the attempt was settled.

        Writes evidence only (an audit row, receipt fields the attempt lacks,
        and a note appended to `error_summary`); the status and its derived
        timestamps are never touched, so no illegal transition is recorded.
        """
        if receipt is None:
            outcome = "failure"
        else:
            outcome = "verified receipt" if receipt.verified else "unverified receipt"
        logger.warning(
            "publish attempt %s was %s when its late %s arrived: %s",
            attempt.id,
            current.value,
            outcome,
            detail[:500],
        )
        if receipt is not None:
            if attempt.external_id is None:
                attempt.external_id = receipt.external_id
            if attempt.external_url is None:
                attempt.external_url = receipt.external_url
            try:
                has_screenshot_paths = bool(json.loads(attempt.screenshot_paths_json or "[]"))
            except (TypeError, json.JSONDecodeError):
                # Corrupt stored evidence is treated as potentially present rather
                # than overwritten; the new receipt remains in the audit details.
                has_screenshot_paths = True
            if receipt.screenshot_paths and not has_screenshot_paths:
                attempt.screenshot_paths_json = json.dumps(receipt.screenshot_paths)
        note = f"Late {outcome} after the attempt was {current.value}: {detail}"
        attempt.error_summary = (
            f"{attempt.error_summary} {note}" if attempt.error_summary else note
        )[:2000]
        details: dict[str, object] = {
            "attempt_id": attempt.id,
            "attempt_status": current.value,
            "outcome": outcome,
            "detail": detail[:2000],
        }
        if extra_details:
            details.update(extra_details)
        if receipt is not None:
            details.update(
                {
                    "verified": receipt.verified,
                    "external_id": receipt.external_id,
                    "external_url": receipt.external_url,
                    "screenshots": receipt.screenshot_paths,
                }
            )
        audit(
            session,
            f"youtube_late_{kind}",
            "proposal",
            attempt.proposal_id,
            details,
        )

    def _require_enabled(self) -> None:
        if not self.settings.authorized_browser_ready:
            raise ValueError(
                "authorized browser publishing requires RUNWAY_PUBLISHING_MODE="
                "authorized_browser, RUNWAY_PUBLISHING_ENABLED=true, and "
                "RUNWAY_YOUTUBE_AUTOMATION_AUTHORIZED=true"
            )

    @staticmethod
    def confirmation_phrase(proposal_id: int) -> str:
        return f"SCHEDULE QLOB #{proposal_id}"

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _payload_hash(self, post: PreparedPost, image_sha256: str) -> str:
        value = json.dumps(
            {
                "proposal_id": post.proposal_id,
                "channel_id": self.settings.publisher_channel_id,
                "planned_publish_at": post.planned_publish_at,
                "caption": post.caption,
                "image_sha256": image_sha256,
            },
            sort_keys=True,
        )
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _validate_channel_timestamp(value: datetime, timezone: ZoneInfo) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Lineup timestamp must include an explicit UTC offset")
        configured = value.astimezone(timezone)
        if (
            configured.replace(tzinfo=None) != value.replace(tzinfo=None)
            or configured.utcoffset() != value.utcoffset()
        ):
            raise ValueError(
                f"Lineup timestamp must be expressed in {timezone.key} with the correct offset"
            )
        round_trip = configured.astimezone(UTC).astimezone(timezone)
        if (
            round_trip.replace(tzinfo=None) != configured.replace(tzinfo=None)
            or round_trip.utcoffset() != configured.utcoffset()
        ):
            raise ValueError("Lineup timestamp is not a real local time in the channel timezone")
        return configured

    @staticmethod
    def _aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    @staticmethod
    def _attempt_dict(attempt: PublishAttempt) -> dict[str, object]:
        return {
            "id": attempt.id,
            "proposal_id": attempt.proposal_id,
            "publisher": attempt.publisher,
            "status": attempt_status_of(attempt).value,
            "planned_publish_at": attempt.planned_publish_at,
            "screenshot_paths": json.loads(attempt.screenshot_paths_json),
            "external_id": attempt.external_id,
            "external_url": attempt.external_url,
            "error_summary": attempt.error_summary,
            "prepared_at": attempt.prepared_at.isoformat(),
            "expires_at": attempt.expires_at.isoformat(),
            "submitted_at": (attempt.submitted_at.isoformat() if attempt.submitted_at else None),
            "completed_at": (attempt.completed_at.isoformat() if attempt.completed_at else None),
        }

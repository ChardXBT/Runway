from __future__ import annotations

import asyncio
import hashlib
import json
import multiprocessing
import sqlite3
import threading
import time
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Update

import runway.publishing.youtube as youtube_module
from runway.analysis.service import AnalysisService
from runway.api.proposal_routes import build_proposal_router
from runway.capture.service import CaptureService
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import (
    AuditEvent,
    CandidateImage,
    MediaAsset,
    Proposal,
    PublishAttempt,
    PublisherBrowserLease,
)
from runway.db.repositories import get_channel
from runway.discovery.service import DiscoveryService
from runway.domain.enums import ProposalStatus, PublishAttemptStatus
from runway.domain.state_machine import attempt_status_of
from runway.intelligence.profile import StyleProfileService
from runway.proposals.service import ProposalService
from runway.publishing.base import PreparedPost, PublisherSessionStatus
from runway.publishing.internal import InternalPublisher
from runway.publishing.queue import PublisherQueueCoordinator
from runway.publishing.youtube import (
    BrowserMutationReceipt,
    BrowserPublishingLease,
    BrowserScheduleReceipt,
    PlaywrightYouTubeAdapter,
    StalePublishAttempt,
    YouTubeBrowserPublisher,
)


class FakeYouTubeAdapter:
    def __init__(self) -> None:
        self.validate_calls = 0
        self.session_valid = True
        self.session_detail = "Qlob Editor fixture session valid."
        self.channel_access_calls: list[str] = []
        self.schedule_calls: list[PreparedPost] = []
        self.verify_calls: list[PreparedPost] = []
        self.edit_calls: list[tuple[PreparedPost, PreparedPost]] = []
        self.remove_calls: list[PreparedPost] = []
        self.schedule_receipt = BrowserScheduleReceipt(
            submitted=True,
            verified=True,
            external_id="Ugfixture",
            external_url="https://www.youtube.com/post/Ugfixture",
            detail="Fixture scheduled post verified.",
        )
        self.verify_receipt = self.schedule_receipt
        self.edit_receipt = BrowserMutationReceipt(
            applied=True,
            verified=True,
            detail="Fixture scheduled post edit verified.",
        )
        self.remove_receipt = BrowserMutationReceipt(
            applied=True,
            verified=True,
            detail="Fixture scheduled post removal verified.",
        )

    async def validate_session(self) -> PublisherSessionStatus:
        self.validate_calls += 1
        return PublisherSessionStatus(
            valid=self.session_valid,
            publisher="fixture",
            detail=self.session_detail,
            checks={
                "configured channel URL": self.session_valid,
                "Community composer": self.session_valid,
            },
        )

    async def validate_channel_access(
        self,
        channel_url: str,
    ) -> PublisherSessionStatus:
        self.channel_access_calls.append(channel_url)
        return await self.validate_session()

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.schedule_calls.append(post)
        return self.schedule_receipt

    async def verify(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.verify_calls.append(post)
        return self.verify_receipt

    async def edit(
        self,
        current: PreparedPost,
        updated: PreparedPost,
    ) -> BrowserMutationReceipt:
        self.edit_calls.append((current, updated))
        return self.edit_receipt

    async def remove(self, post: PreparedPost) -> BrowserMutationReceipt:
        self.remove_calls.append(post)
        return self.remove_receipt


def _queue_attempt_in_independent_process(
    data_dir: str,
    proposal_id: int,
    barrier: Any,
    results: Any,
) -> None:
    """Queue from a fresh publisher/database connection, as a separate process would.

    The flush gate holds both workers after their existence checks and before
    their competing INSERTs, making the cross-process race deterministic.
    """

    original_flush = Session.flush

    def gated_flush(session: Session) -> None:
        if any(
            isinstance(item, PublishAttempt) and item.status == "queued" for item in session.new
        ):
            barrier.wait(timeout=15)
        original_flush(session)

    try:
        Session.flush = gated_flush  # type: ignore[method-assign]
        process_settings = Settings(
            data_dir=Path(data_dir),
            discovery_secondary_topics="",
            publishing_mode="authorized_browser",
            publishing_enabled=True,
            youtube_automation_authorized=True,
        )
        process_database = Database(process_settings)
        try:
            publisher = YouTubeBrowserPublisher(
                process_database,
                process_settings,
                FakeYouTubeAdapter(),
            )
            results.put({"result": publisher.queue_attempt(proposal_id)})
        finally:
            process_database.engine.dispose()
    except BaseException as exc:  # multiprocessing assertions need the remote failure detail
        results.put(
            {
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }
        )


def _confirm_attempt_in_independent_process(
    data_dir: str,
    attempt_id: int,
    confirmation_token: str,
    confirmation_phrase: str,
    barrier: Any,
    results: Any,
) -> None:
    """Confirm from a fresh publisher/database connection, as a separate process would.

    The prepared-post gate holds both workers after their validation reads and before
    their competing submission claims, making the cross-process race deterministic.
    """

    original_prepared_post = YouTubeBrowserPublisher._prepared_post

    def gated_prepared_post(
        publisher: YouTubeBrowserPublisher,
        proposal_id_value: int,
        *,
        allowed_statuses: set[str] | None = None,
    ) -> tuple[PreparedPost, str]:
        result = original_prepared_post(
            publisher,
            proposal_id_value,
            allowed_statuses=allowed_statuses,
        )
        barrier.wait(timeout=15)
        return result

    class BypassedLease:
        def release(self) -> None:
            pass

    def bypass_lease(
        _publisher: YouTubeBrowserPublisher,
        _attempt_id: int,
        _cancel_event: threading.Event | None = None,
    ) -> BypassedLease:
        return BypassedLease()

    try:
        YouTubeBrowserPublisher._prepared_post = gated_prepared_post  # type: ignore[method-assign]
        # This fixture isolates the conditional row-claim race that the lease now
        # prevents in the public path. Both protections are tested independently.
        YouTubeBrowserPublisher._acquire_browser_publishing_lease = bypass_lease  # type: ignore[method-assign]
        process_settings = Settings(
            data_dir=Path(data_dir),
            discovery_secondary_topics="",
            publishing_mode="authorized_browser",
            publishing_enabled=True,
            youtube_automation_authorized=True,
        )
        process_database = Database(process_settings)
        adapter = FakeYouTubeAdapter()
        try:
            publisher = YouTubeBrowserPublisher(
                process_database,
                process_settings,
                adapter,
            )
            result = asyncio.run(
                publisher.confirm_schedule(
                    attempt_id,
                    confirmation_token=confirmation_token,
                    confirmation_phrase=confirmation_phrase,
                )
            )
            results.put(
                {
                    "result_status": result.status,
                    "schedule_calls": len(adapter.schedule_calls),
                }
            )
        finally:
            process_database.engine.dispose()
    except BaseException as exc:  # multiprocessing assertions need the remote failure detail
        results.put(
            {
                "error": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )


def _queue_coordinator_in_independent_process(
    data_dir: str,
    worker_index: int,
    attempt_ids: list[int],
    validation_events: list[Any],
    lease_attempt_events: list[Any],
    browser_started_events: list[Any],
    first_browser_claimed: Any,
    release_first_browser: Any,
    results: Any,
) -> None:
    """Run a fresh queue worker exactly as an independent app/CLI process would.

    The first worker to enter its browser adapter blocks there until the parent
    releases it. If distinct queued attempts are not serialized in the database,
    the other worker can enter its own browser adapter before that release.
    """
    schedule_intervals: list[tuple[float, float]] = []

    class CrossProcessAdapter(FakeYouTubeAdapter):
        async def validate_session(self) -> PublisherSessionStatus:
            validation_events[worker_index].set()
            return await super().validate_session()

        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            self.schedule_calls.append(post)
            started = time.time()
            with first_browser_claimed.get_lock():
                is_first_browser = first_browser_claimed.value == 0
                first_browser_claimed.value = 1
            browser_started_events[worker_index].set()
            if is_first_browser:
                release_first_browser.wait(timeout=15)
            finished = time.time()
            schedule_intervals.append((started, finished))
            return self.schedule_receipt

    try:
        original_acquire = YouTubeBrowserPublisher._acquire_browser_publishing_lease

        def witnessed_acquire(
            publisher: YouTubeBrowserPublisher,
            attempt_id: int,
            cancel_event: threading.Event | None = None,
        ) -> BrowserPublishingLease:
            lease_attempt_events[worker_index].set()
            return original_acquire(publisher, attempt_id, cancel_event)

        YouTubeBrowserPublisher._acquire_browser_publishing_lease = witnessed_acquire  # type: ignore[method-assign]
        process_settings = Settings(
            data_dir=Path(data_dir),
            discovery_secondary_topics="",
            publishing_mode="authorized_browser",
            publishing_enabled=True,
            youtube_automation_authorized=True,
        )
        process_database = Database(process_settings)
        try:
            publisher = YouTubeBrowserPublisher(
                process_database,
                process_settings,
                CrossProcessAdapter(),
            )
            coordinator = PublisherQueueCoordinator(publisher)
            coordinator.start()
            terminal = {
                "verified",
                "submitted_unverified",
                "failed_before_submission",
                "invalidated",
                "superseded",
                "expired",
            }
            statuses: list[str] = []
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with process_database.session() as session:
                    statuses = [
                        str(attempt.status)
                        for attempt_id in attempt_ids
                        if (attempt := session.get(PublishAttempt, attempt_id)) is not None
                    ]
                if len(statuses) == len(attempt_ids) and all(
                    status in terminal for status in statuses
                ):
                    break
                time.sleep(0.05)
            results.put(
                {
                    "worker": worker_index,
                    "schedule_intervals": schedule_intervals,
                    "terminal_statuses": statuses,
                    "coordinator": coordinator.status(),
                }
            )
        finally:
            process_database.engine.dispose()
    except BaseException as exc:  # multiprocessing assertions need the remote failure detail
        results.put(
            {
                "worker": worker_index,
                "error": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )


def _browser_operation_in_independent_process(
    data_dir: str,
    operation: str,
    proposal_id: int,
    lease_attempted: Any,
    browser_entered: Any,
    results: Any,
) -> None:
    """Run one public read-only browser entry point in a fresh process.

    The acquisition witness proves whether the operation even reaches the database
    serialization guard; the adapter witness proves whether Chromium work begins
    while the parent process still owns that guard.
    """

    class CrossProcessAdapter(FakeYouTubeAdapter):
        def __init__(self) -> None:
            super().__init__()
            self.database: Database | None = None
            self.lease_states: list[dict[str, object]] = []

        def record_browser_lease(self) -> None:
            assert self.database is not None
            with self.database.session() as session:
                lease = session.get(
                    PublisherBrowserLease,
                    YouTubeBrowserPublisher.publisher_name,
                )
            self.lease_states.append(
                {
                    "present": lease is not None,
                    "attempt_id": lease.attempt_id if lease is not None else None,
                    "owner_token_present": lease is not None and bool(lease.owner_token),
                }
            )

        async def validate_session(self) -> PublisherSessionStatus:
            self.record_browser_lease()
            browser_entered.set()
            return await super().validate_session()

        async def validate_channel_access(
            self,
            channel_url: str,
        ) -> PublisherSessionStatus:
            self.record_browser_lease()
            browser_entered.set()
            return await super().validate_channel_access(channel_url)

        async def verify(self, post: PreparedPost) -> BrowserScheduleReceipt:
            self.record_browser_lease()
            browser_entered.set()
            return await super().verify(post)

    try:
        original_acquire = YouTubeBrowserPublisher._acquire_browser_publishing_lease

        def witnessed_acquire(
            publisher: YouTubeBrowserPublisher,
            attempt_id: int | None = None,
            cancel_event: threading.Event | None = None,
        ) -> BrowserPublishingLease:
            lease_attempted.set()
            return original_acquire(publisher, attempt_id, cancel_event)

        YouTubeBrowserPublisher._acquire_browser_publishing_lease = witnessed_acquire  # type: ignore[method-assign]
        youtube_module.PUBLISHER_BROWSER_LEASE_RETRY_SECONDS = 0.01
        process_settings = _authorized_settings(
            Settings(
                data_dir=Path(data_dir),
                discovery_secondary_topics="",
            )
        )
        process_database = Database(process_settings)
        try:
            adapter = CrossProcessAdapter()
            adapter.database = process_database
            publisher = YouTubeBrowserPublisher(
                process_database,
                process_settings,
                adapter,
            )

            async def run_operation() -> str:
                if operation == "validate_session":
                    status = await publisher.validate_session()
                    return f"valid={status.valid}"
                if operation == "validate_channel_access":
                    status = await publisher.validate_channel_access(
                        process_settings.publisher_channel_url
                    )
                    return f"valid={status.valid}"
                if operation == "prepare_attempt":
                    preparation = await publisher.prepare_attempt(proposal_id)
                    return preparation.status
                if operation == "verify_scheduled_post":
                    verification = await publisher.verify_scheduled_post(proposal_id)
                    return verification.status
                raise AssertionError(f"unknown browser operation fixture: {operation}")

            outcome = asyncio.run(run_operation())
            results.put(
                {
                    "operation": operation,
                    "result": outcome,
                    "browser_entered": browser_entered.is_set(),
                    "lease_states": adapter.lease_states,
                }
            )
        finally:
            process_database.engine.dispose()
    except BaseException as exc:  # multiprocessing assertions need the remote failure detail
        results.put(
            {
                "operation": operation,
                "error": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        )


def _authorized_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "publishing_mode": "authorized_browser",
            "publishing_enabled": True,
            "youtube_automation_authorized": True,
        }
    )


class _FirstAttemptWriteRace:
    """Commit a competing write exactly before the victim's first attempt write.

    ORM-only transitions reach the database at ``flush``; conditional transitions
    reach it at ``execute``. Arming both hooks keeps the same deterministic
    interleaving valid before and after the concurrency fix.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        attempt_id: int,
        competitor: Any,
    ) -> None:
        self.attempt_id = attempt_id
        self.competitor = competitor
        self.fired = False
        self._armed_value = False
        original_execute = Session.execute
        original_flush = Session.flush

        def execute(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
            if (
                self._armed()
                and not self.fired
                and isinstance(statement, Update)
                and statement.table == PublishAttempt.__table__
            ):
                self._compete()
            return original_execute(session, statement, *args, **kwargs)

        def flush(session: Session) -> None:
            if (
                self._armed()
                and not self.fired
                and any(
                    isinstance(item, PublishAttempt) and item.id == attempt_id
                    for item in session.dirty
                )
            ):
                self._compete()
            original_flush(session)

        monkeypatch.setattr(Session, "execute", execute)
        monkeypatch.setattr(Session, "flush", flush)

    def _armed(self) -> bool:
        return self._armed_value

    def arm(self) -> None:
        self._armed_value = True

    def disarm(self) -> None:
        self._armed_value = False

    def _compete(self) -> None:
        self.fired = True
        self._armed_value = False
        try:
            self.competitor()
        finally:
            self._armed_value = True


def _independent_publisher(settings: Settings) -> tuple[Database, YouTubeBrowserPublisher]:
    database = Database(settings)
    return database, YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )


def _mark_attempt_blocked(database: Database, attempt_id: int) -> None:
    now = datetime.now(UTC)
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        attempt.status = "blocked_session"
        attempt.completed_at = now
        attempt.error_summary = "fixture session invalid"


def _mark_attempt_stale_submitting(
    database: Database,
    attempt_id: int,
    proposal_id: int,
) -> None:
    stale = datetime.now(UTC) - timedelta(minutes=30)
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        attempt.status = "submitting"
        attempt.completed_at = None
        attempt.submitted_at = stale
        attempt.completed_at = None
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publishing"


def _recover_with_independent_publisher(settings: Settings) -> int:
    other_database, other = _independent_publisher(settings)
    try:
        with other_database.session() as session:
            return other.recover_interrupted_attempts(session)
    finally:
        other_database.engine.dispose()


async def _wait_until(predicate: Any, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met before the timeout")


def _verified_race_receipt() -> BrowserScheduleReceipt:
    return BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugrace",
        external_url="https://www.youtube.com/post/Ugrace",
        screenshot_paths=["race.png"],
        detail="Race receipt verified.",
    )


class _FirstSettlementWriteRace:
    """Commit a competitor exactly before the victim's first settlement write.

    Before the fix verification reaches the database as an ORM ``Proposal`` flush;
    after it, settlement starts with conditional ``PublishAttempt``/``Proposal``
    UPDATE statements. Hooking both shapes preserves the same deterministic
    interleaving across the implementation change.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        attempt_id: int,
        proposal_id: int,
        competitor: Any,
    ) -> None:
        self.fired = False
        self._armed_value = False
        original_execute = Session.execute
        original_flush = Session.flush

        def execute(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
            if (
                self._armed_value
                and not self.fired
                and isinstance(statement, Update)
                and statement.table in (PublishAttempt.__table__, Proposal.__table__)
            ):
                self._compete(competitor)
            return original_execute(session, statement, *args, **kwargs)

        def flush(session: Session) -> None:
            if (
                self._armed_value
                and not self.fired
                and any(
                    (isinstance(item, PublishAttempt) and item.id == attempt_id)
                    or (isinstance(item, Proposal) and item.id == proposal_id)
                    for item in session.dirty
                )
            ):
                self._compete(competitor)
            original_flush(session)

        monkeypatch.setattr(Session, "execute", execute)
        monkeypatch.setattr(Session, "flush", flush)

    def arm(self) -> None:
        self._armed_value = True

    def disarm(self) -> None:
        self._armed_value = False

    def _compete(self, competitor: Any) -> None:
        self.fired = True
        self._armed_value = False
        try:
            competitor()
        finally:
            self._armed_value = True


def _outcome_receipt(*, verified: bool, label: str) -> BrowserScheduleReceipt:
    external_id = f"Ug{label}" if verified else None
    return BrowserScheduleReceipt(
        submitted=True,
        verified=verified,
        external_id=external_id,
        external_url=f"https://www.youtube.com/post/{external_id}" if external_id else None,
        screenshot_paths=[f"{label}.png"],
        detail=f"{label} outcome {'verified' if verified else 'unverified'}.",
    )


class _VerifyDuringScheduleAdapter(FakeYouTubeAdapter):
    """Commit human verification from a second connection while submission is in flight.

    The singleton browser lease now serializes full ``verify_scheduled_post`` calls
    behind an active submission, so this test drives the post-browser verification
    settlement path directly to exercise the concurrent database race.
    """

    def __init__(self, settings: Settings, verification_receipt: BrowserScheduleReceipt) -> None:
        super().__init__()
        self.settings = settings
        self.verification_receipt = verification_receipt
        self.verification_status: str | None = None

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.schedule_calls.append(post)
        verification_adapter = FakeYouTubeAdapter()
        verification_adapter.verify_receipt = self.verification_receipt
        verification_database = Database(self.settings)
        try:
            verification_publisher = YouTubeBrowserPublisher(
                verification_database,
                self.settings,
                verification_adapter,
            )
            verified_post, lineage = verification_publisher._verification_post(post.proposal_id)
            receipt = await verification_adapter.verify(verified_post)
            final_status, _detail = verification_publisher._record_verification_outcome(
                post.proposal_id,
                receipt,
                lineage,
            )
            self.verification_status = final_status
        finally:
            verification_database.engine.dispose()
        return self.schedule_receipt


async def _scheduled_proposal(database: Database, settings: Settings) -> int:
    CaptureService(database, settings).run_fixture()
    await AnalysisService(database, settings).analyze_history()
    await StyleProfileService(database, settings).build()
    await DiscoveryService(database, settings).discover(provider_name="fixture", dry_run=True)
    local_today = datetime.now(ZoneInfo(settings.timezone)).date()
    proposals = ProposalService(database, settings)
    generated = await proposals.generate_batch(
        days=1,
        start_date=local_today + timedelta(days=2),
    )
    proposal_id = int(generated["proposal_ids"][0])
    proposals.approve(proposal_id)
    result = await InternalPublisher(database, settings).schedule_post(proposal_id)
    assert result.status == "internally_scheduled"
    return proposal_id


async def _scheduled_proposal_pair(
    database: Database,
    settings: Settings,
) -> tuple[int, int]:
    CaptureService(database, settings).run_fixture()
    await AnalysisService(database, settings).analyze_history()
    await StyleProfileService(database, settings).build()
    await DiscoveryService(database, settings).discover(provider_name="fixture", dry_run=True)
    local_today = datetime.now(ZoneInfo(settings.timezone)).date()
    proposals = ProposalService(database, settings)
    generated = await proposals.generate_batch(
        days=2,
        start_date=local_today + timedelta(days=2),
    )
    proposal_ids = tuple(int(value) for value in generated["proposal_ids"])
    assert len(proposal_ids) == 2
    publisher = InternalPublisher(database, settings)
    for proposal_id in proposal_ids:
        proposals.approve(proposal_id)
        await publisher.schedule_post(proposal_id)
    return proposal_ids


@pytest.mark.asyncio
async def test_publisher_requires_feature_gate_and_exact_one_time_confirmation(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    disabled = YouTubeBrowserPublisher(database, settings, adapter)
    with pytest.raises(ValueError, match="RUNWAY_PUBLISHING_MODE"):
        await disabled.prepare_attempt(proposal_id)
    assert adapter.validate_calls == 0
    assert adapter.schedule_calls == []

    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    preparation = await publisher.prepare_attempt(proposal_id)
    assert preparation.confirmation_phrase == f"SCHEDULE QLOB #{proposal_id}"
    assert adapter.schedule_calls == []

    with pytest.raises(ValueError, match="exact confirmation phrase"):
        await publisher.confirm_schedule(
            preparation.attempt_id,
            confirmation_token=preparation.confirmation_token,
            confirmation_phrase="schedule it",
        )
    assert adapter.schedule_calls == []
    assert publisher.attempt_status(preparation.attempt_id)["status"] == "prepared"

    with pytest.raises(ValueError, match="caption editing requires"):
        ProposalService(database, settings).edit_caption(proposal_id, "Changed too late.")

    result = await publisher.confirm_schedule(
        preparation.attempt_id,
        confirmation_token=preparation.confirmation_token,
        confirmation_phrase=preparation.confirmation_phrase,
    )
    assert result.status == "externally_scheduled"
    assert len(adapter.schedule_calls) == 1
    assert publisher.attempt_status(preparation.attempt_id)["status"] == "verified"
    with database.session() as session:
        attempt = session.get(PublishAttempt, preparation.attempt_id)
        assert attempt is not None
        assert attempt.confirmation_token_hash != preparation.confirmation_token
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.external_post_id == "Ugfixture"

    with pytest.raises(ValueError, match="verified, not prepared"):
        await publisher.confirm_schedule(
            preparation.attempt_id,
            confirmation_token=preparation.confirmation_token,
            confirmation_phrase=preparation.confirmation_phrase,
        )
    assert len(adapter.schedule_calls) == 1


@pytest.mark.asyncio
async def test_independent_processes_cannot_consume_one_prepared_confirmation(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, FakeYouTubeAdapter())
    preparation = await publisher.prepare_attempt(proposal_id)

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=_confirm_attempt_in_independent_process,
            args=(
                str(settings.resolved_data_dir),
                preparation.attempt_id,
                preparation.confirmation_token,
                preparation.confirmation_phrase,
                barrier,
                results,
            ),
            daemon=True,
        )
        for _ in range(2)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(30)
    for process in processes:
        if process.is_alive():
            process.terminate()
            process.join(5)

    outcomes = [results.get(timeout=2) for _ in range(2)]
    successes = [outcome for outcome in outcomes if "result_status" in outcome]
    failures = [outcome for outcome in outcomes if "error" in outcome]
    assert len(successes) == 1, outcomes
    assert successes[0]["result_status"] == "externally_scheduled"
    assert len(failures) == 1, outcomes
    assert failures[0]["error"] == "StalePublishAttempt"
    assert "superseded before submission" in failures[0]["message"]
    assert sum(int(outcome.get("schedule_calls", 0)) for outcome in outcomes) == 1
    with database.session() as session:
        events = session.scalars(
            select(AuditEvent).where(
                AuditEvent.event_type == "youtube_submission_started",
                AuditEvent.entity_id == proposal_id,
            )
        ).all()
    assert len(events) == 1


@pytest.mark.asyncio
async def test_new_preparation_cannot_overwrite_a_claimed_confirmation(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, FakeYouTubeAdapter())
    preparation = await publisher.prepare_attempt(proposal_id)

    prepare_at_supersede = threading.Event()
    release_prepare = threading.Event()
    schedule_started = threading.Event()
    finish_schedule = threading.Event()

    original_transition = youtube_module.transition_attempt

    def gated_transition(
        attempt: PublishAttempt,
        new_status: PublishAttemptStatus,
        *,
        now: datetime,
    ) -> PublishAttemptStatus:
        if new_status is PublishAttemptStatus.SUPERSEDED and attempt.id == preparation.attempt_id:
            prepare_at_supersede.set()
            release_prepare.wait(timeout=10)
        return original_transition(attempt, new_status, now=now)

    class BlockingAdapter(FakeYouTubeAdapter):
        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            self.schedule_calls.append(post)
            schedule_started.set()
            finish_schedule.wait(timeout=10)
            return self.schedule_receipt

    monkeypatch.setattr(youtube_module, "transition_attempt", gated_transition)
    prepare_database = Database(settings)
    confirm_database = Database(settings)
    confirm_adapter = BlockingAdapter()
    prepare_publisher = YouTubeBrowserPublisher(
        prepare_database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    confirm_publisher = YouTubeBrowserPublisher(
        confirm_database,
        enabled_settings,
        confirm_adapter,
    )
    outcomes: dict[str, tuple[str, str]] = {}

    def run_prepare() -> None:
        try:
            result = asyncio.run(prepare_publisher.prepare_attempt(proposal_id))
        except Exception as exc:  # race assertions need the remote thread's exception type
            outcomes["prepare"] = ("error", type(exc).__name__)
        else:
            outcomes["prepare"] = ("success", str(result.attempt_id))

    def run_confirm() -> None:
        try:
            result = asyncio.run(
                confirm_publisher.confirm_schedule(
                    preparation.attempt_id,
                    confirmation_token=preparation.confirmation_token,
                    confirmation_phrase=preparation.confirmation_phrase,
                )
            )
        except Exception as exc:
            outcomes["confirm"] = ("error", type(exc).__name__)
        else:
            outcomes["confirm"] = ("success", result.status)

    prepare_thread = threading.Thread(target=run_prepare, daemon=True)
    confirm_thread = threading.Thread(target=run_confirm, daemon=True)
    try:
        prepare_thread.start()
        assert prepare_at_supersede.wait(timeout=10)
        confirm_thread.start()
        assert schedule_started.wait(timeout=10)

        release_prepare.set()
        prepare_thread.join(timeout=10)
        assert not prepare_thread.is_alive()
        assert outcomes["prepare"] == ("error", "StalePublishAttempt")
        with database.session() as session:
            claimed = session.get(PublishAttempt, preparation.attempt_id)
            assert claimed is not None
            assert claimed.status == "submitting"
            assert claimed.submitted_at is not None
            assert claimed.completed_at is None
            assert len(session.scalars(select(PublishAttempt)).all()) == 1
    finally:
        release_prepare.set()
        finish_schedule.set()
        prepare_thread.join(timeout=5)
        confirm_thread.join(timeout=5)
        prepare_database.engine.dispose()
        confirm_database.engine.dispose()

    assert not confirm_thread.is_alive()
    assert outcomes["confirm"] == ("success", "externally_scheduled")
    assert len(confirm_adapter.schedule_calls) == 1
    assert publisher.attempt_status(preparation.attempt_id)["status"] == "verified"


@pytest.mark.asyncio
async def test_confirmation_rejects_bad_token_missing_and_stale_attempts(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    preparation = await publisher.prepare_attempt(proposal_id)

    with pytest.raises(ValueError, match="publish confirmation token is invalid"):
        await publisher.confirm_schedule(
            preparation.attempt_id,
            confirmation_token="not-the-prepared-token",
            confirmation_phrase=preparation.confirmation_phrase,
        )
    assert publisher.attempt_status(preparation.attempt_id)["status"] == "prepared"

    for invalid_phrase in ("", "   ", "confirm é post"):
        with pytest.raises(ValueError, match="exact confirmation phrase"):
            await publisher.confirm_schedule(
                preparation.attempt_id,
                confirmation_token=preparation.confirmation_token,
                confirmation_phrase=invalid_phrase,
            )
    assert publisher.attempt_status(preparation.attempt_id)["status"] == "prepared"

    with pytest.raises(LookupError, match="publish attempt .* not found"):
        await publisher.confirm_schedule(
            preparation.attempt_id + 100_000,
            confirmation_token=preparation.confirmation_token,
            confirmation_phrase=preparation.confirmation_phrase,
        )

    with database.session() as session:
        attempt = session.get(PublishAttempt, preparation.attempt_id)
        assert attempt is not None
        attempt.status = "superseded"
        attempt.completed_at = datetime.now(UTC)
    with pytest.raises(ValueError, match="superseded, not prepared"):
        await publisher.confirm_schedule(
            preparation.attempt_id,
            confirmation_token=preparation.confirmation_token,
            confirmation_phrase=preparation.confirmation_phrase,
        )
    assert adapter.schedule_calls == []


def test_authorized_browser_mode_requires_both_independent_interlocks(
    settings: Settings,
) -> None:
    for update in (
        {"publishing_mode": "authorized_browser"},
        {"publishing_mode": "authorized_browser", "publishing_enabled": True},
        {
            "publishing_mode": "authorized_browser",
            "youtube_automation_authorized": True,
        },
    ):
        with pytest.raises(ValueError, match="authorized_browser requires"):
            Settings(data_dir=settings.data_dir, **update)


def test_channel_timestamp_validation_rejects_naive_and_dst_gap_values() -> None:
    timezone = ZoneInfo("America/Toronto")
    with pytest.raises(ValueError, match="explicit UTC offset"):
        YouTubeBrowserPublisher._validate_channel_timestamp(
            datetime(2026, 8, 9, 13, 30),
            timezone,
        )
    with pytest.raises(ValueError, match="correct offset"):
        YouTubeBrowserPublisher._validate_channel_timestamp(
            datetime.fromisoformat("2026-03-08T02:30:00-05:00"),
            timezone,
        )

    repeated_hour = YouTubeBrowserPublisher._validate_channel_timestamp(
        datetime.fromisoformat("2026-11-01T01:30:00-05:00"),
        timezone,
    )
    assert repeated_hour.isoformat() == "2026-11-01T01:30:00-05:00"


@pytest.mark.asyncio
async def test_editorial_accept_stays_local_and_never_creates_publisher_work(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "needs_review"
        proposal.scheduled_publish_at = None

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("editorial acceptance must not create publisher work")

    monkeypatch.setattr(PublisherQueueCoordinator, "enqueue", forbidden)
    monkeypatch.setattr(PublisherQueueCoordinator, "enqueue_many", forbidden)
    monkeypatch.setattr(YouTubeBrowserPublisher, "validate_session", forbidden)

    application = FastAPI()
    application.include_router(build_proposal_router(database, settings))
    detail = ProposalService(database, settings).detail(proposal_id)
    with TestClient(application, base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            f"/api/editorial/proposals/{proposal_id}/approve",
            json={"final_caption": detail["final_caption"]},
        )

    assert response.status_code == 200
    assert response.json()["detail"] == (
        "Accepted and added to Lineup. Nothing was sent to YouTube."
    )
    assert response.json()["proposal"]["status"] == "internally_scheduled"
    with database.session() as session:
        assert session.scalars(select(PublishAttempt)).all() == []


@pytest.mark.asyncio
async def test_assisted_preparation_is_offline_and_rejects_a_corrupt_image(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, settings, adapter)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        candidate.rights_status = "unknown"
        proposal.rights_decision = None

    workspace = publisher.prepare_assisted_batch([proposal_id])

    assert workspace.mode == "assisted"
    assert [item.proposal_id for item in workspace.items] == [proposal_id]
    assert workspace.items[0].image_url.startswith("/media/")
    assert any("Rights status is unknown" in item for item in workspace.items[0].warnings)
    assert adapter.validate_calls == 0
    assert adapter.schedule_calls == []
    with database.session() as session:
        assert session.scalars(select(PublishAttempt)).all() == []
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        media = session.get(MediaAsset, candidate.media_asset_id)
        assert media is not None
        image_path = settings.resolved_data_dir / media.local_path
        media_id = media.id
        candidate_id = candidate.id
        original_local_path = media.local_path

    original_bytes = image_path.read_bytes()
    image_path.write_bytes(b"")
    with pytest.raises(ValueError, match="image is empty"):
        publisher.prepare_assisted_batch([proposal_id])
    image_path.write_bytes(b"not a real image")
    with pytest.raises(ValueError, match="valid image"):
        publisher.prepare_assisted_batch([proposal_id])
    image_path.write_bytes(original_bytes)

    unsupported_path = image_path.with_suffix(".txt")
    unsupported_path.write_bytes(original_bytes)
    with database.session() as session:
        media = session.get(MediaAsset, media_id)
        assert media is not None
        media.local_path = str(unsupported_path.relative_to(settings.resolved_data_dir))
    with pytest.raises(ValueError, match="JPG, PNG, GIF, or WEBP"):
        publisher.prepare_assisted_batch([proposal_id])
    with database.session() as session:
        media = session.get(MediaAsset, media_id)
        assert media is not None
        media.local_path = original_local_path

    image_path.write_bytes(b"0" * (16 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match="16 MB"):
        publisher.prepare_assisted_batch([proposal_id])
    image_path.write_bytes(original_bytes)
    image_path.unlink()
    with pytest.raises(ValueError, match="missing from local storage"):
        publisher.prepare_assisted_batch([proposal_id])
    image_path.write_bytes(original_bytes)

    with database.session() as session:
        candidate = session.get(CandidateImage, candidate_id)
        assert candidate is not None
        candidate.rights_status = "blocked"
    with pytest.raises(ValueError, match="blocked image"):
        publisher.prepare_assisted_batch([proposal_id])


@pytest.mark.asyncio
async def test_publisher_connection_status_is_durable_and_becomes_stale(
    database: Database,
    settings: Settings,
) -> None:
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)

    assert publisher.connection_status()["state"] == "unchecked"
    checked = await publisher.validate_session()
    assert checked.valid is True
    connected = publisher.connection_status()
    assert connected["state"] == "connected"
    assert connected["checks"] == {
        "configured channel URL": True,
        "Community composer": True,
    }

    with database.session() as session:
        validation = session.scalar(
            select(AuditEvent)
            .where(AuditEvent.event_type == "youtube_session_validated")
            .order_by(AuditEvent.id.desc())
            .limit(1)
        )
        assert validation is not None
        validation.created_at = datetime.now(UTC) - timedelta(hours=25)
    stale = publisher.connection_status()
    assert stale["state"] == "stale"
    assert stale["stale"] is True

    adapter.session_valid = False
    adapter.session_detail = "Sign in to the Qlob Editor account."
    failed = await publisher.validate_session()
    assert failed.valid is False
    needs_attention = publisher.connection_status()
    assert needs_attention["state"] == "needs_attention"
    assert needs_attention["valid"] is False
    assert needs_attention["checked_at"] is not None


@pytest.mark.asyncio
async def test_publisher_persists_expiry_invalidation_and_unverified_recovery(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)

    expired = await publisher.prepare_attempt(proposal_id)
    with database.session() as session:
        attempt = session.get(PublishAttempt, expired.attempt_id)
        assert attempt is not None
        attempt.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(ValueError, match="expired"):
        await publisher.confirm_schedule(
            expired.attempt_id,
            confirmation_token=expired.confirmation_token,
            confirmation_phrase=expired.confirmation_phrase,
        )
    assert publisher.attempt_status(expired.attempt_id)["status"] == "expired"
    assert adapter.schedule_calls == []

    invalidated = await publisher.prepare_attempt(proposal_id)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.final_caption = f"{proposal.final_caption} changed"
    with pytest.raises(ValueError, match="changed after preparation"):
        await publisher.confirm_schedule(
            invalidated.attempt_id,
            confirmation_token=invalidated.confirmation_token,
            confirmation_phrase=invalidated.confirmation_phrase,
        )
    assert publisher.attempt_status(invalidated.attempt_id)["status"] == "invalidated"
    assert adapter.schedule_calls == []

    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Submission may have succeeded; fixture verification was inconclusive.",
    )
    prepared = await publisher.prepare_attempt(proposal_id)
    submitted = await publisher.confirm_schedule(
        prepared.attempt_id,
        confirmation_token=prepared.confirmation_token,
        confirmation_phrase=prepared.confirmation_phrase,
    )
    assert submitted.status == "publish_unverified"
    assert publisher.attempt_status(prepared.attempt_id)["status"] == "submitted_unverified"
    assert len(adapter.schedule_calls) == 1

    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugrecovered",
        external_url="https://www.youtube.com/post/Ugrecovered",
        detail="Fixture scheduled post recovered.",
    )
    verification = await publisher.verify_scheduled_post(proposal_id)
    assert verification.verified is True
    assert verification.status == "externally_scheduled"
    assert len(adapter.verify_calls) == 1


@pytest.mark.asyncio
async def test_editorial_approval_queue_schedules_once_without_rights_gate(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.rights_decision = None
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        candidate.rights_status = "unknown"

    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)
    duplicate = publisher.queue_attempt(proposal_id)
    assert queued["id"] == duplicate["id"]
    assert queued["status"] == "queued"
    assert adapter.schedule_calls == []

    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "externally_scheduled"
    assert adapter.validate_calls == 1
    assert len(adapter.schedule_calls) == 1
    assert publisher.next_queued_attempt_id() is None


@pytest.mark.asyncio
async def test_independent_processes_cannot_persist_duplicate_live_queue_attempts(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=_queue_attempt_in_independent_process,
            args=(str(settings.resolved_data_dir), proposal_id, barrier, results),
            daemon=True,
        )
        for _ in range(2)
    ]

    for process in processes:
        process.start()
    for process in processes:
        process.join(30)
    for process in processes:
        if process.is_alive():
            process.terminate()
            process.join(5)

    outcomes = [results.get(timeout=2) for _ in range(2)]
    errors = [outcome for outcome in outcomes if "error" in outcome]
    assert not errors, errors
    ids = {int(outcome["result"]["id"]) for outcome in outcomes}
    assert len(ids) == 1
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(
                PublishAttempt.proposal_id == proposal_id,
                PublishAttempt.status == "queued",
                PublishAttempt.submitted_at.is_(None),
                PublishAttempt.completed_at.is_(None),
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].id in ids


@pytest.mark.asyncio
async def test_prepare_attempt_refuses_to_create_a_parallel_confirmation_for_queued_work(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)

    with pytest.raises(ValueError, match="already queued"):
        await publisher.prepare_attempt(proposal_id)

    assert adapter.schedule_calls == []
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
    assert [row.id for row in rows] == [int(queued["id"])]
    assert rows[0].status == "queued"


@pytest.mark.asyncio
async def test_failed_before_submission_retry_replaces_only_the_terminal_attempt(
    database: Database,
    settings: Settings,
) -> None:
    class FailOnceScheduleAdapter(FakeYouTubeAdapter):
        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            self.schedule_calls.append(post)
            if len(self.schedule_calls) == 1:
                raise RuntimeError("browser closed before confirming the composer")
            return self.schedule_receipt

    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FailOnceScheduleAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)

    with pytest.raises(RuntimeError, match="browser closed"):
        await publisher.process_queued_attempt(int(queued["id"]))
    assert publisher.attempt_status(int(queued["id"]))["status"] == ("failed_before_submission")

    retried = publisher.queue_attempt(
        proposal_id,
        trigger="human_retry_after_failed_before_submission",
    )
    assert int(retried["id"]) != int(queued["id"])
    assert retried["status"] == "queued"
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
        live = [
            row
            for row in rows
            if row.status in {"prepared", "queued", "submitting", "blocked_session"}
        ]
    assert [row.id for row in live] == [int(retried["id"])]

    result = await publisher.process_queued_attempt(int(retried["id"]))

    assert result.status == "externally_scheduled"
    assert len(adapter.schedule_calls) == 2
    assert publisher.attempt_status(int(retried["id"]))["status"] == "verified"
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
    assert len(rows) == 2
    assert {row.status for row in rows} == {"failed_before_submission", "verified"}


@pytest.mark.asyncio
async def test_blocked_session_attempt_can_resume_without_duplicate_submission(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.session_valid = False
    adapter.session_detail = "Sign in to the Qlob Editor account."
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)

    with pytest.raises(ValueError, match="Sign in"):
        await publisher.process_queued_attempt(int(queued["id"]))
    assert publisher.attempt_status(int(queued["id"]))["status"] == "blocked_session"
    assert adapter.schedule_calls == []

    repeated = publisher.queue_attempt(proposal_id)
    assert repeated["id"] == queued["id"]
    assert repeated["status"] == "blocked_session"
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
    assert len(rows) == 1

    adapter.session_valid = True
    assert publisher.requeue_blocked_session_attempts() == 1
    assert publisher.requeue_blocked_session_attempts() == 0
    result = await publisher.process_queued_attempt(int(queued["id"]))

    assert result.status == "externally_scheduled"
    assert len(adapter.schedule_calls) == 1
    assert publisher.attempt_status(int(queued["id"]))["status"] == "verified"


@pytest.mark.asyncio
async def test_legacy_terminal_duplicate_does_not_hide_or_freeze_blocked_session(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)
    now = datetime.now(UTC)
    with database.session() as session:
        blocked = session.get(PublishAttempt, int(queued["id"]))
        assert blocked is not None
        blocked.status = "blocked_session"
        blocked.completed_at = now
        blocked.error_summary = "session invalid"
        session.add(
            PublishAttempt(
                proposal_id=proposal_id,
                publisher=publisher.publisher_name,
                status="invalidated",
                confirmation_token_hash="f" * 64,
                payload_hash="e" * 64,
                planned_publish_at="2030-01-01T10:00:00-05:00",
                expires_at=now + timedelta(days=1),
                completed_at=now,
            )
        )

    coordinator = PublisherQueueCoordinator(publisher)
    status = coordinator.status()

    assert status["paused"] is True
    assert status["paused_reason"] == "session invalid"
    assert publisher.requeue_blocked_session_attempts() == 1
    assert publisher.attempt_status(int(queued["id"]))["status"] == "queued"

    result = await publisher.process_queued_attempt(int(queued["id"]))

    assert result.status == "externally_scheduled"
    assert len(adapter.schedule_calls) == 1
    assert publisher.attempt_status(int(queued["id"]))["status"] == "verified"


@pytest.mark.asyncio
async def test_newer_unknown_attempt_keeps_blocked_session_fail_closed(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database, _authorized_settings(settings), FakeYouTubeAdapter()
    )
    queued = publisher.queue_attempt(proposal_id)
    now = datetime.now(UTC)
    with database.session() as session:
        blocked = session.get(PublishAttempt, int(queued["id"]))
        assert blocked is not None
        blocked.status = "blocked_session"
        blocked.completed_at = now
        blocked.error_summary = "session invalid"
        session.add(
            PublishAttempt(
                proposal_id=proposal_id,
                publisher=publisher.publisher_name,
                # A queued row with completed_at violates the lifecycle
                # invariants, so it resolves to UNKNOWN outside the partial index.
                status="queued",
                confirmation_token_hash="f" * 64,
                payload_hash="e" * 64,
                planned_publish_at="2030-01-01T10:00:00-05:00",
                expires_at=now + timedelta(days=1),
                completed_at=now,
            )
        )

    assert publisher.requeue_blocked_session_attempts() == 0
    assert publisher.attempt_status(int(queued["id"]))["status"] == "blocked_session"


@pytest.mark.asyncio
async def test_independent_queue_workers_claim_one_attempt_atomically(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    first_adapter = FakeYouTubeAdapter()
    second_adapter = FakeYouTubeAdapter()
    first = YouTubeBrowserPublisher(database, enabled_settings, first_adapter)
    second_database = Database(settings)
    second = YouTubeBrowserPublisher(second_database, enabled_settings, second_adapter)
    queued = first.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])

    prepared_gate = threading.Barrier(2)

    original_prepared_post = YouTubeBrowserPublisher._prepared_post

    def gated_prepared_post(
        publisher: YouTubeBrowserPublisher,
        proposal_id_value: int,
        *,
        allowed_statuses: set[str] | None = None,
    ) -> tuple[PreparedPost, str]:
        result = original_prepared_post(
            publisher,
            proposal_id_value,
            allowed_statuses=allowed_statuses,
        )
        prepared_gate.wait(timeout=5)
        return result

    monkeypatch.setattr(YouTubeBrowserPublisher, "_prepared_post", gated_prepared_post)

    outcomes: list[tuple[int, str, str]] = []

    def worker(index: int, publisher: YouTubeBrowserPublisher) -> None:
        try:
            # Exercise the atomic database claim directly. The public processing
            # path is now serialized by the browser lease before either worker can
            # reach this race; the conditional UPDATE remains the final guard if a
            # lease expires or is externally corrupted.
            result = publisher._consume_queued_attempt(attempt_id)
        except Exception as exc:  # noqa: BLE001
            outcomes.append((index, "error", type(exc).__name__))
        else:
            outcomes.append((index, "success", str(result.proposal_id)))

    threads = [
        threading.Thread(target=worker, args=(0, first)),
        threading.Thread(target=worker, args=(1, second)),
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert all(not thread.is_alive() for thread in threads)
    finally:
        second_database.engine.dispose()

    successes = [outcome for outcome in outcomes if outcome[1] == "success"]
    failures = [outcome for outcome in outcomes if outcome[1] == "error"]
    assert len(successes) == 1
    assert successes[0][2] == str(proposal_id)
    assert len(failures) == 1
    assert failures[0][2] == "StalePublishAttempt"
    assert first_adapter.schedule_calls + second_adapter.schedule_calls == []
    with database.session() as session:
        events = session.scalars(
            select(AuditEvent).where(
                AuditEvent.event_type == "youtube_submission_started",
                AuditEvent.entity_id == proposal_id,
            )
        ).all()
    assert len(events) == 1


@pytest.mark.asyncio
async def test_independent_queue_workers_serialize_distinct_browser_attempts(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    enabled_settings = _authorized_settings(settings)
    queue_publisher = YouTubeBrowserPublisher(
        database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    attempts = queue_publisher.queue_attempts([first_id, second_id])
    attempt_ids = [int(attempt["id"]) for attempt in attempts]

    context = multiprocessing.get_context("spawn")
    validation_events = [context.Event(), context.Event()]
    lease_attempt_events = [context.Event(), context.Event()]
    browser_started_events = [context.Event(), context.Event()]
    first_browser_claimed = context.Value("i", 0)
    release_first_browser = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_queue_coordinator_in_independent_process,
            args=(
                str(settings.resolved_data_dir),
                worker_index,
                attempt_ids,
                validation_events,
                lease_attempt_events,
                browser_started_events,
                first_browser_claimed,
                release_first_browser,
                results,
            ),
            daemon=True,
        )
        for worker_index in range(2)
    ]

    for process in processes:
        process.start()
    try:
        winner_index: int | None = None
        deadline = time.monotonic() + 10
        while winner_index is None and time.monotonic() < deadline:
            if browser_started_events[0].is_set():
                winner_index = 0
            elif browser_started_events[1].is_set():
                winner_index = 1
            else:
                await asyncio.sleep(0.01)
        assert winner_index is not None, "neither independent worker reached the browser"
        loser_index = 1 - winner_index

        # The loser must reach the database lease and wait there while the winner
        # is still inside its first browser schedule. In particular it must not
        # claim the second queued row and open a parallel browser merely because
        # its database/publisher objects are independent.
        loser_reached_lease = await asyncio.to_thread(
            lease_attempt_events[loser_index].wait,
            5,
        )
        assert loser_reached_lease
        await asyncio.sleep(0.2)
        assert not validation_events[loser_index].is_set()
        assert not browser_started_events[loser_index].is_set()
        with database.session() as session:
            second_attempt = session.get(PublishAttempt, attempt_ids[1])
            assert second_attempt is not None
            assert second_attempt.status == "queued"
    finally:
        release_first_browser.set()

    for process in processes:
        process.join(30)
    for process in processes:
        if process.is_alive():
            process.terminate()
            process.join(5)

    outcomes = [results.get(timeout=2) for _ in range(2)]
    errors = [outcome for outcome in outcomes if "error" in outcome]
    assert not errors, errors
    intervals = sorted(
        interval for outcome in outcomes for interval in outcome["schedule_intervals"]
    )
    assert len(intervals) == 2, outcomes
    assert intervals[1][0] >= intervals[0][1], intervals
    for outcome in outcomes:
        assert outcome["terminal_statuses"] == ["verified", "verified"]


@pytest.mark.parametrize(
    "operation",
    [
        "validate_session",
        "validate_channel_access",
        "prepare_attempt",
        "verify_scheduled_post",
    ],
)
@pytest.mark.asyncio
async def test_independent_validation_and_verification_wait_for_browser_lease(
    database: Database,
    settings: Settings,
    operation: str,
) -> None:
    first_id, target_proposal_id = await _scheduled_proposal_pair(database, settings)
    enabled_settings = _authorized_settings(settings)
    lease_owner = YouTubeBrowserPublisher(
        database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    queued = lease_owner.queue_attempt(first_id)
    if operation == "verify_scheduled_post":
        setup_adapter = FakeYouTubeAdapter()
        setup_adapter.schedule_receipt = BrowserScheduleReceipt(
            submitted=True,
            verified=False,
            detail="Fixture verification lineage submission was inconclusive.",
        )
        setup_publisher = YouTubeBrowserPublisher(database, enabled_settings, setup_adapter)
        target_queued = setup_publisher.queue_attempt(target_proposal_id)
        setup_result = await setup_publisher.process_queued_attempt(int(target_queued["id"]))
        assert setup_result.status == "publish_unverified"
    owner_lease = lease_owner._acquire_browser_publishing_lease(int(queued["id"]))

    context = multiprocessing.get_context("spawn")
    lease_attempted = context.Event()
    browser_entered = context.Event()
    results = context.Queue()
    process = context.Process(
        target=_browser_operation_in_independent_process,
        args=(
            str(settings.resolved_data_dir),
            operation,
            target_proposal_id,
            lease_attempted,
            browser_entered,
            results,
        ),
        daemon=True,
    )
    process.start()
    try:
        reached_lease = await asyncio.to_thread(lease_attempted.wait, 10)
        assert reached_lease, (
            f"{operation} never reached the database browser lease; "
            f"browser entered={browser_entered.is_set()}"
        )
        await asyncio.sleep(0.2)
        assert not browser_entered.is_set()
    finally:
        owner_lease.release()

    await asyncio.to_thread(process.join, 15)
    if process.is_alive():
        process.terminate()
        process.join(5)
        pytest.fail(f"independent {operation} process did not finish")
    outcome = results.get(timeout=2)
    assert "error" not in outcome, outcome
    assert outcome["browser_entered"] is True
    assert outcome["lease_states"]
    assert all(state["present"] for state in outcome["lease_states"])
    assert all(state["attempt_id"] is None for state in outcome["lease_states"])
    assert all(state["owner_token_present"] for state in outcome["lease_states"])
    assert browser_entered.is_set()
    with database.session() as session:
        assert session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name) is None


@pytest.mark.asyncio
async def test_validation_failure_releases_attemptless_browser_lease(
    database: Database,
    settings: Settings,
) -> None:
    class FailingAdapter(FakeYouTubeAdapter):
        async def validate_session(self) -> PublisherSessionStatus:
            raise RuntimeError("fixture browser validation crashed")

    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FailingAdapter(),
    )

    with pytest.raises(RuntimeError, match="fixture browser validation crashed"):
        await publisher.validate_session()

    with database.session() as session:
        assert session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name) is None


@pytest.mark.asyncio
async def test_cancelled_lease_wait_cannot_orphan_an_acquired_browser_lease(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_TTL_SECONDS", 0.4)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS", 0.05)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    owner_lease = publisher._acquire_browser_publishing_lease()
    acquisition_started = threading.Event()
    original_acquire = YouTubeBrowserPublisher._acquire_browser_publishing_lease

    def witnessed_acquire(
        publisher_instance: YouTubeBrowserPublisher,
        attempt_id: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BrowserPublishingLease:
        acquisition_started.set()
        return original_acquire(publisher_instance, attempt_id, cancel_event)

    monkeypatch.setattr(
        YouTubeBrowserPublisher,
        "_acquire_browser_publishing_lease",
        witnessed_acquire,
    )
    validation_task = asyncio.create_task(publisher.validate_session())
    try:
        await asyncio.to_thread(acquisition_started.wait, 2)
        await asyncio.sleep(0.05)
        validation_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await validation_task

        owner_lease.release()
        # A cancelled waiter may not even acquire the row. Give a broken orphaned
        # acquisition enough time to appear and heartbeat before requiring the
        # terminal state; otherwise the initial post-release gap would be a false pass.
        await asyncio.sleep(0.5)
        with database.session() as session:
            assert session.get(PublisherBrowserLease, publisher.publisher_name) is None
        assert adapter.validate_calls == 0
    finally:
        owner_lease.release()


@pytest.mark.asyncio
async def test_active_browser_lease_is_exclusive_until_owner_releases(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_RETRY_SECONDS", 0.01)
    enabled_settings = _authorized_settings(settings)
    first_publisher = YouTubeBrowserPublisher(
        database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    queued = first_publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    first_lease = first_publisher._acquire_browser_publishing_lease(attempt_id)
    second_database = Database(settings)
    second_publisher = YouTubeBrowserPublisher(
        second_database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    acquired: list[BrowserPublishingLease] = []

    def wait_for_lease() -> None:
        acquired.append(second_publisher._acquire_browser_publishing_lease(attempt_id))

    waiter = threading.Thread(target=wait_for_lease, daemon=True)
    try:
        waiter.start()
        await asyncio.sleep(0.2)
        assert acquired == []

        first_lease.release()
        await asyncio.to_thread(waiter.join, 5)
        assert not waiter.is_alive()
        assert len(acquired) == 1
    finally:
        if acquired:
            acquired[0].release()
        elif waiter.is_alive():
            first_lease.release()
        second_database.engine.dispose()

    with database.session() as session:
        assert session.get(PublisherBrowserLease, first_publisher.publisher_name) is None


@pytest.mark.asyncio
async def test_expired_browser_lease_is_reclaimed_without_copying_crash_state(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, FakeYouTubeAdapter())
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    now = datetime.now(UTC)
    with database.session() as session:
        session.add(
            PublisherBrowserLease(
                publisher=publisher.publisher_name,
                owner_token="crashed-owner",
                attempt_id=attempt_id,
                acquired_at=now - timedelta(minutes=10),
                heartbeat_at=now - timedelta(minutes=10),
                expires_at_epoch=time.time() - 1,
            )
        )

    lease = publisher._acquire_browser_publishing_lease(attempt_id)
    try:
        with database.session() as session:
            row = session.get(PublisherBrowserLease, publisher.publisher_name)
            assert row is not None
            assert row.owner_token != "crashed-owner"
            assert row.attempt_id == attempt_id
            assert row.expires_at_epoch > time.time()
    finally:
        lease.release()

    with database.session() as session:
        assert session.get(PublisherBrowserLease, publisher.publisher_name) is None


def _insert_raw_browser_lease(
    database: Database,
    *,
    publisher_name: str,
    attempt_id: int,
    expires_at_epoch: object,
) -> None:
    now = datetime.now(UTC).isoformat()
    with database.session() as session:
        session.execute(
            text(
                """
                INSERT INTO publisher_browser_leases (
                    publisher, owner_token, attempt_id, acquired_at, heartbeat_at, expires_at_epoch
                ) VALUES (
                    :publisher, :owner_token, :attempt_id, :acquired_at, :heartbeat_at, :expires
                )
                """
            ),
            {
                "publisher": publisher_name,
                "owner_token": "corrupt-fixture-owner",
                "attempt_id": attempt_id,
                "acquired_at": now,
                "heartbeat_at": now,
                "expires": expires_at_epoch,
            },
        )


@pytest.mark.parametrize("corrupt_expiry", ["not-a-time", "far-future"])
@pytest.mark.asyncio
async def test_corrupt_browser_lease_expiry_does_not_deadlock_acquisition(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_expiry: object,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_RETRY_SECONDS", 0.01)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    expiry = time.time() + 86400 if corrupt_expiry == "far-future" else corrupt_expiry
    _insert_raw_browser_lease(
        database,
        publisher_name=publisher.publisher_name,
        attempt_id=attempt_id,
        expires_at_epoch=expiry,
    )
    acquired: list[BrowserPublishingLease] = []
    errors: list[BaseException] = []

    def wait_for_lease() -> None:
        try:
            acquired.append(publisher._acquire_browser_publishing_lease(attempt_id))
        except BaseException as exc:  # keep remote assertion detail
            errors.append(exc)

    waiter = threading.Thread(target=wait_for_lease, daemon=True)
    waiter.start()
    await asyncio.to_thread(waiter.join, 1)
    if waiter.is_alive():
        with database.session() as session:
            session.execute(
                text("DELETE FROM publisher_browser_leases WHERE publisher = :publisher"),
                {"publisher": publisher.publisher_name},
            )
        await asyncio.to_thread(waiter.join, 2)
        if acquired:
            acquired[0].release()
        pytest.fail("corrupt browser lease expiry blocked acquisition")
    assert not errors
    assert len(acquired) == 1
    acquired[0].release()


@pytest.mark.parametrize("corrupt_expiry", ["not-a-time", "far-future"])
@pytest.mark.asyncio
async def test_corrupt_browser_lease_does_not_block_crash_recovery(
    database: Database,
    settings: Settings,
    corrupt_expiry: object,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _simulate_crash_mid_submit(database, attempt_id, proposal_id)
    expiry = time.time() + 86400 if corrupt_expiry == "far-future" else corrupt_expiry
    _insert_raw_browser_lease(
        database,
        publisher_name=publisher.publisher_name,
        attempt_id=attempt_id,
        expires_at_epoch=expiry,
    )

    other_database = Database(settings)
    try:
        other = YouTubeBrowserPublisher(
            other_database,
            _authorized_settings(settings),
            FakeYouTubeAdapter(),
        )
        with database.session() as session:
            assert other.recover_interrupted_attempts(session) == 1
    finally:
        other_database.engine.dispose()

    assert publisher.attempt_status(attempt_id)["status"] == "submitted_unverified"


@pytest.mark.asyncio
async def test_live_browser_lease_keeps_slow_submission_out_of_crash_recovery(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ttl_seconds = 0.5
    monkeypatch.setattr(
        "runway.publishing.youtube.PUBLISHER_BROWSER_LEASE_TTL_SECONDS",
        ttl_seconds,
    )
    monkeypatch.setattr(
        "runway.publishing.youtube.PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS",
        0.05,
    )
    proposal_id = await _scheduled_proposal(database, settings)
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowAdapter(FakeYouTubeAdapter):
        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            entered.set()
            await release.wait()
            return await super().schedule(post)

    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        SlowAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    process_task = asyncio.create_task(publisher.process_queued_attempt(attempt_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        entered_at = time.time()
        await asyncio.sleep(ttl_seconds + 0.12)
        assert time.time() > entered_at + ttl_seconds
        with database.session() as session:
            lease = session.get(PublisherBrowserLease, publisher.publisher_name)
            assert lease is not None
            assert float(lease.expires_at_epoch) > time.time()

        other_database = Database(settings)
        try:
            other = YouTubeBrowserPublisher(
                other_database,
                _authorized_settings(settings),
                FakeYouTubeAdapter(),
            )
            with other_database.session() as session:
                assert other.recover_interrupted_attempts(session) == 0
        finally:
            other_database.engine.dispose()

        assert publisher.attempt_status(attempt_id)["status"] == "submitting"
    finally:
        release.set()
    await asyncio.wait_for(process_task, timeout=2)


@pytest.mark.asyncio
async def test_cancelled_browser_schedule_cannot_overlap_the_next_lease(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_RETRY_SECONDS", 0.01)
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    enabled_settings = _authorized_settings(settings)
    first_started = threading.Event()
    release_first_browser = threading.Event()
    second_started = threading.Event()
    interval_lock = threading.Lock()
    intervals: dict[str, tuple[float, float]] = {}

    class ThreadedAdapter(FakeYouTubeAdapter):
        def __init__(self, label: str) -> None:
            super().__init__()
            self.label = label

        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            return await asyncio.to_thread(self._schedule_in_thread, post)

        def _schedule_in_thread(self, post: PreparedPost) -> BrowserScheduleReceipt:
            started = time.monotonic()
            if self.label == "first":
                first_started.set()
                release_first_browser.wait(timeout=10)
            else:
                second_started.set()
            finished = time.monotonic()
            with interval_lock:
                intervals[self.label] = (started, finished)
            self.schedule_calls.append(post)
            return self.schedule_receipt

    first_database = Database(settings)
    second_database = Database(settings)
    first_publisher = YouTubeBrowserPublisher(
        first_database,
        enabled_settings,
        ThreadedAdapter("first"),
    )
    second_publisher = YouTubeBrowserPublisher(
        second_database,
        enabled_settings,
        ThreadedAdapter("second"),
    )
    attempts = first_publisher.queue_attempts([first_id, second_id])
    first_attempt_id = int(attempts[0]["id"])
    second_attempt_id = int(attempts[1]["id"])
    first_task = asyncio.create_task(first_publisher.process_queued_attempt(first_attempt_id))
    second_task: asyncio.Task[Any] | None = None
    try:
        assert await asyncio.to_thread(first_started.wait, 2)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(first_task, timeout=0.1)
        with database.session() as session:
            assert (
                session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name)
                is not None
            )

        second_task = asyncio.create_task(
            second_publisher.process_queued_attempt(second_attempt_id)
        )
        await asyncio.sleep(0.2)
        assert not second_started.is_set()

        release_first_browser.set()
        await asyncio.wait_for(second_task, timeout=5)
    finally:
        release_first_browser.set()
        if second_task is not None and not second_task.done():
            second_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second_task
        first_database.engine.dispose()
        second_database.engine.dispose()

    assert set(intervals) == {"first", "second"}
    assert intervals["second"][0] >= intervals["first"][1]
    with database.session() as session:
        assert session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name) is None


@pytest.mark.asyncio
async def test_cancelled_manual_confirmation_records_receipt_before_lease_release(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    browser_started = threading.Event()
    release_browser = threading.Event()

    class ThreadedScheduleAdapter(FakeYouTubeAdapter):
        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            return await asyncio.to_thread(self._schedule_in_thread, post)

        def _schedule_in_thread(self, post: PreparedPost) -> BrowserScheduleReceipt:
            browser_started.set()
            release_browser.wait(timeout=10)
            self.schedule_calls.append(post)
            return self.schedule_receipt

    adapter = ThreadedScheduleAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    preparation = await publisher.prepare_attempt(proposal_id)
    confirm_task = asyncio.create_task(
        publisher.confirm_schedule(
            preparation.attempt_id,
            confirmation_token=preparation.confirmation_token,
            confirmation_phrase=preparation.confirmation_phrase,
        )
    )
    try:
        assert await asyncio.to_thread(browser_started.wait, 2)
        confirm_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(confirm_task, timeout=1)
        assert adapter.schedule_calls == []
        with database.session() as session:
            assert session.get(PublisherBrowserLease, publisher.publisher_name) is not None

        release_browser.set()
        await _wait_until(
            lambda: publisher.attempt_status(preparation.attempt_id)["status"] == "verified"
        )
    finally:
        release_browser.set()
        if not confirm_task.done():
            confirm_task.cancel()

    assert len(adapter.schedule_calls) == 1

    def lease_absent() -> bool:
        with database.session() as session:
            return session.get(PublisherBrowserLease, publisher.publisher_name) is None

    await _wait_until(lease_absent)


@pytest.mark.asyncio
async def test_cancelled_queue_preflight_validation_drains_thread_before_lease_release(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    validation_started = threading.Event()
    release_validation = threading.Event()

    class ThreadedValidationAdapter(FakeYouTubeAdapter):
        async def validate_session(self) -> PublisherSessionStatus:
            return await asyncio.to_thread(self._validate_in_thread)

        def _validate_in_thread(self) -> PublisherSessionStatus:
            validation_started.set()
            release_validation.wait(timeout=10)
            self.validate_calls += 1
            return PublisherSessionStatus(
                valid=True,
                publisher="fixture",
                detail="Fixture session valid.",
                checks={"configured channel URL": True},
            )

    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        ThreadedValidationAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    process_task = asyncio.create_task(publisher.process_queued_attempt(attempt_id))
    try:
        assert await asyncio.to_thread(validation_started.wait, 2)
        process_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(process_task, timeout=1)
        with database.session() as session:
            assert session.get(PublisherBrowserLease, publisher.publisher_name) is not None

        release_validation.set()
    finally:
        release_validation.set()
        if not process_task.done():
            process_task.cancel()

    assert publisher.attempt_status(attempt_id)["status"] == "queued"

    def lease_absent() -> bool:
        with database.session() as session:
            return session.get(PublisherBrowserLease, publisher.publisher_name) is None

    await _wait_until(lease_absent)


@pytest.mark.asyncio
async def test_cancelled_manual_validation_keeps_attemptless_lease_until_thread_complete(
    database: Database,
    settings: Settings,
) -> None:
    validation_started = threading.Event()
    release_validation = threading.Event()

    class ThreadedValidationAdapter(FakeYouTubeAdapter):
        async def validate_session(self) -> PublisherSessionStatus:
            return await asyncio.to_thread(self._validate_in_thread)

        def _validate_in_thread(self) -> PublisherSessionStatus:
            validation_started.set()
            release_validation.wait(timeout=10)
            self.validate_calls += 1
            return PublisherSessionStatus(
                valid=True,
                publisher="fixture",
                detail="Fixture session valid.",
                checks={"configured channel URL": True},
            )

    adapter = ThreadedValidationAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    validate_task = asyncio.create_task(publisher.validate_session())
    try:
        assert await asyncio.to_thread(validation_started.wait, 2)
        validate_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(validate_task, timeout=1)
        with database.session() as session:
            lease = session.get(PublisherBrowserLease, publisher.publisher_name)
            assert lease is not None
            assert lease.attempt_id is None

        release_validation.set()

        def lease_absent() -> bool:
            with database.session() as session:
                return session.get(PublisherBrowserLease, publisher.publisher_name) is None

        await _wait_until(lease_absent)
    finally:
        release_validation.set()
        if not validate_task.done():
            validate_task.cancel()

    assert adapter.validate_calls == 1


@pytest.mark.asyncio
async def test_detached_browser_failure_is_recorded_before_lease_release(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    browser_started = threading.Event()
    release_browser = threading.Event()

    class FailingThreadedAdapter(FakeYouTubeAdapter):
        async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
            return await asyncio.to_thread(self._schedule_in_thread, post)

        def _schedule_in_thread(self, post: PreparedPost) -> BrowserScheduleReceipt:
            browser_started.set()
            release_browser.wait(timeout=10)
            raise RuntimeError("browser thread exploded before submission")

    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FailingThreadedAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    process_task = asyncio.create_task(publisher.process_queued_attempt(attempt_id))
    try:
        assert await asyncio.to_thread(browser_started.wait, 2)
        process_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(process_task, timeout=1)
        release_browser.set()
        await _wait_until(
            lambda: publisher.attempt_status(attempt_id)["status"] == "failed_before_submission"
        )
    finally:
        release_browser.set()
        if not process_task.done():
            process_task.cancel()

    assert "browser thread exploded" in str(publisher.attempt_status(attempt_id)["error_summary"])

    def lease_absent() -> bool:
        with database.session() as session:
            return session.get(PublisherBrowserLease, publisher.publisher_name) is None

    await _wait_until(lease_absent)


@pytest.mark.asyncio
async def test_cancellation_while_waiting_for_browser_lease_cannot_orphan_heartbeat(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(youtube_module, "PUBLISHER_BROWSER_LEASE_TTL_SECONDS", 0.5)
    proposal_id = await _scheduled_proposal(database, settings)
    enabled_settings = _authorized_settings(settings)
    holder = YouTubeBrowserPublisher(database, enabled_settings, FakeYouTubeAdapter())
    queued = holder.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    first_lease = holder._acquire_browser_publishing_lease(attempt_id)

    waiting_database = Database(settings)
    waiting = YouTubeBrowserPublisher(
        waiting_database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    waiting_task = asyncio.create_task(waiting.process_queued_attempt(attempt_id))
    try:
        await asyncio.sleep(0.2)
        waiting_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiting_task, timeout=1)

        first_lease.release()
        await asyncio.sleep(0.15)
        with database.session() as session:
            assert (
                session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name) is None
            )
    finally:
        if not waiting_task.done():
            waiting_task.cancel()
        first_lease.release()
        waiting_database.engine.dispose()


@pytest.mark.asyncio
async def test_waiting_queued_worker_stays_paused_behind_blocked_session(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    attempts = publisher.queue_attempts([first_id, second_id])
    first_attempt_id = int(attempts[0]["id"])
    second_attempt_id = int(attempts[1]["id"])
    publisher._record_preflight_failure(first_attempt_id, "saved session is blocked")

    with pytest.raises(ValueError, match="saved session is blocked"):
        await publisher.process_queued_attempt(second_attempt_id)

    assert adapter.validate_calls == 0
    assert adapter.schedule_calls == []
    assert publisher.attempt_status(first_attempt_id)["status"] == "blocked_session"
    assert publisher.attempt_status(second_attempt_id)["status"] == "queued"
    with database.session() as session:
        assert session.get(PublisherBrowserLease, publisher.publisher_name) is None


@pytest.mark.asyncio
async def test_persisted_queue_starts_after_application_restart(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)

    coordinator = PublisherQueueCoordinator(publisher)
    coordinator.start()
    for _ in range(200):
        if publisher.attempt_status(int(queued["id"]))["status"] == "verified":
            break
        await asyncio.sleep(0.01)

    assert publisher.attempt_status(int(queued["id"]))["status"] == "verified"
    assert len(adapter.schedule_calls) == 1
    assert coordinator.status()["queued"] == 0


@pytest.mark.asyncio
async def test_lineup_batch_validates_every_post_before_queueing(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(
        database,
        enabled_settings,
        FakeYouTubeAdapter(),
    )
    with database.session() as session:
        second = session.get(Proposal, second_id)
        assert second is not None
        second.status = "rejected"

    with pytest.raises(ValueError, match="internally scheduled proposal"):
        publisher.queue_attempts([first_id, second_id])

    with database.session() as session:
        attempts = session.scalars(select(PublishAttempt)).all()
    assert attempts == []

    with database.session() as session:
        second = session.get(Proposal, second_id)
        assert second is not None
        second.status = "internally_scheduled"

    original_queue = publisher._queue_preflight_in_session
    queue_calls = 0

    def fail_second_queue(*args: object, **kwargs: object) -> PublishAttempt:
        nonlocal queue_calls
        attempt = original_queue(*args, **kwargs)
        queue_calls += 1
        if queue_calls == 2:
            raise RuntimeError("simulated second insert failure")
        return attempt

    monkeypatch.setattr(publisher, "_queue_preflight_in_session", fail_second_queue)
    with pytest.raises(RuntimeError, match="second insert failure"):
        publisher.queue_attempts([first_id, second_id])

    with database.session() as session:
        attempts = session.scalars(select(PublishAttempt)).all()
    assert attempts == []


@pytest.mark.asyncio
async def test_lineup_batch_is_serialized_and_deduplicated(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    coordinator = PublisherQueueCoordinator(publisher)

    queued = coordinator.enqueue_many([first_id, second_id, first_id])
    assert len(queued["attempts"]) == 2

    for _ in range(300):
        if coordinator.status()["queued"] == 0 and not coordinator.status()["running"]:
            break
        await asyncio.sleep(0.01)

    assert [post.proposal_id for post in adapter.schedule_calls] == [
        first_id,
        second_id,
    ]
    assert coordinator.status()["queued"] == 0
    assert coordinator.status()["running"] is False


@pytest.mark.asyncio
async def test_lineup_edit_preserves_punctuation_and_supersedes_stale_payload(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)
    original = ProposalService(database, settings).detail(proposal_id)
    original_slot = datetime.fromisoformat(str(original["scheduled_publish_at"]))
    new_date = original_slot.astimezone(ZoneInfo(settings.timezone)).date() + timedelta(days=2)

    result = await publisher.update_lineup(
        proposal_id,
        final_caption="Wait... what?!",
        new_date=new_date,
    )

    assert result["requeue_proposal_ids"] == []
    assert result["externally_synced"] is False
    assert publisher.attempt_status(int(queued["id"]))["status"] == "superseded"
    updated = ProposalService(database, settings).detail(proposal_id)
    assert updated["final_caption"] == "Wait... what?!"
    assert (
        datetime.fromisoformat(str(updated["scheduled_publish_at"]))
        .astimezone(ZoneInfo(settings.timezone))
        .date()
        == new_date
    )
    assert adapter.edit_calls == []


@pytest.mark.asyncio
async def test_lineup_move_accepts_a_full_channel_timezone_timestamp(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    with database.session() as session:
        channel = get_channel(session, settings.channel_handle)
        channel.timezone = "America/Vancouver"
    publisher = YouTubeBrowserPublisher(database, settings, FakeYouTubeAdapter())
    new_date = datetime.now(ZoneInfo("America/Vancouver")).date() + timedelta(days=10)
    new_timestamp = datetime(
        new_date.year,
        new_date.month,
        new_date.day,
        14,
        45,
        tzinfo=ZoneInfo("America/Vancouver"),
    )

    await publisher.update_lineup(
        proposal_id,
        final_caption=None,
        new_scheduled_publish_at=new_timestamp,
    )

    updated = ProposalService(database, settings).detail(proposal_id)
    slot = datetime.fromisoformat(str(updated["scheduled_publish_at"]))
    configured = slot.astimezone(ZoneInfo("America/Vancouver"))
    assert configured.date() == new_date
    assert (configured.hour, configured.minute) == (14, 45)


@pytest.mark.asyncio
async def test_confirmed_external_posts_are_immutable_in_normal_lineup_actions(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)
    await publisher.process_queued_attempt(int(queued["id"]))
    before = ProposalService(database, settings).detail(proposal_id)
    with pytest.raises(ValueError, match="immutable"):
        await publisher.update_lineup(
            proposal_id,
            final_caption="Would you trust this look?!",
            new_date=None,
        )
    with pytest.raises(ValueError, match="immutable"):
        await publisher.remove_from_lineup(proposal_id)

    assert adapter.edit_calls == []
    assert adapter.remove_calls == []
    after = ProposalService(database, settings).detail(proposal_id)
    assert after == before


@pytest.mark.asyncio
async def test_lineup_occupied_date_swaps_slots_without_a_daily_conflict(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    publisher = YouTubeBrowserPublisher(database, settings, FakeYouTubeAdapter())
    proposals = ProposalService(database, settings)
    first_before = proposals.detail(first_id)
    second_before = proposals.detail(second_id)
    second_slot = datetime.fromisoformat(str(second_before["scheduled_publish_at"]))
    with database.session() as session:
        second = session.get(Proposal, second_id)
        assert second is not None
        second.scheduled_publish_at = second_slot.replace(hour=11, minute=30).isoformat()
    second_before = proposals.detail(second_id)
    second_date = (
        datetime.fromisoformat(str(second_before["scheduled_publish_at"]))
        .astimezone(ZoneInfo(settings.timezone))
        .date()
    )

    result = await publisher.update_lineup(
        first_id,
        final_caption=None,
        new_date=second_date,
    )

    assert result["swapped_with"] == second_id
    first_after = proposals.detail(first_id)
    second_after = proposals.detail(second_id)
    assert second_after["scheduled_publish_at"] == first_before["scheduled_publish_at"]
    assert (
        datetime.fromisoformat(str(first_after["scheduled_publish_at"]))
        .astimezone(ZoneInfo(settings.timezone))
        .date()
        == second_date
    )
    local_dates = {
        datetime.fromisoformat(str(item["scheduled_publish_at"]))
        .astimezone(ZoneInfo(settings.timezone))
        .date()
        for item in (first_after, second_after)
    }
    assert len(local_dates) == 2


@pytest.mark.asyncio
async def test_lineup_move_rejects_multiple_existing_posts_on_target_date(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    proposals = ProposalService(database, settings)
    first_before = proposals.detail(first_id)
    second_before = proposals.detail(second_id)
    second_slot = datetime.fromisoformat(str(second_before["scheduled_publish_at"]))

    with database.session() as session:
        second = session.get(Proposal, second_id)
        assert second is not None
        copied_fields = {
            column.name: getattr(second, column.name)
            for column in Proposal.__table__.columns
            if column.name not in {"id", "created_at", "updated_at"}
        }
        copied_fields["planned_publish_at"] = (
            datetime.fromisoformat(second.planned_publish_at) + timedelta(hours=1)
        ).isoformat()
        copied_fields["scheduled_publish_at"] = (second_slot + timedelta(hours=1)).isoformat()
        session.add(Proposal(**copied_fields))

    target_date = second_slot.astimezone(ZoneInfo(settings.timezone)).date()
    publisher = YouTubeBrowserPublisher(database, settings, FakeYouTubeAdapter())
    with pytest.raises(ValueError, match="multiple active RunWay posts"):
        await publisher.update_lineup(
            first_id,
            final_caption=None,
            new_date=target_date,
        )

    assert (
        proposals.detail(first_id)["scheduled_publish_at"] == first_before["scheduled_publish_at"]
    )


@pytest.mark.asyncio
async def test_unverified_lineup_edit_is_blocked_and_keeps_local_record_unchanged(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    enabled_settings = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, enabled_settings, adapter)
    queued = publisher.queue_attempt(proposal_id)
    await publisher.process_queued_attempt(int(queued["id"]))
    before = ProposalService(database, settings).detail(proposal_id)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publish_unverified"

    with pytest.raises(ValueError, match="unverified"):
        await publisher.update_lineup(
            proposal_id,
            final_caption="Do not save this?!",
            new_date=None,
        )

    after = ProposalService(database, settings).detail(proposal_id)
    assert after["final_caption"] == before["final_caption"]
    assert after["scheduled_publish_at"] == before["scheduled_publish_at"]


@pytest.mark.asyncio
async def test_overdue_internal_lineup_post_can_move_to_a_future_slot(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    timezone = ZoneInfo(settings.timezone)
    overdue = datetime.now(timezone) - timedelta(days=1)
    overdue = overdue.replace(hour=10, minute=0, second=0, microsecond=0)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.scheduled_publish_at = overdue.isoformat()

    future_date = datetime.now(timezone).date() + timedelta(days=2)
    publisher = YouTubeBrowserPublisher(database, settings, FakeYouTubeAdapter())
    result = await publisher.update_lineup(
        proposal_id,
        final_caption=None,
        new_date=future_date,
    )

    assert result["requeue_proposal_ids"] == []
    updated = ProposalService(database, settings).detail(proposal_id)
    moved = datetime.fromisoformat(str(updated["scheduled_publish_at"]))
    assert moved.astimezone(timezone).date() == future_date
    assert moved.astimezone(timezone).hour == 10


@pytest.mark.asyncio
async def test_connector_check_works_while_disabled_without_arming_saved_session(
    database: Database,
    settings: Settings,
) -> None:
    adapter = FakeYouTubeAdapter()
    disabled = YouTubeBrowserPublisher(database, settings, adapter)

    status = await disabled.validate_channel_access(settings.publisher_channel_url)

    assert status.valid is True
    assert adapter.channel_access_calls == [settings.publisher_channel_url]
    enabled = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    assert enabled.connection_status()["state"] == "unchecked"


@pytest.mark.asyncio
async def test_connector_rejects_a_different_managed_channel(
    database: Database,
    settings: Settings,
) -> None:
    publisher = YouTubeBrowserPublisher(database, settings, FakeYouTubeAdapter())

    with pytest.raises(ValueError, match="pinned to Qlob"):
        await publisher.validate_channel_access("https://www.youtube.com/@another-channel")


def test_loaded_channel_identity_requires_an_exact_path_segment(settings: Settings) -> None:
    adapter = PlaywrightYouTubeAdapter(settings)

    assert adapter._configured_channel_loaded(SimpleNamespace(url=settings.publisher_channel_url))
    assert adapter._configured_channel_loaded(
        SimpleNamespace(url="https://www.youtube.com/@Qlob/posts")
    )
    assert not adapter._configured_channel_loaded(
        SimpleNamespace(
            url=(f"https://www.youtube.com/channel/not-{settings.publisher_channel_id}/posts")
        )
    )
    assert not adapter._configured_channel_loaded(
        SimpleNamespace(url="https://www.youtube.com/@Qlob-imposter/posts")
    )


def test_saved_session_status_is_scoped_to_the_configured_channel(
    database: Database,
    settings: Settings,
) -> None:
    with database.session() as session:
        session.add(
            AuditEvent(
                event_type="youtube_session_validated",
                entity_type="publisher",
                entity_id=None,
                details_json=(
                    '{"valid": true, "publisher": "fixture", '
                    '"detail": "Wrong channel", "checks": {}, '
                    '"checked_channel_id": "UC-not-qLOB"}'
                ),
            )
        )

    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )

    assert publisher.connection_status()["state"] == "unchecked"


@pytest.mark.asyncio
async def test_persisted_session_block_prevents_other_queued_work_after_restart(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.session_valid = False
    adapter.session_detail = "Sign in to the Qlob Editor account."
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    attempts = publisher.queue_attempts([first_id, second_id])

    with pytest.raises(ValueError, match="Sign in"):
        await publisher.process_queued_attempt(int(attempts[0]["id"]))
    assert publisher.attempt_status(int(attempts[0]["id"]))["status"] == ("blocked_session")
    assert publisher.attempt_status(int(attempts[1]["id"]))["status"] == "queued"

    adapter.session_valid = True
    restarted = PublisherQueueCoordinator(publisher)
    status = restarted.start()
    await asyncio.sleep(0.05)

    assert status["paused"] is True
    assert publisher.attempt_status(int(attempts[1]["id"]))["status"] == "queued"
    assert adapter.schedule_calls == []


def test_explicit_empty_lineup_selection_is_never_expanded_to_all_posts(
    database: Database,
    settings: Settings,
) -> None:
    application = FastAPI()
    application.include_router(build_proposal_router(database, settings))

    with TestClient(application, base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            "/api/lineup/push",
            json={"confirmed": True, "mode": "assisted", "proposal_ids": []},
        )

    assert response.status_code == 422
    assert "select at least one" in response.json()["detail"]


@pytest.mark.asyncio
async def test_waiting_lineup_post_cannot_bypass_batch_confirmation_through_retry(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    application = FastAPI()
    application.include_router(build_proposal_router(database, settings))

    with TestClient(application, base_url="http://127.0.0.1:8000") as client:
        response = client.post(f"/api/lineup/{proposal_id}/retry")

    assert response.status_code == 422
    assert "failed-before-submission" in response.json()["detail"]
    with database.session() as session:
        assert session.scalars(select(PublishAttempt)).all() == []


def test_queue_resume_requires_a_fresh_saved_session_check(
    database: Database,
    settings: Settings,
) -> None:
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    coordinator = PublisherQueueCoordinator(publisher)

    with pytest.raises(ValueError, match="fresh successful saved-session check"):
        coordinator.resume()


def _simulate_crash_mid_submit(
    database: Database,
    attempt_id: int,
    proposal_id: int,
) -> None:
    """Leave the row a process crash would: submitting with no recorded result."""
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        attempt.status = "submitting"
        # Backdated past the live-submission window a recovery sweep respects.
        attempt.submitted_at = datetime.now(UTC) - timedelta(minutes=30)
        attempt.completed_at = None
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publishing"


@pytest.mark.asyncio
async def test_interrupted_submission_recovers_as_unverified_without_resubmitting(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)
    _simulate_crash_mid_submit(database, int(queued["id"]), proposal_id)

    coordinator = PublisherQueueCoordinator(publisher)
    snapshot = coordinator.status()

    # The stale row is settled as an unverified submission: it no longer counts
    # as queue work, but it is never re-executed either.
    assert publisher.attempt_status(int(queued["id"]))["status"] == ("submitted_unverified")
    assert snapshot["proposal_ids"] == []
    assert coordinator.status()["queued"] == 0
    with database.session() as session:
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        assert attempt.completed_at is not None
        assert attempt.error_summary is not None
        assert "interrupted" in attempt.error_summary
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
    assert adapter.schedule_calls == []

    # The proposal cannot be silently re-queued (that would double-schedule a
    # possibly submitted post); the only way forward is the verify path.
    with pytest.raises(ValueError, match="internally scheduled proposal"):
        publisher.queue_attempt(proposal_id)
    assert adapter.schedule_calls == []

    verification = await publisher.verify_scheduled_post(proposal_id)
    assert verification.verified is True
    assert verification.status == "externally_scheduled"


@pytest.mark.asyncio
async def test_recently_submitted_attempt_is_never_touched_by_recovery(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)

    # A `submitting` row this fresh could belong to a live submission in
    # another process, so the sweep leaves it and the proposal untouched.
    with database.session() as session:
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        attempt.status = "submitting"
        attempt.submitted_at = datetime.now(UTC)
        attempt.completed_at = None
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publishing"

    snapshot = PublisherQueueCoordinator(publisher).status()

    assert publisher.attempt_status(int(queued["id"]))["status"] == "submitting"
    assert snapshot["proposal_ids"] == [proposal_id]
    assert adapter.schedule_calls == []


@pytest.mark.asyncio
async def test_interrupted_submission_does_not_stall_other_queued_work(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    stale = publisher.queue_attempt(first_id)
    queued = publisher.queue_attempt(second_id)
    _simulate_crash_mid_submit(database, int(stale["id"]), first_id)

    coordinator = PublisherQueueCoordinator(publisher)
    coordinator.start()
    for _ in range(600):
        if publisher.attempt_status(int(queued["id"]))["status"] == "verified":
            break
        await asyncio.sleep(0.01)

    assert coordinator.status()["paused"] is False, coordinator.status()
    assert publisher.attempt_status(int(queued["id"]))["status"] == "verified"
    assert [post.proposal_id for post in adapter.schedule_calls] == [second_id]
    assert publisher.attempt_status(int(stale["id"]))["status"] == ("submitted_unverified")
    assert coordinator.status()["proposal_ids"] == []


@pytest.mark.asyncio
async def test_attempt_with_impossible_timestamps_is_never_executed_or_counted(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    now = datetime.now(UTC)
    with database.session() as session:
        corrupt = PublishAttempt(
            proposal_id=proposal_id,
            publisher=publisher.publisher_name,
            status="queued",
            confirmation_token_hash="c" * 64,
            payload_hash="d" * 64,
            planned_publish_at="2030-01-01T10:00:00-05:00",
            expires_at=now + timedelta(days=1),
            submitted_at=None,
            completed_at=now,
        )
        session.add(corrupt)
        session.flush()
        corrupt_id = corrupt.id

    # A row whose status string is queued but whose timestamps say finished is
    # inert: it is never picked for execution and never counted as queue work.
    assert publisher.next_queued_attempt_id() is None
    snapshot = PublisherQueueCoordinator(publisher).status()
    assert snapshot["queued"] == 0
    assert snapshot["proposal_ids"] == []
    assert publisher.attempt_status(corrupt_id)["status"] == "unknown"
    with pytest.raises(ValueError, match="superseded before submission"):
        await publisher.process_queued_attempt(corrupt_id)
    assert adapter.schedule_calls == []


@pytest.mark.asyncio
async def test_publish_attempts_written_by_raw_string_code_load_into_declared_states(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    now = datetime.now(UTC)
    legacy_states = {
        "prepared": {},
        "queued": {},
        "submitting": {"submitted_at": now},
        "blocked_session": {"completed_at": now},
        "verified": {"submitted_at": now, "completed_at": now},
        "submitted_unverified": {"submitted_at": now, "completed_at": now},
        "failed_before_submission": {"submitted_at": now, "completed_at": now},
        "expired": {"completed_at": now},
        "invalidated": {"completed_at": now},
        "superseded": {"completed_at": now},
    }
    with database.session() as session:
        attempts = [
            PublishAttempt(
                proposal_id=proposal_id,
                publisher=f"{publisher.publisher_name}-fixture-{raw_status}",
                status=raw_status,
                confirmation_token_hash=f"{index:064d}",
                payload_hash="e" * 64,
                planned_publish_at="2030-01-01T10:00:00-05:00",
                expires_at=now + timedelta(days=1),
                **fields,
            )
            for index, (raw_status, fields) in enumerate(legacy_states.items())
        ]
        session.add_all(attempts)
        session.flush()
        legacy_ids = [attempt.id for attempt in attempts]

    for attempt_id, raw_status in zip(legacy_ids, legacy_states, strict=True):
        assert publisher.attempt_status(attempt_id)["status"] == raw_status


def _add_raw_attempt(
    database: Database,
    proposal_id: int,
    publisher: YouTubeBrowserPublisher,
    *,
    status: str,
    submitted_at: datetime | None,
    completed_at: datetime | None,
    tag: str,
) -> int:
    now = datetime.now(UTC)
    with database.session() as session:
        attempt = PublishAttempt(
            proposal_id=proposal_id,
            publisher=publisher.publisher_name,
            status=status,
            confirmation_token_hash=tag * 64,
            payload_hash="d" * 64,
            planned_publish_at="2030-01-01T10:00:00-05:00",
            expires_at=now + timedelta(days=1),
            submitted_at=submitted_at,
            completed_at=completed_at,
        )
        session.add(attempt)
        session.flush()
        return attempt.id


# (raw status, submitted_at set, completed_at set) for rows resolving to UNKNOWN
_UNKNOWN_ROWS = {
    # pending status string, timestamps say finished
    "queued_completed": ("queued", False, True),
    # in flight per status, but never crossed the submission boundary
    "submitting_without_submitted_at": ("submitting", False, False),
    # a status string the machine never writes
    "unrecognized_status": ("mystery_status", False, False),
    # settled status string with impossible timestamps
    "verified_without_submitted_at": ("verified", False, True),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("row", list(_UNKNOWN_ROWS))
async def test_unknown_attempt_blocks_queueing_a_duplicate_attempt(
    database: Database,
    settings: Settings,
    row: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    status, submitted, completed = _UNKNOWN_ROWS[row]
    now = datetime.now(UTC)
    corrupt_id = _add_raw_attempt(
        database,
        proposal_id,
        publisher,
        status=status,
        submitted_at=now if submitted else None,
        completed_at=now if completed else None,
        tag="u",
    )
    assert publisher.attempt_status(corrupt_id)["status"] == "unknown"

    # Fail closed: the corrupt row may be a live submission, so no fresh
    # queued attempt is created beside it (that could double-publish).
    with pytest.raises(ValueError, match="unknown state"):
        publisher.queue_attempt(proposal_id)
    with pytest.raises(ValueError, match="unknown state"):
        publisher.queue_attempts([proposal_id])
    with database.session() as session:
        rows = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
        assert [attempt.id for attempt in rows] == [corrupt_id]
    assert publisher.next_queued_attempt_id() is None
    assert adapter.schedule_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("row", list(_UNKNOWN_ROWS))
async def test_timezone_guard_treats_unknown_attempt_as_unfinished(
    database: Database,
    settings: Settings,
    row: str,
) -> None:
    from runway.services.settings import SettingsService

    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        # Take the proposal out of the active-Lineup arm of the guard so only
        # the attempt arm decides.
        proposal.status = "cancelled"
    status, submitted, completed = _UNKNOWN_ROWS[row]
    now = datetime.now(UTC)
    corrupt_id = _add_raw_attempt(
        database,
        proposal_id,
        publisher,
        status=status,
        submitted_at=now if submitted else None,
        completed_at=now if completed else None,
        tag="t",
    )
    service = SettingsService(database, settings)

    with pytest.raises(ValueError, match="timezone cannot change"):
        service.update({"timezone": "America/Vancouver"})

    # Control: once the row is a provably settled attempt the guard opens.
    with database.session() as session:
        attempt = session.get(PublishAttempt, corrupt_id)
        assert attempt is not None
        attempt.status = "superseded"
        attempt.submitted_at = None
        attempt.completed_at = now
    updated = service.update({"timezone": "America/Vancouver"})
    assert updated["timezone"] == "America/Vancouver"


class _CrossProcessRecoveryAdapter(FakeYouTubeAdapter):
    """While the browser submits, another process recovers the row as stale."""

    def __init__(self, database: Database, settings: Settings, *, fail: bool) -> None:
        super().__init__()
        self.database = database
        self.settings = settings
        self.fail = fail
        self.schedule_receipt = BrowserScheduleReceipt(
            submitted=True,
            verified=True,
            external_id="Uglate",
            external_url="https://www.youtube.com/post/Uglate",
            screenshot_paths=["late.png"],
            detail="Late fixture receipt verified.",
        )

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.schedule_calls.append(post)
        with self.database.session() as session:
            attempt = session.scalar(
                select(PublishAttempt).where(PublishAttempt.status == "submitting")
            )
            assert attempt is not None
            attempt.submitted_at = datetime.now(UTC) - timedelta(minutes=30)
        # A second publisher instance has its own lock, like the CLI process. Remove
        # the live lease first: while that lease is fresh, recovery correctly refuses
        # to touch the still-running submission. The late-outcome guard still has to
        # keep evidence if the lease itself is lost or externally corrupted.
        with self.database.session() as session:
            lease = session.get(PublisherBrowserLease, YouTubeBrowserPublisher.publisher_name)
            assert lease is not None
            session.delete(lease)
        other = YouTubeBrowserPublisher(self.database, self.settings, FakeYouTubeAdapter())
        with self.database.session() as session:
            assert other.recover_interrupted_attempts(session) == 1
        if self.fail:
            raise RuntimeError("browser crashed after recovery")
        return self.schedule_receipt


@pytest.mark.asyncio
async def test_blocked_requeue_cannot_overwrite_committed_supersession(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_blocked(database, attempt_id)

    def supersede() -> None:
        other_database, _other = _independent_publisher(settings)
        try:
            with other_database.session() as session:
                invalidated = YouTubeBrowserPublisher._invalidate_active_attempts(
                    session,
                    proposal_id,
                    datetime.now(UTC),
                )
                assert invalidated == 1
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, supersede)
    race.arm()
    try:
        requeued = publisher.requeue_blocked_session_attempts()
    finally:
        race.disarm()

    assert race.fired
    assert requeued == 0
    assert publisher.attempt_status(attempt_id)["status"] == "superseded"
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        assert attempt.error_summary == "Superseded by a confirmed Lineup change."
        resumed = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_resumed")
        ).all()
    assert resumed == []


@pytest.mark.asyncio
async def test_supersession_cannot_overwrite_committed_blocked_requeue(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_blocked(database, attempt_id)

    def requeue() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            assert other.requeue_blocked_session_attempts() == 1
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, requeue)
    race.arm()
    try:
        with (
            pytest.raises(StalePublishAttempt, match="changed before it could be superseded"),
            database.session() as session,
        ):
            YouTubeBrowserPublisher._invalidate_active_attempts(
                session,
                proposal_id,
                datetime.now(UTC),
            )
    finally:
        race.disarm()

    assert race.fired
    assert publisher.attempt_status(attempt_id)["status"] == "queued"
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        assert attempt.error_summary is None
        resumed = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_resumed")
        ).all()
    assert len(resumed) == 1


@pytest.mark.asyncio
async def test_queued_preflight_failure_cannot_overwrite_committed_queue_claim(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.session_valid = False
    adapter.session_detail = "fixture session invalid"
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])

    def claim() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            post = other._consume_queued_attempt(attempt_id)
            assert post.proposal_id == proposal_id
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, claim)
    race.arm()
    try:
        with pytest.raises(StalePublishAttempt, match="claimed before preflight failed"):
            await publisher.process_queued_attempt(attempt_id)
    finally:
        race.disarm()

    assert race.fired
    status = publisher.attempt_status(attempt_id)
    assert status["status"] == "submitting"
    assert status["submitted_at"] is not None
    assert status["completed_at"] is None
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        assert attempt.error_summary is None
        blocked = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_blocked")
        ).all()
    assert blocked == []


@pytest.mark.asyncio
async def test_queue_claim_cannot_overwrite_committed_preflight_failure(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])

    def block() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            other._record_preflight_failure(attempt_id, "fixture session invalid")
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, block)
    race.arm()
    try:
        with pytest.raises(StalePublishAttempt, match="superseded before submission"):
            await publisher.process_queued_attempt(attempt_id)
    finally:
        race.disarm()

    assert race.fired
    status = publisher.attempt_status(attempt_id)
    assert status["status"] == "blocked_session"
    assert status["submitted_at"] is None
    assert status["completed_at"] is not None
    assert "fixture session invalid" in str(status["error_summary"])
    assert adapter.schedule_calls == []
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        assert attempt.error_summary == "fixture session invalid"
        started = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_submission_started")
        ).all()
        blocked = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_blocked")
        ).all()
    assert started == []
    assert len(blocked) == 1


@pytest.mark.asyncio
async def test_preflight_failure_cannot_overwrite_committed_supersession(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.session_valid = False
    adapter.session_detail = "fixture session invalid"
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        adapter,
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])

    def supersede() -> None:
        other_database, _other = _independent_publisher(settings)
        try:
            with other_database.session() as session:
                invalidated = YouTubeBrowserPublisher._invalidate_active_attempts(
                    session,
                    proposal_id,
                    datetime.now(UTC),
                )
                assert invalidated == 1
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, supersede)
    race.arm()
    try:
        with pytest.raises(StalePublishAttempt, match="claimed before preflight failed"):
            await publisher.process_queued_attempt(attempt_id)
    finally:
        race.disarm()

    assert race.fired
    status = publisher.attempt_status(attempt_id)
    assert status["status"] == "superseded"
    assert status["error_summary"] == "Superseded by a confirmed Lineup change."
    assert adapter.schedule_calls == []
    with database.session() as session:
        blocked = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_blocked")
        ).all()
    assert blocked == []


@pytest.mark.asyncio
async def test_supersession_cannot_overwrite_committed_preflight_failure(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])

    def block() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            other._record_preflight_failure(attempt_id, "fixture session invalid")
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, block)
    race.arm()
    try:
        with (
            pytest.raises(StalePublishAttempt, match="changed before it could be superseded"),
            database.session() as session,
        ):
            YouTubeBrowserPublisher._invalidate_active_attempts(
                session,
                proposal_id,
                datetime.now(UTC),
            )
    finally:
        race.disarm()

    assert race.fired
    status = publisher.attempt_status(attempt_id)
    assert status["status"] == "blocked_session"
    assert status["error_summary"] == "fixture session invalid"
    with database.session() as session:
        blocked = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_queue_blocked")
        ).all()
    assert len(blocked) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["receipt", "failure"])
async def test_interrupted_recovery_cannot_overwrite_committed_settlement(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    settlement: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, authorized, FakeYouTubeAdapter())
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)

    def settle() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            if settlement == "receipt":
                other._record_receipt(attempt_id, _verified_race_receipt())
            else:
                other._record_failure(attempt_id, "browser failed before submission")
        finally:
            other_database.engine.dispose()

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, settle)
    race.arm()
    try:
        with database.session() as session:
            recovered = publisher.recover_interrupted_attempts(session)
    finally:
        race.disarm()

    assert race.fired
    assert recovered == 0
    expected = "verified" if settlement == "receipt" else "failed_before_submission"
    assert publisher.attempt_status(attempt_id)["status"] == expected
    with database.session() as session:
        interrupted = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_submission_interrupted")
        ).all()
    assert interrupted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["receipt", "failure"])
async def test_settlement_cannot_overwrite_committed_interrupted_recovery(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    settlement: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, authorized, FakeYouTubeAdapter())
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)

    def recover() -> None:
        assert _recover_with_independent_publisher(settings) == 1

    race = _FirstAttemptWriteRace(monkeypatch, attempt_id, recover)
    race.arm()
    receipt_result = None
    try:
        if settlement == "receipt":
            receipt_result = publisher._record_receipt(attempt_id, _verified_race_receipt())
        else:
            publisher._record_failure(attempt_id, "browser failed after recovery")
    finally:
        race.disarm()

    assert race.fired
    if receipt_result is not None:
        assert receipt_result.status == "publish_unverified"
    assert publisher.attempt_status(attempt_id)["status"] == "submitted_unverified"
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        assert attempt.error_summary is not None
        assert "interrupted" in attempt.error_summary
        if settlement == "receipt":
            assert "Late verified receipt" in attempt.error_summary
            assert attempt.external_id == "Ugrace"
        else:
            assert "Late failure" in attempt.error_summary
            assert "browser failed after recovery" in attempt.error_summary
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        late = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == f"youtube_late_{settlement}")
        ).all()
    assert len(late) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_verified", [True, False])
@pytest.mark.parametrize("human_verified", [True, False])
async def test_human_verification_winning_during_submission_settles_before_late_receipt(
    database: Database,
    settings: Settings,
    human_verified: bool,
    browser_verified: bool,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = _VerifyDuringScheduleAdapter(
        authorized,
        _outcome_receipt(verified=human_verified, label="human"),
    )
    adapter.schedule_receipt = _outcome_receipt(verified=browser_verified, label="browser")
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)

    result = await publisher.process_queued_attempt(int(queued["id"]))

    expected_status = "externally_scheduled" if human_verified else "publish_unverified"
    expected_attempt = "verified" if human_verified else "submitted_unverified"
    assert adapter.verification_status == expected_status
    assert result.status == expected_status
    assert "recorded for review" in result.detail
    assert publisher.attempt_status(int(queued["id"]))["status"] == expected_attempt
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == expected_status
        if human_verified:
            assert proposal.external_post_id == "Ughuman"
        else:
            assert proposal.external_post_id is None
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        if human_verified:
            assert attempt.external_id == "Ughuman"
        elif browser_verified:
            # The late browser receipt is evidence only; it must not move the
            # proposal state the already committed human verification wrote.
            assert attempt.external_id == "Ugbrowser"
        late = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_receipt")
        ).all()
        assert len(late) == 1
        assert "browser outcome" in late[0].details_json
        if browser_verified:
            assert "Ugbrowser" in late[0].details_json


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_verified", [True, False])
@pytest.mark.parametrize("human_verified", [True, False])
async def test_receipt_winning_during_human_verification_is_never_overwritten(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    human_verified: bool,
    browser_verified: bool,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    adapter.verify_receipt = _outcome_receipt(verified=human_verified, label="human")
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)
    browser_receipt = _outcome_receipt(verified=browser_verified, label="browser")

    def receipt_wins() -> None:
        other_database, other = _independent_publisher(settings)
        try:
            other._record_receipt(attempt_id, browser_receipt)
        finally:
            other_database.engine.dispose()

    race = _FirstSettlementWriteRace(monkeypatch, attempt_id, proposal_id, receipt_wins)
    race.arm()
    try:
        verification = await publisher.verify_scheduled_post(proposal_id)
    finally:
        race.disarm()

    assert race.fired
    expected_status = (
        "externally_scheduled" if browser_verified or human_verified else "publish_unverified"
    )
    expected_attempt = "verified" if browser_verified else "submitted_unverified"
    assert verification.status == expected_status
    assert verification.verified is human_verified
    assert publisher.attempt_status(attempt_id)["status"] == expected_attempt
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == expected_status
        if browser_verified:
            # The first committed verified receipt identity is newer committed
            # state; a racing verification never replaces it.
            assert proposal.external_post_id == "Ugbrowser"
        elif human_verified:
            assert proposal.external_post_id == "Ughuman"
        else:
            assert proposal.external_post_id is None
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        if browser_verified:
            assert attempt.external_id == "Ugbrowser"
        elif human_verified:
            assert attempt.external_id == "Ughuman"
        late_verification = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(late_verification) == 1
        assert "human outcome" in late_verification[0].details_json
        outcome_events = session.scalars(
            select(AuditEvent).where(
                AuditEvent.event_type.in_(
                    [
                        "youtube_schedule_verified",
                        "youtube_submission_unverified",
                        "youtube_conflicting_verification",
                    ]
                )
            )
        ).all()
        assert any("human outcome" in event.details_json for event in outcome_events)


@pytest.mark.asyncio
async def test_verification_write_lock_prevents_a_stale_sqlite_snapshot_race(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    adapter.verify_receipt = _outcome_receipt(verified=True, label="human")
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)
    verification_write_ready = threading.Event()
    competitor_done = threading.Event()
    competitor_errors: list[str] = []
    original_transition = YouTubeBrowserPublisher._conditional_attempt_transition

    def gated_transition(self: YouTubeBrowserPublisher, *args: Any, **kwargs: Any) -> bool:
        if not verification_write_ready.is_set():
            verification_write_ready.set()
            assert competitor_done.wait(timeout=10)
        return original_transition(self, *args, **kwargs)

    def receipt_wins_before_verification_write() -> None:
        try:
            assert verification_write_ready.wait(timeout=10)
            other_database, other = _independent_publisher(settings)
            try:
                other._record_receipt(
                    attempt_id,
                    _outcome_receipt(verified=True, label="browser"),
                )
            finally:
                other_database.engine.dispose()
        except BaseException:
            competitor_errors.append(traceback.format_exc())
        finally:
            competitor_done.set()

    monkeypatch.setattr(
        YouTubeBrowserPublisher,
        "_conditional_attempt_transition",
        gated_transition,
    )
    competitor = threading.Thread(target=receipt_wins_before_verification_write)
    competitor.start()
    try:
        verification = await publisher.verify_scheduled_post(proposal_id)
    finally:
        competitor_done.set()
        competitor.join(timeout=10)

    assert not competitor.is_alive()
    assert competitor_errors
    assert "locked" in competitor_errors[0].lower()
    assert verification.status == "externally_scheduled"
    assert publisher.attempt_status(attempt_id)["status"] == "verified"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        attempt = session.get(PublishAttempt, attempt_id)
        late_verification = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
    assert proposal is not None
    assert proposal.external_post_id == "Ughuman"
    assert attempt is not None
    assert attempt.external_id == "Ughuman"
    assert late_verification == []


@pytest.mark.asyncio
async def test_repeat_verification_adds_audit_without_replacing_first_committed_evidence(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = _outcome_receipt(verified=True, label="browser")
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)
    await publisher.process_queued_attempt(int(queued["id"]))
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        first_verified_at = proposal.scheduled_verified_at
    assert first_verified_at is not None

    adapter.verify_receipt = _outcome_receipt(verified=True, label="human")
    verification = await publisher.verify_scheduled_post(proposal_id)

    assert verification.status == "externally_scheduled"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        audits = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_schedule_verified")
        ).all()
    assert proposal is not None
    assert proposal.external_post_id == "Ugbrowser"
    assert proposal.external_post_url == "https://www.youtube.com/post/Ugbrowser"
    assert proposal.scheduled_verified_at == first_verified_at
    assert any("human outcome" in event.details_json for event in audits)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "committed_status",
    [
        ProposalStatus.PUBLISHED,
        ProposalStatus.PUBLISH_FAILED,
        ProposalStatus.CANCELLED,
    ],
)
async def test_receipt_settles_attempt_without_overwriting_newer_committed_proposal_state(
    database: Database,
    settings: Settings,
    committed_status: ProposalStatus,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    publisher = YouTubeBrowserPublisher(database, authorized, FakeYouTubeAdapter())
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = committed_status.value

    result = publisher._record_receipt(
        attempt_id,
        _outcome_receipt(verified=True, label="browser"),
    )

    assert result.status == committed_status.value
    assert publisher.attempt_status(attempt_id)["status"] == "verified"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        attempt = session.get(PublishAttempt, attempt_id)
        conflicts = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_conflicting_receipt")
        ).all()
    assert proposal is not None
    assert proposal.status == committed_status.value
    assert attempt is not None
    assert attempt.external_id == "Ugbrowser"
    assert len(conflicts) == 1
    assert '"resolution": "conflicting"' in conflicts[0].details_json
    assert "Ugbrowser" in conflicts[0].details_json


@pytest.mark.asyncio
@pytest.mark.parametrize("settlement", ["receipt", "verification"])
async def test_unverified_settlement_truncates_huge_error_detail(
    database: Database,
    settings: Settings,
    settlement: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database, _authorized_settings(settings), FakeYouTubeAdapter()
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)
    receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="x" * 5000,
    )

    if settlement == "receipt":
        publisher._record_receipt(attempt_id, receipt)
    else:
        _post, lineage = publisher._verification_post(proposal_id)
        publisher._record_verification_outcome(proposal_id, receipt, lineage)

    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
    assert attempt is not None
    assert attempt.error_summary is not None
    assert len(attempt.error_summary) == 2000


@pytest.mark.asyncio
async def test_late_receipt_preserves_evidence_when_stored_screenshot_json_is_corrupt(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database, _authorized_settings(settings), FakeYouTubeAdapter()
    )
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    _mark_attempt_stale_submitting(database, attempt_id, proposal_id)
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        attempt.status = "submitted_unverified"
        attempt.completed_at = datetime.now(UTC)
        attempt.screenshot_paths_json = "not-json"
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publish_unverified"

    result = publisher._record_receipt(
        attempt_id,
        _outcome_receipt(verified=True, label="browser"),
    )

    assert result.status == "publish_unverified"
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        late = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_receipt")
        ).all()
    assert attempt is not None
    assert attempt.external_id == "Ugbrowser"
    assert attempt.screenshot_paths_json == "not-json"
    assert len(late) == 1
    assert "browser.png" in late[0].details_json


@pytest.mark.asyncio
async def test_receipt_after_cross_process_recovery_is_recorded_not_lost(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = _CrossProcessRecoveryAdapter(database, authorized, fail=False)
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)

    result = await publisher.process_queued_attempt(int(queued["id"]))

    # No illegal transition: the recovered state stands and only the human
    # verify path can move the proposal forward ...
    assert result.status == "publish_unverified"
    assert "Late fixture receipt verified." in result.detail
    assert publisher.attempt_status(int(queued["id"]))["status"] == "submitted_unverified"
    with database.session() as session:
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        assert attempt.completed_at is not None
        # ... but the receipt detail and evidence are kept.
        assert attempt.external_id == "Uglate"
        assert attempt.external_url == "https://www.youtube.com/post/Uglate"
        assert attempt.screenshot_paths_json == '["late.png"]'
        assert attempt.error_summary is not None
        assert "interrupted" in attempt.error_summary
        assert "Late verified receipt" in attempt.error_summary
        assert "Late fixture receipt verified." in attempt.error_summary
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        late = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_receipt")
        ).all()
        assert len(late) == 1
        assert "Late fixture receipt verified." in late[0].details_json
        assert "Uglate" in late[0].details_json
    assert len(adapter.schedule_calls) == 1


@pytest.mark.asyncio
async def test_failure_after_cross_process_recovery_keeps_detail_and_original_error(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = _CrossProcessRecoveryAdapter(database, authorized, fail=True)
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)

    with pytest.raises(RuntimeError, match="browser crashed after recovery"):
        await publisher.process_queued_attempt(int(queued["id"]))

    assert publisher.attempt_status(int(queued["id"]))["status"] == "submitted_unverified"
    with database.session() as session:
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        assert attempt.error_summary is not None
        assert "browser crashed after recovery" in attempt.error_summary
        late = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_failure")
        ).all()
        assert len(late) == 1
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"


@pytest.mark.asyncio
async def test_rows_written_by_base_code_paths_load_into_declared_states(
    database: Database,
    settings: Settings,
) -> None:
    """Replay the exact raw-string writes of the pre-lifecycle publisher.

    Each step copies the attribute assignments (and their order) that
    origin/audit/implicit-state-machines `youtube.py` performed, one committed
    session per publisher call, so the rows are the ones old code left behind.
    """
    from runway.db.repositories import publish_attempt_may_be_unsettled
    from runway.domain.state_machine import attempt_blocks_new_work, attempt_status_of

    proposal_id = await _scheduled_proposal(database, settings)
    publisher = YouTubeBrowserPublisher(
        database,
        _authorized_settings(settings),
        FakeYouTubeAdapter(),
    )
    counter = iter(range(10_000))

    def create(status: str) -> int:
        # prepare_schedule ("prepared") / _queue_preflight_in_session ("queued")
        now = datetime.now(UTC)
        with database.session() as session:
            fixture_index = next(counter)
            attempt = PublishAttempt(
                proposal_id=proposal_id,
                publisher=f"{publisher.publisher_name}-fixture-{fixture_index}",
                status=status,
                confirmation_token_hash=f"{fixture_index:064d}",
                payload_hash="e" * 64,
                planned_publish_at="2030-01-01T10:00:00-05:00",
                expires_at=now + timedelta(days=1),
            )
            session.add(attempt)
            session.flush()
            return attempt.id

    def step(attempt_id: int, name: str) -> None:
        now = datetime.now(UTC)
        with database.session() as session:
            attempt = session.get(PublishAttempt, attempt_id)
            assert attempt is not None
            if name == "supersede_prepared":  # re-prepare / queue over prepared
                attempt.status = "superseded"
                attempt.completed_at = now
            elif name == "preflight_failure":  # _record_preflight_failure
                attempt.status = "blocked_session"
                attempt.error_summary = "session invalid"
                attempt.completed_at = datetime.now(UTC)
            elif name == "requeue":  # requeue_blocked_attempts
                attempt.status = "queued"
                attempt.error_summary = None
                attempt.completed_at = None
                attempt.expires_at = now + timedelta(days=1)
            elif name == "lineup_invalidate":  # Lineup-change invalidation
                attempt.status = "superseded"
                attempt.error_summary = "Superseded by a confirmed Lineup change."
                attempt.completed_at = now
            elif name == "expire":  # _consume_confirmation, token expired
                attempt.status = "expired"
                attempt.completed_at = now
            elif name == "invalidate":  # _consume_*, payload changed
                attempt.status = "invalidated"
                attempt.completed_at = now
            elif name == "submit":  # _consume_*, accepted
                attempt.status = "submitting"
                attempt.submitted_at = now
            elif name == "fail":  # _record_failure
                attempt.status = "failed_before_submission"
                attempt.error_summary = "browser failed"
                attempt.completed_at = now
            elif name in {"receipt_verified", "receipt_unverified"}:  # _record_receipt
                verified = name == "receipt_verified"
                attempt.status = "verified" if verified else "submitted_unverified"
                attempt.external_id = "Uglegacy"
                attempt.external_url = "https://www.youtube.com/post/Uglegacy"
                attempt.screenshot_paths_json = "[]"
                attempt.error_summary = None if verified else "unverified"
                attempt.completed_at = now
            else:  # pragma: no cover - test table typo
                raise AssertionError(name)

    paths: dict[tuple[str, ...], str] = {
        ("prepared",): "prepared",
        ("prepared", "supersede_prepared"): "superseded",
        ("prepared", "expire"): "expired",
        ("prepared", "invalidate"): "invalidated",
        ("prepared", "lineup_invalidate"): "superseded",
        ("prepared", "submit"): "submitting",
        ("prepared", "submit", "receipt_verified"): "verified",
        ("prepared", "submit", "receipt_unverified"): "submitted_unverified",
        ("prepared", "submit", "fail"): "failed_before_submission",
        ("queued",): "queued",
        ("queued", "preflight_failure"): "blocked_session",
        ("queued", "preflight_failure", "requeue"): "queued",
        ("queued", "preflight_failure", "lineup_invalidate"): "superseded",
        ("queued", "lineup_invalidate"): "superseded",
        ("queued", "invalidate"): "invalidated",
        ("queued", "submit", "receipt_verified"): "verified",
        ("queued", "submit", "receipt_unverified"): "submitted_unverified",
        ("queued", "submit", "fail"): "failed_before_submission",
        ("queued", "preflight_failure", "requeue", "submit", "receipt_verified"): "verified",
    }
    built: dict[tuple[str, ...], int] = {}
    for path in paths:
        attempt_id = create(path[0])
        for name in path[1:]:
            step(attempt_id, name)
        built[path] = attempt_id

    for path, expected in paths.items():
        assert publisher.attempt_status(built[path])["status"] == expected, path

    # The fail-closed guards neither miss nor over-block legacy rows: exactly
    # the unfinished ones count as unsettled work, and none resolves to UNKNOWN.
    unfinished = {"prepared", "queued", "submitting", "blocked_session"}
    with database.session() as session:
        prefiltered = set(
            session.scalars(
                select(PublishAttempt.id).where(publish_attempt_may_be_unsettled())
            ).all()
        )
        for path, attempt_id in built.items():
            attempt = session.get(PublishAttempt, attempt_id)
            assert attempt is not None
            assert attempt_status_of(attempt).value != "unknown", path
            assert attempt_blocks_new_work(attempt) is (paths[path] in unfinished), path
            assert (attempt_id in prefiltered) is (paths[path] in unfinished), path


async def _wait_for_idle_queue(coordinator: PublisherQueueCoordinator) -> dict[str, object]:
    status = coordinator.status()
    for _ in range(300):
        status = coordinator.status()
        if not status["running"]:
            break
        await asyncio.sleep(0.01)
    return status


@pytest.mark.asyncio
async def test_per_attempt_preflight_failure_settles_that_attempt_and_keeps_queue_moving(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    attempts = publisher.queue_attempts([first_id, second_id])
    # Before the worker reaches the first post its slot drifts inside the
    # five-minute submission window.
    too_close = datetime.now(ZoneInfo(settings.timezone)) + timedelta(minutes=2)
    with database.session() as session:
        proposal = session.get(Proposal, first_id)
        assert proposal is not None
        proposal.scheduled_publish_at = too_close.replace(microsecond=0).isoformat()

    coordinator = PublisherQueueCoordinator(publisher)
    coordinator.start()
    status = await _wait_for_idle_queue(coordinator)

    first = publisher.attempt_status(int(attempts[0]["id"]))
    assert first["status"] == "invalidated"
    assert first["submitted_at"] is None
    assert "five minutes" in str(first["error_summary"])
    assert publisher.attempt_status(int(attempts[1]["id"]))["status"] == "verified"
    assert [post.proposal_id for post in adapter.schedule_calls] == [second_id]
    assert status["paused"] is False
    assert status["queued"] == 0
    detail = ProposalService(database, settings).detail(first_id)
    assert detail["status"] == "internally_scheduled"


@pytest.mark.asyncio
async def test_missing_image_settles_only_that_attempt_before_submission(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    attempts = publisher.queue_attempts([first_id, second_id])
    with database.session() as session:
        proposal = session.get(Proposal, first_id)
        assert proposal is not None
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        media = session.get(MediaAsset, candidate.media_asset_id)
        assert media is not None
        media.local_path = "media/missing-after-queue.png"

    with pytest.raises(ValueError, match="missing from local storage"):
        await publisher.process_queued_attempt(int(attempts[0]["id"]))
    assert publisher.attempt_status(int(attempts[0]["id"]))["status"] == "invalidated"
    assert publisher.next_queued_attempt_id() == int(attempts[1]["id"])
    assert adapter.schedule_calls == []


class _ChallengeOnceAdapter(FakeYouTubeAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.challenge = True

    async def validate_session(self) -> PublisherSessionStatus:
        if self.challenge:
            self.validate_calls += 1
            raise RuntimeError("Google/YouTube challenge detected; resolve it manually and retry")
        return await super().validate_session()


@pytest.mark.asyncio
async def test_session_check_challenge_is_persisted_and_resumable_after_manual_fix(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = _ChallengeOnceAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    coordinator = PublisherQueueCoordinator(publisher)
    queued = coordinator.enqueue_many([first_id, second_id])
    attempts = queued["attempts"]
    assert isinstance(attempts, list)
    status = await _wait_for_idle_queue(coordinator)

    first_attempt_id = int(attempts[0]["id"])
    assert publisher.attempt_status(first_attempt_id)["status"] == "blocked_session"
    assert "challenge detected" in str(publisher.attempt_status(first_attempt_id)["error_summary"])
    assert publisher.attempt_status(int(attempts[1]["id"]))["status"] == "queued"
    assert status["paused"] is True
    assert adapter.schedule_calls == []
    # Runway never retries a challenge on its own; the queue stays paused.
    restarted = PublisherQueueCoordinator(publisher)
    assert restarted.start()["paused"] is True
    with pytest.raises(ValueError, match="fresh successful saved-session check"):
        coordinator.resume()
    assert adapter.validate_calls == 1

    # The operator resolves the challenge manually and runs a fresh check.
    adapter.challenge = False
    assert (await publisher.validate_session()).valid is True
    resumed = coordinator.resume()
    assert resumed["requeued"] == 1
    await _wait_for_idle_queue(coordinator)

    assert [post.proposal_id for post in adapter.schedule_calls] == [first_id, second_id]
    assert publisher.attempt_status(first_attempt_id)["status"] == "verified"
    assert coordinator.status()["paused"] is False


@pytest.mark.asyncio
async def test_resume_clears_worker_pause_after_blocked_post_is_removed(
    database: Database,
    settings: Settings,
) -> None:
    first_id, second_id = await _scheduled_proposal_pair(database, settings)
    adapter = _ChallengeOnceAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    coordinator = PublisherQueueCoordinator(publisher)
    queued = coordinator.enqueue_many([first_id, second_id])
    attempts = queued["attempts"]
    assert isinstance(attempts, list)
    await _wait_for_idle_queue(coordinator)
    assert coordinator.status()["paused"] is True

    await publisher.remove_from_lineup(first_id)
    assert publisher.attempt_status(int(attempts[0]["id"]))["status"] == "superseded"
    adapter.challenge = False
    assert (await publisher.validate_session()).valid is True
    resumed = coordinator.resume()
    assert resumed["requeued"] == 0
    await _wait_for_idle_queue(coordinator)

    assert [post.proposal_id for post in adapter.schedule_calls] == [second_id]
    assert publisher.attempt_status(int(attempts[1]["id"]))["status"] == "verified"
    assert coordinator.status()["paused"] is False
    # Nothing left to resume is still reported as such.
    with pytest.raises(ValueError, match="no session-blocked YouTube actions"):
        coordinator.resume()


@pytest.mark.asyncio
async def test_unverified_post_can_be_verified_after_its_slot_is_close_or_past(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Submission may have succeeded; fixture verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)
    submitted = await publisher.process_queued_attempt(int(queued["id"]))
    assert submitted.status == "publish_unverified"

    timezone = ZoneInfo(settings.timezone)
    past_slot = (datetime.now(timezone) - timedelta(hours=1)).replace(microsecond=0)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.scheduled_publish_at = past_slot.isoformat()
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        media = session.get(MediaAsset, candidate.media_asset_id)
        assert media is not None
        image_path = settings.resolved_data_dir / media.local_path
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        # Make the fixture represent an attempt originally submitted for the past
        # slot; verification must not re-apply the pre-submission five-minute gate.
        image_sha256 = hashlib.sha256(image_path.read_bytes()).hexdigest()
        attempt.planned_publish_at = past_slot.isoformat()
        attempt.payload_hash = publisher._payload_hash(
            PreparedPost(
                proposal_id=proposal_id,
                planned_publish_at=past_slot.isoformat(),
                caption=proposal.final_caption,
                local_image_path=str(image_path),
            ),
            image_sha256,
        )
    image_path.unlink()

    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Uglate",
        external_url="https://www.youtube.com/post/Uglate",
        detail="Fixture scheduled post found.",
    )
    verification = await publisher.verify_scheduled_post(proposal_id)

    assert verification.verified is True
    assert verification.status == "externally_scheduled"
    assert [post.planned_publish_at for post in adapter.verify_calls] == [past_slot.isoformat()]
    assert len(adapter.schedule_calls) == 1


@pytest.mark.asyncio
async def test_verify_still_rejects_a_timestamp_outside_the_channel_timezone(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Submission may have succeeded; fixture verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    queued = publisher.queue_attempt(proposal_id)
    await publisher.process_queued_attempt(int(queued["id"]))
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        planned = datetime.fromisoformat(str(proposal.scheduled_publish_at))
        proposal.scheduled_publish_at = planned.replace(tzinfo=None).isoformat()

    with pytest.raises(ValueError, match="explicit UTC offset"):
        await publisher.verify_scheduled_post(proposal_id)
    assert adapter.verify_calls == []

    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "internally_scheduled"
    with pytest.raises(ValueError, match="only a submitted YouTube action can be verified"):
        await publisher.verify_scheduled_post(proposal_id)
    assert adapter.verify_calls == []


@pytest.mark.asyncio
async def test_verification_write_transaction_excludes_a_replacement_commit(
    database: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)
    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "publish_unverified"
    _post, lineage = publisher._verification_post(proposal_id)
    receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugverification-wins-race",
        external_url="https://www.youtube.com/post/Ugverification-wins-race",
        screenshot_paths=["verification-wins-race.png"],
        detail="Manual verification evidence for the current attempt.",
    )
    competitor: dict[str, object] = {"attempted": False, "committed": False, "error": None}
    original_execute = Session.execute

    def insert_replacement() -> None:
        competitor["attempted"] = True
        connection = sqlite3.connect(settings.database_path, timeout=0)
        try:
            now = datetime.now(UTC).isoformat()
            connection.execute(
                """
                INSERT INTO publish_attempts (
                    proposal_id, publisher, status, confirmation_token_hash, payload_hash,
                    planned_publish_at, screenshot_paths_json, prepared_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal_id,
                    publisher.publisher_name,
                    "queued",
                    "f" * 64,
                    "e" * 64,
                    "2030-01-01T10:00:00-05:00",
                    "[]",
                    now,
                    now,
                ),
            )
            connection.commit()
            competitor["committed"] = True
        except sqlite3.Error as exc:
            competitor["error"] = f"{type(exc).__name__}: {exc}"
            connection.rollback()
        finally:
            connection.close()

    def execute(session: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        result = original_execute(session, statement, *args, **kwargs)
        if (
            not competitor["attempted"]
            and isinstance(statement, Update)
            and statement.table == PublishAttempt.__table__
        ):
            insert_replacement()
        return result

    monkeypatch.setattr(Session, "execute", execute)
    final_status, detail = publisher._record_verification_outcome(proposal_id, receipt, lineage)

    assert competitor["attempted"] is True
    assert competitor["committed"] is False
    assert "locked" in str(competitor["error"]).lower()
    assert final_status == "externally_scheduled"
    assert detail == receipt.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "externally_scheduled"
        assert proposal.external_post_id == "Ugverification-wins-race"
        attempts = session.scalars(
            select(PublishAttempt).where(PublishAttempt.proposal_id == proposal_id)
        ).all()
        assert [attempt.id for attempt in attempts] == [int(queued["id"])]


class _ControlledFailureScheduleAdapter(FakeYouTubeAdapter):
    """Hold a public queue submission open until the test releases it."""

    def __init__(self) -> None:
        super().__init__()
        self.schedule_started = asyncio.Event()
        self.fail_schedule = asyncio.Event()

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.schedule_calls.append(post)
        self.schedule_started.set()
        await self.fail_schedule.wait()
        raise RuntimeError("original submission failed while verification was in flight")


class _PausedVerifyAdapter(FakeYouTubeAdapter):
    """Hold manual verification open while the replacement is submitted."""

    def __init__(self) -> None:
        super().__init__()
        self.verify_started = asyncio.Event()
        self.release_verification = asyncio.Event()

    async def verify(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.verify_calls.append(post)
        self.verify_started.set()
        await self.release_verification.wait()
        return self.verify_receipt


class _BlockingScheduleAdapter(FakeYouTubeAdapter):
    """Hold a replacement queue submission open at the publishing boundary."""

    def __init__(self) -> None:
        super().__init__()
        self.schedule_started = asyncio.Event()
        self.release_schedule = asyncio.Event()

    async def schedule(self, post: PreparedPost) -> BrowserScheduleReceipt:
        self.schedule_calls.append(post)
        self.schedule_started.set()
        await self.release_schedule.wait()
        return self.schedule_receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("manual_verified", [True, False])
@pytest.mark.parametrize("mutate_payload", [True, False])
async def test_manual_verification_evidence_cannot_settle_a_replacement_attempt(
    database: Database,
    settings: Settings,
    manual_verified: bool,
    mutate_payload: bool,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    original_adapter = _BlockingScheduleAdapter()
    original_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, original_adapter)
    queued = publisher.queue_attempt(proposal_id)
    original_attempt_id = int(queued["id"])
    original_submission = asyncio.create_task(publisher.process_queued_attempt(original_attempt_id))
    await asyncio.wait_for(original_adapter.schedule_started.wait(), timeout=5)
    with database.session() as session:
        original = session.get(PublishAttempt, original_attempt_id)
        assert original is not None
        original_payload_hash = original.payload_hash
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publishing"

    adapter = _PausedVerifyAdapter()
    external_id = "Ugmanual-verified" if manual_verified else None
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=manual_verified,
        external_id=external_id,
        external_url=f"https://www.youtube.com/post/{external_id}" if external_id else None,
        screenshot_paths=["manual-evidence.png"],
        detail="Manual verification evidence for the original payload.",
    )
    original_adapter.release_schedule.set()
    original_result = await original_submission
    assert original_result.status == "publish_unverified"
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)

    with database.session() as session:
        original = session.get(PublishAttempt, original_attempt_id)
        proposal = session.get(Proposal, proposal_id)
        assert original is not None and proposal is not None
        original.status = "submitting"
        original.completed_at = None
        proposal.status = "publishing"
    publisher._record_failure(original_attempt_id, "original submission failed")
    if mutate_payload:
        await publisher.update_lineup(
            proposal_id,
            final_caption=f"{adapter.verify_calls[0].caption} replacement",
        )
    replacement_adapter = _BlockingScheduleAdapter()
    replacement_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Replacement submission may have succeeded; verification was inconclusive.",
    )
    replacement_publisher = YouTubeBrowserPublisher(
        database,
        authorized,
        replacement_adapter,
    )
    replacement_queued = replacement_publisher.queue_attempt(proposal_id)
    replacement_attempt_id = int(replacement_queued["id"])
    replacement_submission = asyncio.create_task(
        replacement_publisher.process_queued_attempt(replacement_attempt_id)
    )
    await asyncio.sleep(0.1)
    assert not replacement_adapter.schedule_started.is_set()

    adapter.release_verification.set()
    verification = await verification_task
    await asyncio.wait_for(replacement_adapter.schedule_started.wait(), timeout=5)
    assert verification_publisher.attempt_status(replacement_attempt_id)["status"] == "submitting"

    assert verification.verified is manual_verified
    assert verification.status == "publish_failed"
    assert "stale" in verification.detail
    assert publisher.attempt_status(original_attempt_id)["status"] == "failed_before_submission"
    replacement_status = verification_publisher.attempt_status(replacement_attempt_id)
    assert replacement_status["status"] == "submitting"
    assert replacement_status["external_id"] is None
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publishing"
        assert proposal.external_post_id is None
        assert proposal.external_post_url is None
        original = session.get(PublishAttempt, original_attempt_id)
        assert original is not None
        if manual_verified:
            assert original.external_id == external_id
            assert original.external_url == f"https://www.youtube.com/post/{external_id}"
        assert "Late verified receipt" in (original.error_summary or "") or (
            "Late unverified receipt" in (original.error_summary or "")
        )
        replacement = session.get(PublishAttempt, replacement_attempt_id)
        assert replacement is not None
        assert replacement.submitted_at is not None
        assert replacement.error_summary is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["expected_attempt_id"] == original_attempt_id
        assert details["current_attempt_id"] == replacement_attempt_id
        assert details["expected_payload_hash"] == original_payload_hash
        assert details["current_payload_hash"] == replacement.payload_hash
        if mutate_payload:
            assert details["current_payload_hash"] != details["expected_payload_hash"]
        else:
            assert details["current_payload_hash"] == details["expected_payload_hash"]
        assert details["verified"] is manual_verified
        assert details["screenshots"] == ["manual-evidence.png"]

    replacement_adapter.release_schedule.set()
    replacement_result = await replacement_submission
    assert replacement_result.status == "publish_unverified"
    assert verification_publisher.attempt_status(replacement_attempt_id)["status"] == (
        "submitted_unverified"
    )

    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugreplacement-current",
        external_url="https://www.youtube.com/post/Ugreplacement-current",
        screenshot_paths=["replacement-verification.png"],
        detail="Manual verification evidence for the replacement payload.",
    )
    current_verification = await verification_publisher.verify_scheduled_post(proposal_id)
    assert current_verification.verified is True
    assert current_verification.status == "externally_scheduled"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "externally_scheduled"
        assert proposal.external_post_id == "Ugreplacement-current"


@pytest.mark.asyncio
async def test_manual_verification_still_settles_after_interrupted_submission_recovery(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    original_adapter = _BlockingScheduleAdapter()
    original_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, original_adapter)
    queued = publisher.queue_attempt(proposal_id)
    original_attempt_id = int(queued["id"])
    original_submission = asyncio.create_task(publisher.process_queued_attempt(original_attempt_id))
    await asyncio.wait_for(original_adapter.schedule_started.wait(), timeout=5)

    adapter = _PausedVerifyAdapter()
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugrecovered-current",
        external_url="https://www.youtube.com/post/Ugrecovered-current",
        screenshot_paths=["recovered-current.png"],
        detail="Manual verification evidence for the interrupted current attempt.",
    )
    original_adapter.release_schedule.set()
    original_result = await original_submission
    assert original_result.status == "publish_unverified"
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)

    stale = datetime.now(UTC) - timedelta(minutes=30)
    with database.session() as session:
        attempt = session.get(PublishAttempt, original_attempt_id)
        proposal = session.get(Proposal, proposal_id)
        assert attempt is not None and proposal is not None
        attempt.status = "submitting"
        attempt.completed_at = None
        attempt.submitted_at = stale
        proposal.status = "publishing"
    with database.session() as session:
        assert publisher.recover_interrupted_attempts(session) == 1

    adapter.release_verification.set()
    verification = await verification_task

    assert verification.verified is True
    assert verification.status == "externally_scheduled"
    assert verification.detail == adapter.verify_receipt.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "externally_scheduled"
        assert proposal.external_post_id == "Ugrecovered-current"
        attempt = session.get(PublishAttempt, original_attempt_id)
        assert attempt is not None
        assert attempt_status_of(attempt) is PublishAttemptStatus.SUBMITTED_UNVERIFIED
        late_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert late_events == []


@pytest.mark.asyncio
async def test_manual_verification_after_original_attempt_failure_is_conflicting_evidence(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    original_adapter = _BlockingScheduleAdapter()
    original_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, original_adapter)
    queued = publisher.queue_attempt(proposal_id)
    original_attempt_id = int(queued["id"])
    original_submission = asyncio.create_task(publisher.process_queued_attempt(original_attempt_id))
    await asyncio.wait_for(original_adapter.schedule_started.wait(), timeout=5)

    adapter = _PausedVerifyAdapter()
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugfailed-attempt-evidence",
        external_url="https://www.youtube.com/post/Ugfailed-attempt-evidence",
        screenshot_paths=["failed-attempt-evidence.png"],
        detail="Manual verification evidence contradicts the local submission failure.",
    )
    original_adapter.release_schedule.set()
    original_result = await original_submission
    assert original_result.status == "publish_unverified"
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)

    with database.session() as session:
        original = session.get(PublishAttempt, original_attempt_id)
        proposal = session.get(Proposal, proposal_id)
        assert original is not None and proposal is not None
        original.status = "submitting"
        original.completed_at = None
        proposal.status = "publishing"
    publisher._record_failure(original_attempt_id, "original submission failed")
    adapter.release_verification.set()
    verification = await verification_task

    assert verification.verified is True
    assert verification.status == "publish_failed"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_failed"
        assert proposal.external_post_id is None
        assert proposal.external_post_url is None
        assert proposal.scheduled_verified_at is None
        original = session.get(PublishAttempt, original_attempt_id)
        assert original is not None
        assert attempt_status_of(original) is PublishAttemptStatus.FAILED_BEFORE_SUBMISSION
        assert original.external_id == "Ugfailed-attempt-evidence"
        assert "Late verified receipt" in (original.error_summary or "")
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == "attempt_state_not_verifiable"
        assert details["expected_attempt_id"] == original_attempt_id
        assert details["current_attempt_id"] == original_attempt_id
        verified_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_schedule_verified")
        ).all()
        assert verified_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drift_kind", "expected_reason"),
    [
        ("caption", "checked_payload_changed"),
        ("image", "checked_payload_changed"),
        ("missing_slot", "checked_payload_unavailable"),
    ],
)
async def test_manual_verification_is_late_when_checked_payload_drifts_in_flight(
    database: Database,
    settings: Settings,
    drift_kind: str,
    expected_reason: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    schedule_adapter = FakeYouTubeAdapter()
    schedule_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, schedule_adapter)
    queued = publisher.queue_attempt(proposal_id)
    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "publish_unverified"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        media = session.get(MediaAsset, candidate.media_asset_id)
        assert media is not None
        image_path = settings.resolved_data_dir / media.local_path

    adapter = _PausedVerifyAdapter()
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugin-flight-drift",
        external_url="https://www.youtube.com/post/Ugin-flight-drift",
        screenshot_paths=["in-flight-drift.png"],
        detail="Manual verification evidence for the pre-drift payload.",
    )
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)
    if drift_kind == "caption":
        with database.session() as session:
            proposal = session.get(Proposal, proposal_id)
            assert proposal is not None
            proposal.final_caption = f"{proposal.final_caption} in-flight edit"
    elif drift_kind == "missing_slot":
        with database.session() as session:
            proposal = session.get(Proposal, proposal_id)
            assert proposal is not None
            proposal.scheduled_publish_at = None
    else:
        image_path.write_bytes(b"replacement image bytes after verification started")

    adapter.release_verification.set()
    verification = await verification_task

    assert verification.verified is True
    assert verification.status == "publish_unverified"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        assert proposal.external_post_id is None
        assert proposal.external_post_url is None
        assert proposal.scheduled_verified_at is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == expected_reason
        assert details["current_checked_payload_hash"] != details["checked_payload_hash"]
        verified_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_schedule_verified")
        ).all()
        assert verified_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("delete", "attempt_lineage_missing"),
        ("payload_hash", "payload_hash_changed"),
        ("unknown_state", "attempt_state_unknown"),
    ],
)
async def test_manual_verification_is_late_when_attempt_lineage_is_corrupted_in_flight(
    database: Database,
    settings: Settings,
    mutation: str,
    expected_reason: str,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    schedule_adapter = FakeYouTubeAdapter()
    schedule_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, schedule_adapter)
    queued = publisher.queue_attempt(proposal_id)
    attempt_id = int(queued["id"])
    result = await publisher.process_queued_attempt(attempt_id)
    assert result.status == "publish_unverified"

    adapter = _PausedVerifyAdapter()
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugcorrupt-attempt-lineage",
        external_url="https://www.youtube.com/post/Ugcorrupt-attempt-lineage",
        screenshot_paths=["corrupt-attempt-lineage.png"],
        detail="Manual verification evidence arrived after attempt corruption.",
    )
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)
    with database.session() as session:
        attempt = session.get(PublishAttempt, attempt_id)
        assert attempt is not None
        if mutation == "delete":
            session.delete(attempt)
        elif mutation == "payload_hash":
            attempt.payload_hash = "0" * 64
        else:
            attempt.status = "submitting"

    adapter.release_verification.set()
    verification = await verification_task

    assert verification.verified is True
    assert verification.status == "publish_unverified"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        assert proposal.external_post_id is None
        assert proposal.external_post_url is None
        assert proposal.scheduled_verified_at is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == expected_reason
        assert details["expected_attempt_id"] == attempt_id
        if mutation == "delete":
            assert details["attempt_status"] == "missing"
            assert details["current_attempt_id"] is None
        else:
            assert details["current_attempt_id"] == attempt_id
        verified_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_schedule_verified")
        ).all()
        assert verified_events == []


@pytest.mark.asyncio
async def test_manual_verification_is_late_when_proposal_leaves_verifiable_state(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    schedule_adapter = FakeYouTubeAdapter()
    schedule_adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, schedule_adapter)
    queued = publisher.queue_attempt(proposal_id)
    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "publish_unverified"

    adapter = _PausedVerifyAdapter()
    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugcorrupt-proposal-state",
        external_url="https://www.youtube.com/post/Ugcorrupt-proposal-state",
        screenshot_paths=["corrupt-proposal-state.png"],
        detail="Manual verification evidence arrived after local state corruption.",
    )
    verification_publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    verification_task = asyncio.create_task(
        verification_publisher.verify_scheduled_post(proposal_id)
    )
    await asyncio.wait_for(adapter.verify_started.wait(), timeout=5)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "cancelled"

    adapter.release_verification.set()
    verification = await verification_task

    assert verification.verified is True
    assert verification.status == "cancelled"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "cancelled"
        assert proposal.external_post_id is None
        assert proposal.external_post_url is None
        assert proposal.scheduled_verified_at is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == "proposal_state_not_verifiable"
        verified_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_schedule_verified")
        ).all()
        assert verified_events == []


@pytest.mark.asyncio
async def test_manual_verification_payload_mismatch_is_late_even_without_replacement(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)
    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "publish_unverified"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.final_caption = f"{proposal.final_caption} edited outside Lineup"
        attempt = session.get(PublishAttempt, int(queued["id"]))
        assert attempt is not None
        attempt_payload_hash = attempt.payload_hash

    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugpayload-drift",
        external_url="https://www.youtube.com/post/Ugpayload-drift",
        screenshot_paths=["payload-drift.png"],
        detail="Manual verification evidence for a drifted payload.",
    )
    verification = await publisher.verify_scheduled_post(proposal_id)

    assert verification.verified is True
    assert verification.status == "publish_unverified"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        assert proposal.external_post_id is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == "checked_payload_mismatch"
        assert details["expected_attempt_id"] == int(queued["id"])
        assert details["current_attempt_id"] == int(queued["id"])
        assert details["expected_payload_hash"] == attempt_payload_hash
        assert details["current_payload_hash"] == attempt_payload_hash
        assert details["checked_payload_hash"] != attempt_payload_hash


@pytest.mark.asyncio
async def test_manual_verification_payload_mismatch_is_late_when_image_is_missing(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    authorized = _authorized_settings(settings)
    adapter = FakeYouTubeAdapter()
    adapter.schedule_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=False,
        detail="Original submission may have succeeded; verification was inconclusive.",
    )
    publisher = YouTubeBrowserPublisher(database, authorized, adapter)
    queued = publisher.queue_attempt(proposal_id)
    result = await publisher.process_queued_attempt(int(queued["id"]))
    assert result.status == "publish_unverified"
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.final_caption = f"{proposal.final_caption} edited outside Lineup"
        candidate = session.get(CandidateImage, proposal.candidate_image_id)
        assert candidate is not None
        media = session.get(MediaAsset, candidate.media_asset_id)
        assert media is not None
        image_path = settings.resolved_data_dir / media.local_path
    image_path.unlink()

    adapter.verify_receipt = BrowserScheduleReceipt(
        submitted=True,
        verified=True,
        external_id="Ugmissing-image-drift",
        external_url="https://www.youtube.com/post/Ugmissing-image-drift",
        screenshot_paths=["missing-image-drift.png"],
        detail="Manual verification evidence for a drifted payload.",
    )
    verification = await publisher.verify_scheduled_post(proposal_id)

    assert verification.verified is True
    assert verification.status == "publish_unverified"
    assert "stale" in verification.detail
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        assert proposal.status == "publish_unverified"
        assert proposal.external_post_id is None
        evidence_events = session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "youtube_late_verification")
        ).all()
        assert len(evidence_events) == 1
        details = json.loads(evidence_events[0].details_json)
        assert details["stale_reason"] == "checked_payload_mismatch"
        assert details["checked_payload_hash"] != details["expected_payload_hash"]


@pytest.mark.asyncio
async def test_manual_verification_requires_submitted_attempt_lineage(
    database: Database,
    settings: Settings,
) -> None:
    proposal_id = await _scheduled_proposal(database, settings)
    adapter = FakeYouTubeAdapter()
    publisher = YouTubeBrowserPublisher(database, _authorized_settings(settings), adapter)
    with database.session() as session:
        proposal = session.get(Proposal, proposal_id)
        assert proposal is not None
        proposal.status = "publishing"

    with pytest.raises(ValueError, match="no publish attempt lineage"):
        await publisher.verify_scheduled_post(proposal_id)
    assert adapter.verify_calls == []

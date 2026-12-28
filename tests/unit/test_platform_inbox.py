from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from runway.db.base import Database
from runway.db.models import CommentRecord, ConnectedAccount, PlatformAction, utcnow
from runway.platforms.base import ProviderError, TokenSet, provider_request
from runway.platforms.capabilities import YOUTUBE_ENGAGE_SCOPE, Platform
from runway.platforms.inbox import InboxReplyConflict, InboxService
from runway.platforms.mock import MockPlatformProvider
from runway.platforms.registry import ProviderRegistry


def _account(database: Database) -> ConnectedAccount:
    with database.session() as session:
        account = ConnectedAccount(
            platform="youtube",
            external_account_id="UCx",
            status="connected",
            granted_scopes_json="[]",
        )
        session.add(account)
        session.flush()
        session.expunge(account)
        return account


def _comment(database: Database, account_id: int, external_id: str, **overrides: object) -> int:
    with database.session() as session:
        comment = CommentRecord(
            account_id=account_id,
            platform="youtube",
            external_id=external_id,
            text="hello",
            status=str(overrides.get("status", "new")),
            has_owner_reply=bool(overrides.get("has_owner_reply", False)),
            permalink=overrides.get("permalink"),
            published_at=utcnow(),
        )
        session.add(comment)
        session.flush()
        return comment.id


def test_unanswered_requires_no_owner_reply_and_open_status(database: Database) -> None:
    service = InboxService(database, database.settings)
    account = _account(database)
    # owner replied but status still new -> answered, NOT unanswered
    answered_id = _comment(database, account.id, "c-answered", status="new", has_owner_reply=True)
    # escalated without owner reply -> unanswered
    escalated_id = _comment(
        database, account.id, "c-escalated", status="escalated", has_owner_reply=False
    )
    _comment(database, account.id, "c-ignored", status="ignored")

    result = service.list_comments(unanswered=True)
    ids = {item["id"] for item in result["items"]}
    assert answered_id not in ids
    assert escalated_id in ids
    assert result["counts"]["unanswered"] == 1


def test_handoff_url_prefers_comment_then_content_permalink(
    database: Database,
) -> None:
    from runway.db.models import PlatformContent

    service = InboxService(database, database.settings)
    account = _account(database)
    with database.session() as session:
        content = PlatformContent(
            account_id=account.id,
            platform="youtube",
            external_id="v1",
            content_type="video",
            permalink="https://youtu.be/v1",
        )
        session.add(content)
        session.flush()
        content_id = content.id
    with_permalink = _comment(
        database,
        account.id,
        "c1",
        permalink="https://youtube.com/comment/c1",
        status="new",
    )
    with database.session() as session:
        bare = CommentRecord(
            account_id=account.id,
            platform="youtube",
            external_id="c2",
            text="x",
            status="new",
            content_id=content_id,
        )
        session.add(bare)
        session.flush()
        bare_id = bare.id
    view = service.get_comment(with_permalink)
    assert view is not None
    capability = view["reply_capability"]
    assert capability["handoff_url"] == "https://youtube.com/comment/c1"
    view = service.get_comment(bare_id)
    assert view is not None
    assert view["reply_capability"]["handoff_url"] == "https://youtu.be/v1"


def test_reply_transport_error_marks_action_failed(database: Database) -> None:
    settings = database.settings.model_copy(
        update={"inbox_replies_enabled": True, "youtube_engage_scopes": True}
    )
    registry = ProviderRegistry(database, settings)

    class BrokenReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            raise httpx.ConnectError("connection refused")

    registry.set_provider(Platform.youtube, BrokenReply(Platform.youtube, settings))
    service = InboxService(database, settings, registry)

    token_ref = registry.token_store.new_token_ref()
    with database.session() as session:
        account = ConnectedAccount(
            platform="youtube",
            external_account_id="UCx",
            status="connected",
            granted_scopes_json=json.dumps([YOUTUBE_ENGAGE_SCOPE]),
            token_ref=token_ref,
        )
        session.add(account)
        session.flush()
        account_id = account.id
    registry.token_store.store(token_ref, TokenSet(access_token="yt-access"))
    comment_id = _comment(database, account_id, "c1")

    with pytest.raises(httpx.ConnectError):
        service.reply(comment_id, "hello")

    with database.session() as session:
        action = session.scalar(select(PlatformAction))
        assert action is not None
        assert action.state == "failed"
        assert action.error
        assert action.completed_at is not None
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "new"
        assert comment.has_owner_reply is False


def _reply_service(database: Database, provider_class: type[MockPlatformProvider]):
    settings = database.settings.model_copy(
        update={"inbox_replies_enabled": True, "youtube_engage_scopes": True}
    )
    registry = ProviderRegistry(database, settings)
    registry.set_provider(Platform.youtube, provider_class(Platform.youtube, settings))
    service = InboxService(database, settings, registry)
    token_ref = registry.token_store.new_token_ref()
    with database.session() as session:
        account = ConnectedAccount(
            platform="youtube",
            external_account_id="UCx",
            status="connected",
            granted_scopes_json=json.dumps([YOUTUBE_ENGAGE_SCOPE]),
            token_ref=token_ref,
        )
        session.add(account)
        session.flush()
        account_id = account.id
    registry.token_store.store(token_ref, TokenSet(access_token="yt-access"))
    return service, _comment(database, account_id, "c1")


@pytest.mark.parametrize("raw", [False, True])
def test_reply_timeout_after_sending_is_uncertain_not_failed(database: Database, raw: bool) -> None:
    # A read timeout means the POST may already have created the public reply.
    # "failed" invites a second click and a duplicate reply on the platform.
    class TimedOutReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            request = httpx.Request("POST", "https://www.googleapis.com/youtube/v3/comments")
            if raw:
                raise httpx.ReadTimeout("read timed out", request=request)

            def handler(_: httpx.Request) -> httpx.Response:
                raise httpx.ReadTimeout("read timed out", request=request)

            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                provider_request(client, "YouTube", "POST", str(request.url))
            raise AssertionError("unreachable")

    service, comment_id = _reply_service(database, TimedOutReply)

    with pytest.raises(ProviderError) as caught:
        service.reply(comment_id, "hello")

    assert "may have been posted" in caught.value.detail
    assert caught.value.retryable is False
    with database.session() as session:
        action = session.scalar(select(PlatformAction))
        assert action is not None
        assert action.state == "uncertain"
        assert action.error
        assert action.completed_at is not None
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "needs_verification"
        assert comment.has_owner_reply is False


def test_reply_rejected_by_the_platform_is_still_failed(database: Database) -> None:
    class Rejected(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            raise ProviderError("YouTube rejected the reply", status=400)

    service, comment_id = _reply_service(database, Rejected)

    with pytest.raises(ProviderError, match="rejected"):
        service.reply(comment_id, "hello")

    with database.session() as session:
        action = session.scalar(select(PlatformAction))
        assert action is not None
        assert action.state == "failed"
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "new"
        assert comment.has_owner_reply is False


def test_verified_reply_marks_comment_answered_and_leaves_attention_queue(
    database: Database,
) -> None:
    service, comment_id = _reply_service(database, MockPlatformProvider)

    result = service.reply(comment_id, "hello")

    assert result["state"] == "completed"
    assert result["verified"] is True
    with database.session() as session:
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "answered"
        assert comment.has_owner_reply is True
    assert comment_id not in {
        item["id"] for item in service.list_comments(unanswered=True)["items"]
    }


def test_unverified_reply_stays_visible_for_manual_verification(database: Database) -> None:
    class UnverifiedReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            from runway.platforms.base import ReplyResult

            return ReplyResult(
                external_id="reply99",
                verified=False,
                detail="reply posted but not yet visible",
            )

    service, comment_id = _reply_service(database, UnverifiedReply)

    result = service.reply(comment_id, "hello")

    assert result["state"] == "uncertain"
    assert result["verified"] is False
    with database.session() as session:
        action = session.scalar(select(PlatformAction))
        assert action is not None
        assert action.state == "uncertain"
        assert action.verified_at is None
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "needs_verification"
        assert comment.has_owner_reply is False
    visible = service.list_comments(unanswered=True)
    assert comment_id in {item["id"] for item in visible["items"]}
    assert visible["counts"]["unanswered"] >= 1


def test_unverified_completion_does_not_reopen_an_already_answered_comment(
    database: Database,
) -> None:
    class OutOfOrderUnverifiedReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            from runway.platforms.base import ReplyResult

            with database.session() as session:
                comment = session.get(CommentRecord, comment_id)
                assert comment is not None
                comment.status = "answered"
                comment.has_owner_reply = True
            return ReplyResult(
                external_id="reply99",
                verified=False,
                detail="reply posted but not yet visible",
            )

    service, comment_id = _reply_service(database, OutOfOrderUnverifiedReply)

    result = service.reply(comment_id, "hello")

    assert result["state"] == "uncertain"
    with database.session() as session:
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "answered"
        assert comment.has_owner_reply is True


def test_unverified_timeout_marks_comment_for_manual_verification(database: Database) -> None:
    class TimedOut(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            request = httpx.Request("POST", "https://www.googleapis.com/youtube/v3/comments")
            raise httpx.ReadTimeout("read timed out", request=request)

    service, comment_id = _reply_service(database, TimedOut)

    with pytest.raises(ProviderError):
        service.reply(comment_id, "hello")

    with database.session() as session:
        action = session.scalar(select(PlatformAction))
        assert action is not None
        assert action.state == "uncertain"
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.status == "needs_verification"
        assert comment.has_owner_reply is False


def test_out_of_order_unverified_completion_preserves_sync_verified_owner_reply(
    database: Database,
) -> None:
    class SyncVerifiedFirst(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            from runway.platforms.base import ReplyResult

            # A concurrent sync can observe the owner reply before the original
            # provider receipt finishes. That newer platform evidence is stronger
            # than this duplicate, unverified completion and must not be erased.
            with database.session() as session:
                comment = session.get(CommentRecord, comment_id)
                assert comment is not None
                comment.has_owner_reply = True
            return ReplyResult(
                external_id="reply99",
                verified=False,
                detail="reply posted but not yet visible",
            )

    service, comment_id = _reply_service(database, SyncVerifiedFirst)

    result = service.reply(comment_id, "hello")

    assert result["state"] == "uncertain"
    with database.session() as session:
        comment = session.get(CommentRecord, comment_id)
        assert comment is not None
        assert comment.has_owner_reply is True
        assert comment.status != "needs_verification"


def test_unverified_reply_blocks_second_send(database: Database) -> None:
    calls = 0

    class UnverifiedOnce(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            nonlocal calls
            calls += 1
            from runway.platforms.base import ReplyResult

            return ReplyResult(
                external_id="reply99",
                verified=False,
                detail="reply posted but not yet visible",
            )

    service, comment_id = _reply_service(database, UnverifiedOnce)
    first = service.reply(comment_id, "first")
    assert first["state"] == "uncertain"

    with pytest.raises(InboxReplyConflict, match="could not be verified"):
        service.reply(comment_id, "second")

    assert calls == 1


def test_timeout_after_send_blocks_second_send(database: Database) -> None:
    calls = 0

    class TimedOutOnce(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            nonlocal calls
            calls += 1
            request = httpx.Request("POST", "https://www.googleapis.com/youtube/v3/comments")
            raise httpx.ReadTimeout("read timed out", request=request)

    service, comment_id = _reply_service(database, TimedOutOnce)
    with pytest.raises(ProviderError):
        service.reply(comment_id, "first")

    with pytest.raises(InboxReplyConflict, match="could not be verified"):
        service.reply(comment_id, "second")

    assert calls == 1


def test_concurrent_reply_while_in_flight_is_blocked(database: Database) -> None:
    import threading

    calls = 0
    entered = threading.Event()
    release = threading.Event()

    class BlockingReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            nonlocal calls
            calls += 1
            entered.set()
            assert release.wait(timeout=5)
            from runway.platforms.base import ReplyResult

            return ReplyResult(external_id="reply1", verified=True, detail="ok")

    service, comment_id = _reply_service(database, BlockingReply)
    outcomes: list[object] = []

    def run_first() -> None:
        outcomes.append(service.reply(comment_id, "first"))

    thread = threading.Thread(target=run_first)
    thread.start()
    assert entered.wait(timeout=2)
    try:
        with pytest.raises(InboxReplyConflict, match="already in progress"):
            service.reply(comment_id, "second")
    finally:
        release.set()
        thread.join(timeout=5)

    assert calls == 1
    assert len(outcomes) == 1


def test_definitive_rejection_allows_retry(database: Database) -> None:
    calls = 0

    class RejectThenAccept(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ProviderError("YouTube rejected the reply", status=400)
            from runway.platforms.base import ReplyResult

            return ReplyResult(external_id="reply2", verified=True, detail="ok")

    service, comment_id = _reply_service(database, RejectThenAccept)
    with pytest.raises(ProviderError, match="rejected"):
        service.reply(comment_id, "bad")

    retried = service.reply(comment_id, "good")
    assert retried["state"] == "completed"
    assert retried["verified"] is True
    assert calls == 2


def test_reply_endpoint_returns_409_when_unresolved_action_exists(database: Database) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from runway.api.platform_routes import build_platform_router

    settings = database.settings.model_copy(
        update={"inbox_replies_enabled": True, "youtube_engage_scopes": True}
    )
    with database.session() as session:
        account = ConnectedAccount(
            platform="youtube",
            external_account_id="UCx",
            status="connected",
            granted_scopes_json=json.dumps([YOUTUBE_ENGAGE_SCOPE]),
            token_ref="fake-token-ref",
        )
        session.add(account)
        session.flush()
        account_id = account.id
    comment_id = _comment(database, account_id, "c-conflict", status="needs_verification")
    with database.session() as session:
        session.add(
            PlatformAction(
                account_id=account_id,
                action_type="comment_reply",
                target_type="comment",
                target_id=comment_id,
                state="uncertain",
                request_json=json.dumps({"text": "first"}),
            )
        )

    app = FastAPI()
    app.include_router(build_platform_router(database, settings))
    client = TestClient(app)
    response = client.post(
        f"/api/inbox/{comment_id}/reply",
        json={"text": "second", "confirmed": True},
    )
    assert response.status_code == 409
    assert "could not be verified" in response.json()["detail"]

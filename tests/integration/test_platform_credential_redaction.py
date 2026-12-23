from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from runway.api.app import create_app
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import CommentRecord, ConnectedAccount, PlatformContent
from runway.platforms.base import ProviderError, TokenSet
from runway.platforms.capabilities import Platform
from runway.platforms.instagram import InstagramProvider
from runway.platforms.mock import MockPlatformProvider
from runway.platforms.registry import ProviderRegistry

FAKE_ACCESS = "fake-access-token-9f8e7d6c5b"
FAKE_REFRESH = "fake-refresh-token-1a2b3c4d5e"


def test_import_token_error_response_never_echoes_exact_access_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="live",
        instagram_app_id="ig-app",
        instagram_app_secret="ig-secret",
    )

    class EchoingInstagram(InstagramProvider):
        def fetch_identity(self, token):
            raise ProviderError(f"upstream says token {token.access_token} is malformed")

    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.instagram:
            return EchoingInstagram(settings)
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)

    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            "/api/platforms/instagram/import-token",
            json={"access_token": FAKE_ACCESS, "granted_scopes": ["instagram_business_basic"]},
        )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert FAKE_ACCESS not in detail
    assert "malformed" in detail


def test_inbox_reply_error_response_never_echoes_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply failure echoing exact access/refresh material must surface only
    redacted text in the API response and the durable action error."""

    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="mock",
        inbox_replies_enabled=True,
        youtube_engage_scopes=True,
    )

    class EchoingReply(MockPlatformProvider):
        def reply_to_comment(self, token, *, comment_external_id, text):
            raise ProviderError(
                f"reply rejected access={token.access_token} refresh={token.refresh_token}"
            )

    echoing = EchoingReply(Platform.youtube, settings)
    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.youtube:
            return echoing
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)

    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        accounts = client.get("/api/platforms/accounts").json()
        youtube = next(a for a in accounts if a["platform"] == "youtube")
        database: Database = app.state.database
        registry = ProviderRegistry(database, settings)

        with database.session() as session:
            import json as _json

            record = session.get(ConnectedAccount, youtube["id"])
            assert record is not None and record.token_ref is not None
            registry_tokenless = TokenSet(access_token=FAKE_ACCESS, refresh_token=FAKE_REFRESH)
            registry.token_store.store(record.token_ref, registry_tokenless)
            scopes = _json.loads(record.granted_scopes_json or "[]")
            if "https://www.googleapis.com/auth/youtube.force-ssl" not in scopes:
                scopes.append("https://www.googleapis.com/auth/youtube.force-ssl")
                record.granted_scopes_json = _json.dumps(scopes)
            content = PlatformContent(
                account_id=youtube["id"],
                platform="youtube",
                external_id="v1",
                content_type="video",
                title="t",
            )
            session.add(content)
            session.flush()
            session.add(
                CommentRecord(
                    account_id=youtube["id"],
                    platform="youtube",
                    external_id="c1",
                    content_id=content.id,
                    text="hi",
                    status="new",
                )
            )
            session.flush()
            comment_id = session.scalar(
                select(CommentRecord.id).where(CommentRecord.external_id == "c1")
            )
        assert comment_id is not None

        response = client.post(
            f"/api/inbox/{comment_id}/reply", json={"text": "hello", "confirmed": True}
        )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert FAKE_ACCESS not in detail
    assert FAKE_REFRESH not in detail
    assert "reply rejected" in detail

    with database.session() as session:
        from runway.db.models import PlatformAction

        action = session.scalar(
            select(PlatformAction).where(PlatformAction.target_id == comment_id)
        )
        assert action is not None
        if action.error:
            assert FAKE_ACCESS not in action.error
            assert FAKE_REFRESH not in action.error


def test_inbox_refresh_error_response_never_echoes_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-send token refresh failure echoing exact credentials must not leak
    into the API response or the durable action error."""

    from datetime import UTC, datetime, timedelta

    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="mock",
        inbox_replies_enabled=True,
        youtube_engage_scopes=True,
    )

    class EchoingRefresh(MockPlatformProvider):
        def refresh(self, token):
            raise ProviderError(
                f"refresh rejected access={token.access_token} refresh={token.refresh_token}"
            )

    echoing = EchoingRefresh(Platform.youtube, settings)
    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.youtube:
            return echoing
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)

    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        accounts = client.get("/api/platforms/accounts").json()
        youtube = next(a for a in accounts if a["platform"] == "youtube")
        database: Database = app.state.database
        registry = ProviderRegistry(database, settings)

        with database.session() as session:
            import json as _json

            record = session.get(ConnectedAccount, youtube["id"])
            assert record is not None and record.token_ref is not None
            registry.token_store.store(
                record.token_ref,
                TokenSet(
                    access_token=FAKE_ACCESS,
                    refresh_token=FAKE_REFRESH,
                    expires_at=datetime.now(UTC) - timedelta(minutes=1),
                ),
            )
            scopes = _json.loads(record.granted_scopes_json or "[]")
            if "https://www.googleapis.com/auth/youtube.force-ssl" not in scopes:
                scopes.append("https://www.googleapis.com/auth/youtube.force-ssl")
                record.granted_scopes_json = _json.dumps(scopes)
            content = PlatformContent(
                account_id=youtube["id"],
                platform="youtube",
                external_id="v-refresh",
                content_type="video",
                title="t",
            )
            session.add(content)
            session.flush()
            session.add(
                CommentRecord(
                    account_id=youtube["id"],
                    platform="youtube",
                    external_id="c-refresh",
                    content_id=content.id,
                    text="hi",
                    status="new",
                )
            )
            session.flush()
            comment_id = session.scalar(
                select(CommentRecord.id).where(CommentRecord.external_id == "c-refresh")
            )
        assert comment_id is not None

        response = client.post(
            f"/api/inbox/{comment_id}/reply", json={"text": "hello", "confirmed": True}
        )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert FAKE_ACCESS not in detail
    assert FAKE_REFRESH not in detail
    assert "refresh rejected" in detail

    with database.session() as session:
        from runway.db.models import PlatformAction

        action = session.scalar(
            select(PlatformAction).where(PlatformAction.target_id == comment_id)
        )
        assert action is not None
        if action.error:
            assert FAKE_ACCESS not in action.error
            assert FAKE_REFRESH not in action.error


def test_oauth_callback_warning_log_never_echoes_exact_access_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="live",
        instagram_app_id="ig-app",
        instagram_app_secret="ig-secret",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/access_token":
            return httpx.Response(200, json={"access_token": FAKE_ACCESS, "user_id": 1})
        return httpx.Response(
            400,
            json={"error": {"message": f"exchange echo {FAKE_ACCESS}", "code": 190}},
        )

    echoing = InstagramProvider(
        settings, httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    )
    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.instagram:
            return echoing
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)

    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000") as client:
        connect = client.post("/api/platforms/instagram/connect")
        assert connect.status_code == 200
        state = connect.json()["state"]
        response = client.get(
            "/api/platforms/instagram/oauth/callback",
            params={"code": "fake-oauth-code", "state": state},
            follow_redirects=False,
        )

    captured = capsys.readouterr()
    rendered = captured.out + captured.err
    assert response.status_code == 303
    assert FAKE_ACCESS not in rendered
    assert "exchange echo" in rendered

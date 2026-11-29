from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from runway.api.app import create_app
from runway.config import Settings
from runway.db.base import Database
from runway.db.models import (
    AccountMetricSnapshot,
    CommentRecord,
    ConnectedAccount,
    PlatformContent,
)
from runway.platforms.base import ProviderError, TokenSet
from runway.platforms.capabilities import Platform
from runway.platforms.mock import MockPlatformProvider
from runway.platforms.registry import ProviderRegistry
from runway.platforms.tokens import TokenStore, TokenStoreError
from runway.platforms.youtube import YouTubeProvider


@pytest.fixture()
def live_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", platform_provider="live")


@pytest.fixture()
def mock_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", platform_provider="mock")


def test_live_mode_without_credentials_reports_unconfigured(live_settings: Settings) -> None:
    with TestClient(create_app(live_settings), base_url="http://127.0.0.1:8000") as client:
        response = client.get("/api/platforms")
        assert response.status_code == 200
        payload = response.json()
        assert payload["provider_mode"] == "live"
        entries = {entry["platform"]: entry for entry in payload["platforms"]}
        assert set(entries) == {"youtube", "instagram", "tiktok"}
        assert all(entry["configured"] is False for entry in entries.values())
        connect = client.post("/api/platforms/youtube/connect")
        assert connect.status_code == 409


def test_mock_mode_connect_is_rejected(mock_settings: Settings) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        response = client.post("/api/platforms/youtube/connect")
        assert response.status_code == 400


def _youtube_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/token":
        return httpx.Response(
            200,
            json={
                "access_token": "yt-access",
                "refresh_token": "yt-refresh",
                "expires_in": 3600,
                "scope": "https://www.googleapis.com/auth/youtube.readonly",
            },
        )
    if request.url.path == "/youtube/v3/channels":
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "UCtest",
                        "snippet": {
                            "title": "Northwind Studio",
                            "customUrl": "@northwindstudio",
                            "thumbnails": {"default": {"url": "https://img/a.jpg"}},
                        },
                        "statistics": {"subscriberCount": "10", "videoCount": "3"},
                        "contentDetails": {"relatedPlaylists": {"uploads": "UUt"}},
                    }
                ]
            },
        )
    return httpx.Response(404, json={})


def test_oauth_connect_and_callback_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="live",
        youtube_client_id="yt-client",
        youtube_client_secret="yt-secret",
    )
    client = httpx.Client(transport=httpx.MockTransport(_youtube_handler), timeout=20.0)
    provider = YouTubeProvider(settings, client)
    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.youtube:
            return provider
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000") as web:
        connect = web.post("/api/platforms/youtube/connect")
        assert connect.status_code == 200
        payload = connect.json()
        url_query = parse_qs(urlparse(payload["authorization_url"]).query)
        assert url_query["state"] == [payload["state"]]
        assert url_query["code_challenge_method"] == ["S256"]
        assert url_query["code_challenge"]

        bad = web.get(
            "/api/platforms/youtube/oauth/callback",
            params={"code": "x", "state": "unknown-state"},
            follow_redirects=False,
        )
        assert bad.status_code == 303
        assert bad.headers["location"].endswith("/accounts?error=invalid_state")

        good = web.get(
            "/api/platforms/youtube/oauth/callback",
            params={"code": "auth-code", "state": payload["state"]},
            follow_redirects=False,
        )
        assert good.status_code == 303
        assert good.headers["location"].endswith("/accounts?connected=youtube")

        accounts = web.get("/api/platforms/accounts").json()
        assert len(accounts) == 1
        assert accounts[0]["platform"] == "youtube"
        assert accounts[0]["external_account_id"] == "UCtest"
        assert accounts[0]["status"] == "connected"


def test_mock_mode_auto_creates_three_accounts(mock_settings: Settings) -> None:
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        accounts = client.get("/api/platforms/accounts").json()
        assert len(accounts) == 3
        # Mock seeding synchronously populated content, comments, and snapshots.
        database: Database = app.state.database
        with database.session() as session:
            assert (session.scalar(select(func.count()).select_from(PlatformContent)) or 0) > 0
            assert (session.scalar(select(func.count()).select_from(CommentRecord)) or 0) > 0
            assert (
                session.scalar(select(func.count()).select_from(AccountMetricSnapshot)) or 0
            ) >= 3
        assert {account["platform"] for account in accounts} == {
            "youtube",
            "instagram",
            "tiktok",
        }
        # Idempotent on repeat calls.
        again = client.get("/api/platforms/accounts").json()
        assert len(again) == 3
        # No token refs or token material may appear in API output.
        rendered = str(accounts).lower()
        assert "token_ref" not in rendered
        assert "mock-access-token" not in rendered
        assert "access_token" not in rendered


def test_disconnect_deletes_token_and_keeps_content(
    mock_settings: Settings,
) -> None:
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        database: Database = app.state.database
        with database.session() as session:
            session.add(
                PlatformContent(
                    account_id=account["id"],
                    platform=account["platform"],
                    external_id="keep-me",
                    content_type="video",
                    title="kept",
                )
            )
        token_ref = None
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            token_ref = record.token_ref
        assert token_ref is not None

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        assert response.json()["provider_revocation"] == "revoked"
        assert response.json()["local_token_deleted"] is True

        store = TokenStore(mock_settings.resolved_data_dir / "secrets")
        assert store.load(token_ref) is None
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert record.status == "disconnected"
            assert record.token_ref is None
            kept = session.scalar(
                select(PlatformContent).where(
                    PlatformContent.account_id == account["id"],
                    PlatformContent.external_id == "keep-me",
                )
            )
            assert kept is not None


def test_disconnect_reports_unsupported_provider_revocation(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MockPlatformProvider, "supports_revocation", lambda self: False)
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        assert response.json()["provider_revocation"] == "unsupported"
        database: Database = client.app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert '"provider_revocation": "unsupported"' in record.metadata_json


def test_disconnect_reports_provider_revocation_failure_without_secret_detail(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_revoke(self: MockPlatformProvider, token: TokenSet) -> bool:
        raise ProviderError("provider rejected secret-token-value", status=400)

    monkeypatch.setattr(MockPlatformProvider, "revoke", fail_revoke)
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["provider_revocation"] == "failed"
        assert "secret-token-value" not in str(payload)
        database: Database = client.app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert record.status == "disconnected"
            assert "secret-token-value" not in record.metadata_json
            assert '"provider_revocation": "failed"' in record.metadata_json


def test_disconnect_reports_false_provider_revoke_as_failed(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MockPlatformProvider, "revoke", lambda self, token: False)
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        assert response.json()["provider_revocation"] == "failed"


def test_disconnect_reports_real_instagram_revocation_as_unsupported(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", platform_provider="live")
    app = create_app(settings)
    database: Database = app.state.database
    token_ref = "instagram-token-ref"
    TokenStore(settings.resolved_data_dir / "secrets").store(
        token_ref, TokenSet(access_token="instagram-access-token")
    )
    with database.session() as session:
        account = ConnectedAccount(
            platform="instagram",
            external_account_id="instagram-user",
            status="connected",
            token_ref=token_ref,
        )
        session.add(account)
        session.flush()
        account_id = account.id
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            f"/api/platforms/accounts/{account_id}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["provider_revocation"] == "unsupported"
        assert payload["local_token_deleted"] is True
        assert "instagram-access-token" not in str(payload)


def test_disconnect_retry_preserves_original_revocation_outcome(mock_settings: Settings) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        first = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert first.status_code == 200
        assert first.json()["provider_revocation"] == "revoked"

        retry = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert retry.status_code == 200
        assert retry.json()["provider_revocation"] == "revoked"
        assert retry.json()["local_token_deleted"] is True
        database: Database = client.app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert '"provider_revocation": "revoked"' in record.metadata_json


@pytest.mark.parametrize("corrupt_metadata", ["not-json{", "[]"])
def test_disconnect_tolerates_corrupt_account_metadata(
    mock_settings: Settings, corrupt_metadata: str
) -> None:
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        database: Database = app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            record.metadata_json = corrupt_metadata

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert response.status_code == 200
        assert response.json()["provider_revocation"] == "revoked"
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert record.status == "disconnected"
            assert '"provider_revocation": "revoked"' in record.metadata_json


def test_disconnect_without_stored_token_reports_local_only(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def revoke_must_not_run(self: MockPlatformProvider, token: TokenSet) -> bool:
        raise AssertionError("revoke must not run without a stored token")

    monkeypatch.setattr(MockPlatformProvider, "revoke", revoke_must_not_run)
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        database: Database = app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            record.token_ref = None

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["provider_revocation"] == "local_only"
        assert payload["local_token_deleted"] is False


def test_disconnect_reports_revocation_timeout_as_failed_without_token_detail(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def timeout_revoke(self: MockPlatformProvider, token: TokenSet) -> bool:
        raise ProviderError(
            f"provider timed out while processing {token.access_token}",
            retryable=True,
            delivery_unknown=True,
        )

    monkeypatch.setattr(MockPlatformProvider, "revoke", timeout_revoke)
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["provider_revocation"] == "failed"
        assert "mock-access-token" not in str(payload)


def test_disconnect_preserves_unicode_metadata_and_writes_timezone_timestamp(
    mock_settings: Settings,
) -> None:
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        database: Database = app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            record.metadata_json = json.dumps(
                {"operator_note": "héllo 世界", "nested": {"z": 1, "a": 2}},
                ensure_ascii=False,
            )

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert response.status_code == 200
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            metadata = json.loads(record.metadata_json)
            assert metadata["operator_note"] == "héllo 世界"
            audit = metadata["last_disconnect"]
            assert audit["disconnected_at"].endswith("+00:00")
            assert audit["provider_revocation"] == "revoked"


def test_disconnect_reports_local_token_delete_failure_without_secret_detail(
    mock_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_delete(self: TokenStore, token_ref: str) -> None:
        raise TokenStoreError("simulated delete failure")

    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        database: Database = app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            token_ref = record.token_ref
        assert token_ref is not None
        monkeypatch.setattr(TokenStore, "delete", fail_delete)

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["local_token_deleted"] is False
        assert payload["provider_revocation"] == "revoked"
        assert "simulated delete failure" not in str(payload)
        store = TokenStore(mock_settings.resolved_data_dir / "secrets")
        assert store.load(str(token_ref)) is not None
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert '"local_token_deleted": false' in record.metadata_json
            assert "simulated delete failure" not in record.metadata_json


def test_disconnect_revocation_failure_does_not_log_token_material(
    mock_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail_revoke(self: MockPlatformProvider, token: TokenSet) -> bool:
        raise ProviderError(f"provider rejected {token.access_token}", status=400)

    monkeypatch.setattr(MockPlatformProvider, "revoke", fail_revoke)
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert response.status_code == 200
        assert response.json()["provider_revocation"] == "failed"
        captured = capsys.readouterr()
        assert "mock-access-token" not in captured.out
        assert "mock-access-token" not in captured.err


def test_disconnect_requires_confirmation(mock_settings: Settings) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": False},
        )
        assert response.status_code == 422


def test_sync_of_disconnected_account_is_refused_and_status_kept(
    mock_settings: Settings,
) -> None:
    app = create_app(mock_settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        disconnect = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )
        assert disconnect.status_code == 200
        runs_before = client.get(f"/api/platforms/accounts/{account['id']}/sync-runs").json()

        response = client.post(f"/api/platforms/accounts/{account['id']}/sync")

        assert response.status_code == 409
        assert "reconnect" in response.json()["detail"]
        database: Database = app.state.database
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert record.status == "disconnected"
            assert record.last_error is None
        runs_after = client.get(f"/api/platforms/accounts/{account['id']}/sync-runs").json()
        assert runs_after == runs_before


def test_sync_endpoint_returns_202_and_run_completes(
    mock_settings: Settings,
) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        response = client.post(f"/api/platforms/accounts/{account['id']}/sync")
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 15
        status = "running"
        while time.monotonic() < deadline:
            run = client.get(f"/api/platforms/sync-runs/{run_id}").json()
            status = run["status"]
            if status != "running":
                break
            time.sleep(0.1)
        assert status == "completed"
        runs = client.get(f"/api/platforms/accounts/{account['id']}/sync-runs").json()
        assert runs[0]["id"] == run_id


def test_local_request_guard_still_blocks_foreign_origin(
    mock_settings: Settings,
) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            "/api/platforms/accounts/1/disconnect",
            json={"confirmed": True},
            headers={"origin": "https://attacker.example"},
        )
        assert response.status_code == 403
        response = client.post(
            "/api/platforms/youtube/connect",
            headers={"origin": "https://attacker.example"},
        )
        assert response.status_code == 403
        # Safe reads are unaffected.
        assert client.get("/api/platforms").status_code == 200


def test_settings_endpoint_exposes_no_secret_values(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        youtube_client_secret="yt-secret-abc",
        instagram_app_secret="ig-secret-abc",
        tiktok_client_secret="tt-secret-abc",
    )
    with TestClient(create_app(settings), base_url="http://127.0.0.1:8000") as client:
        body = client.get("/api/settings").text
        for secret in ("yt-secret-abc", "ig-secret-abc", "tt-secret-abc"):
            assert secret not in body


def test_health_product_is_runway(mock_settings: Settings) -> None:
    with TestClient(create_app(mock_settings), base_url="http://127.0.0.1:8000") as client:
        payload = client.get("/health").json()
        assert payload["product"] == mock_settings.product_name
        assert payload["platform_provider"] == "mock"


def _quarantine_dirs(secrets_dir: Path) -> list[Path]:
    root = secrets_dir / "quarantine"
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


@pytest.mark.parametrize("damage", ["corrupt_blob", "missing_key", "wrong_key"])
def test_reconnect_after_reconciliation_quarantines_unreadable_store_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    settings = Settings(
        data_dir=tmp_path / "data",
        platform_provider="live",
        youtube_client_id="yt-client",
        youtube_client_secret="yt-secret",
    )
    client = httpx.Client(transport=httpx.MockTransport(_youtube_handler), timeout=20.0)
    provider = YouTubeProvider(settings, client)
    original = ProviderRegistry.provider

    def patched(self: ProviderRegistry, platform: Platform):
        if platform is Platform.youtube:
            return provider
        return original(self, platform)

    monkeypatch.setattr(ProviderRegistry, "provider", patched)
    app = create_app(settings)
    database: Database = app.state.database
    with TestClient(app, base_url="http://127.0.0.1:8000") as web:
        connect = web.post("/api/platforms/youtube/connect")
        assert connect.status_code == 200
        first_callback = web.get(
            "/api/platforms/youtube/oauth/callback",
            params={"code": "auth-code", "state": connect.json()["state"]},
            follow_redirects=False,
        )
        assert first_callback.status_code == 303

        with database.session() as session:
            account = session.scalar(select(ConnectedAccount))
            assert account is not None
            account_id = account.id
            original_token_ref = str(account.token_ref)

        secrets_dir = settings.resolved_data_dir / "secrets"
        store = TokenStore(secrets_dir)
        original_key = store.key_path.read_bytes()
        original_blob = store.store_path.read_bytes()
        expected_blob = original_blob
        expected_key: bytes | None = original_key
        if damage == "corrupt_blob":
            corrupted = bytearray(original_blob)
            corrupted[len(corrupted) // 2] ^= 0xFF
            expected_blob = bytes(corrupted)
            store.store_path.write_bytes(expected_blob)
        elif damage == "missing_key":
            store.key_path.unlink()
            expected_key = None
        else:
            expected_key = Fernet.generate_key() + b"\n"
            store.key_path.write_bytes(expected_key)

        reconciled_response = web.get("/api/platforms/accounts")
        assert reconciled_response.status_code == 200
        reconciled_account = reconciled_response.json()[0]
        assert reconciled_account["status"] == "needs_reauth"
        assert "reconnect" in reconciled_account["last_error"]
        # Reconciliation is honest but does not discard the encrypted material:
        # the actual reconnect write is what performs disaster recovery.
        assert _quarantine_dirs(secrets_dir) == []

        reconnect = web.post(f"/api/platforms/accounts/{account_id}/reconnect")
        assert reconnect.status_code == 200
        callback = web.get(
            "/api/platforms/youtube/oauth/callback",
            params={"code": "auth-code", "state": reconnect.json()["state"]},
            follow_redirects=False,
        )

        assert callback.status_code == 303
        assert callback.headers["location"].endswith("/accounts?connected=youtube")
        quarantined = _quarantine_dirs(secrets_dir)
        assert len(quarantined) == 1
        assert (quarantined[0] / "platform-tokens.json").read_bytes() == expected_blob
        if expected_key is None:
            assert not (quarantined[0] / "token.key").exists()
        else:
            assert (quarantined[0] / "token.key").read_bytes() == expected_key
        manifest = (quarantined[0] / "recovery.json").read_text(encoding="utf-8")
        assert "unreadable" in manifest
        assert "yt-access" not in manifest
        assert "yt-refresh" not in manifest
        assert original_key.decode("ascii").strip() not in manifest

        with database.session() as session:
            account = session.get(ConnectedAccount, account_id)
            assert account is not None
            current_token_ref = str(account.token_ref)
        assert current_token_ref
        replacement = store.load(current_token_ref)
        assert replacement is not None
        assert replacement.access_token == "yt-access"
        if current_token_ref != original_token_ref:
            assert store.load(original_token_ref) is None
        accounts_response = web.get("/api/platforms/accounts")
        assert accounts_response.status_code == 200
        assert accounts_response.json()[0]["status"] == "connected"
        assert "yt-access" not in accounts_response.text
        assert "yt-refresh" not in accounts_response.text
        for path in settings.resolved_data_dir.rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                assert b"yt-access" not in contents
                assert b"yt-refresh" not in contents
    client.close()


def test_disconnect_with_unreadable_store_quarantines_it_and_disconnects(
    mock_settings: Settings,
) -> None:
    app = create_app(mock_settings)
    database: Database = app.state.database
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        account = client.get("/api/platforms/accounts").json()[0]
        secrets_dir = mock_settings.resolved_data_dir / "secrets"
        store = TokenStore(secrets_dir)
        original_key = store.key_path.read_bytes()
        corrupted = bytearray(store.store_path.read_bytes())
        corrupted[len(corrupted) // 2] ^= 0xFF
        corrupted_blob = bytes(corrupted)
        store.store_path.write_bytes(corrupted_blob)

        response = client.post(
            f"/api/platforms/accounts/{account['id']}/disconnect",
            json={"confirmed": True},
        )

        assert response.status_code == 200
        quarantined = _quarantine_dirs(secrets_dir)
        assert len(quarantined) == 1
        assert (quarantined[0] / "platform-tokens.json").read_bytes() == corrupted_blob
        assert (quarantined[0] / "token.key").read_bytes() == original_key
        with database.session() as session:
            record = session.get(ConnectedAccount, account["id"])
            assert record is not None
            assert record.status == "disconnected"
            assert record.token_ref is None

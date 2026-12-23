from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from urllib.parse import quote_plus

import httpx
import pytest

from runway.config import Settings
from runway.db import initialize_database
from runway.platforms.base import ProviderError, TokenSet, safe_error_summary
from runway.platforms.capabilities import Platform
from runway.platforms.instagram import InstagramProvider
from runway.platforms.mock import MockPlatformProvider
from runway.platforms.registry import ProviderRegistry
from runway.platforms.sync import SyncService
from runway.platforms.tiktok import TikTokProvider
from runway.platforms.youtube import YouTubeProvider

FAKE_ACCESS = "fake-access-token-9f8e7d6c5b"
FAKE_REFRESH = "fake-refresh-token-1a2b3c4d5e"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        instagram_app_id="ig-app",
        instagram_app_secret="ig-secret",
        inbox_replies_enabled=True,
    )


def test_instagram_provider_error_never_carries_exact_bearer_token(tmp_path: Path) -> None:
    """Provider error detail echoes the bearer token verbatim; the raised
    ProviderError must have it redacted before any caller can log or persist it."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": f"debug echo: token {FAKE_ACCESS} was rejected",
                    "code": 100,
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    provider = InstagramProvider(_settings(tmp_path), client)
    token = TokenSet(access_token=FAKE_ACCESS, extra={"user_id": "u1"})

    with pytest.raises(ProviderError) as captured:
        provider.fetch_identity(token)

    assert FAKE_ACCESS not in captured.value.detail
    assert "[redacted]" in captured.value.detail


def test_instagram_long_lived_exchange_error_redacts_query_token(tmp_path: Path) -> None:
    """The long-lived exchange puts the token in the documented query params;
    an echoing provider error must not carry it out."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": f"access_token {FAKE_ACCESS} invalid", "code": 190}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    provider = InstagramProvider(_settings(tmp_path), client)

    with pytest.raises(ProviderError) as captured:
        provider.exchange_long_lived(TokenSet(access_token=FAKE_ACCESS))

    assert FAKE_ACCESS not in captured.value.detail


def test_instagram_insights_warning_never_carries_token(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/insights"):
            return httpx.Response(
                400,
                json={"error": {"message": f"echo {FAKE_ACCESS}", "code": 100}},
            )
        return httpx.Response(200, json={"media_type": "IMAGE", "media_product_type": "IMAGE"})

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    provider = InstagramProvider(_settings(tmp_path), client)
    metrics = provider.fetch_content_metrics(TokenSet(access_token=FAKE_ACCESS), ["ig1"])

    assert metrics["ig1"] == {}
    assert provider.warnings
    assert all(FAKE_ACCESS not in warning for warning in provider.warnings)


def test_safe_error_summary_redacts_exact_sensitive_values() -> None:
    exc = ProviderError(f"upstream rejected {FAKE_ACCESS} and {FAKE_REFRESH}")
    summary = safe_error_summary(exc, sensitive_values=[FAKE_ACCESS, FAKE_REFRESH])
    assert FAKE_ACCESS not in summary
    assert FAKE_REFRESH not in summary
    assert "upstream rejected" in summary


def test_safe_error_summary_without_sensitive_values_keeps_useful_detail() -> None:
    exc = ProviderError("plain provider outage")
    assert safe_error_summary(exc) == "plain provider outage"


def test_sync_totals_warning_log_never_contains_access_token(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A provider object echoing the exact token through a totals failure must
    not leak it into the sync warning log (stdout/stderr), whatever the source."""

    settings = Settings(data_dir=tmp_path / "data", platform_provider="mock")
    database = initialize_database(settings)
    registry = ProviderRegistry(database, settings)
    registry.ensure_mock_accounts()
    service = SyncService(database, settings, registry)

    with database.session() as session:
        from sqlalchemy import select

        from runway.db.models import ConnectedAccount

        account = session.scalar(
            select(ConnectedAccount).where(ConnectedAccount.platform == "instagram")
        )
        assert account is not None
        account_id = account.id

    class EchoingTotals(InstagramProvider):
        def fetch_identity(self, token):
            from runway.platforms.base import AccountIdentity

            return AccountIdentity(external_account_id="u1")

        def fetch_account_totals(self, token):
            raise ProviderError(f"totals echo {FAKE_ACCESS}")

    echoing = EchoingTotals(settings)
    token = TokenSet(access_token=FAKE_ACCESS)
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    sync_logger = logging.getLogger("runway.platforms.sync")
    handler = Capture()
    sync_logger.addHandler(handler)
    try:
        service._step_identity(echoing, account_id, token)
    finally:
        sync_logger.removeHandler(handler)

    assert records, "totals failure must produce a warning log record"
    rendered = "\n".join(records)
    assert "totals echo" in rendered or "unavailable" in rendered
    assert FAKE_ACCESS not in rendered
    database.engine.dispose()


def test_sync_step_failure_records_redacted_error_in_durable_state(tmp_path: Path) -> None:
    """A step failure echoing exact token material must persist only redacted
    text into sync run steps and the account error (metadata surfaces)."""

    settings = Settings(data_dir=tmp_path / "data", platform_provider="mock")
    database = initialize_database(settings)
    registry = ProviderRegistry(database, settings)
    registry.ensure_mock_accounts()
    service = SyncService(database, settings, registry)

    with database.session() as session:
        from sqlalchemy import select

        from runway.db.models import ConnectedAccount

        account = session.scalar(
            select(ConnectedAccount).where(ConnectedAccount.platform == "youtube")
        )
        assert account is not None
        account_id = account.id

    class EchoingContent(MockPlatformProvider):
        def list_content(self, token, *, cursor, limit):
            raise ProviderError(f"echo access {token.access_token} refresh {FAKE_REFRESH}")

    registry.set_provider(Platform.youtube, EchoingContent(Platform.youtube, settings))
    # Overwrite the seeded token with marker material for this run.
    with database.session() as session:
        from sqlalchemy import select

        from runway.db.models import ConnectedAccount

        record = session.get(ConnectedAccount, account_id)
        assert record is not None
        token_ref = record.token_ref
    assert token_ref is not None
    registry.token_store.store(
        token_ref, TokenSet(access_token=FAKE_ACCESS, refresh_token=FAKE_REFRESH)
    )

    run = service.run(account_id)

    assert run.status in {"partial", "failed"}
    steps = json.loads(run.steps_json)
    rendered = json.dumps(steps) + (run.error_summary or "")
    assert FAKE_ACCESS not in rendered
    assert FAKE_REFRESH not in rendered
    with database.session() as session:
        from runway.db.models import ConnectedAccount

        account = session.get(ConnectedAccount, account_id)
        assert account is not None
        if account.last_error:
            assert FAKE_ACCESS not in account.last_error
            assert FAKE_REFRESH not in account.last_error
    database.engine.dispose()


def test_instagram_long_lived_exchange_error_redacts_encoded_query_token(tmp_path: Path) -> None:
    special_access = "Fake+Access/Token%="
    encoded_access = quote_plus(special_access, safe="")
    lower_escape_access = re.sub(
        r"%[0-9A-F]{2}", lambda match: match.group(0).lower(), encoded_access
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": f"encoded echo {lower_escape_access}", "code": 190}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    provider = InstagramProvider(_settings(tmp_path), client)

    with pytest.raises(ProviderError) as captured:
        provider.exchange_long_lived(TokenSet(access_token=special_access))

    assert special_access not in captured.value.detail
    assert encoded_access not in captured.value.detail
    assert lower_escape_access not in captured.value.detail


def test_tiktok_provider_error_never_carries_exact_bearer_token(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid_params",
                    "message": f"debug echo: token {FAKE_ACCESS} was rejected",
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    settings = Settings(
        data_dir=tmp_path / "data",
        tiktok_client_key="tt-key",
        tiktok_client_secret="tt-secret",
    )
    provider = TikTokProvider(settings, client)

    with pytest.raises(ProviderError) as captured:
        provider.fetch_identity(TokenSet(access_token=FAKE_ACCESS))

    assert FAKE_ACCESS not in captured.value.detail
    assert "[redacted]" in captured.value.detail


def test_tiktok_refresh_error_redacts_form_refresh_token_and_client_secret(
    tmp_path: Path,
) -> None:
    client_secret = "fake-tiktok-client-secret-12345"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid_grant",
                    "message": f"echo {FAKE_REFRESH} and {client_secret}",
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    settings = Settings(
        data_dir=tmp_path / "data",
        tiktok_client_key="tt-key",
        tiktok_client_secret=client_secret,
    )
    provider = TikTokProvider(settings, client)
    token = TokenSet(access_token=FAKE_ACCESS, refresh_token=FAKE_REFRESH)

    with pytest.raises(ProviderError) as captured:
        provider.refresh(token)

    assert FAKE_REFRESH not in captured.value.detail
    assert client_secret not in captured.value.detail


def test_sync_refresh_failure_records_redacted_error_in_durable_state(tmp_path: Path) -> None:
    """A token-refresh failure echoing exact credential material must persist
    only redacted text into the sync run summary and account last_error."""

    from datetime import UTC, datetime, timedelta

    settings = Settings(data_dir=tmp_path / "data", platform_provider="mock")
    database = initialize_database(settings)
    registry = ProviderRegistry(database, settings)
    registry.ensure_mock_accounts()
    service = SyncService(database, settings, registry)

    with database.session() as session:
        from sqlalchemy import select

        from runway.db.models import ConnectedAccount

        account = session.scalar(
            select(ConnectedAccount).where(ConnectedAccount.platform == "youtube")
        )
        assert account is not None
        account_id = account.id
        token_ref = account.token_ref
    assert token_ref is not None
    registry.token_store.store(
        token_ref,
        TokenSet(
            access_token=FAKE_ACCESS,
            refresh_token=FAKE_REFRESH,
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        ),
    )

    class EchoingRefresh(MockPlatformProvider):
        def refresh(self, token):
            raise ProviderError(f"refresh echo {token.access_token} {token.refresh_token}")

    registry.set_provider(Platform.youtube, EchoingRefresh(Platform.youtube, settings))

    run = service.run(account_id)

    assert run.status == "failed"
    rendered = (run.error_summary or "") + (run.steps_json or "")
    assert FAKE_ACCESS not in rendered
    assert FAKE_REFRESH not in rendered
    with database.session() as session:
        from runway.db.models import ConnectedAccount

        account = session.get(ConnectedAccount, account_id)
        assert account is not None
        if account.last_error:
            assert FAKE_ACCESS not in account.last_error
            assert FAKE_REFRESH not in account.last_error
    database.engine.dispose()


def test_youtube_refresh_error_redacts_form_refresh_token_and_client_secret(
    tmp_path: Path,
) -> None:
    client_secret = "fake-youtube-client-secret-12345"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": f"echo {FAKE_REFRESH} and {client_secret}",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    settings = Settings(
        data_dir=tmp_path / "data",
        youtube_client_id="yt-client",
        youtube_client_secret=client_secret,
    )
    provider = YouTubeProvider(settings, client)
    token = TokenSet(access_token=FAKE_ACCESS, refresh_token=FAKE_REFRESH)

    with pytest.raises(ProviderError) as captured:
        provider.refresh(token)

    assert FAKE_REFRESH not in captured.value.detail
    assert client_secret not in captured.value.detail


def test_redacted_provider_error_does_not_cause_itself(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": f"echo {FAKE_ACCESS}", "code": 100}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    provider = InstagramProvider(_settings(tmp_path), client)

    with pytest.raises(ProviderError) as captured:
        provider.fetch_identity(TokenSet(access_token=FAKE_ACCESS))

    assert captured.value.__cause__ is not captured.value

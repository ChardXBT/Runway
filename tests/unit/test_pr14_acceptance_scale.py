"""Fixture-only scale acceptance for the PR14 platform connection harness."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from runway.db.base import Database
from runway.db.models import ConnectedAccount, OAuthState, Workspace
from runway.platforms.capabilities import Platform
from runway.platforms.oauth import OAuthStateError, OAuthStateService, read_state_storage

PLATFORMS = (Platform.youtube, Platform.instagram, Platform.tiktok)


@pytest.fixture()
def two_workspaces(database: Database) -> Database:
    with database.system_session() as session:
        session.add(Workspace(id=2, slug="other", name="Other"))
    return database


def test_oauth_states_scale_out_of_order_and_stay_bound(two_workspaces: Database) -> None:
    """Many mixed flows can be consumed out of order without losing their binding."""
    service = OAuthStateService(two_workspaces)
    issued_rows = []
    for index in range(96):
        platform = PLATFORMS[index % len(PLATFORMS)]
        workspace_id = 1 + (index % 2)
        purpose = ("connect", "reconnect", "enable_publishing")[index % 3]
        use_pkce = index % 2 == 0
        payload = (
            None
            if use_pkce
            else json.dumps(
                {"index": index, "unicode": "é", "padding": "x" * 100}, ensure_ascii=False
            )
        )
        issued = service.issue(
            platform,
            redirect_uri=f"https://edge.example/api/platforms/{platform.value}/oauth/callback",
            use_pkce=use_pkce,
            payload=payload,
            purpose=purpose,
            account_id=None if purpose == "connect" else 10_000 + index,
            workspace_id=workspace_id,
        )
        issued_rows.append((index, platform, workspace_id, purpose, use_pkce, issued.state))

    # A state issued for one workspace is invisible to the other, then remains
    # consumable in its correct workspace.
    first = issued_rows[0]
    wrong_workspace = 2 if first[2] == 1 else 1
    with pytest.raises(OAuthStateError, match="invalid_state"):
        service.consume(first[1], state=first[5], workspace_id=wrong_workspace)

    for index, platform, workspace_id, purpose, use_pkce, state in reversed(issued_rows):
        record = service.consume(platform, state=state, workspace_id=workspace_id)
        assert record.workspace_id == workspace_id
        assert record.purpose == purpose
        assert (record.account_id is not None) == (purpose != "connect")
        verifier, payload = read_state_storage(record)
        if use_pkce:
            assert verifier is not None and payload is None
        else:
            assert verifier is None
            assert payload is not None
            assert json.loads(payload)["index"] == index
        with pytest.raises(OAuthStateError, match="invalid_state"):
            service.consume(platform, state=state, workspace_id=workspace_id)

    with two_workspaces.system_session() as session:
        total = session.scalar(select(func.count()).select_from(OAuthState))
        consumed = session.scalar(
            select(func.count()).select_from(OAuthState).where(OAuthState.consumed_at.is_not(None))
        )
    assert (total, consumed) == (96, 96)


def test_alternate_accounts_scale_without_cross_workspace_identity_collisions(
    two_workspaces: Database,
) -> None:
    """Alternate accounts keep separate rows/token refs; only same-workspace duplicates collide."""
    for workspace_id in (1, 2):
        with two_workspaces.session(workspace_id=workspace_id) as session:
            for platform in PLATFORMS:
                for number in (1, 2):
                    session.add(
                        ConnectedAccount(
                            workspace_id=workspace_id,
                            platform=platform.value,
                            external_account_id=f"{platform.value}-{number}",
                            handle=f"@{platform.value}-{number}",
                            status="connected",
                            token_ref=f"ref-{workspace_id}-{platform.value}-{number}",
                            granted_scopes_json="[]",
                        )
                    )

    for workspace_id in (1, 2):
        with two_workspaces.session(workspace_id=workspace_id) as session:
            accounts = session.scalars(select(ConnectedAccount)).all()
            assert len(accounts) == 6
            assert {account.workspace_id for account in accounts} == {workspace_id}
            assert len({account.token_ref for account in accounts}) == 6

    # The same external identity is already present in both workspaces. One
    # more row in workspace 1 violates only that workspace's uniqueness rule.
    with pytest.raises(IntegrityError), two_workspaces.session(workspace_id=1) as session:
        session.add(
            ConnectedAccount(
                workspace_id=1,
                platform="youtube",
                external_account_id="youtube-1",
                status="connected",
                token_ref="ref-duplicate",
                granted_scopes_json="[]",
            )
        )

    with two_workspaces.system_session() as session:
        total = session.scalar(select(func.count()).select_from(ConnectedAccount))
    assert total == 12

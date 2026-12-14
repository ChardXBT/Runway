# PR14 Tailscale and alternate-account acceptance audit

Date: 2026-11-29
Branch reviewed: `release/production-rehearsal` at `419673bea6a1f6ee792cdaed7dd1aecd3ab14a7d`

This is fixture-only evidence. No platform account, OAuth console, Tailscale account, live webhook, credential, production database, deployment or publishing setting was touched.

## Naming note

GitHub has no pull request #14 in this repository. Issue #14 is the owner-actions checklist for developer apps, Tailscale Funnel, private instance setup and live acceptance tests. This audit therefore treats "PR14" as shorthand for that issue plus the related integrated release branches:

- PR #16, integrated verification
- PR #20, release checklist
- PR #28, `release/production-rehearsal`, the broad release branch reviewed here

PR #28 was open as a draft and conflicted with `main` when reviewed. This report does not merge or approve it.

## Existing evidence found on the release branch

| Area | Evidence already present | Audit result |
|---|---|---|
| Tailscale/public edge path boundary | `tests/integration/test_public_edge.py` covers exact edge host and port matching, `/hooks/*` and OAuth callback allow-listing, refusal of other API paths, cookie/bearer rejection, forwarding-marker handling, encoded slash and dot-segment smuggling, and behavior with no configured edge | Strong offline boundary coverage |
| OAuth state boundary | `tests/unit/test_platform_oauth.py` covers single use, expiry, platform mismatch, unknown state, PKCE storage and concurrent consume | Strong offline boundary coverage |
| Workspace binding | `tests/integration/test_platform_routes.py` covers hosted connect state bound to the principal workspace and callback refusal across workspaces | Strong offline boundary coverage |
| Wrong-account protection | `_persist_bound_connection` compares the platform identity returned for the grant with the exact connected account a bound reconnect or enable-publishing state was issued for and redirects `wrong_channel` on mismatch | Safety control present |
| Shared identity across workspaces | `tests/integration/test_webhook_inbox.py` proves one delivery reaches every workspace that connected the same external identity, with separate sync jobs | Covered |
| Rollback rehearsal | `scripts/rehearse_migrations.py` copies a production database through SQLite's online backup API, rehearses upgrade and downgrade on copies only, checks table presence, original-table row counts, integrity and foreign keys, and documents that semantic schema structure and row contents are not compared | Covered with explicit limits |
| Alternate-account instructions | `docs/CONNECT_ACCOUNTS.md` did not previously explain how to add a second account or what happens when consent returns the wrong identity | Gap closed in this branch |

## Added fixture-only scale harness

`tests/unit/test_pr14_acceptance_scale.py` adds two acceptance tests:

1. **OAuth scale and ordering:** 96 synthetic OAuth states across YouTube, Instagram, TikTok, two workspaces, three purposes, PKCE and payload-carrying flows. They are consumed in reverse order; each row keeps its platform, workspace, purpose and account binding; payload Unicode survives; a wrong-workspace consume is refused; every state is single-use.
2. **Alternate-account scale:** six connected accounts in each of two workspaces keep separate token refs and workspace-scoped reads. The same external identity may exist in both workspaces, while a duplicate platform/external-identity row in one workspace violates the uniqueness rule.

These tests use only the temporary database fixture. They do not contact a platform or use a real token.

## Added owner instructions

`docs/CONNECT_ACCOUNTS.md` now explains how to connect an alternate account: sign in to the intended platform account first, start a fresh connect, verify handle/display/avatar after callback, understand same-identity reconnect behavior, rely on `wrong_channel` for bound-flow mismatch, keep workspace identity rows separate, disconnect only a mistaken row, and respect hosted connected-account quotas.

## Remaining owner-only acceptance

Eric still must perform every live step. Offline fixtures cannot prove these:

1. Create or configure the Google, Meta and TikTok developer apps and paste credentials into the private instance or chosen settings layer.
2. Run `tailscale funnel status` and verify exactly the `/hooks` and `/api/platforms` mounts, never `/`.
3. Run `runway doctor platforms --check-edge` on the active private-instance machine.
4. Connect the real accounts and perform the Y-1 through Y-5, I-1 through I-4 and T-1 through T-2 acceptance checks in `docs/CONNECT_ACCOUNTS.md`.
5. For an alternate account, verify the real consent-screen account chooser lands on the intended handle before enabling publishing or syncing important data.
6. Resolve PR #28's merge conflict and approve any release or deployment separately.

## Verification commands

```text
.venv/bin/python -m pytest -q -p no:cacheprovider tests/unit/test_pr14_acceptance_scale.py
.venv/bin/python -m pytest -q -p no:cacheprovider -n auto
```

Focused result: 2 passed. Full-suite before/after counts are recorded in the pull request and issue comment.

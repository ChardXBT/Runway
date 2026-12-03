# PR14 scale, rollback and alternate-account harness audit

Date: 2026-11-29
Scope: issue #134 review and follow-up issue #215, using only offline fixtures.

## Findings

1. There is no open or closed GitHub pull request number 14 in the current repository. Issue #14
   is the owner-action checklist for developer apps, Tailscale Funnel, a private instance and live
   acceptance tests. The audit therefore treats "PR14" as that historical handoff plus the current
   `main` implementation.
2. Related branch review: pre-existing remote branch `devin-free/134-pr14-scale-oauth-harness`
   (`058dadf81d14ea8b151b07abf2ec800b14b0d8ab`) sits on the divergent
   `release/production-rehearsal` line. It already contains fixture-scale multi-workspace OAuth
   tests, detailed Tailscale Funnel path-prefix instructions, public-edge boundary tests and a
   migration rehearsal script. That architecture is not present on current `main`, so those files
   cannot be cherry-picked directly; this branch implements the equivalent current-main safety
   boundary without importing the divergent release line.
3. Current `main` already has substantial fixture coverage for OAuth state expiry, platform
   mismatch, unknown state, single use and concurrent consume; migration upgrade/downgrade;
   encrypted token persistence; missing, corrupt and malformed token reconciliation; and
   representation/preference rollback paths.
4. A genuine alternate-account boundary gap remained: **Reconnect** issued an unbound OAuth state.
   If the browser consent session belonged to a different account, the callback could persist that
   identity against the wrong existing row. This branch binds reconnect state to the intended
   connected-account row and fails closed with `wrong_account` before any row or token is written.
5. Fixture-scale alternate-account coverage was missing. The new integration test connects eight
   distinct synthetic YouTube accounts and verifies unique rows, unique token references and
   isolated encrypted token values.
6. Migration rollback rehearsal for the new schema change is explicit: upgrade to the previous
   head, insert a synthetic OAuth row, upgrade to head, verify the nullable binding column and row
   preservation, then downgrade and verify rollback without deleting the pre-existing row.
7. Tailscale Funnel is not accepted as a verified TikTok tunnel configuration in this audit.
   Runway's loopback Host-header guard is a security boundary. TikTok requires an HTTPS tunnel that
   rewrites Host to `127.0.0.1:8000`; the committed docs already describe that requirement, but no
   Tailscale-specific Host-rewrite proof exists. The divergent related branch instead proposes a
   path-prefix-limited public-edge design; that design is not in `main`. Do not weaken the guard or
   claim Tailscale support on `main` until Eric verifies a configuration with fixtures.

## Code and fixture changes

- `oauth_states.expected_account_id` is nullable and set only for reconnect flows. Upgrade consumes unresolved pre-migration OAuth states so an unbound in-flight reconnect cannot survive the deploy; the operator simply starts consent again.
- `OAuthStateService.issue` persists that binding; normal connect remains unbound.
- `reconnect(account_id)` issues bound state.
- `_persist_connection` compares the provider-verified external account id with the bound row
  before writing the encrypted token or mutating any account row.
- The callback redirects with `wrong_account` on mismatch. Generic connect behavior is unchanged.
- `docs/CREATOR_OS_SETUP.md` now tells Eric to use a fresh platform session for an alternate
  account, choose Connect rather than Reconnect, verify the returned handle, and keep the Host
  guard intact.

## Edge-case coverage relied on or added

Malformed, expired, replayed and platform-mismatched OAuth states are covered by existing tests.
Concurrent consume is already proven single-use. Token-store corruption, malformed payloads and
missing blobs reconcile to re-authorization without exposing token material. The new fixtures cover
concurrent account coexistence at small scale, wrong-account reconnect, positive reconnect, crash
ordering around token persistence, migration upgrade/downgrade, row preservation and invalidation of unbound pre-migration states. Rate-limit,
provider timeout and partial provider failure remain provider-boundary behavior; no live provider
was contacted in this audit.

## Validation

Exact commands and full-suite counts are recorded in the pull request. No OAuth consent, secret,
live platform, social account, deployment, marketplace, purchase, sale, listing, bid, trade or
Tailscale/node configuration was touched.

## Owner handoff

Eric provides the real OAuth developer-app credentials and decides whether release acceptance may
proceed. For TikTok he must either use a verified Host-rewriting HTTPS tunnel or first prove a
Tailscale Funnel configuration that preserves the loopback Host guard. He should then connect one
account at a time, verify the handle, and approve release explicitly.

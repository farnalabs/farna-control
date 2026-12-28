---
id: feat-auth
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/auth.py
  - backend/src/farna/api/routes/sso.py
  - backend/src/farna/auth/login_lockout.py
  - frontend/src/views/LoginView.vue
  - frontend/src/views/AcceptInviteView.vue
  - frontend/src/views/ForceChangePasswordView.vue
  - frontend/src/views/MyProfileView.vue
  - frontend/src/views/OAuthConsentView.vue
unit-tests:
  - backend/tests/unit/api/test_auth_routes_coverage.py
  - backend/tests/unit/auth/test_login_endpoint.py
  - backend/tests/unit/api/test_auth_rate_limiter.py
  - backend/tests/unit/rate_limiter/test_auth_rate_limiter.py
  - backend/tests/unit/auth/test_login_lockout.py
  - backend/tests/unit/auth/test_key_lifecycle.py
  - backend/tests/integration/test_key_lifecycle_automation.py
  - backend/tests/unit/api/test_login_lockout_route.py
bdd:
  - backend/tests/bdd/features/auth/login.feature
  - backend/tests/bdd/features/auth/jwt_security.feature
  - backend/tests/bdd/features/auth/rbac.feature
  - backend/tests/bdd/features/auth/api_keys.feature
  - backend/tests/bdd/features/auth/tenant_isolation.feature
  - backend/tests/bdd/features/auth/change_password.feature
  - backend/tests/bdd/features/auth/sso_oidc.feature
  - backend/tests/bdd/features/auth/sso_saml.feature
  - backend/tests/bdd/features/auth/sso_team_mapping.feature
depends-on: []
status: covered
---

# Auth

OAuth authorization, sessions, user profile, and brute-force rate limiting. Covers
JWT login (email/password), demo auto-login, invitation enrollment, token rotation,
logout, profile management, password change, and the OAuth consent screen for MCP
clients.

## Behaviors

- [x] Login authenticates credentials, resolves org membership, and mints JWT
      access+refresh token pairs via token families; break-glass credentials are
      consumed with compare-and-swap; brute-force rate limiting applies exponential
      backoff per IP (`backend/src/farna/api/routes/auth.py`,
      `backend/tests/unit/api/test_auth_routes_coverage.py`)
      <!-- behaviour: auth-01 | tests: backend/tests/unit/api/test_auth_routes_coverage.py -->
- [x] Demo auto-login mints short-lived tokens (2h TTL, 4h hard cap) with no
      refresh token; all failures return 404 to hide the feature
      <!-- behaviour: auth-02 | tests: backend/tests/unit/auth/test_demo_login_endpoint.py::test_demo_login_success_mints_short_lived_demo_token, backend/tests/unit/auth/test_demo_login_endpoint.py::test_demo_login_sets_session_cookie_with_demo_ttl, backend/tests/unit/auth/test_demo_login_endpoint.py::test_demo_login_kill_switch_answers_plain_404 -->
- [x] Token rotation validates refresh claims, detects token theft (reused sequence
      numbers blacklist the family), and returns new access+refresh tokens. A stale
      sequence presented within the FAR-819 reuse grace window (inside
      `REFRESH_REUSE_GRACE_SECONDS` of the last rotation) is treated as a benign
      reuse-interval replay: the family advances normally and mints new tokens
      (reuse_replay=True for logging). Reuse outside the window, ahead of max, or
      from a blacklisted family blacklists the family as theft
      (`backend/src/farna/db/crud/token_family.py`)
      <!-- behaviour: auth-03 | tests: backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_claim_shape_401s, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_theft_detected_returns_401, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_happy_path_rotates_tokens, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_reuse_within_window_mints_tokens -->
- [x] Cross-tab refresh serialization: the refresh token rides the httpOnly
      `modulo_refresh` cookie (FAR-1197 - no longer persisted in localStorage),
      which the browser shares across tabs, so a rotation by one tab is
      immediately visible to the others and no cross-tab adopt/retry loop is
      needed. Refresh attempts are still serialized with the Web Locks API
      (`navigator.locks.request('farna-auth-refresh', ...)`) and an in-tab
      single-flight promise, falling back to a direct refresh when Web Locks are
      unavailable (older browsers, test environments)
      (`frontend/src/lib/api/auth.ts`)
      <!-- behaviour: auth-04 | tests: frontend/src/__tests__/auth-web-locks.spec.ts::acquires the exclusive farna-auth-refresh lock and releases it when the refresh settles, frontend/src/__tests__/auth-web-locks.spec.ts::re-acquires the lock on a later refresh after releasing it, frontend/src/__tests__/auth-web-locks.spec.ts::sends no request and returns unavailable when the bounded lock wait times out, frontend/src/__tests__/auth-cross-tab.spec.ts::opens a BroadcastChannel and posts a refresh hint after a successful refresh, frontend/src/__tests__/auth-cross-tab.spec.ts::sends no JSON body — the token rides the httpOnly cookie automatically, frontend/src/__tests__/api-auth.spec.ts::deduplicates concurrent refresh attempts into a single request -->
- [x] Reuse-interval refresh (client view): a within-window stale refresh token
      is accepted by the server, so the frontend does not retry or re-mint –
      `attemptTokenRefresh` POSTs once and consumes the returned pair; outside
      the window, ahead of max, or from a blacklisted family the server answers
      401 and the client treats the session as dead. The family is NOT
      blacklisted on a within-window reuse
      (`backend/src/farna/db/crud/token_family.py`,
      `backend/src/farna/api/routes/auth.py`)
      <!-- behaviour: auth-05 | tests: frontend/src/__tests__/api-auth.spec.ts::POSTs bodyless and sends the CSRF double-submit header from the cookie, frontend/src/__tests__/api-auth.spec.ts::returns false and keeps the access token when the refresh endpoint is non-ok, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_reuse_within_window_mints_tokens -->
- [x] Logout blacklists the token family so all tokens from that session are
      invalidated
      <!-- behaviour: auth-06 | tests: backend/tests/unit/api/test_auth_routes_coverage.py::test_logout_happy_path_blacklists_family -->
- [x] `/me` returns the authenticated user's profile with `must_change_password`
      flag for forced password change on first login
      <!-- behaviour: auth-07 | tests: backend/tests/unit/auth/test_login_endpoint.py::test_me_reports_must_change_password, backend/tests/unit/api/test_auth_routes_coverage.py::test_me_happy_path_returns_live_role -->
- [x] Invitation enrollment handles four account-resolution branches: new account,
      SSO rejection (409), local account without password adopts password (only
      when signed in as it), local account with password reports
      existing_account=true (only with its current password or a session of it)
      <!-- behaviour: auth-08 | tests: backend/tests/unit/api/test_auth_routes_coverage.py::test_accept_invite_new_account_creates_membership, backend/tests/unit/api/test_auth_routes_coverage.py::test_accept_invite_non_local_account_returns_409, backend/tests/unit/api/test_auth_routes_coverage.py::test_accept_invite_passwordless_account_adopts_password, backend/tests/unit/api/test_auth_routes_coverage.py::test_accept_invite_existing_local_account_keeps_password -->
- [x] Password change clears `must_change_password`, invalidates refresh-token
      families, and records an audit event
      <!-- behaviour: auth-09 | tests: backend/tests/bdd/features/auth/change_password.feature -->
- [x] The forced (admin-reset) change flow is BDD-covered: the same
      `PUT /api/v1/me/password` clears the `must_change_password` admin-reset
      flag in the same transaction as the hash swap, so App.vue's forced
      change-password gate un-arms on the change (`backend/tests/bdd/features/auth/change_password.feature`
      "Forced password change clears the admin-reset flag" scenario)
      <!-- behaviour: auth-10 | tests: backend/tests/bdd/features/auth/change_password.feature -->
- [x] OAuth consent screen authorizes third-party MCP applications via PKCE flow
      <!-- behaviour: auth-11 | tests: backend/tests/unit/api/test_mcp_oauth_bdd.py::test_authorize_redirects_to_spa_consent_route, backend/tests/unit/api/test_mcp_oauth_bdd.py::test_authorize_rejects_plain_pkce_method, frontend/src/__tests__/OAuthConsentView.spec.ts::excludes a toggled-off scope from the approve payload, frontend/src/__tests__/OAuthConsentView.spec.ts::shows the success state and redirects to the client on approve -->
- [x] All auth endpoints are org-RLS scoped; tenant isolation prevents cross-org
      pipeline access (`backend/tests/bdd/features/auth/tenant_isolation.feature`)
      <!-- behaviour: auth-12 | tests: backend/tests/bdd/features/auth/tenant_isolation.feature -->
- [x] RBAC privilege-cap model enforces team role ≤ org role; team CRUD,
      membership management, and feature gating by role
      (`backend/tests/bdd/features/auth/rbac.feature`)
      <!-- behaviour: auth-13 | tests: backend/tests/bdd/features/auth/rbac.feature -->
- [x] User-scoped API-key lifecycle management is owner-bound: the key owner may update or revoke their own key only when they also satisfy the endpoint's normal permission checks (the runner permission floor for `api_key.update` / `api_key.revoke`; a viewer owner is still denied), an admin holding `api_key.manage_any` may manage any user-scoped key, and a different non-admin caller is denied before mutation (HTTP 403 on REST, `insufficient_scope` on MCP); missing or partial actor context fails closed; org-scoped and service-account key behaviour remains unchanged (`backend/src/farna/auth/api_key.py`, `backend/src/farna/api/routes/api_keys.py`)
      <!-- behaviour: auth-15 | tests: backend/tests/unit/auth/test_api_key.py::test_enforce_api_key_owner_authorization_matrix, backend/tests/unit/auth/test_api_key_scope.py::test_owner_guard_matrix, backend/tests/unit/auth/test_api_key.py::test_absent_actor_context_fails_closed_for_user_scoped_key, backend/tests/unit/api/test_api_keys_endpoint.py::test_update_user_scoped_key_denies_different_non_admin_owner, backend/tests/unit/api/test_api_keys_endpoint.py::test_api_key_owner_authorization_matrix, backend/tests/unit/mcp/test_api_key_mgmt_tools.py::test_revoke_denies_non_owner_user_scoped_key, backend/tests/unit/mcp/test_api_key_mgmt_tools.py::test_revoke_allows_owner_user_scoped_key, backend/tests/unit/mcp/test_api_key_mgmt_tools.py::test_revoke_allows_admin_override_for_non_owner_user_scoped_key, backend/tests/integration/auth/test_oidc_callback_http_flow.py::test_oidc_sign_in_issued_jwt_enforces_user_key_owner_gate -->
- [x] Access revocation is immediate (ADR 047): every tenant-scoped request
      re-reads the account's LIVE org role from `org_memberships` (deactivated
      rows excluded; INNER JOIN requires `accounts.active IS TRUE`) on each
      call – a removed member's JWT is rejected 401 (`OrganisationMembershipNotFound`)
      on the next API call, so they cannot list pipelines or view runs, and a
      removed member's refresh token is rejected 401 ("Account no longer has
      access to this organization") BEFORE the family sequence advances
      (`backend/src/farna/auth/dependencies.py` `_verify_identity` /
      `get_current_tenant_user`, `backend/src/farna/api/routes/auth.py`
      `_advance_refresh_sequence`, `backend/src/farna/db/crud/org_membership.py`)
      <!-- behaviour: auth-14 | tests: backend/tests/bdd/features/personas/marcus-ciso.feature, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_inactive_account_returns_401, backend/tests/unit/api/test_auth_routes_coverage.py::test_refresh_missing_membership_returns_401, backend/tests/unit/api/test_auth_routes_coverage.py::test_ws_token_removed_member_denied -->
- [x] Key rotation and revocation take effect immediately without altering
      historical snapshots: rotating the default org key revokes the previous
      key in the same transaction that mints its replacement (the old key is
      rejected at once), and the token-mint gate denies a security-revoked key,
      a revoked owner state or a revoked grant before any broker token or run
      credential is issued (while the run-teardown seal's revocation still
      allows a recovered run to rotate); a rotated or revoked key leaves every
      historical run binding snapshot untouched
      <!-- behaviour: auth-16 | tests: backend/tests/unit/auth/test_api_key.py::test_rotate_api_key_revokes_previous_named_key_and_mints_replacement, backend/tests/unit/auth/test_api_key.py::test_run_token_mint_denial_denies_revoked_key, backend/tests/unit/auth/test_api_key.py::test_run_token_mint_denial_denies_revoked_owner_state, backend/tests/unit/auth/test_api_key.py::test_run_token_mint_denial_denies_when_any_linked_key_is_revoked, backend/tests/unit/auth/test_api_key.py::test_run_token_mint_denial_allows_rotation_after_teardown_revocation, backend/tests/unit/auth/test_api_key.py::test_async_run_token_mint_denial_fails_closed_on_read_error, backend/tests/integration/test_key_lifecycle_snapshot.py::test_key_rotation_revokes_previous_key_immediately, backend/tests/integration/test_key_lifecycle_snapshot.py::test_revoked_key_cannot_mint_broker_token_and_historical_snapshot_is_unchanged, backend/tests/integration/test_key_lifecycle_snapshot.py::test_teardown_revoked_run_key_allows_recovery_rotation -->
- [x] Key lifecycle automation (KEYS-05): a key with a scheduled rotation policy rotates when due (the old key is revoked with `key_rotation`, the replacement preserves owner/role/scope/grants and receives a fresh lifetime, and each rotation is committed per key before its one-time new secret is emailed to a live human owner or active human admins — an unconfigured SMTP or failed delivery compensates by restoring the old key and dropping the undelivered replacement so the old key stays active, and a later key, notice or audit failure cannot roll back a rotation whose email was sent; expired keys are never rotated and the secret is never persisted or logged); a live key inside the expiry-notice window gets one metadata-only in-app notice (owner-scoped for a live human owner, otherwise admin-scoped) stamped `expiry_notice_sent_at` so repeated sweeps do not duplicate it; identity-provider (SCIM) deprovisioning revokes the account's live keys in the same transaction with `account_decommissioned`; and the orphaned-key report reconciles active key owners against active identities with per-field provenance keyed by every emitted field name (active keys are excluded — the negative case — and deactivated/inactive/missing owners are reported with observed facts including owner_kind/expires_at/last_used_at, derived masked prefix and identity reconciliation, and unavailable facts with a reason, plus report-level records for organisation_id, generated_at, keys_evaluated, active_identities, orphaned_keys and reconciled_active_keys, never key material), revoking only the orphans on reconciliation. The MCP surface can set a key's rotation interval at mint or via `set_api_key_rotation_policy` and expose the read-only report via `get_orphaned_api_keys`; the hourly system cron runs these actions per active organisation with per-org error isolation and records a metadata-only `api_key_lifecycle_run` system audit event in its own transaction after the actions commit (an audit failure is logged without undoing a delivered rotation, and a later rotation or expiry-notice stage failure is logged and reported in `failed_stages` without discarding earlier committed actions) (`backend/src/farna/auth/key_lifecycle.py`, `backend/src/farna/db/crud/api_key.py`, `backend/src/farna/core/saq_worker.py`, `backend/src/farna/api/mcp_tools/secrets_api_keys.py`)
      <!-- behaviour: auth-17 | tests: backend/tests/unit/auth/test_key_lifecycle.py::test_run_scheduled_rotation_rotates_due_key_only, backend/tests/unit/auth/test_key_lifecycle.py::test_send_expiry_notices_routes_owner_and_admin_once, backend/tests/unit/auth/test_key_lifecycle.py::test_build_orphaned_key_report_reconciles_owners_with_negative_case, backend/tests/unit/auth/test_key_lifecycle.py::test_reconcile_orphaned_keys_revokes_only_orphans, backend/tests/unit/auth/test_key_lifecycle.py::test_revoke_keys_for_deprovisioned_identity_is_scoped_and_idempotent, backend/tests/integration/test_key_lifecycle_automation.py::test_key_lifecycle_rotates_expiry_notices_and_scim_deprovisioning_revokes_keys, backend/tests/integration/test_key_lifecycle_automation.py::test_orphaned_key_report_reconciles_owners_and_revokes_only_orphans -->

## Brute-force protection (FAR-3496)

Password login has two independent failed-login dimensions. The per-IP
dimension (`AuthRateLimitMiddleware`, Redis) applies exponential backoff to
auth POST/PUT/PATCH requests. The per-account dimension
(`backend/src/farna/auth/login_lockout.py`, table `login_lockouts`, migration
`0393_login_lockouts`) is durable in PostgreSQL: each attempt is counted
atomically under a row lock before password verification, and after
`FARNA_CONTROL_AUTH_ACCOUNT_MAX_ATTEMPTS` failed attempts (default 5) inside
`FARNA_CONTROL_AUTH_ACCOUNT_WINDOW_SECONDS` (default 900s), further attempts
answer `429` with `Retry-After` for a cool-down of
`FARNA_CONTROL_AUTH_ACCOUNT_LOCKOUT_SECONDS` (default 900s), doubling per repeat
lockout up to `FARNA_CONTROL_AUTH_ACCOUNT_MAX_LOCKOUT_SECONDS` (default 3600s).
The key is a SHA-256 hash of the normalised email address, so an existing and a
non-existing address receive the same response (no enumeration leak); a
successful login resets the counter and strike, and the cool-down expires on
its own. Live break-glass accounts are exempt from the per-account dimension
(still subject to the per-IP backoff) so emergency recovery is not blocked.
Each lockout trigger emits a `login_account_locked` audit event under the
account's organisation (the earliest active membership) or the system org when
no account resolves with an active membership, with the email hash, strike
count and cool-down (never the raw email). Proven by
`backend/tests/unit/auth/test_login_lockout.py`,
`backend/tests/unit/api/test_login_lockout_route.py` and
`backend/tests/integration/test_login_lockout_persistence.py`.

## Token-claim contract (FAR-3097)

`is_system_admin` is sourced from the live account row at every access-token
mint (password login, demo login, SSO, password change and refresh rotation), and
a refresh token never carries the claim. Token rotation re-reads the live row and
stamps the privilege onto the rotated access token only. The full contract lives
in `auth/jwt-auth.md` (§ Token-claim contract).

SSO account linking refuses to bind an identity to an existing privileged
account (`is_system_admin` or `is_break_glass`) unless that account already
carries the matching `sso_subject` from the same provider; otherwise the link
fails closed and the account must use its local password. This closes the
in-product path where an org admin (`sso.manage`) points a provider at an IdP
they control and asserts the system admin's email
(`backend/src/farna/auth/sso.py` `_upsert_sso_identity`).

SSO links or relinks any other existing account only when every membership of the
account (removed ones included) is in the provider's organisation, or when the
identity is already linked and the account is a member of that organisation
(FAR-3688). Otherwise the sign-in fails generically, is audited as
`sso_link_refused`, and consumes no invitation.

A link records its issuing provider in `accounts.sso_provider_key` (migration
`0409_account_sso_provider_key`: `db:<sso_providers row id>` or
`env:<protocol>[:<slug>]`), and "already linked" means same subject from that
provider (FAR-3693). A link from before 0409 has no provider recorded: it is
honoured only with exactly one tenant organisation (reserved organisations
excluded) and exactly one provider of the protocol, unchanged since the account
last signed in; otherwise the single-organisation ownership rule above re-binds it, or
the sign-in is refused. SSO never reactivates a system-admin or break-glass
account's deactivated membership. Changing a provider's client ID, discovery or
metadata URL, metadata XML or SP entity ID, and creating or deleting a provider,
mark the affected system-admin and break-glass links `revoked`
(`db/crud/sso_provider.py`); content served behind an unchanged URL is not
detected. Proven by
`backend/tests/unit/auth/test_sso_provider_binding.py`,
`backend/tests/unit/auth/test_sso_provider_binding_db.py` and
`backend/tests/integration/test_sso_provider_binding_rls.py`.

## QA History
- 2026-12-25: **KEYS-05 key lifecycle automation**: added per-key rotation policy metadata (`rotation_interval_days`, `rotation_due_at`, `expiry_notice_sent_at`, migration `0404_api_key_lifecycle_policy`), scheduled rotation with per-key commit-before-email delivery and compensation on delivery failure plus expiry notices (`auth/key_lifecycle.py`), SCIM deprovisioning-triggered key revocation with `account_decommissioned` (`db/crud/api_key.py` wired into the SCIM deactivate/delete seam), the read-only orphaned-key report plus reconciliation (per-field provenance keyed by emitted field name, metadata-only, active-owner negative case), and the MCP surface (`create_api_key` rotation interval, `set_api_key_rotation_policy`, `get_orphaned_api_keys`). Added unit and real-Postgres integration proofs.
- 2026-12-22: **KEYS-04 key lifecycle**: added immediate key rotation (`rotate_api_key`, wired into the default org key regeneration so the previous key is revoked in the same transaction that mints the replacement), the `revocation_reason` column (migration `0390_org_api_keys_revocation_reason`) that separates security revocations from the run-teardown seal, and the key token-mint gate that denies a security-revoked key, a revoked owner state or a revoked grant before any broker token or run credential is issued — without touching any historical run binding snapshot. The E2B dispatch seam propagates the typed `EgressTokenMintDeniedError` as `egress.broker_token_denied` before any script or LLM command runs. Added unit and real-Postgres integration proofs, including the denied token-minting negative case and teardown-recovery rotation.
- 2026-12-10: **FAR-3097 token-mint sweep** - documented the access/refresh
  `is_system_admin` contract; password change and SSO now mint from the live
  account row, and refresh tokens carry no privilege. Added the SSO
  privileged-account link guard: an existing system-admin or break-glass account
  may only be SSO-linked when pre-linked to the incoming `sso_subject`.
- 2026-12-02: **Improve Architecture product-map walk**: bound the ten ticked
  auth behaviours that carried `tests: none` to the proving tests that already
  exercise them - demo auto-login's short TTL / no-refresh-token / stealth-404
  contract (`auth-02`, `test_demo_login_endpoint.py`), refresh claim validation,
  theft detection and rotation (`auth-03`, `test_auth_routes_coverage.py`),
  cross-tab cookie transport and single-flight refresh (`auth-04`,
  `auth-cross-tab.spec.ts` / `api-auth.spec.ts`), the within-window reuse
  contract from both server and client (`auth-05`), logout family blacklisting
  (`auth-06`), `/me` `must_change_password` and live role (`auth-07`), all four
  invitation enrollment branches (`auth-08`), the password-change session /
  audit / admin-reset clearing scenarios (`auth-09`,
  `change_password.feature`), the OAuth PKCE authorize/consent flow (`auth-11`,
  `test_mcp_oauth_bdd.py` / `OAuthConsentView.spec.ts`), and immediate access
  revocation (`auth-14`, the real-seam offboarding persona journey plus the
  refresh/ws-token rejection tests). No product behaviour changed; the
  shrink-only baseline and generated unbound report were regenerated.
- 2026-10-02: **Improve Architecture product-map walk**: closed
  the `personas/marcus-ciso.feature` "Marcus confirms offboarding immediately
  revokes access" persona-journey gap (pinned `@awaiting-implementation` since
  2026-08 while the feature shipped underneath it). The scenario now executes
  against the REAL ADR 047 seams via `steps/test_personas.py`: a real in-memory
  aiosqlite DB (Account / Organization / OrgMembership / TokenFamily rows),
  REAL minted access + refresh tokens (`create_access_token` /
  `create_refresh_token`), the real `get_current_tenant_user` /
  `get_current_tenant_user_or_api_key` JWT branch (which composes
  `_verify_identity`'s live-role re-read against the real rows –
  `pipeline.list` / `run.list` mount it) and the real
  `_advance_refresh_sequence` refresh seam (401 before the family sequence
  advances, family untouched) – and was removed from
  `PINNED_AWAITING_IMPLEMENTATION` (`test_test_suite_safety_nets.py`).
- 2026-09-17: **product-map review pass**: closed the "No
  dedicated BDD for `/me` password-change forced flow" gap. `auth/change_password.feature`
  gained the "Forced password change clears the admin-reset flag in the same
  transaction" scenario (driven by `steps/test_change_password.py`), asserting the
  `must_change_password` flag App.vue's forced-change gate arms on is cleared by the
  real `PUT /api/v1/me/password` route in the same transaction as the hash swap –
  the flagship forced-flow behavior that was previously unit-tested only
  (`tests/unit/api/test_me_password.py::test_successful_password_change_clears_must_change_flag`).

- 2026-09-13: **product-map review pass**: removed the phantom
  `force-change-password-sign-out` element from the `/admin/my-profile` manifest
  `elements:` inventory: its only render site is the app-level forced-password-gate
  (`frontend/src/views/ForceChangePasswordView.vue`, mounted by `App.vue`), never the
  profile page, so the product map was advertising a surface the route does not ship.
  Added a new architecture guard (`test_registered_elements_render_on_their_route`) that
  requires every registered element's testid to render within its route's owning-view
  closure, closing the mis-attribution drift direction none of the existing guards covered.

- 2026-09-12: **product-map review pass**: registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/admin/my-profile`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass**: extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/oauth/authorize`: the whole-page view(s) `OAuthConsentView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-11: **product-map review pass**: extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/admin/my-profile`: the whole-page view(s) `MyProfileView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-07: **product-map review pass**: added this
  behavior-tracker for `feat-auth`, which previously had behaviors only in
  `manifest.yaml` inline. Behaviors verified against `routes/auth.py`,
  `routes/sso.py`, the auth unit+BDD suites, and frontend views. Status: covered.

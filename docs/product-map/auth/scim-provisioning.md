---
id: feat-scim
prd: 9.4
adr: [ADR 047 (live-role re-read)]
code:
  - backend/src/farna/api/routes/scim.py
  - backend/src/farna/auth/scim_auth.py
  - backend/src/farna/db/crud/scim.py
  - backend/src/farna/core/feature_flags.py
unit-tests:
  - backend/tests/unit/scim/test_scim_provisioning.py
  - backend/tests/unit/scim/test_scim_provisioning_programming_error.py
  - backend/tests/unit/api/test_scim_route_branch.py
  - backend/tests/unit/auth/test_scim_auth.py
  - backend/tests/unit/db/crud/test_scim.py
bdd:
  - backend/tests/bdd/features/scim/scim_provisioning.feature
depends-on:
  - feat-sso
  - feat-teams-org-entity
status: covered
---

# SCIM 2.0 Provisioning

**Status: disabled by default, planned for Beta.** The built surface is kept and
tested, but it is not offered: `FARNA_CONTROL_SCIM_ENABLED` defaults off, so the
`/scim/v2/*` router is not mounted, the routes do not exist and the paths are
absent from `/openapi.json`. Every shipped front door now carries a dedicated
SCIM route (nginx `location ^~ /scim/` plus an exact `location = /scim`
redirect, Caddy `@scim` matching both the bare path and the subtree) that proxies
to the backend instead of the SPA, so the front door is READY for the switch-on
and an IdP SCIM request can never be answered 200 HTML; the backend router itself
stays off until `FARNA_CONTROL_SCIM_ENABLED=true`. The `status: partial` frontmatter
below is DERIVED from the behaviour bindings (proof of the built code), not a
claim that the feature is available.

API-only SCIM 2.0 provisioning surface (`/scim/v2/*`) that, when enabled, lets an
Enterprise identity provider (Okta, Entra ID, ...) push users and groups into
Farna Control so team membership syncs automatically from the IdP. There is
deliberately **no UI**: SCIM is a machine-to-machine protocol driven by the IdP,
so it is a backend-only plan feature (`scim`, `tier: team`) and the frontend
`teamFeatureGateParity` suite lists it as a backend-only exception. Auth is a
shared-secret bearer token (`FARNA_CONTROL_SCIM_TOKEN`) rather than a user JWT;
the target org must be named explicitly by
`FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`, and an enabled request without it fails
closed (there is no first-created-org fallback). Every mutation runs under org
RLS and is audited fail-closed (ADR 047).

## Behaviors

- [x] Auth + gating: a missing bearer token is 401 `Missing SCIM token`, an
      invalid token is 401 `Invalid SCIM token`, an unconfigured instance
      (`FARNA_CONTROL_SCIM_TOKEN` unset) is 501 `SCIM is not configured`, a malformed
      `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` is 500, an enabled instance with no
      `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` at all is 500 with the explicit
      configuration message (there is no first-org fallback), and the whole surface
      is gated behind the `scim` plan feature - a plan without it gets 402
      `scim is not available on your plan`
      (`backend/src/farna/auth/scim_auth.py`; `test_scim_auth.py`,
      `scim_provisioning.feature`)
      <!-- behaviour: scim-provisioning-01 | tests: backend/tests/unit/auth/test_scim_auth.py, backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] `GET /scim/v2/ServiceProviderConfig` advertises the supported
      capabilities truthfully: `patch` supported, `bulk` / `sort` / `etag` /
      `changePassword` not, `filter` supported with `maxResults: 100`, and a
      Bearer authentication scheme
      <!-- behaviour: scim-provisioning-02 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_service_provider_config_returns_patch_supported, backend/tests/unit/scim/test_scim_provisioning.py::test_capability_document_declares_unsupported_features -->
- [x] `GET /scim/v2/Users` returns a SCIM `ListResponse`
      (`totalResults` / `itemsPerPage` / `startIndex` / `Resources`), paginated
      by `startIndex` (>= 1) and `count` (1–100, default 20) with an optional
      SCIM `filter`; `GET /scim/v2/Groups` mirrors it for teams
      <!-- behaviour: scim-provisioning-03 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_list_users_returns_scim_list_response, backend/tests/unit/scim/test_scim_provisioning.py::test_list_groups_returns_scim_list_response, backend/tests/unit/scim/test_scim_provisioning.py::test_filter_by_email_returns_matching, backend/tests/unit/scim/test_scim_provisioning.py::test_filter_no_match_returns_empty, backend/tests/unit/scim/test_scim_provisioning.py::test_groups_filter_no_match, backend/tests/unit/scim/test_scim_provisioning.py::test_second_page_returns_empty, backend/tests/unit/scim/test_scim_provisioning.py::test_count_exceeds_max_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_count_zero_returns_400_invalid_value -->
- [x] `POST /scim/v2/Users` JIT-provisions a Farna Control user: a brand-new account is
      created with `auth_provider="scim"`, a NULL `password_hash` (a
      password login on a SCIM account is 401 by design) and an org membership
      at the default `runner` role; an existing account without a membership is
      attached, and a tombstoned (soft-deleted) membership is REVIVED
      (tombstone cleared, account re-activated) so an IdP delete-then-recreate
      is reversible rather than a permanent 409; a duplicate ACTIVE membership
      is 409 (`backend/src/farna/db/crud/scim.py`; `test_scim_provisioning.py`)
      <!-- behaviour: scim-provisioning-04 | tests: backend/tests/unit/scim/test_scim_provisioning.py -->
- [x] `GET` / `PUT` / `PATCH` / `DELETE /scim/v2/Users/{user_id}`: reads are
      404 for an unknown id; `PUT` replaces attributes; `PATCH` applies
      add/replace/remove operations; a `PATCH active=false` (or a `PUT`/`PATCH`
      that clears `active`) DEPROVISIONS via the caller-bound
      `deactivate_break_glass` SECURITY DEFINER - the membership is tombstoned
      and record-preserving, never hard-deleted - and `DELETE` applies the same
      tombstone (`scim_provisioning.feature` "Delete ... deactivates",
      "Deprovisioning ... preserves the record")
      <!-- behaviour: scim-provisioning-05 | tests: backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] Deprovisioning fails closed around the last-admin invariant: SCIM
      authenticates with a shared token and has no per-user identity, so the
      acting caller is the org's first active non-break-glass admin; when none
      exists the delete is 409 `No active admin exists ...`, a last-admin
      lockout is 409 with the guard's reason, and an unverifiable guard is 503
      (never a silent success that locks the org out)
      (`assert_not_last_admin`, `_resolve_scim_admin_caller`)
      <!-- behaviour: scim-provisioning-06 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_delete_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_deactivate_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_deactivate_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_last_admin_lockout_returns_409_with_guard_reason, backend/tests/unit/scim/test_scim_provisioning.py::test_unverifiable_last_admin_guard_returns_503 -->
- [x] `POST /scim/v2/Groups` maps an IdP group to a Farna Control team (duplicate
      `displayName` → 409) and syncs its initial members; `PATCH`/`PUT`
      `/scim/v2/Groups/{group_id}` add/remove members and rename the team, and
      the member operations are validated against the caller's org so a group
      update can never attach a cross-tenant user (cross-org membership hole
      closed); `DELETE` removes the team
      (`backend/src/farna/db/crud/scim.py`; `test_scim_route_branch.py`,
      `test_scim.py`)
      <!-- behaviour: scim-provisioning-07 | tests: backend/tests/unit/api/test_scim_route_branch.py, backend/tests/unit/db/crud/test_scim.py -->
- [x] Every user/group mutation is audited fail-closed
      (`scim_user_created` / `scim_user_updated` / `scim_user_deleted` and the
      group equivalents; FAR-1472), attributed to that same resolved admin
      authority - a provisioning change that lands without an audit event fails
      the response rather than mutating membership unattributably
      <!-- behaviour: scim-provisioning-08 | tests: backend/tests/unit/scim/test_scim_mutation_audit.py::test_create_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_put_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_patch_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_delete_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_create_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_replace_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_patch_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_delete_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_forced_append_failure_aborts_the_transaction -->
- [x] Database failures on the mutating routes map to honest SCIM status codes
      instead of a generic 500: `ProgrammingError` (missing migration) → 501,
      `IntegrityError` → 409 and other `SQLAlchemyError` → 503 - except a
      session-contract violation (`InvalidRequestError` / `MissingGreenlet`),
      which `raise_session_contract_error` classifies to 500 rather than a
      retry-inviting 503. The `GET` list routes are the exception: their CRUD
      helper swallows `ProgrammingError` and returns an empty collection (200),
      so the route-level 501 arm is unreachable for a real query failure
      (`scim_provisioning.feature`, `test_scim_provisioning_programming_error.py`)
      <!-- behaviour: scim-provisioning-09 | tests: backend/tests/bdd/features/scim/scim_provisioning.feature, backend/tests/unit/scim/test_scim_provisioning_programming_error.py -->

## Known Gaps

- **Disabled by default and not offered (FAR-2956).** The surface exists only
  in code: the router is mounted solely when `FARNA_CONTROL_SCIM_ENABLED=true`.
  Every shipped front door (nginx, Caddy, the compose bundle, Helm) now routes
  both the bare `/scim` path and the `/scim/` subtree to the backend, so the
  front door is ready for the switch-on, but the
  backend surface is still not offered until the flag is set. Re-enabling it is
  planned for Beta, scoped to a self-hosted,
  single-organisation install, and needs real IdP conformance against Okta and
  Microsoft Entra before it is advertised again.
- **A per-tenant token model is a prerequisite for any shared deployment.** Auth
  is one shared secret, so anyone holding it can provision into the configured
  organisation; per-tenant tokens (hashed at rest, with create/rotate/revoke and
  last-used) are not built.
- **No `PATCH` role-update path** - ADR 047 phase 1 leaves the SCIM user
  role-update intentionally unwired: a SCIM user defaults to the `runner`
  grant and an IdP-driven role change is not propagated. Wiring it needs an
  ADR 047 follow-up.
- **Group membership is org-scoped, not team-scoped** - a SCIM group syncs to
  the caller's org team; there is no per-IdP-group → multiple-team fan-out.

## QA History

- 2026-12-15: **Improve Architecture product-map walk** - bound the four
  remaining frozen SCIM behaviours (`scim-provisioning-02`, `-03`, `-06`,
  `-08`) to proving tests and cleared their shrink-only baseline entries.
  `ServiceProviderConfig` binds to the capability-document tests; list
  pagination/filter behaviour binds to the Users/Groups list and pagination
  edge-case tests (the list tests now also pin `itemsPerPage` / `startIndex`);
  the audit behaviour binds to the mutation-audit suite. Added real coverage for
  the two unproven last-admin guard legs through delete, replace and patch: a
  `LastAdminLockoutError` returns 409 with the guard's reason and a guard
  `LastAdminLockoutUnavailableError` returns 503 without deactivating, plus
  audit-event tests for PUT user and PUT/PATCH/DELETE group so every user/group
  mutation route is proven to write its inline machine event.
- 2026-11-30: **FAR-2956 disabled-by-default switch.** Duncan's decision: SCIM
  is not ready and was being advertised. The router is now mounted only when
  `FARNA_CONTROL_SCIM_ENABLED=true`, so the `/scim/v2/...` paths are absent from
  `/openapi.json` by default (and the frontend contract no longer publishes
  them). The "first org in the DB" target fallback is retired: an enabled
  instance must name `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` or the request fails
  closed. The routes, CRUD and tests are unchanged, which is how the feature is
  re-enabled for Beta.
- 2026-10-08: **Improve Architecture product-map walk** – tracked the untracked
  SCIM 2.0 provisioning surface as its own `feat-scim` behavior tracker. The
  full API-only surface (`/scim/v2/ServiceProviderConfig`, Users and Groups
  CRUD, the shared-secret `FARNA_CONTROL_SCIM_TOKEN` auth, the `scim` plan gate, the
  last-admin-safe deprovisioning and the fail-closed mutation audits) shipped
  with executing BDD (`scim_provisioning.feature`) and unit coverage but had NO
  home in either product-map layer - it was invisible to the feature graph and
  to Assistant's `search_documentation` indexer. Corrected the stale
  `feat-sso` deferral that still claimed "SCIM deprovisioning [is] not
  implemented yet": SCIM user deprovisioning (`DELETE /scim/v2/Users/{id}` and
  `PATCH active=false`) is implemented as a record-preserving tombstone, so the
  deferral now names only the genuinely-unshipped SAML single logout.
  `_ORPHANED_BDD_FEATURES` stays empty.

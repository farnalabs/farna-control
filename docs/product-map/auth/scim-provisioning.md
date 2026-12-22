---
id: feat-scim
prd: 9.4
adr: [ADR 047 (live-role re-read)]
code:
  - backend/src/farna/api/routes/scim.py
  - backend/src/farna/api/scim/
  - backend/src/farna/scim/schema.py
  - backend/src/farna/auth/scim_auth.py
  - backend/src/farna/db/crud/scim.py
  - backend/src/farna/db/migrations/versions/0387_scim_user_attributes.py
  - backend/src/farna/db/migrations/versions/0390_scim_deleted_at.py
  - backend/src/farna/core/feature_flags.py
unit-tests:
  - backend/tests/unit/scim/test_scim_provisioning.py
  - backend/tests/unit/scim/test_scim_provisioning_programming_error.py
  - backend/tests/unit/scim/test_scim_user_attributes.py
  - backend/tests/unit/scim/test_scim_lifecycle.py
  - backend/tests/unit/scim/test_scim_discovery.py
  - backend/tests/unit/scim/test_scim_schema_registry.py
  - backend/tests/unit/scim/test_scim_patch_engine.py
  - backend/tests/unit/scim/test_scim_validation.py
  - backend/tests/unit/scim/test_scim_filter.py
  - backend/tests/unit/scim/test_scim_media_and_errors.py
  - backend/tests/unit/scim/test_scim_break_glass.py
  - backend/tests/unit/api/test_scim_route_branch.py
  - backend/tests/unit/auth/test_scim_auth.py
  - backend/tests/unit/db/crud/test_scim.py
  - backend/tests/architecture/test_scim_schema_single_source.py
  - backend/tests/integration/scim/test_scim_postgres_conformance.py
  - backend/tests/integration/scim/test_scim_lifecycle_postgres.py
  - backend/tests/integration/scim/test_scim_user_attributes_postgres.py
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
stays off until `FARNA_CONTROL_SCIM_ENABLED=true`. The `status: covered` frontmatter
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
RLS and is audited fail-closed (ADR 047). The built surface implements the
RFC 7643 User, Group and enterprise User extension schemas from one immutable
registry, serves `/Schemas` and `/ResourceTypes` discovery, persists the
supported User attributes on the org membership, and keeps lifecycle and group
member resolution strictly org-scoped and truthful.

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
      404 for an unknown or SCIM-deleted id; `PUT` replaces attributes; `PATCH`
      applies add/replace/remove operations; a `PATCH active=false` (or a
      `PUT`/`PATCH` that clears `active`) DEPROVISIONS via the caller-bound
      `deactivate_break_glass` SECURITY DEFINER - the membership's
      `deactivated_at` is set and the record is preserved, never hard-deleted -
      while the resource stays READABLE with `active=false` (GET 200); `DELETE`
      additionally stamps `scim_deleted_at`, so the resource is hidden (GET 404,
      LIST excluded) and a repeat DELETE is an idempotent 204
      (`scim_provisioning.feature` "Delete ... deactivates", "Deprovisioning ...
      preserves the record")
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
- [x] One immutable schema registry (`farna/scim/schema.py`) is the single source
      of every SCIM URN, attribute and RFC 7643 flag: User, Group and enterprise
      User extension schemas are published with their mutability/returned/
      uniqueness flags, common attributes are omitted except `externalId`,
      every resource payload renders only registry attributes, and every declared
      attribute this install does not implement is marked `implemented: False`
      with a truthful note and never emitted; `ServiceProviderConfig` and error
      bodies read their URNs from the same registry
      <!-- behaviour: scim-provisioning-10 | tests: backend/tests/architecture/test_scim_schema_single_source.py::test_the_registry_module_exists, backend/tests/architecture/test_scim_schema_single_source.py::test_only_the_registry_module_declares_a_scim_urn, backend/tests/unit/scim/test_scim_schema_registry.py::test_user_schema_declares_the_core_attribute_flags, backend/tests/unit/scim/test_scim_schema_registry.py::test_unimplemented_attributes_carry_a_truthful_note, backend/tests/unit/scim/test_scim_schema_registry.py::test_user_payload_uses_only_registry_attributes, backend/tests/unit/scim/test_scim_schema_registry.py::test_removing_a_registry_attribute_removes_it_from_the_payload, backend/tests/unit/scim/test_scim_schema_registry.py::test_group_payload_keeps_the_wire_shape, backend/tests/unit/scim/test_scim_schema_registry.py::test_service_provider_config_uses_the_registry_urn -->
- [x] RFC 7643 discovery ships at `/scim/v2/Schemas` (with per-URN
      case-insensitive lookup) and `/scim/v2/ResourceTypes` (with per-id
      lookup): SCIM ListResponse envelopes and media type carry registry-derived
      attribute metadata (omitting unimplemented attributes), `meta.location`
      is built from the configured public URL or stays relative when unset,
      unknown ids return 404 in the SCIM `noTarget` error envelope, and
      `ServiceProviderConfig` advertises its resource types, schemas,
      `documentationUri` and `meta`
      <!-- behaviour: scim-provisioning-11 | tests: backend/tests/unit/scim/test_scim_discovery.py::test_returns_scim_list_response_with_all_registry_schemas, backend/tests/unit/scim/test_scim_discovery.py::test_publishes_registry_attributes_and_omits_unimplemented_ones, backend/tests/unit/scim/test_scim_discovery.py::test_get_schema_is_case_insensitive, backend/tests/unit/scim/test_scim_discovery.py::test_unknown_schema_is_404_no_target_in_the_scim_envelope, backend/tests/unit/scim/test_scim_discovery.py::test_list_returns_user_and_group_with_endpoints_schemas_and_meta, backend/tests/unit/scim/test_scim_discovery.py::test_get_resource_type_by_id, backend/tests/unit/scim/test_scim_discovery.py::test_unknown_resource_type_is_404_no_target_in_the_scim_envelope, backend/tests/unit/scim/test_scim_discovery.py::test_uses_a_configured_public_url_for_absolute_locations, backend/tests/unit/scim/test_scim_discovery.py::test_service_provider_config_resource_types_then_schemas -->
- [x] SCIM User attributes persisted on the org membership (migration 0387)
      round-trip through POST/GET/LIST/PUT/PATCH: `displayName`, name parts
      (formatted re-derived and bounded), typed multi-valued `emails` (first
      primary, derived from the account email when absent), the enterprise
      extension (`department`, `organization`, `division`, `employeeNumber`,
      `costCenter`, `manager`); GET/LIST echo stored attributes,
      omit an empty extension, resolve read-only `groups` from team memberships
      in one bulk query, omit an unresolved manager displayName and never echo
      a manager `$ref`; PATCH applies add/replace/remove paths, value filters
      and extension URN/bare names, rejects read-only attribute writes, unknown
      attributes and over-255-character values with 400 `invalidValue` without
      mutating (FAR-3227)
      <!-- behaviour: scim-provisioning-12 | tests: backend/tests/unit/scim/test_scim_user_attributes.py::test_create_user_persists_and_echoes_attributes, backend/tests/unit/scim/test_scim_user_attributes.py::test_get_user_returns_persisted_attributes_groups_and_manager, backend/tests/unit/scim/test_scim_user_attributes.py::test_list_users_projects_attributes_and_resolves_groups_and_managers_in_bulk, backend/tests/unit/scim/test_scim_user_attributes.py::test_replace_user_persists_and_echoes_all_attributes, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_user_persists_and_echoes_new_attributes, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_user_groups_is_mutability_400, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_user_external_id_only_refreshes_meta_timestamp, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_echoes_all_persisted_attributes_and_extension, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_omits_extension_when_no_enterprise_attributes_are_stored, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_emails_replace_add_remove_and_value_filter, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_enterprise_scalar_attributes_and_remove, backend/tests/unit/scim/test_scim_user_attributes.py::test_create_user_rejects_combined_overlength_name_parts_with_invalid_value, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_create_persists_and_echoes_every_user_attribute, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_groups_are_computed_from_team_memberships_and_read_only, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_list_users_resolves_groups_in_one_bulk_query -->
- [x] SCIM lifecycle truth and truthful pagination (FAR-3228/FAR-3549):
      deactivation (`active=false` through PUT/PATCH) and SCIM deletion
      (`DELETE`) are distinct. `active=false` sets `deactivated_at` only: the
      resource stays VISIBLE - GET 200 with `active=false`, LIST includes it,
      `active eq false` matches and `active eq true` excludes it, and
      userName/externalId lookups still find it; `active=true` reactivates a
      deactivated membership (GET 200 active true). `DELETE` sets BOTH
      `deactivated_at` and `scim_deleted_at`: GET is 404 `noTarget`, LIST and
      filters exclude it, a SCIM-deleted user is absent for PUT/PATCH by id, and
      a repeat DELETE is an idempotent 204 with no second mutation; POST with
      the same `externalId`/`userName` revives the membership and clears both
      markers. The rendered `active` is the global `accounts.active` flag AND a
      live membership (never deactivated, never SCIM-deleted), so an operator
      ban keeps `active=false` and is never lifted; break-glass rows stay 404
      for every lifecycle operation; group member resolution requires a live
      membership (a deactivated membership is rejected); LIST applies
      SCIM-delete, service-principal and break-glass exclusions before paging
      so `itemsPerPage` is the returned count and `totalResults` is exact (a
      deactivated-but-visible user is not excluded; Groups LIST obeys the same
      paging)
      <!-- behaviour: scim-provisioning-13 | tests: backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_then_get_is_404_no_target_and_list_excludes, backend/tests/unit/scim/test_scim_lifecycle.py::test_repeat_delete_is_an_idempotent_204_without_a_second_mutation, backend/tests/unit/scim/test_scim_lifecycle.py::test_active_false_keeps_the_user_visible_and_inactive, backend/tests/unit/scim/test_scim_lifecycle.py::test_active_true_revives_a_deactivated_membership, backend/tests/unit/scim/test_scim_lifecycle.py::test_scim_deleted_user_is_absent_for_put_and_patch_by_id, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_clears_both_lifecycle_markers, backend/tests/unit/scim/test_scim_lifecycle.py::test_revive_never_lifts_the_operator_ban, backend/tests/unit/scim/test_scim_lifecycle.py::test_break_glass_stays_404_for_every_lifecycle_operation, backend/tests/unit/scim/test_scim_lifecycle.py::test_list_users_pagination_totals_and_exclusions_are_truthful, backend/tests/unit/scim/test_scim_lifecycle.py::test_groups_list_pagination_uses_returned_count_and_excludes_deleted, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_put_active_false_echoes_false_and_get_is_200_inactive, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_patch_active_false_echoes_false_and_get_is_200_inactive, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_recreate_with_external_id_clears_both_markers, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_revive_never_lifts_an_operator_ban, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_list_users_paging_totals_partial_last_page_and_exclusions, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_delete_then_get_404_list_excludes_filter_never_resurrects_and_repeat_delete_is_idempotent, backend/tests/unit/scim/test_scim_filter.py::test_list_users_filter_does_not_resurrect_a_tombstoned_user -->
- [x] SCIM group member resolution is strict and org-scoped (FAR-3230): group
      create, replace and PATCH add share one resolver that accepts only a valid
      UUID for a live human account with a live membership in the caller's
      organisation - never a service principal or break-glass account; every
      requested ref is validated before any mutation so a mixed valid/invalid
      request adds none and answers 400 `invalidValue` naming only the
      client-supplied value, duplicates collapse in first-seen order, and the
      membership role is always the CRUD default `viewer`
      <!-- behaviour: scim-provisioning-14 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_create_group_with_unknown_member_rejects_every_member, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_group_with_unknown_member_rejects_without_mutating, backend/tests/unit/scim/test_scim_provisioning.py::test_duplicate_refs_collapse_to_one_member, backend/tests/unit/scim/test_scim_provisioning.py::test_add_member_foreign_org_user_is_rejected, backend/tests/unit/scim/test_scim_provisioning.py::test_add_member_mixed_foreign_and_same_org_adds_none, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_members_foreign_org_user_is_rejected, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_members_mixed_foreign_and_same_org_adds_none, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_create_replace_and_patch_add_reject_every_invalid_member_kind, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_mutations_validate_every_member_before_writing, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_valid_members_persist_viewer_and_echo_only_persisted -->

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
- **Unimplemented RFC 7643 User attributes stay unsupported** - the
  registry-declared attributes outside the persisted subset (`nickName`,
  `profileUrl`, `title`, `userType`, `preferredLanguage`, `locale`,
  `timezone`, `phoneNumbers`, `name.honorificPrefix`,
  `name.honorificSuffix`, `emails.display`, `meta.version`) are marked
  `implemented: False` with a truthful note and omitted from discovery, and
  RFC 7643 attributes the registry does not declare at all (`ims`, `photos`,
  `addresses`, `entitlements`, `roles`, `x509Certificates`, `password`) are
  neither advertised nor accepted; supporting them needs membership columns
  and a migration.

## QA History

- 2026-12-22: **FAR-3549 SCIM active=false vs DELETE distinction** - separated
  deactivation (`deactivated_at`) from SCIM deletion (`scim_deleted_at`,
  migration 0390) so `active=false` stays a visible inactive resource while
  DELETE hides (404/list-excluded); effective `active` is the global account
  flag AND a live membership; POST revives a SCIM-deleted membership clearing
  both markers. Updated behaviour 05 and 13 and their proving tests.
- 2026-12-22: **Improve Architecture product-map walk** - closed the SCIM
  feature-graph gap for the RFC 7643 surface shipped after the 2026-12-15 walk
  (`FAR-3220` schema registry, `FAR-3221` discovery, `FAR-3227` persisted User
  attributes/groups/enterprise extension, `FAR-3228` lifecycle truth and
  pagination, `FAR-3230` strict group member resolution). Added five checked
  behaviours (`scim-provisioning-10` .. `-14`) bound to the schema-registry,
  discovery, user-attribute, lifecycle and group-resolution unit/integration
  tests, cited the new `api/scim/` modules, schema registry and migration 0387,
  recorded the unimplemented-attribute gap, and corrected the stale status
  sentence that still said `partial`.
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

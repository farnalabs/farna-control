---
id: feat-scim
prd: 9.4
adr: [ADR 047 (live-role re-read)]
code:
  - backend/src/farna/api/routes/scim.py
  - backend/src/farna/api/routes/admin_scim_sync.py
  - backend/src/farna/db/migrations/versions/0410_scim_rejected_writes.py
  - backend/src/farna/api/scim/
  - backend/src/farna/auth/scim_auth.py
  - backend/src/farna/db/crud/scim.py
  - backend/src/farna/core/scim_managed.py
  - backend/src/farna/db/migrations/versions/0417_scim_managed_marker.py
  - backend/src/farna/db/migrations/versions/0387_scim_user_attributes.py
  - backend/src/farna/db/migrations/versions/0391_scim_deleted_at.py
  - backend/src/farna/scim/schema.py
  - backend/src/farna/core/feature_flags.py
  - backend/src/farna/core/directory_check/
  - backend/src/farna/api/routes/admin_directory_check.py
  - backend/src/farna/db/models/directory_check.py
  - backend/src/farna/db/crud/directory_check.py
  - backend/src/farna/core/fernet_rotation.py
  - backend/src/farna/core/saq_worker.py
  - backend/src/farna/db/crud/org_deletion.py
unit-tests:
  - backend/tests/unit/scim/test_scim_provisioning.py
  - backend/tests/unit/scim/test_scim_rejected_writes.py
  - backend/tests/unit/scim/test_scim_provisioning_programming_error.py
  - backend/tests/unit/scim/test_scim_discovery.py
  - backend/tests/unit/scim/test_scim_filter.py
  - backend/tests/unit/scim/test_scim_patch_engine.py
  - backend/tests/unit/scim/test_scim_validation.py
  - backend/tests/unit/scim/test_scim_media_and_errors.py
  - backend/tests/unit/scim/test_scim_schema_registry.py
  - backend/tests/unit/scim/test_scim_user_attributes.py
  - backend/tests/unit/scim/test_scim_lifecycle.py
  - backend/tests/unit/scim/test_scim_managed_lock.py
  - backend/tests/unit/db/test_migration_0417_scim_managed_marker.py
  - backend/tests/unit/scim/test_scim_mutation_audit.py
  - backend/tests/unit/scim/test_scim_break_glass.py
  - backend/tests/unit/scim/test_scim_active_real_session.py
  - backend/tests/unit/api/test_scim_route_branch.py
  - backend/tests/unit/auth/test_scim_auth.py
  - backend/tests/unit/db/crud/test_scim.py
  - backend/tests/architecture/test_scim_schema_single_source.py
  - backend/tests/unit/api/test_rate_limiter_scim.py
  - backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py
  - backend/tests/integration/scim/test_scim_postgres_conformance.py
  - backend/tests/integration/scim/test_scim_lifecycle_postgres.py
  - backend/tests/integration/scim/test_scim_user_attributes_postgres.py
  - backend/tests/unit/core/directory_check/test_providers.py
  - backend/tests/unit/core/directory_check/test_compare.py
  - backend/tests/unit/core/directory_check/test_runner.py
  - backend/tests/unit/core/directory_check/test_routes.py
  - backend/tests/unit/core/test_fernet_rotation.py
  - backend/tests/integration/test_directory_check_postgres.py
bdd:
  - backend/tests/bdd/features/scim/scim_provisioning.feature
depends-on:
  - feat-sso
  - feat-teams-org-entity
status: partial
---

# SCIM 2.0 Provisioning

**Status: disabled by default, planned for Beta.** The built surface is kept and
tested, but it is not offered: `FARNA_CONTROL_SCIM_ENABLED` defaults off, so the
`/scim/v2/*` router is not mounted, the routes do not exist and the paths are
absent from `/openapi.json`. Every shipped reverse-proxy front door carries a
dedicated SCIM route (nginx `location ^~ /scim/` plus an exact `location = /scim`
proxy, Caddy `@scim` matching both the bare path and the subtree) that proxies
to the backend instead of the SPA, so bare `/scim` and `/scim/` answer SCIM JSON
(no redirect or HTML) and the front door is ready for the switch-on
and an IdP SCIM request to those front doors is never answered 200 HTML; the
backend router itself stays off until
`FARNA_CONTROL_SCIM_ENABLED=true`; the native single-port installer's SPA
fallback also excludes the `/scim` path space, so an unmatched `/scim` path is
a 404 rather than `index.html` whether SCIM is enabled or disabled.
`docs/scim/conformance-matrix.yaml` (with its readable companion
`docs/scim/conformance-matrix.md`) is the source of truth for what this build
implements, partially implements or deliberately does not support against
RFC 7643 and RFC 7644, and the tests that prove each row. The `status: partial`
frontmatter is DERIVED from the behaviour bindings (the unchecked pending live
IdP conformance run below), not a claim that the feature is available.

API-only SCIM 2.0 provisioning surface (`/scim/v2/*`) that, when enabled, lets an
Enterprise identity provider (Okta, Microsoft Entra ID, ...) push users and groups
into Farna Control so team membership syncs automatically from the IdP. SCIM is a
machine-to-machine protocol driven by the IdP (`scim`, `tier: team`); its only
UI manages OAuth 2.0 client credentials clients, which are an alternative to the
static token (see `docs/scim/oauth-client-credentials.md`; not yet verified
against Okta or Entra). Only a system administrator can create or rotate a
client, and it stops working when that person is removed from the organisation or
loses either admin role. The static credential is a
shared-secret bearer token (`FARNA_CONTROL_SCIM_TOKEN`) seeded at boot rather
than a user JWT, checked against a minimum strength at boot; an admin
runtime-config override (validated against the same strength bar, encrypted and
persisted in the deployment-wide `system_config` store) rotates it hot without a
restart across processes/replicas within a bounded 5-second in-process refresh
window (single-flight, one store read per window per process, only for a
bearer-bearing `/scim/v2...` request) and survives a restart; the persisted
override participates in Fernet key rotation and reads fall back to
`FERNET_KEY_OLD` during the rotation window, and a store read failure fails
closed with `503` only after the SCIM lockout/request ceiling are enforced, and
clearing the override reverts to the boot-time token. The target org
must be named explicitly by `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID`, and an enabled
request without it fails closed (there is no first-created-org fallback). Every
mutation runs under org RLS and is audited fail-closed by a machine-attributed
`scim`-channel event (ADR 047). The built surface implements the RFC 7643 User,
Group and enterprise User extension schemas from one immutable registry, serves
`/Schemas` and `/ResourceTypes` discovery, persists the supported User
attributes on the org membership, and keeps lifecycle and group member
resolution strictly org-scoped and truthful.

## Behaviors

- [x] Auth + gating: a missing bearer token is 401 `Missing SCIM token`, an
      invalid token (including a non-ASCII token) is 401 `Invalid SCIM token`, an
      unconfigured instance (`FARNA_CONTROL_SCIM_TOKEN` unset) is 501 `SCIM is
      not configured`, a malformed `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` is 500, an
      enabled instance with no `FARNA_CONTROL_SCIM_DEFAULT_ORG_ID` at all is 500
      with the explicit configuration message (there is no first-org fallback),
      and the whole surface is gated behind the `scim` plan feature - a plan
      without it gets 402 rendered as the SCIM error envelope, never a Problem
      JSON body (`backend/src/farna/auth/scim_auth.py`; `test_scim_auth.py`,
      `test_scim_media_and_errors.py`, `scim_provisioning.feature`)
      <!-- behaviour: scim-provisioning-01 | tests: backend/tests/unit/auth/test_scim_auth.py::test_valid_token_with_default_org_id, backend/tests/unit/auth/test_scim_auth.py::test_missing_default_org_id_fails_closed, backend/tests/unit/auth/test_scim_auth.py::test_missing_credentials_returns_401, backend/tests/unit/auth/test_scim_auth.py::test_missing_scim_token_returns_501, backend/tests/unit/auth/test_scim_auth.py::test_wrong_token_returns_401, backend/tests/unit/auth/test_scim_auth.py::test_non_ascii_token_returns_401_without_raising, backend/tests/unit/auth/test_scim_auth.py::test_invalid_uuid_in_default_org_id_returns_500, backend/tests/unit/auth/test_scim_auth.py::test_feature_disabled_returns_problem, backend/tests/unit/scim/test_scim_media_and_errors.py::test_missing_token_is_a_scim_error_with_challenge, backend/tests/unit/scim/test_scim_media_and_errors.py::test_plan_gate_is_a_scim_error_not_a_problem_body, backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] `GET /scim/v2/ServiceProviderConfig` advertises the supported
      capabilities truthfully: `patch` supported, `bulk` / `sort` / `etag` /
      `changePassword` not, `filter` supported with `maxResults: 100`, a Bearer
      authentication scheme, documentation URI and `meta.location` (relative when
      `FARNA_CONTROL_PUBLIC_URL` is unset, absolute when configured)
      <!-- behaviour: scim-provisioning-02 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_service_provider_config_returns_patch_supported, backend/tests/unit/scim/test_scim_provisioning.py::test_capability_document_declares_unsupported_features, backend/tests/unit/scim/test_scim_discovery.py::test_advertises_documentation_uri_and_meta, backend/tests/unit/scim/test_scim_discovery.py::test_uses_a_relative_location_when_public_url_is_unset, backend/tests/unit/scim/test_scim_discovery.py::test_uses_a_configured_public_url_for_absolute_locations, backend/tests/unit/scim/test_scim_discovery.py::test_service_provider_config_resource_types_then_schemas -->
- [x] `GET /scim/v2/Users` returns a SCIM `ListResponse`
      (`totalResults` / `itemsPerPage` / `startIndex` / `Resources`), paginated
      by `startIndex` (normalized to >= 1) and `count` (clamped 0-100, default
      20; zero/negative returns an empty page), with an optional SCIM `filter`;
      `GET /scim/v2/Groups` mirrors it for teams. Exclusion of
      SCIM-deleted memberships, service principals and break-glass accounts is
      applied in the same SQL predicate as the count, page and filter BEFORE
      paging, so `totalResults` is the exact count, `itemsPerPage` is the
      number actually returned and the list reports effective `active` (the
      global `accounts.active` flag AND a live membership, never the global ban
      alone); a deactivated (`active=false`) membership stays listed. Sorting
      parameters and conditional headers are advertised unsupported and are
      rejected (`400 invalidValue` / `412`, never silently ignored)
      <!-- behaviour: scim-provisioning-03 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_list_users_returns_scim_list_response, backend/tests/unit/scim/test_scim_provisioning.py::test_reports_membership_scoped_active, backend/tests/unit/scim/test_scim_provisioning.py::test_count_above_max_is_clamped_to_max_results, backend/tests/unit/scim/test_scim_provisioning.py::test_non_positive_count_returns_no_resources_and_the_total, backend/tests/unit/scim/test_scim_provisioning.py::test_start_index_zero_is_treated_as_one, backend/tests/unit/scim/test_scim_provisioning.py::test_groups_count_above_max_is_clamped_to_max_results, backend/tests/unit/scim/test_scim_provisioning.py::test_groups_count_zero_is_accepted, backend/tests/unit/scim/test_scim_provisioning.py::test_second_page_returns_empty, backend/tests/unit/scim/test_scim_provisioning.py::test_groups_filter_no_match, backend/tests/unit/scim/test_scim_discovery.py::test_sorting_parameters_on_groups_are_scim_errors, backend/tests/unit/scim/test_scim_discovery.py::test_conditional_header_on_a_list_is_also_refused, backend/tests/unit/scim/test_scim_lifecycle.py::test_list_users_pagination_totals_and_exclusions_are_truthful, backend/tests/unit/scim/test_scim_lifecycle.py::test_groups_list_pagination_uses_returned_count_and_excludes_deleted, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_list_users_paging_totals_partial_last_page_and_exclusions, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_groups_list_paging_excludes_deleted_and_reports_returned_count -->
- [x] `POST /scim/v2/Users` JIT-provisions a Farna Control user: a brand-new
      account is created with `auth_provider="scim"`, a NULL `password_hash` (a
      password login on a SCIM account is 401 by design) and an org membership
      at the default `runner` role; an existing account without a membership is
      attached, and a SCIM-deleted membership is REVIVED (both
      `deactivated_at` and `scim_deleted_at` cleared, membership reactivated —
      the global `accounts.active` flag is untouched) so
      an IdP delete-then-recreate is reversible rather than a permanent 409; a
      duplicate visible membership (live OR deactivated `active=false`) or a
      collision with a break-glass/service account is 409 with the same generic
      message; `active=false` on create deactivates the membership and echoes
      `active: false` without writing `accounts.active`
      (`backend/src/farna/db/crud/scim.py`; `test_scim_provisioning.py`,
      `test_scim_postgres_conformance.py`)
      <!-- behaviour: scim-provisioning-04 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_returns_201, backend/tests/unit/scim/test_scim_provisioning.py::test_create_with_active_false_echoes_active_false, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_uses_the_formatted_name, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_without_a_name_uses_the_user_name, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_external_id_of_undisclosable_account_is_conflict, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_external_id_on_a_tombstoned_membership_revives_it, backend/tests/unit/scim/test_scim_provisioning.py::test_duplicate_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_create_over_a_non_live_membership_proceeds, backend/tests/unit/scim/test_scim_provisioning.py::test_rejects_external_id_longer_than_the_column_bound, backend/tests/unit/scim/test_scim_break_glass.py::test_create_email_collision_returns_a_generic_conflict, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_user_create_is_idempotent_on_external_id, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_create_active_false_leaves_accounts_active_true, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_create_with_break_glass_email_is_a_generic_conflict, backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] `GET` / `PUT` / `PATCH` / `DELETE /scim/v2/Users/{user_id}` lifecycle
      (FAR-3228/FAR-3549): deactivation (`active=false` through PUT/PATCH) and
      SCIM deletion (`DELETE`) are distinct. `active=false` revokes membership
      access (`deactivated_at`) only: the resource stays VISIBLE - GET 200 with
      `active=false`, LIST includes it, `active eq false` matches and
      `active eq true` excludes it, and userName/externalId lookups still find
      it; `active=true` reactivates a deactivated membership. `DELETE` stamps
      BOTH `deactivated_at` and `scim_deleted_at` and returns 204: GET is 404
      `noTarget`, LIST and filters exclude it, PUT/PATCH by id are 404, and a
      repeat DELETE on the still-deactivated membership is an idempotent 204
      with no second mutation (a membership is SCIM-deleted only while BOTH
      markers are set, so an external non-SCIM reactivation that clears
      `deactivated_at` makes the resource visible again and a later DELETE
      re-runs the guarded deactivation instead of short-circuiting (the
      SCIM-managed lock below refuses that reactivation by hand, SSO and
      invitation while SCIM operates for the organisation); a SCIM
      `active=false` on such a row clears the stale delete marker so it stays
      readable as `active=false`); POST with the
      same `externalId`/`userName` revives the membership clearing both
      markers (a deactivated visible user stays an existing resource and POST
      answers 200 unchanged). The rendered `active` is the global
      `accounts.active` flag AND a live membership, never the global flag
      alone, so an operator ban keeps `active=false` and is never lifted; a
      break-glass account is 404 to reads and every lifecycle operation and is
      never mutated (`test_scim_lifecycle.py`,
      `test_scim_active_real_session.py`, `test_scim_break_glass.py`,
      `scim_provisioning.feature`)
      <!-- behaviour: scim-provisioning-05 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_deactivated_membership_get_is_200_with_active_false, backend/tests/unit/scim/test_scim_provisioning.py::test_scim_deleted_membership_get_is_404_no_target, backend/tests/unit/scim/test_scim_provisioning.py::test_live_get_reports_membership_scoped_active, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_active_true_revives_via_membership_update, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_active_true_revives_tombstoned_membership, backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_then_get_is_404_no_target_and_list_excludes, backend/tests/unit/scim/test_scim_lifecycle.py::test_repeat_delete_is_an_idempotent_204_without_a_second_mutation, backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_of_deactivated_user_stamps_scim_deleted_and_hides_it, backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_after_external_reactivation_re_runs_the_guarded_delete, backend/tests/unit/scim/test_scim_lifecycle.py::test_deactivation_after_external_reactivation_keeps_the_user_visible, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_on_externally_reactivated_deleted_user_returns_visible_resource, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_banned_user_after_delete_keeps_the_operator_ban, backend/tests/unit/scim/test_scim_lifecycle.py::test_migration_0391_backfill_hides_only_pre_existing_tombstones, backend/tests/unit/scim/test_scim_lifecycle.py::test_delete_of_unknown_id_is_404, backend/tests/unit/scim/test_scim_lifecycle.py::test_active_false_keeps_the_user_visible_and_inactive, backend/tests/unit/scim/test_scim_lifecycle.py::test_active_false_external_id_lookup_still_finds_the_visible_user, backend/tests/unit/scim/test_scim_lifecycle.py::test_scim_deleted_user_is_absent_for_put_and_patch_by_id, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_clears_both_lifecycle_markers, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_user_name_without_external_id_clears_both_markers, backend/tests/unit/scim/test_scim_lifecycle.py::test_recreate_with_external_id_on_deactivated_visible_user_does_not_change_state, backend/tests/unit/scim/test_scim_lifecycle.py::test_group_add_rejects_a_deactivated_member, backend/tests/unit/scim/test_scim_lifecycle.py::test_active_true_revives_a_deactivated_membership, backend/tests/unit/scim/test_scim_lifecycle.py::test_revive_never_lifts_the_operator_ban, backend/tests/unit/scim/test_scim_lifecycle.py::test_break_glass_stays_404_for_every_lifecycle_operation, backend/tests/unit/scim/test_scim_active_real_session.py::test_put_active_true_revives_a_tombstoned_membership, backend/tests/unit/scim/test_scim_active_real_session.py::test_patch_active_true_revives_a_tombstoned_membership, backend/tests/unit/scim/test_scim_active_real_session.py::test_deactivation_echo_reports_inactive_and_following_get_is_200_inactive, backend/tests/unit/scim/test_scim_active_real_session.py::test_revive_does_not_lift_an_operator_ban, backend/tests/unit/scim/test_scim_active_real_session.py::test_break_glass_user_is_still_404, backend/tests/unit/scim/test_scim_break_glass.py::test_get_returns_404_like_an_unknown_id, backend/tests/unit/scim/test_scim_break_glass.py::test_put_returns_404_and_never_updates, backend/tests/unit/scim/test_scim_break_glass.py::test_put_deactivate_returns_404_and_never_deactivates, backend/tests/unit/scim/test_scim_break_glass.py::test_patch_deactivate_returns_404_and_never_deactivates, backend/tests/unit/scim/test_scim_break_glass.py::test_delete_returns_404_and_never_deletes, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_delete_then_get_404_list_excludes_filter_never_resurrects_and_repeat_delete_is_idempotent, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_put_active_false_echoes_false_and_get_is_200_inactive, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_patch_active_false_echoes_false_and_get_is_200_inactive, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_scim_deleted_user_is_404_for_put_and_patch, backend/tests/integration/scim/test_scim_lifecycle_postgres.py::test_recreate_with_external_id_clears_both_markers, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_revive_does_not_lift_an_operator_ban, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_full_cycle_leaves_accounts_active_unchanged, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_operator_ban_survives_a_full_cycle, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_full_sweep_leaves_break_glass_row_unchanged, backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] Deprovisioning fails closed around the last-admin invariant: SCIM
      authenticates with a shared token and has no per-user identity, so the
      SECURITY DEFINER caller is resolved to the org's first active
      non-break-glass admin; when none exists the deactivation is 409 `No active
      admin exists ...`, a last-admin lockout is 409 carrying the guard's reason,
      and an unverifiable guard is 503 (never a silent success that locks the org
      out) (`assert_not_last_admin`, `_resolve_scim_admin_caller`)
      <!-- behaviour: scim-provisioning-06 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_delete_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_deactivate_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_deactivate_without_an_active_admin_returns_409, backend/tests/unit/scim/test_scim_provisioning.py::test_last_admin_lockout_returns_409_with_guard_reason, backend/tests/unit/scim/test_scim_provisioning.py::test_unverifiable_last_admin_guard_returns_503, backend/tests/unit/api/test_scim_route_branch.py::test_resolve_scim_admin_caller_returns_id_and_none -->
- [x] `POST /scim/v2/Groups` maps an IdP group to a Farna Control team (duplicate
      `displayName` is 409) and syncs its initial members; `PUT` replaces the
      group's displayName/externalId/members; `PATCH` adds, removes or replaces
      members and renames the group; `GET` reads a group (404 for unknown);
      `DELETE` removes the team (404 for unknown). Group member refs are
      STRICTLY resolved against the caller's org before any mutation: a non-UUID,
      unknown, out-of-org, deactivated or SCIM-deleted, service-principal or
      break-glass ref is
      400 `invalidValue` (generic detail naming only the supplied value), a
      mixed valid/invalid request adds none, duplicates collapse preserving
      first-seen order, the assigned role is the deterministic `viewer`, and a
      group update can never attach a cross-tenant user
      (`backend/src/farna/api/routes/scim.py::_resolve_group_member_ids`,
      `test_scim_provisioning.py::TestGroupMemberResolution`,
      `test_scim_postgres_conformance.py`, `test_scim_break_glass.py`)
      <!-- behaviour: scim-provisioning-07 | tests: backend/tests/unit/scim/test_scim_provisioning.py::test_valid_live_human_member_resolves, backend/tests/unit/scim/test_scim_provisioning.py::test_duplicate_refs_collapse_to_one_member, backend/tests/unit/scim/test_scim_provisioning.py::test_non_uuid_is_rejected_without_a_lookup, backend/tests/unit/scim/test_scim_provisioning.py::test_missing_or_tombstoned_membership_is_rejected, backend/tests/unit/scim/test_scim_provisioning.py::test_service_principal_is_rejected_generically, backend/tests/unit/scim/test_scim_provisioning.py::test_break_glass_account_is_rejected_generically, backend/tests/unit/scim/test_scim_provisioning.py::test_mixed_valid_and_invalid_refs_are_rejected_as_a_whole, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_group_remove_member_accepts_both_value_shapes, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_group_replace_members, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_group_clear_members, backend/tests/unit/scim/test_scim_break_glass.py::test_patch_group_add_member_rejects_a_break_glass_target, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_create_replace_and_patch_add_reject_every_invalid_member_kind, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_mutations_validate_every_member_before_writing, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_valid_members_persist_viewer_and_echo_only_persisted, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_creation_persists_a_valid_member, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_external_id_persists_is_idempotent_filtered_and_patchable, backend/tests/bdd/features/scim/scim_provisioning.feature -->
- [x] Every user/group mutation is audited fail-closed with a MACHINE
      attribution: `scim_user_created` / `scim_user_updated` /
      `scim_user_deleted` and `scim_group_created` / `scim_group_updated` /
      `scim_group_deleted` are appended as actor-less (`actor_user_id=NULL`)
      principal_kind=`machine` events carrying the `scim` channel and the
      resource id (never a fabricated human admin). The append runs atomically
      inside the mutation's own transaction, so a forced append failure rolls
      the mutation back rather than committing membership without its audit
      event; an idempotent create/revive that changes no state writes no
      success event, and break-glass refusals are recorded as error events.
      Every audit event carries the request's `request_id` (the same value as
      `X-Request-ID`), and every authenticated SCIM error response not already
      covered writes one `scim_request_rejected` machine event for an unknown
      path (`/Bulk`), wrong method, malformed body, targetless refusal or a
      rate-limiter `429` (the refusal middleware wraps the SCIM limiter; a
      failed route-level append still triggers the fallback exactly once)
      <!-- behaviour: scim-provisioning-08 | tests: backend/tests/unit/scim/test_scim_mutation_audit.py::test_create_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_patch_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_delete_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_create_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_put_user, backend/tests/unit/scim/test_scim_mutation_audit.py::test_replace_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_patch_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_delete_group, backend/tests/unit/scim/test_scim_mutation_audit.py::test_forced_append_failure_aborts_the_transaction, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_create_writes_one_machine_principal_event, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_forced_audit_append_failure_rolls_back_the_mutation, backend/tests/unit/scim/test_scim_break_glass.py::test_put_refusal_records_a_machine_error_event, backend/tests/unit/core/test_audit_coverage_machine.py::test_carries_the_request_correlation_id, backend/tests/unit/core/test_audit_coverage_machine.py::test_refusal_outcome_and_extra_payload_are_recorded, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unknown_bulk_path_writes_a_machine_refusal_event, backend/tests/unit/scim/test_scim_media_and_errors.py::test_wrong_method_writes_a_machine_refusal_event, backend/tests/unit/scim/test_scim_media_and_errors.py::test_create_without_username_uses_the_route_audit_once, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unauthenticated_scim_error_is_not_audited, backend/tests/unit/scim/test_scim_media_and_errors.py::test_route_append_failure_falls_back_to_one_refusal_event, backend/tests/unit/scim/test_scim_media_and_errors.py::test_authenticated_429_through_refusal_audit_and_limiter_records_one_event, backend/tests/unit/api/middleware/test_scim_rate_limiter_app.py::test_real_app_orders_refusal_audit_outside_the_scim_limiter -->
- [x] Database failures on the routes map to honest SCIM status codes instead of
      a generic 500 or a false 200 empty collection: `ProgrammingError` (missing
      migration) → 501, `IntegrityError` → 409, other `SQLAlchemyError` → 503,
      and a session-contract violation (`InvalidRequestError` /
      `MissingGreenlet`) is classified to 500 rather than a retry-inviting 503.
      The `GET` list helpers no longer swallow `ProgrammingError`; the list
      routes propagate it to the route taxonomy (501 missing migration, 503
      other database failure) rather than returning an empty 200 collection
      <!-- behaviour: scim-provisioning-09 | tests: backend/tests/unit/scim/test_scim_provisioning_programming_error.py::test_error_returns_expected_status, backend/tests/unit/scim/test_scim_provisioning_programming_error.py::test_list_users_returns_500, backend/tests/unit/scim/test_scim_provisioning_programming_error.py::test_get_user_returns_500, backend/tests/unit/auth/test_scim_auth.py::test_programming_error_returns_501, backend/tests/unit/scim/test_scim_media_and_errors.py::test_database_failure_is_503_scim, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unexpected_error_is_500_scim, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_list_users_programming_error_maps_to_501, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_list_users_sqlalchemy_error_maps_to_503 -->
- [x] One immutable schema registry (`farna/scim/schema.py`) is the single source
      of every SCIM URN, attribute and RFC 7643 flag: User, Group and enterprise
      User extension schemas are published with their mutability/returned/
      uniqueness flags, common attributes are omitted except `externalId`,
      every resource payload renders only registry attributes (removing a
      registry attribute removes it from the payload), every declared attribute
      this install does not implement is marked `implemented: False` with a
      truthful note and never emitted, and `ServiceProviderConfig` and error
      bodies read their URNs from the same registry. Discovery follows RFC 7643
      §6-§7 from that registry: `GET /scim/v2/Schemas` returns a SCIM
      `ListResponse` of the schema documents (User, Group and the EnterpriseUser
      extension), each schema document is an RFC 7643 schema resource publishing
      the implemented attributes and omitting unimplemented ones,
      `GET /scim/v2/Schemas/{schema_id}` resolves case-insensitively by URN and
      404 `noTarget` otherwise, `GET /scim/v2/ResourceTypes` lists User and
      Group ResourceTypes with relative endpoints, schemas and `meta`, and
      `GET /scim/v2/ResourceTypes/{resource_type_id}` resolves case-insensitively
      and 404 `noTarget` otherwise (`test_scim_schema_single_source.py`,
      `test_scim_discovery.py`, `test_scim_schema_registry.py`)
      <!-- behaviour: scim-provisioning-10 | tests: backend/tests/architecture/test_scim_schema_single_source.py::test_the_registry_module_exists, backend/tests/architecture/test_scim_schema_single_source.py::test_only_the_registry_module_declares_a_scim_urn, backend/tests/unit/scim/test_scim_schema_registry.py::test_unimplemented_attributes_carry_a_truthful_note, backend/tests/unit/scim/test_scim_schema_registry.py::test_user_payload_uses_only_registry_attributes, backend/tests/unit/scim/test_scim_schema_registry.py::test_removing_a_registry_attribute_removes_it_from_the_payload, backend/tests/unit/scim/test_scim_schema_registry.py::test_group_payload_keeps_the_wire_shape, backend/tests/unit/scim/test_scim_schema_registry.py::test_service_provider_config_uses_the_registry_urn, backend/tests/unit/scim/test_scim_schema_registry.py::test_registry_lists_every_schema, backend/tests/unit/scim/test_scim_discovery.py::test_returns_scim_list_response_with_all_registry_schemas, backend/tests/unit/scim/test_scim_discovery.py::test_each_schema_document_is_an_rfc_7643_schema_resource, backend/tests/unit/scim/test_scim_discovery.py::test_publishes_registry_attributes_and_omits_unimplemented_ones, backend/tests/unit/scim/test_scim_discovery.py::test_get_schema_by_urn, backend/tests/unit/scim/test_scim_discovery.py::test_get_schema_is_case_insensitive, backend/tests/unit/scim/test_scim_discovery.py::test_unknown_schema_is_404_no_target_in_the_scim_envelope, backend/tests/unit/scim/test_scim_discovery.py::test_list_returns_user_and_group_with_endpoints_schemas_and_meta, backend/tests/unit/scim/test_scim_discovery.py::test_get_resource_type_by_id, backend/tests/unit/scim/test_scim_discovery.py::test_unknown_resource_type_is_404_no_target_in_the_scim_envelope -->
- [x] The RFC 7644 filter parser evaluates the supported User and Group
      attributes: `eq`, `ne`, `co`, `sw`, `ew` and `pr` combined with `and`,
      `or`, `not` and parentheses, case-insensitive keywords/operators, boolean
      values quoted or bare, and escaped-string handling. Malformed or
      unsupported grammar, an unknown attribute, an over-long or too-deep
      filter is 400 `invalidFilter`; allowed attributes are a fixed per-resource
      allowlist and values bind as data (never SQL interpolation); explicitly
      unassigned `displayName`, `emails.value` and `active` do not match their
      former fallback values. `emails.value` matches every stored SCIM email
      value (case-insensitively), falls back to the account email only when no
      list is stored, and matches nothing when unassigned
      (`test_scim_filter.py`, `test_scim_email_filter_real_session.py`,
      `test_scim_provisioning.py`, `test_scim_user_attributes_postgres.py`)
      <!-- behaviour: scim-provisioning-11 | tests: backend/tests/unit/scim/test_scim_filter.py::test_user_filter_parses, backend/tests/unit/scim/test_scim_filter.py::test_group_filter_parses, backend/tests/unit/scim/test_scim_filter.py::test_keywords_and_operators_are_case_insensitive, backend/tests/unit/scim/test_scim_filter.py::test_boolean_value_may_be_quoted, backend/tests/unit/scim/test_scim_filter.py::test_malformed_filter_raises, backend/tests/unit/scim/test_scim_filter.py::test_unknown_attribute_names_the_attribute, backend/tests/unit/scim/test_scim_filter.py::test_unsupported_operator_names_the_operator, backend/tests/unit/scim/test_scim_filter.py::test_group_allowlist_rejects_a_user_attribute, backend/tests/unit/scim/test_scim_filter.py::test_user_allowlist_rejects_a_group_attribute, backend/tests/unit/scim/test_scim_filter.py::test_over_long_filter_is_rejected, backend/tests/unit/scim/test_scim_filter.py::test_too_deep_filter_is_rejected, backend/tests/unit/scim/test_scim_filter.py::test_equality_binds_the_payload_and_never_interpolates_it, backend/tests/unit/scim/test_scim_filter.py::test_co_escapes_like_metacharacters, backend/tests/unit/scim/test_scim_filter.py::test_user_filter_matches, backend/tests/unit/scim/test_scim_filter.py::test_emails_value_filter_matches_stored_entries, backend/tests/unit/scim/test_scim_filter.py::test_unassigned_emails_excludes_every_operator, backend/tests/unit/scim/test_scim_filter.py::test_postgresql_dialect_uses_jsonb_array_elements_and_sqlite_uses_json_each, backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_matches_stored_secondary_and_primary, backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_presence_and_negation, backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_respects_stored_list_fallback_and_unassigned, backend/tests/unit/scim/test_scim_provisioning.py::test_bad_user_filter_is_invalid_filter, backend/tests/unit/scim/test_scim_provisioning.py::test_bad_group_filter_is_invalid_filter, backend/tests/unit/scim/test_scim_provisioning.py::test_over_long_filter_is_invalid_filter, backend/tests/unit/scim/test_scim_media_and_errors.py::test_400_on_a_filter_request_is_invalid_filter, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_emails_filter_matches_every_stored_email_value, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_unassigned_emails_match_no_emails_value_filter -->
- [x] PATCH path grammar and application: `add`, `replace` and `remove`
      operation names are case-insensitive; paths resolve top-level
      attributes, sub-attributes, value filters and a schema URN prefix;
      no-path replace/add expands a whole value object; unknown, unwritable or
      malformed paths are 400 `invalidPath`, an unsupported operation is 400
      `invalidSyntax`, invalid values are 400 `invalidValue`, and readOnly
      paths (such as manager.displayName) are 400 mutability. Recorded Okta
      and Microsoft Entra request payloads apply and render through the real
      HTTP route (`test_scim_patch_engine.py`, `test_scim_provisioning.py`)
      <!-- behaviour: scim-provisioning-12 | tests: backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_resolves_top_level_and_sub_attribute, backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_resolves_value_filter, backend/tests/unit/scim/test_scim_patch_engine.py::test_path_grammar_accepts_the_resource_schema_urn_prefix, backend/tests/unit/scim/test_scim_patch_engine.py::test_parse_rejects_unknown_unwritable_or_malformed_paths, backend/tests/unit/scim/test_scim_patch_engine.py::test_operation_names_are_case_insensitive, backend/tests/unit/scim/test_scim_patch_engine.py::test_unsupported_operation_name_is_invalid_syntax, backend/tests/unit/scim/test_scim_patch_engine.py::test_invalid_values_are_rejected, backend/tests/unit/scim/test_scim_patch_engine.py::test_http_recorded_okta_name_patch_applies_and_renders, backend/tests/unit/scim/test_scim_patch_engine.py::test_http_recorded_entra_capitalised_replace_deactivates, backend/tests/unit/scim/test_scim_patch_engine.py::test_http_unknown_path_is_400_invalid_path, backend/tests/unit/scim/test_scim_patch_engine.py::test_http_invalid_value_is_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_user_read_only_path_returns_400_mutability, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_user_invalid_ops, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_group_invalid_ops, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_round_trips_attributes_and_extension_paths, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_valid_members_persist_viewer_and_echo_only_persisted -->
- [x] Schema validation against the shared registry: request `schemas` is
      required and case-insensitively matched to the resource schema (a
      declared extension is accepted; the other resource's schema or an unknown
      URN is 400 `invalidValue`); PATCH requires the PatchOp URN; required
      attributes must be present and non-blank; readOnly attributes are ignored
      on create/replace and rejected as 400 mutability on PATCH paths; unknown
      or unimplemented attributes are ignored; string values and combined name
      parts are bounded to the column limits (over-bound is 400 `invalidValue`)
      (`test_scim_validation.py`, `test_scim_provisioning.py`)
      <!-- behaviour: scim-provisioning-13 | tests: backend/tests/unit/scim/test_scim_validation.py::test_resource_schemas_accept_the_core_schema_case_insensitively, backend/tests/unit/scim/test_scim_validation.py::test_resource_schemas_accept_an_extension_declared_for_the_resource, backend/tests/unit/scim/test_scim_validation.py::test_resource_schemas_reject_an_empty_list, backend/tests/unit/scim/test_scim_validation.py::test_resource_schemas_reject_the_other_resource_schema, backend/tests/unit/scim/test_scim_validation.py::test_resource_schemas_reject_an_unknown_urn, backend/tests/unit/scim/test_scim_validation.py::test_patch_schemas_accept_the_patch_op_urn, backend/tests/unit/scim/test_scim_validation.py::test_patch_schemas_reject_a_resource_schema, backend/tests/unit/scim/test_scim_validation.py::test_required_attributes_accept_a_present_value, backend/tests/unit/scim/test_scim_validation.py::test_required_attributes_reject_a_missing_or_blank_value, backend/tests/unit/scim/test_scim_validation.py::test_resource_request_accepts_a_valid_payload, backend/tests/unit/scim/test_scim_validation.py::test_resource_request_ignores_read_only_attributes_on_create_or_replace, backend/tests/unit/scim/test_scim_validation.py::test_resource_request_rejects_overlong_string_attributes, backend/tests/unit/scim/test_scim_validation.py::test_resource_request_rejects_combined_name_parts_over_the_display_name_bound, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_missing_username_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_missing_schemas_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_group_schema_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_unknown_schema_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_allows_enterprise_extension_schema, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_read_only_attribute_is_ignored, backend/tests/unit/scim/test_scim_provisioning.py::test_create_group_missing_displayname_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_user_missing_username_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_user_group_schema_returns_400_invalid_value, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_user_read_only_path_returns_400_mutability, backend/tests/unit/scim/test_scim_media_and_errors.py::test_create_user_validation_error_is_400_invalid_value -->
- [x] `externalId` persists per organisation on the resource's org membership
      (Users) or team (Groups), is echoed when present and omitted when NULL,
      is writable through POST/PUT/PATCH, is filterable, and is unique within
      an organisation (partial unique indexes). It is the create-idempotency
      key: a repeat POST carrying a visible resource's externalId (live, or
      deactivated active=false) returns that resource with 200 and no state
      change; a new externalId creates a
      distinct resource with 201; a SCIM-deleted membership carrying the same
      externalId is revived in place (201), never duplicated; a deactivated
      (`active=false`) visible membership stays an existing resource (200
      unchanged); the same externalId in a different organisation does not
      collide
      (`test_scim_postgres_conformance.py`, `test_scim_provisioning.py`)
      <!-- behaviour: scim-provisioning-14 | tests: backend/tests/integration/scim/test_scim_postgres_conformance.py::test_user_external_id_is_persisted_echoed_filtered_and_patchable, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_user_create_is_idempotent_on_external_id, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_recreate_with_external_id_and_new_user_name_revives_membership, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_external_id_persists_is_idempotent_filtered_and_patchable, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_same_external_id_in_a_different_org_does_not_collide, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_partial_unique_indexes_enforce_per_org_external_id, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_external_id_persists_and_echoes_it, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_existing_external_id_returns_existing_resource, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_new_external_id_creates_a_distinct_resource, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_with_external_id_on_a_tombstoned_membership_revives_it, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_persists_and_echoes_external_id, backend/tests/unit/scim/test_scim_provisioning.py::test_replace_without_external_id_clears_it, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_external_id_persists_and_echoes_it, backend/tests/unit/scim/test_scim_provisioning.py::test_external_id_filter_is_accepted, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_external_id_only_updates_meta_timestamp -->
- [x] User attributes, EnterpriseUser extension, read-only groups and `meta`:
      stored SCIM attributes (displayName, name parts, emails, enterprise
      department/division/organization/employeeNumber and manager with value,
      its echoed `$ref` URI and a resolved displayName, the latter omitted when
      the manager explicitly removed its own displayName) are persisted on the
      membership and echoed
      with documented precedence and fallbacks (displayName/name/emails derive
      from the account when unset; manager.displayName resolves only when the
      manager has a display name of its own, not merely the userName fallback);
      `groups` is computed read-only in bulk from
      team memberships; `meta` carries resourceType, created, lastModified and
      location (never `meta.version`, because ETag is not supported); values
      are bounded to column limits (test_scim_user_attributes.py,
      test_scim_schema_registry.py, test_scim_user_attributes_postgres.py)
      <!-- behaviour: scim-provisioning-15 | tests: backend/tests/unit/scim/test_scim_schema_registry.py::test_user_schema_declares_the_core_attribute_flags, backend/tests/unit/scim/test_scim_schema_registry.py::test_enterprise_extension_declares_the_supported_subset, backend/tests/unit/scim/test_scim_schema_registry.py::test_external_id_is_implemented_on_both_resources, backend/tests/unit/scim/test_scim_schema_registry.py::test_group_schema_urn_and_resource_type, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_echoes_all_persisted_attributes_and_extension, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_manager_echoes_ref_and_omits_unresolved_display_name, backend/tests/unit/scim/test_scim_user_attributes.py::test_get_user_manager_ref_is_echoed_without_display_name_when_not_a_member, backend/tests/unit/scim/test_scim_user_attributes.py::test_projection_accepts_the_manager_ref_sub_attribute, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_emails_fall_back_to_primary_work_address, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_emails_replace_add_remove_and_value_filter, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_sets_display_name_and_all_name_parts, backend/tests/unit/scim/test_scim_user_attributes.py::test_patch_enterprise_scalar_attributes_and_remove, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_create_persists_and_echoes_every_user_attribute, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_meta_block_is_accurate_and_carries_no_version, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_advances_last_modified_and_matches_follow_up_get, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_replace_replaces_and_clears_absent_attributes, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_groups_are_computed_from_team_memberships_and_read_only, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_list_users_resolves_groups_in_one_bulk_query, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_manager_display_name_omitted_when_manager_is_not_an_org_member, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_case_varied_attribute_names_round_trip_on_create_and_replace, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_omits_manager_display_name_derived_from_user_name, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_keeps_manager_display_name_with_its_own_name, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_extension_root_manager_ref_excludes_user_name_fallback_display_name, backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_add_patch_advances_meta_last_modified, backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_remove_patch_advances_meta_last_modified, backend/tests/unit/scim/test_scim_lifecycle.py::test_group_member_replace_patch_advances_meta_last_modified -->
- [x] Media types and the SCIM error envelope: success and error responses use
      `application/scim+json`, request bodies may be `application/scim+json` or
      `application/json`, and every failure is the
      `urn:ietf:params:scim:api:messages:2.0:Error` envelope with a STRING
      `status` and `scimType` where applicable - covering auth (with Bearer
      challenge), plan gate, validation (400 `invalidValue`), 404 `noTarget`,
      uniqueness (409), unsupported PATCH op (400 `invalidSyntax`), bad patch
      path (`invalidPath`), invalid filter (`invalidFilter`), 429 with
      `Retry-After`, unknown SCIM paths (404) and wrong methods (405), and
      unexpected errors (500) (`test_scim_media_and_errors.py`)
      <!-- behaviour: scim-provisioning-16 | tests: backend/tests/unit/scim/test_scim_media_and_errors.py::test_status_is_a_string_and_the_schema_is_the_error_urn, backend/tests/unit/scim/test_scim_media_and_errors.py::test_scim_type_is_omitted_when_none, backend/tests/unit/scim/test_scim_media_and_errors.py::test_response_carries_the_media_type, backend/tests/unit/scim/test_scim_media_and_errors.py::test_discovery_200, backend/tests/unit/scim/test_scim_media_and_errors.py::test_list_200, backend/tests/unit/scim/test_scim_media_and_errors.py::test_create_201, backend/tests/unit/scim/test_scim_media_and_errors.py::test_delete_204, backend/tests/unit/scim/test_scim_media_and_errors.py::test_group_create_201, backend/tests/unit/scim/test_scim_media_and_errors.py::test_accepts_scim_json_body, backend/tests/unit/scim/test_scim_media_and_errors.py::test_accepts_application_json_body, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unknown_user_is_404_no_target, backend/tests/unit/scim/test_scim_media_and_errors.py::test_duplicate_user_is_409_uniqueness, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unsupported_patch_operation_is_400_invalid_syntax, backend/tests/unit/scim/test_scim_media_and_errors.py::test_problem_exception_carries_the_status_scim_type, backend/tests/unit/scim/test_scim_media_and_errors.py::test_explicit_scim_type_is_carried, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unknown_scim_path_is_a_scim_404, backend/tests/unit/scim/test_scim_media_and_errors.py::test_wrong_method_is_a_scim_405_with_allow, backend/tests/unit/scim/test_scim_media_and_errors.py::test_missing_token_is_a_scim_error_with_challenge, backend/tests/unit/scim/test_scim_media_and_errors.py::test_invalid_token_is_a_scim_error_with_challenge, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unconfigured_token_is_a_scim_error, backend/tests/unit/scim/test_scim_media_and_errors.py::test_plan_gate_is_a_scim_error_not_a_problem_body, backend/tests/unit/scim/test_scim_media_and_errors.py::test_a_429_carries_retry_after_and_the_scim_envelope, backend/tests/unit/scim/test_scim_media_and_errors.py::test_create_user_validation_error_is_400_invalid_value -->
- [x] Token strength, durable hot-reloadable rotation, failed-auth lockout and
      the `/scim` rate limit: the enabled surface refuses a weak token at boot
      and accepts a strong one (the disabled surface does not check a dormant
      token); the token is hot-reloadable and durable through the admin
      runtime-config surface (validated against the same strength bar,
      encrypted and persisted in the deployment-wide `system_config` store, so
      every process adopts the rotation within a bounded 5-second in-process
      refresh window without a restart and it survives a restart; the refresh
      is TTL-cached and single-flight, attempted only for bearer-bearing
      `/scim/v2...` API requests, the persisted override is re-encrypted by
      Fernet key rotation and readable via `FERNET_KEY_OLD` during the rotation
      window, and a store read failure fails closed with a SCIM `503` only
      after the lockout and request ceiling are enforced; clearing removes the
      persisted override and reverts to the
      boot-time token); failed auth is tracked per IP and token identity, a
      locked identity is refused before the route runs with escalating backoff,
      a successful request clears its failure state, the request ceiling is
      keyed by token digest (falling back to client IP without a bearer) and a
      bypass token skips the SCIM bucket; exhaustion returns a SCIM 429 with
      `Retry-After` (`test_scim_auth.py`, `test_rate_limiter_scim.py`,
      `test_scim_token_persistence.py`)
      <!-- behaviour: scim-provisioning-17 | tests: backend/tests/unit/auth/test_scim_auth.py::test_weak_tokens_are_identified, backend/tests/unit/auth/test_scim_auth.py::test_strong_token_passes, backend/tests/unit/auth/test_scim_auth.py::test_enabled_surface_refuses_a_weak_token, backend/tests/unit/auth/test_scim_auth.py::test_enabled_surface_accepts_a_strong_token, backend/tests/unit/auth/test_scim_auth.py::test_disabled_surface_does_not_check_the_dormant_token, backend/tests/unit/auth/test_scim_auth.py::test_missing_token_is_left_to_the_not_configured_path, backend/tests/unit/api/test_rate_limiter_scim.py::test_ceiling_exhaustion_returns_scim_429_with_retry_after, backend/tests/unit/api/test_rate_limiter_scim.py::test_request_bucket_is_keyed_by_token_when_present, backend/tests/unit/api/test_rate_limiter_scim.py::test_request_bucket_falls_back_to_ip_without_a_bearer, backend/tests/unit/api/test_rate_limiter_scim.py::test_valid_token_is_not_throttled_by_another_tokens_bucket, backend/tests/unit/api/test_rate_limiter_scim.py::test_bypass_token_skips_the_scim_bucket, backend/tests/unit/api/test_rate_limiter_scim.py::test_token_fingerprint_is_never_the_raw_credential, backend/tests/unit/api/test_rate_limiter_scim.py::test_locked_identity_is_refused_before_the_route_runs, backend/tests/unit/api/test_rate_limiter_scim.py::test_401_records_failure_for_ip_and_token_identity, backend/tests/unit/api/test_rate_limiter_scim.py::test_successful_request_clears_failure_state_for_ip_and_token, backend/tests/unit/api/test_rate_limiter_scim.py::test_request_without_a_bearer_tracks_the_ip_only, backend/tests/unit/api/test_rate_limiter_scim.py::test_global_ceiling_refuses_an_identity_it_has_not_seen, backend/tests/unit/api/test_rate_limiter_scim.py::test_valid_token_bypasses_the_failed_auth_lockout, backend/tests/unit/api/test_rate_limiter_scim.py::test_valid_token_still_consumes_the_request_ceiling, backend/tests/unit/api/test_rate_limiter_scim.py::test_backoff_escalates_through_the_whole_middleware, backend/tests/unit/api/test_rate_limiter_scim.py::test_global_ceiling_bounds_rotating_tokens_through_the_middleware, backend/tests/unit/api/test_rate_limiter_scim.py::test_registry_failure_fails_open_without_a_500, backend/tests/unit/core/runtime_config/test_key_bridge.py::test_scim_token_override_rotates_the_bearer_without_a_restart, backend/tests/unit/core/runtime_config/test_key_bridge.py::test_scim_token_empty_override_disables_the_boot_token, backend/tests/unit/api/test_rate_limiter_scim.py::test_rotated_scim_token_is_recognised_without_a_restart, backend/tests/unit/api/test_admin_runtime_config.py::test_put_strong_scim_token_override_returns_200, backend/tests/unit/api/test_admin_runtime_config.py::test_put_weak_scim_token_override_returns_400, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_rotation_persists_encrypted_and_survives_restart_and_a_second_store, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_hydrated_override_drives_scim_auth_after_restart, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_durable_refresh_uses_the_persisted_rotation_in_a_fresh_process, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_decrypt_falls_back_to_fernet_key_old_during_rotation_window, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_durable_override_survives_fernet_key_rotation, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_is_ttl_cached_and_adopts_a_rotation_after_the_window, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_unauthenticated_scim_requests_never_trigger_the_override_store, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_locked_out_scim_traffic_does_not_open_a_session_per_request, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_fails_closed_503_for_a_bearer_scim_api_request, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_leaves_missing_bearer_401_and_bare_scim_404, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_still_enforces_the_failed_auth_lockout, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_refresh_failure_still_enforces_the_request_ceiling, backend/tests/unit/core/runtime_config/test_scim_token_persistence.py::test_corrupt_persisted_override_fails_closed, backend/tests/unit/api/test_admin_runtime_config.py::test_put_strong_scim_token_persists_encrypted_durable_row, backend/tests/unit/api/test_admin_runtime_config.py::test_put_clear_scim_token_clears_the_durable_override -->
- [x] Front-door routing parity and the feature switch: every shipped nginx and
      Caddy front door routes the bare `/scim` path and the `/scim/` subtree to
      the backend with a dedicated rate-limit zone/body cap instead of the SPA
      (the parity gate covers every real front door), and the backend router and
      its OpenAPI paths are absent by default and present only when
      `FARNA_CONTROL_SCIM_ENABLED` is enabled (the canonical env alias is
      honoured). An unknown `/scim` path is a SCIM 404 when the feature is on
      and a 404 Problem Details response when off, including on the native
      single-port installer whose SPA fallback excludes the `/scim` path space
      (`test_spa_serving.py`, `test_spa_static_files_405.py`)
      <!-- behaviour: scim-provisioning-18 | tests: backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_current_tree_passes, backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_registry_covers_every_real_front_door, backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_nginx_template_is_valid, backend/tests/unit/scripts/test_check_scim_frontdoor_parity.py::test_caddy_template_is_valid, backend/tests/architecture/test_scim_feature_switch.py::test_scim_router_and_paths_are_absent_by_default, backend/tests/architecture/test_scim_feature_switch.py::test_scim_router_and_paths_are_present_when_enabled, backend/tests/architecture/test_scim_feature_switch.py::test_scim_switch_reads_its_canonical_alias, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unknown_scim_path_is_a_scim_404, backend/tests/unit/scim/test_scim_media_and_errors.py::test_unknown_scim_path_is_problem_details_when_feature_off, backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_is_a_json_404_not_the_spa_shell, backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_when_scim_disabled_is_the_problem_404, backend/tests/unit/api/test_spa_static_files_405.py::test_scim_paths_are_not_served_the_spa_shell -->
- [ ] Live Okta and Microsoft Entra conformance runs are incomplete (FAR-3239);
      partial recordings are committed under `docs/scim/evidence/` and replayed
      in CI, but no acceptance criterion has passed, which is a prerequisite
      before the feature is offered (unshipped deferral; see Known Gaps).
      <!-- behaviour: scim-provisioning-19 | tests: none -->
- [x] `emails.value` filters match every stored SCIM email value
      (case-insensitively, `eq`/`ne`/`co`/`sw`/`ew`/`pr`), fall back to the
      account `userName` email only when no email list is stored, and match
      nothing when emails is explicitly unassigned; the SQL expands the JSON
      list per dialect (PostgreSQL `jsonb_array_elements`, SQLite `json_each`)
      preserving FAR-3551 unassigned semantics.
      <!-- behaviour: scim-provisioning-20 | tests: backend/tests/unit/scim/test_scim_filter.py::test_emails_value_filter_matches_stored_entries, backend/tests/unit/scim/test_scim_filter.py::test_unassigned_emails_excludes_every_operator, backend/tests/unit/scim/test_scim_filter.py::test_postgresql_dialect_uses_jsonb_array_elements_and_sqlite_uses_json_each, backend/tests/unit/scim/test_scim_email_filter_real_session.py::test_emails_value_filter_matches_stored_secondary_and_primary, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_emails_filter_matches_every_stored_email_value -->
- [x] The Enterprise User manager echoes `value` and `$ref` (the URI of the
      manager User resource) whenever a manager value is stored, with
      `displayName` resolved only for an organisation member with a display name
      of its own (not merely the userName fallback); the
      registry and discovery mark `manager.$ref` implemented, and a non-member
      manager still carries `$ref` without `displayName`.
      <!-- behaviour: scim-provisioning-21 | tests: backend/tests/unit/scim/test_scim_user_attributes.py::test_user_to_scim_manager_echoes_ref_and_omits_unresolved_display_name, backend/tests/unit/scim/test_scim_user_attributes.py::test_get_user_manager_ref_is_echoed_without_display_name_when_not_a_member, backend/tests/unit/scim/test_scim_schema_registry.py::test_enterprise_manager_matches_rfc_7643_mutability_and_types, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_manager_display_name_omitted_when_manager_is_not_an_org_member, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_omits_manager_display_name_derived_from_user_name, backend/tests/unit/scim/test_scim_user_attributes.py::test_user_projection_keeps_manager_display_name_with_its_own_name, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_patch_extension_root_manager_ref_excludes_user_name_fallback_display_name -->
- [x] Mixed-case write attribute keys are accepted on User and Group create,
      replace and PATCH (including nested name/emails/members entry keys,
      extension objects and extension attribute keys) and persisted and rendered
      with canonical attribute-name case while attribute values keep their case.
      <!-- behaviour: scim-provisioning-22 | tests: backend/tests/unit/scim/test_scim_validation.py::test_canonicalize_resource_payload_canonicalises_user_and_extension_keys, backend/tests/unit/scim/test_scim_validation.py::test_canonicalize_resource_payload_canonicalises_group_member_keys, backend/tests/unit/scim/test_scim_provisioning.py::test_create_user_mixed_case_payload_persists_canonical_attributes, backend/tests/unit/scim/test_scim_provisioning.py::test_patch_user_mixed_case_envelope_and_value_objects_persist_canonical_attributes, backend/tests/unit/scim/test_scim_provisioning.py::test_create_group_mixed_case_payload_persists_canonical_values, backend/tests/integration/scim/test_scim_user_attributes_postgres.py::test_case_varied_attribute_names_round_trip_on_create_and_replace, backend/tests/integration/scim/test_scim_postgres_conformance.py::test_group_mixed_case_write_payloads_round_trip_canonical -->
- [x] The native single-port SPA fallback excludes the `/scim` path space
      (first segment equal to `scim`, not lookalikes such as `/scimfoo`), so an
      unmatched `/scim` path is a 404 rather than `index.html` whether SCIM is
      enabled or disabled, while `/` and ordinary SPA deep links still serve
      the shell.
      <!-- behaviour: scim-provisioning-23 | tests: backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_is_a_json_404_not_the_spa_shell, backend/tests/unit/api/test_spa_serving.py::test_unmatched_scim_path_when_scim_disabled_is_the_problem_404, backend/tests/unit/api/test_spa_static_files_405.py::test_scim_paths_are_not_served_the_spa_shell, backend/tests/unit/api/test_spa_static_files_405.py::test_root_deep_links_and_scim_lookalikes_still_serve_index, backend/tests/unit/api/test_spa_static_files_405.py::test_spa_deep_link_still_serves_index_html_for_get -->

### Rejected-write visibility (FAR-3656)

- [x] A rejected authenticated User or Group write is recorded after the request rolls back, coalesced per target and method, notified to admins again once no earlier notification is left undismissed, and cleared only by an admin acknowledging the revision they saw
      <!-- behaviour: scim-provisioning-24 | tests: backend/tests/unit/scim/test_scim_rejected_writes.py::test_a_rejected_group_patch_is_recorded_after_its_transaction_rolls_back, backend/tests/unit/scim/test_scim_rejected_writes.py::test_retries_coalesce_and_notify_once, backend/tests/unit/scim/test_scim_rejected_writes.py::test_a_dismissed_notification_does_not_silence_later_failures, backend/tests/unit/scim/test_scim_rejected_writes.py::test_a_failed_first_notification_is_sent_with_the_next_failure, backend/tests/unit/scim/test_scim_rejected_writes.py::test_a_server_error_on_one_resource_keeps_its_id, backend/tests/unit/scim/test_scim_rejected_writes.py::test_a_later_successful_request_does_not_clear_the_warning, backend/tests/unit/scim/test_scim_rejected_writes.py::test_admin_acknowledgement_clears_only_what_was_seen, backend/tests/unit/scim/test_scim_rejected_writes.py::test_non_admins_can_neither_list_nor_acknowledge -->
- [x] Throttled requests through the SCIM rate limiter raise one organisation-wide warning, not one per user or group, and a create whose body names nothing is never merged with a different one
      <!-- behaviour: scim-provisioning-25 | tests: backend/tests/unit/scim/test_scim_rejected_writes.py::test_requests_throttled_by_the_real_rate_limiter_raise_one_organisation_warning, backend/tests/unit/scim/test_scim_rejected_writes.py::test_different_unidentified_creates_are_never_merged, backend/tests/unit/scim/test_scim_rejected_writes.py::test_the_recorder_wraps_the_scim_rate_limiter -->

### SCIM-managed records

- [x] SCIM marks an organisation membership or team when SCIM writes it, and while SCIM operates for the organisation (enabled, the configured target organisation, a plan that includes `scim`, and either a static token configured or a live non-revoked OAuth client whose minter is currently authorised) a SCIM-managed membership cannot be deactivated across any organisation the caller administers, reactivated, password-reset in any SCIM-enforced organisation, or adopted into another organisation by hand (a changed `is_active`, deactivate, reactivate, re-invite, reset-password, cross-organisation adoption, and the system-admin member remove and restore routes are `409` with a `scim_managed:` detail), SSO sign-in and invitation acceptance cannot reactivate a deactivated SCIM-managed membership and invitation acceptance cannot set a local password on a SCIM-managed account, a SCIM-managed team cannot be renamed, deleted or have members added or removed by hand (`409` with a `scim_managed:` detail) nor receive SSO group-mapped members, a non-exempt member of a SCIM-managed team cannot be deactivated by hand through either user deactivation route (PUT in the caller's organisation; POST across every organisation the caller administers) or removed from the organisation by hand (`409` team-membership detail; removal locks current-organisation team rows before the advisory lock and removes only memberships in that pre-locked set, re-checking each team marker under the existing lock and leaving concurrently added memberships in other teams untouched), while system-admin and break-glass accounts are exempt from those team-membership guards and service-account decommission preserves SCIM-managed team memberships (POST user deactivation and system-admin org-member removal preserve exempt accounts' SCIM-managed team memberships while removing their other team memberships; a permitted PUT user deactivation with is_active=false only tombstones the org membership and leaves all team memberships unchanged), and team mutations plus existing-membership admin user-route and SCIM membership writes take their row locks before checking or writing, in membership-rows-then-team-rows-then-advisory-lock order; SCIM and admin user deactivation paths lock every target membership in ascending organisation-id order inside the bootstrap read, pre-lock current-organisation team rows, then acquire last-admin advisory keys for every active target-membership organisation in ascending organisation-id order before the guard and definer, and SSO group mappings take team row locks in ascending team-id order; the organisation role, a team's description and its members' team roles stay editable; the lock lifts when SCIM is not operating (disabled, neither a static token nor a live authorised OAuth client, another target organisation or a plan without `scim`) while the stored marker is kept, and system-admin and break-glass accounts are never locked; reads report `scim_managed` only while the lock applies and the admin user list also reports `scim_managed_anywhere` for accounts managed in the enforced target organisation, and the admin UI marks SCIM-managed users, teams and system-admin org members and disables those hand-edit controls
      <!-- behaviour: scim-provisioning-30 | tests: backend/tests/unit/scim/test_scim_managed_lock.py::test_a_managed_user_cannot_be_deactivated_by_hand, backend/tests/unit/scim/test_scim_managed_lock.py::test_a_managed_user_the_provider_deactivated_cannot_be_reactivated_by_hand, backend/tests/unit/scim/test_scim_managed_lock.py::test_the_org_role_of_a_managed_user_stays_editable, backend/tests/unit/scim/test_scim_managed_lock.py::test_the_user_list_flags_managed_users, backend/tests/unit/scim/test_scim_managed_lock.py::test_the_lock_lifts_when_scim_is_not_operating, backend/tests/unit/scim/test_scim_managed_lock.py::test_a_system_admin_is_never_locked, backend/tests/unit/scim/test_scim_managed_lock.py::test_the_system_admin_member_routes_refuse_a_managed_member, backend/tests/unit/scim/test_scim_managed_lock.py::test_the_system_admin_member_list_and_role_change_flag_a_managed_member, backend/tests/unit/scim/test_scim_managed_lock.py::test_a_managed_team_cannot_be_changed_by_hand, backend/tests/unit/scim/test_scim_managed_lock.py::test_a_managed_team_description_stays_editable, backend/tests/unit/scim/test_scim_managed_lock.py::test_a_managed_team_description_stays_editable_via_the_admin_route, backend/tests/unit/scim/test_scim_managed_lock.py::test_team_reads_flag_managed_teams, backend/tests/unit/scim/test_scim_managed_lock.py::test_an_unmanaged_team_is_editable, backend/tests/unit/scim/test_scim_managed_lock.py::test_sso_sign_in_does_not_reactivate_a_deactivated_managed_user, backend/tests/unit/scim/test_scim_managed_lock.py::test_an_invitation_does_not_reactivate_a_deactivated_managed_user, backend/tests/unit/scim/test_scim_managed_lock.py::test_sso_group_mappings_do_not_add_members_to_a_managed_team, backend/tests/unit/scim/test_scim_managed_lock.py::test_enforcement_requires_the_scim_target_organisation, backend/tests/unit/scim/test_scim_managed_lock.py::test_scim_created_users_and_groups_are_marked, frontend/src/__tests__/AdminUsersView.spec.ts::marks SCIM-managed users and disables deactivate and reactivate, frontend/src/__tests__/AdminUsersView.spec.ts::leaves an unmanaged user unmarked with deactivate enabled, frontend/src/__tests__/SettingsTeamsView.spec.ts::marks a SCIM-managed team and disables rename delete and member changes, frontend/src/__tests__/SettingsTeamsView.spec.ts::leaves an unmanaged team unmarked with its controls enabled, frontend/src/__tests__/AdminSystemOrgsView.spec.ts::marks SCIM-managed members and disables remove and restore, backend/tests/unit/scim/test_scim_managed_lock.py::test_system_admin_deactivation_preserves_managed_team_memberships, backend/tests/unit/scim/test_scim_managed_lock.py::test_system_admin_member_removal_preserves_managed_team_memberships, backend/tests/unit/scim/test_scim_managed_lock.py::test_privileged_accounts_are_exempt_from_team_membership_guard -->
### Directory membership checks (FAR-3735, slice 1: report only)

- [x] An admin connects one read-only directory credential per organisation for Okta (an API service app using OAuth `private_key_jwt`: the Okta host name, client id, optional key id and an unencrypted RSA private key PEM) or Microsoft Entra (tenant UUID, client id, client secret and an optional `mail_nickname` match attribute). The credential is write-only through the API (never returned in any response), stored encrypted with Fernet in `directory_connections.credential_ciphertext` (not the pipeline-reachable `secrets` table), left out of the organisation data export and re-encrypted by Fernet key rotation; changing the provider, address or client id requires entering the credential again, and changing the provider deletes the group links (`admin_directory_check.py`, `models/directory_check.py`, `fernet_rotation.py`, `org_deletion.py`)
      <!-- behaviour: scim-provisioning-26 | tests: backend/tests/unit/core/directory_check/test_routes.py::test_the_credential_is_encrypted_and_never_returned, backend/tests/unit/core/directory_check/test_routes.py::test_the_stored_credential_is_kept_only_for_the_same_target, backend/tests/unit/core/directory_check/test_routes.py::test_changing_provider_drops_the_group_links, backend/tests/unit/core/test_fernet_rotation.py::test_re_encrypts_credential_ciphertext -->
- [x] Teams are linked to directory groups only by an explicit admin link (`team_id` to `group_id`); teams are never matched by name. Replacing the links replaces the whole set (at most 200 entries) and each group id must match `^[A-Za-z0-9-]{1,100}$`. An on-demand check compares every linked team with the members of its directory groups and records findings of seven types (`scim_missing_from_group`, `local_missing_from_group`, `group_member_not_in_team`, `group_member_without_account`, `disabled_in_directory`, `not_found_in_directory`, `unmatched_user`) in `directory_check_runs.findings_json`, at most 500 findings per run with a truncation flag. A SCIM-managed account (the org membership carries `scim_external_id`) is matched by that value against the directory user id (or against `mailNickname` for Entra `mail_nickname`), any other active human member is matched by email, shared emails are ambiguous and reported unmatched, break-glass accounts are excluded, and an Entra member returned with only `id` and `@odata.type` fails the read as `insufficient_permission`
      <!-- behaviour: scim-provisioning-27 | tests: backend/tests/unit/core/directory_check/test_routes.py::test_group_links_are_replaced_and_checked_against_real_teams, backend/tests/unit/core/directory_check/test_compare.py::test_matching_team_and_group_has_no_findings, backend/tests/unit/core/directory_check/test_compare.py::test_missing_from_group_distinguishes_scim_managed_members, backend/tests/unit/core/directory_check/test_compare.py::test_group_members_without_a_team_seat_or_an_account, backend/tests/unit/core/directory_check/test_compare.py::test_disabled_deleted_and_unmatched_users, backend/tests/unit/core/directory_check/test_compare.py::test_a_shared_email_cannot_be_matched, backend/tests/unit/core/directory_check/test_compare.py::test_mail_nickname_matching_ignores_case, backend/tests/unit/core/directory_check/test_compare.py::test_findings_are_bounded_and_marked_truncated, backend/tests/unit/core/directory_check/test_providers.py::test_entra_unreadable_or_malformed_member_fails -->
- [x] The check is report-only: it never changes a team, a membership or an account. Every read is complete or fails: all users (including deactivated ones) and the direct user members of every linked group, paginated over SSRF-pinned HTTPS with pagination links accepted only on the expected host. A failed read records a failed run with a fixed error code and no findings, so a failure can never look like in sync; a read past the deadline is a `timeout`. A run still running after 15 minutes is marked failed (`stale`) and runs are purged after 90 days
      <!-- behaviour: scim-provisioning-28 | tests: backend/tests/unit/core/directory_check/test_runner.py::test_a_successful_check_stores_findings_and_changes_nothing, backend/tests/unit/core/directory_check/test_runner.py::test_a_provider_failure_records_a_failed_run_with_no_findings, backend/tests/unit/core/directory_check/test_runner.py::test_a_read_past_the_deadline_is_a_timeout, backend/tests/unit/core/directory_check/test_runner.py::test_the_cleanup_job_fails_stale_runs_and_purges_old_ones, backend/tests/unit/core/directory_check/test_providers.py::test_okta_token_request_is_a_signed_client_assertion, backend/tests/unit/core/directory_check/test_providers.py::test_okta_reads_every_page_and_deprovisioned_users, backend/tests/unit/core/directory_check/test_providers.py::test_entra_follows_next_link_and_keeps_direct_user_members_only, backend/tests/unit/core/directory_check/test_providers.py::test_okta_off_host_next_link_is_not_followed -->
- [x] All seven admin routes under `/api/v1/admin/directory-check` (read, save and delete the connection; read and replace the group links; read the latest run; start a run) are gated on the `scim` plan feature and an admin permission (`directory_check.read` for reads, `directory_check.manage` for writes). Starting a check is 409 until a connection and at least one link exist, returns 202 when queued, refuses a second run while one is running, and marks the run failed (`enqueue_failed`) and returns 503 when it cannot be queued
      <!-- behaviour: scim-provisioning-29 | tests: backend/tests/unit/core/directory_check/test_routes.py::test_every_route_needs_an_admin_and_the_scim_entitlement, backend/tests/unit/core/directory_check/test_routes.py::test_starting_a_check_queues_it_and_refuses_a_second, backend/tests/unit/core/directory_check/test_routes.py::test_a_check_that_cannot_be_queued_is_marked_failed, backend/tests/unit/core/directory_check/test_runner.py::test_only_one_check_runs_at_a_time -->

## Known Gaps

- **Disabled by default and not offered (FAR-2956).** The surface exists only
  in code: the router is mounted solely when `FARNA_CONTROL_SCIM_ENABLED=true`.
  Every shipped front door (nginx, Caddy, the compose bundle, Helm) now routes
  both the bare `/scim` path and the `/scim/` subtree to the backend, so the
  front door is ready for the switch-on, but the
  backend surface is still not offered until the flag is set. Re-enabling it is
  planned for Beta, scoped to a self-hosted,
  single-organisation install, and needs real IdP conformance against Okta and
  Microsoft Entra before it is advertised again (those FAR-3239 runs are
  only partly recorded).
- **Conformance matrix.** `docs/scim/conformance-matrix.yaml` now records the
  four FAR-3554 supported-subset rows (filtering, extension/manager `$ref`,
  attributes and the native single-port SPA fallback) as implemented with no
  known gaps; the deliberate non-goals and unimplemented RFC 7643 attributes
  above remain the supported-subset boundary. The routing claim is pinned by
  the parity gate and router tests.
- **A per-tenant token model is a prerequisite for any shared deployment.** Auth
  is one shared secret, so anyone holding it can provision into the configured
  organisation; per-tenant tokens (hashed at rest, with create/rotate/revoke and
  last-used) are not built. The shared token is hot-reloadable and durable
  through the admin runtime-config surface (persisted encrypted in
  `system_config`, shared across processes and restarts); clearing an override
  reverts to the boot-time token.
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
- **Directory membership checks are slice 1 only: report only (FAR-3735).**
  Scheduled checks, alerts and opt-in automatic removal are later slices and
  are not built; a check runs only when an admin starts one
  (`POST /api/v1/admin/directory-check/runs` or the panel on `/admin/users`).
  A check never changes a team, a membership or an account.
- **The directory read is not verified against real Okta or Microsoft Entra
  tenants (FAR-3735).** The Okta path uses OAuth `private_key_jwt` and assumes
  DPoP is disabled and that the API service app holds an admin role; its
  `DEPROVISIONED` user filter has not been confirmed on a real tenant. The
  Entra path assumes the `User.Read.All` and `GroupMember.Read.All`
  application permissions. App-unassigned users are not detected. Matching
  choices: a non-SCIM account is matched by email, a SCIM-managed account by
  its external id (or `mailNickname` for Entra `mail_nickname`), and shared
  emails are reported unmatched.
- **An Entra member the app cannot read fails the whole directory check.** A
  group member returned with only `id` and `@odata.type` raises
  `insufficient_permission` and the run records no findings; it is never
  silently skipped.

## QA History
- 2026-12-29: **FAR-3661 review follow-up (durable refresh hardening)** - the durable SCIM token override in `system_config` is now re-encrypted by Fernet key rotation (`_rotate_system_config`, narrow `jsonb_set` write) and decrypts with `FERNET_KEY_OLD` during the rotation window, so a rotation cannot leave the override undecryptable while reporting success; the request-path refresh moved out of the refusal-audit middleware into `ScimTokenOverrideMiddleware` with a bounded 5-second TTL cache and single-flight in `durable.refresh_persisted_overrides`, attempted only for bearer-bearing `/scim/v2...` requests so missing-bearer, lockout and bare `/scim` traffic no longer opens a store transaction per request, and a store read failure fails closed with a SCIM `503` only after the SCIM failed-auth lockout and request ceiling are enforced. Bound to the new tests and updated baseline.
- 2026-12-29: **FAR-3661 acceptance-contract gaps** - discovery-unsupported sorting and conditional requests are now refused (`400 invalidValue` / `412`) rather than ignored; bare `/scim` is proxied by every nginx front door and answers the SCIM 404 envelope instead of a 308 HTML redirect (the parity gate now requires the full proxied bare block, not the old redirect); pagination adjusts `startIndex`/`count` per RFC 7644 (clamp 0-100, startIndex below 1 becomes 1); the SCIM token is hot-reloadable and durable (encrypted in `system_config`, shared across processes/restarts) through the validated runtime-config surface; audit events carry the request correlation id, an authenticated 429 is refusal-audited exactly once (the refusal middleware wraps the SCIM limiter), and a failed route append does not suppress the fallback event; the verified install contract names PostgreSQL 17.11. Bound to the updated tests and baseline.
- 2026-12-29: **FAR-3735 slice 1 report-only directory membership checks** -
  added `scim-provisioning-26` to `-29` for the admin connection routes (the
  credential is write-only, encrypted, re-encrypted on key rotation and left
  out of the organisation export; changing provider drops the group links),
  the explicit team-to-group links and comparison rules (seven finding types,
  capped at 500 with a truncation flag), the complete-or-fail read (a failed
  read records a fixed error code and no findings; stale after 15 minutes;
  runs purged after 90 days) and the admin/`scim`-entitlement gates. The
  check is report-only: no scheduled checks, alerts or automatic removal yet,
  and the read is not verified against real Okta or Microsoft Entra tenants.

- 2026-12-25: **KEYS-05 deprovisioning revocation**: IdP deprovisioning (SCIM `active=false` / `DELETE`) now revokes the account's live API keys in the same transaction with the `account_decommissioned` reason (`db/crud/api_key.py::revoke_keys_for_deprovisioned_identity`), covered by the key lifecycle integration proof and SCIM CRUD unit tests.

- 2026-12-24: **FAR-3554 close the remaining SCIM supported-subset gaps** -
  `emails.value` now filters every stored SCIM email (per-dialect PostgreSQL
  JSONB / SQLite JSON expansion, unassigned guard, primary fallback only when
  never stored); `manager.$ref` echoes the manager User URI whenever a manager
  value is stored (registry/discovery marked implemented, displayName still
  only for organisation members); create/replace/PATCH accept mixed-case attribute
  keys and persist/render canonical attribute-name case; and the native
  single-port SPA fallback excludes the `/scim` path space so unmatched SCIM
  paths are 404 not `index.html`. Ticked behaviours 20-23 with proving tests and
  removed the four conformance-matrix known gaps.
- 2026-12-22: **FAR-3549 SCIM active=false vs DELETE distinction** - separated
  deactivation (`deactivated_at`) from SCIM deletion (`scim_deleted_at`,
  migration 0391) so `active=false` stays a visible inactive resource while
  DELETE hides (404/list-excluded); effective `active` is the global account
  flag AND a live membership; POST revives a SCIM-deleted membership clearing
  both markers. Updated behaviour 05 and its proving tests.
  DELETE on a membership that an external non-SCIM reactivation made live
  again re-runs the guarded deactivation instead of short-circuiting as an
  idempotent no-op.
- 2026-12-22: **FAR-3241 merge reconciliation** - merged the FAR-3241 SCIM
  product-map rewrite with the Improve Architecture walk (#4625). Kept #4625's
  schema-registry single-source, discovery, user-attribute, lifecycle and
  group-member-resolution tracking (folded into the rewritten behaviours and
  test bindings: schema registry into behaviour 10, attributes into 15,
  lifecycle into 05 and member resolution into 07, so the behaviour ids quoted
  in the walk entry below are historical; the unimplemented-attribute gap is
  recorded above) and kept FAR-3241's corrections and derived `status: partial`
  from the unchecked known-gap behaviours; SCIM stays disabled by default and
  planned for Beta.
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
- 2026-12-21: **FAR-3241 product-map correction** - rewrote the SCIM behaviour
  entries and conformance coverage against the code and
  `docs/scim/conformance-matrix.yaml`, replacing stale claims (the old
  `deactivate_break_glass` global-active wording, the "list swallows
  ProgrammingError" exception, human-admin audit attribution, module-only test
  bindings) with the proven behaviour: membership-scoped tombstone/revive,
  machine-attributed atomic audit, honest list DB failures, strict group-member
  resolution, discovery/filter/PATCH/schema/externalId/attributes/media-type
  conformance, boot-only token strength, rate-limit/lockout and front-door
  routing parity. Added unchecked behaviours for the known gaps and pending
  FAR-3239 IdP runs, and set the derived frontmatter status to `partial`. Kept
  SCIM disabled by default and planned for Beta; no availability claim changed.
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
- 2026-10-08: **Improve Architecture product-map walk** - tracked the untracked
  SCIM 2.0 provisioning surface as its own `feat-scim` behavior tracker. The
  full API-only surface (`/scim/v2/ServiceProviderConfig`, Users and Groups
  CRUD, the shared-secret `FARNA_CONTROL_SCIM_TOKEN` auth, the `scim` plan gate,
  the last-admin-safe deprovisioning and the fail-closed mutation audits)
  shipped with executing BDD (`scim_provisioning.feature`) and unit coverage
  but had NO home in either product-map layer - it was invisible to the feature
  graph and to Assistant's `search_documentation` indexer. Corrected the stale
  `feat-sso` deferral that still claimed "SCIM deprovisioning [is] not
  implemented yet": SCIM user deprovisioning (`DELETE /scim/v2/Users/{id}` and
  `PATCH active=false`) is implemented as a record-preserving tombstone, so the
  deferral now names only the genuinely-unshipped SAML single logout.
  `_ORPHANED_BDD_FEATURES` stays empty.

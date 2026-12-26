---
id: feat-system-orgs
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/admin_orgs.py
  - backend/src/farna/core/system_audit_logger.py
  - backend/src/farna/db/crud/org_membership.py
  - backend/src/farna/db/crud/organisation.py
  - backend/src/farna/db/crud/team_membership.py
  - frontend/src/views/AdminSystemOrgsView.vue
  - frontend/src/components/admin/orgs/OrgMembersPanel.vue
unit-tests:
  - backend/tests/unit/api/test_admin_orgs.py
  - backend/tests/unit/api/test_admin_orgs_coverage_gaps.py
  - backend/tests/unit/api/test_admin_orgs_members.py
  - backend/tests/unit/core/test_system_audit_logger.py
  - backend/tests/integration/test_system_audit_org_deletion.py
  - frontend/src/__tests__/AdminSystemOrgsView.spec.ts
bdd:
  - backend/tests/bdd/features/system_admin/system_admin_orgs.feature
  - backend/tests/bdd/features/system_admin/system_admin_users.feature
depends-on:
  - feat-teams
status: covered
---

# System Orgs

System-level organization administration for cross-tenant org management. System
admins can create, list (server-paginated, with live member counts), rename and
delete organizations; create users within an org; list an org's memberships and
change a member's role, remove a member, or restore a removed membership; and
manage org-level licenses. The `/admin/system/orgs` console drives these
surfaces.

## Behaviors

- [x] POST `/api/v1/admin/orgs` creates a new org with slug uniqueness check and
      cost-component seeding; duplicate slug returns 409
      (`backend/tests/bdd/features/system_admin/system_admin_orgs.feature`)
      <!-- behaviour: system-orgs-01 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] GET `/api/v1/admin/orgs` lists orgs server-paginated (`page`/`page_size`,
      default 20 capped at 100, response `{items, total, page, page_size}`) so
      orgs beyond the first page are reachable, and hides the nil-UUID orphan
      org and the modulo-library registry org from both items and total; each
      listed org carries `member_count` counted from live (non-deactivated)
      memberships of the visible orgs in one grouped query; a regular admin
      receives 403 (`system_admin_orgs.feature`)
      <!-- behaviour: system-orgs-02 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature, backend/tests/unit/api/test_admin_orgs_members.py::test_list_orgs_paginates_beyond_the_first_hundred, backend/tests/unit/api/test_admin_orgs_members.py::test_list_orgs_reports_active_member_counts -->
- [x] POST `/api/v1/admin/orgs/{org_id}/users` creates a user within an org with
      cross-tenant account takeover protection (email already a member → 409,
      local account holding a password in another org → 409) and boundary
      role/password validation (invalid role or weak password → 422), a missing
      org → 404, and regular admin → 403 (`system_admin_users.feature`)
      <!-- behaviour: system-orgs-03 | tests: backend/tests/bdd/features/system_admin/system_admin_users.feature -->
- [x] DELETE `/api/v1/admin/orgs/{org_id}` deletes an organization; returns 404
      if not found and 403 for a regular admin
      (`backend/tests/bdd/features/system_admin/system_admin_orgs.feature`)
      <!-- behaviour: system-orgs-04 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] Hard-deleting an organization records a durable `org_deletion_completed`
      entry in the org-independent `system_audit_events` ledger before the org
      row is removed (FAR-1517) - the org-scoped `audit_events` chain cascades
      away with the org, so the ledger is the surviving evidence of who deleted
      it; the append is in the same transaction (a failed append aborts the
      delete) and the row is immutable via append-only triggers
      (`core/system_audit_logger.py`,
      `tests/integration/test_system_audit_org_deletion.py`)
      <!-- behaviour: system-orgs-05 | tests: backend/tests/integration/test_system_audit_org_deletion.py -->
- [x] Org-level license management: GET/PUT/DELETE on
      `/api/v1/admin/orgs/{org_id}/license` with validation via
      `parse_and_verify` (`admin_orgs.py`)
      <!-- behaviour: system-orgs-06 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] GET `/api/v1/admin/orgs/{org_id}/license` resolves the effective org
      license - the org's own `settings_json.license_key` when it verifies,
      otherwise the system license; `has_license=false` only when neither
      exists, and a missing org is 404. BDD: system_admin_orgs.feature
      (org-key resolution, system fallback, invalid-stored-key fallback,
      missing org)
      <!-- behaviour: system-orgs-07 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] PUT `/api/v1/admin/orgs/{org_id}/license` verifies the key via
      `parse_and_verify` (invalid key 422; missing org 404 before verification;
      a key naming a different organisation 422 `org_mismatch`, FAR-3073),
      then writes it in one FOR-UPDATE transaction preserving pre-existing
      settings keys. BDD: system_admin_orgs.feature
      <!-- behaviour: system-orgs-08 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] DELETE `/api/v1/admin/orgs/{org_id}/license` clears the org key in the
      same locked read-modify-write and returns `has_license=false`; a missing
      org is 404. BDD: system_admin_orgs.feature
      <!-- behaviour: system-orgs-09 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] License endpoints are role-gated via `require_target_org_role`:
      GET needs `org.license.view` (operator), PUT/DELETE need
      `org.license.manage` (admin); a regular org admin without the live role
      receives 403 on all three. BDD: system_admin_orgs.feature
      <!-- behaviour: system-orgs-10 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature -->
- [x] Regular admin receives 403 on org creation and user creation in other orgs
      (`system_admin_orgs.feature`, `system_admin_users.feature`)
      <!-- behaviour: system-orgs-11 | tests: backend/tests/bdd/features/system_admin/system_admin_orgs.feature, backend/tests/bdd/features/system_admin/system_admin_users.feature -->
- [x] PATCH `/api/v1/admin/orgs/{org_id}` renames an organisation's name and/or
      slug (at least one field, empty body 422): the slug update only lands
      while unique among live orgs, so another org's slug or a concurrent
      unique-index race is 409; reserved orgs and a missing org are 404; the
      change is audited (`organisation_updated`) and system-admin only (403)
      <!-- behaviour: system-orgs-12 | tests: backend/tests/unit/api/test_admin_orgs_members.py::test_rename_org_updates_name_and_slug, backend/tests/unit/api/test_admin_orgs_members.py::test_rename_org_slug_conflict_returns_409 -->
- [x] GET `/api/v1/admin/orgs/{org_id}/members` lists an org's human memberships
      paginated (account_id, email, display_name, role, is_active, and the
      `deactivated_at` tombstone fact) ordered deterministically by account
      created_at then id; a missing or reserved org is 404 and a non-system
      admin is 403
      <!-- behaviour: system-orgs-13 | tests: backend/tests/unit/api/test_admin_orgs_members.py::test_list_members_returns_account_fields_and_liveness, backend/tests/unit/api/test_admin_orgs_members.py::test_list_members_paginates -->
- [x] PUT `/api/v1/admin/orgs/{org_id}/members/{account_id}` changes a member's
      role (role vocabulary validated, invalid role 422) and enforces the shared
      last-admin guard (demoting the last active non-break-glass admin is 422
      and the row stays unchanged; an unverifiable guard is 503); it refuses
      service and break-glass targets (422), 404s a non-member, a tombstoned
      member, a missing or reserved org, is audited
      (`organisation_member_role_updated`) and system-admin only (403)
      <!-- behaviour: system-orgs-14 | tests: backend/tests/unit/api/test_admin_orgs_members.py::test_update_member_role_changes_role, backend/tests/unit/api/test_admin_orgs_members.py::test_update_member_role_refuses_last_admin_demotion, backend/tests/unit/api/test_admin_orgs_members.py::test_update_member_role_rejects_service_account -->
- [x] DELETE `/api/v1/admin/orgs/{org_id}/members/{account_id}` removes the
      membership (org-membership tombstone plus token-family blacklisting and
      org API-key revocation) and drops the member's team memberships, matching
      the admin user-deactivation path; it enforces the last-admin guard
      (removing the last active non-break-glass admin is 422 and an
      unverifiable guard is 503), refuses service and break-glass targets
      (422), 404s a non-member, a tombstoned member, a missing or reserved org,
      is audited (`organisation_member_removed`) and is system-admin only (403).
      POST `.../restore` clears the tombstone and reactivates the membership; it
      refuses service and break-glass targets (422), 404s a non-member or a
      missing or reserved org, is audited (`organisation_member_restored`) and
      is system-admin only (403)
      <!-- behaviour: system-orgs-15 | tests: backend/tests/unit/api/test_admin_orgs_members.py::test_delete_member_deactivates_and_revokes_access, backend/tests/unit/api/test_admin_orgs_members.py::test_delete_member_removes_team_memberships, backend/tests/unit/api/test_admin_orgs_members.py::test_restore_member_reactivates_membership -->
- [x] The `/admin/system/orgs` console drives the org and member surfaces: the
      server-paged org table with create, rename and typed-slug delete dialogs,
      and the per-org members panel with paginated listing, add user, inline
      role change, inline-confirmed remove and restore for a tombstoned
      membership. Role change and remove are gated on the membership
      `deactivated_at` tombstone rather than the derived `is_active` flag, so a
      globally inactive account with a live membership stays manageable and a
      deactivated membership must be restored first
      <!-- behaviour: system-orgs-16 | tests: frontend/src/__tests__/AdminSystemOrgsView.spec.ts::paginates the organisation table against the server, frontend/src/__tests__/AdminSystemOrgsView.spec.ts::renames an organisation and reloads the list, frontend/src/__tests__/AdminSystemOrgsView.spec.ts::gates member actions on the membership tombstone not is_active, frontend/src/__tests__/AdminSystemOrgsView.spec.ts::removes a member after confirmation and refreshes the org counts, frontend/src/__tests__/AdminSystemOrgsView.spec.ts::restores a removed member -->

## QA History

- 2026-11-25: **Improve Architecture product-map walk** - bound
  `system-orgs-06` (org-level license GET/PUT/DELETE with `parse_and_verify`
  validation) to the executing `system_admin_orgs.feature` scenarios that
  already prove the same surface for `system-orgs-07`/`-08`/`-09`. Every ticked
  behaviour now resolves, so the derived status moves from `partial` to
  `covered`. No product code changed.
- 2026-10-06: **Improve Architecture product-map walk** - tracked the FAR-1517
  durable org-deletion audit record: `DELETE /api/v1/admin/orgs/{org_id}` now
  writes `org_deletion_completed` to the org-independent `system_audit_events`
  ledger in the deleting transaction, so the evidence survives the cascade that
  destroys the org-scoped chain. Added the checked behavior line and the
  `core/system_audit_logger.py` / integration-test citations.
- 2026-09-21: **product-map walk** - closed the remaining
  org-CRUD BDD gaps. `system_admin_orgs.feature` gained 3 org-listing scenarios
  (system-admin list success with the two seeded orgs, the reserved
  infrastructure orgs filtered from the list, and a regular-admin 403) and
  `system_admin_users.feature` gained 5 create-user error-path scenarios (email
  already a member → 409, cross-tenant local-account adoption → 409, invalid
  role → 422, weak password → 422, missing org → 404), all driving the real
  `/api/v1/admin/orgs` routes with DB seams patched
  (`steps/test_system_admin.py`). The org-CRUD gap tracked under
  `feat-teams-org-entity` is now closed too.
- 2026-09-17: **product-map review pass** - closed the "No BDD
  for org-level license management" gap: added 10 license scenarios to
  `system_admin_orgs.feature` (GET org-key resolution / system fallback /
  invalid-stored-key fallback / missing-org 404; PUT valid-200 + invalid-422 +
  missing-org 404; DELETE clears key + missing-org 404; and regular-admin 403
  across GET/PUT/DELETE), driving the real `require_target_org_role` gate and
  `admin_orgs._resolve_org_license` / `_verify_license_key` / locked
  read-modify-write. Removed the tracked known gap.
  Status: covered with no remaining known gaps.

- 2026-09-17: **product-map review pass** - closed the "No BDD
  for DELETE org" half of the `feat-system-orgs` BDD gap: added DELETE coverage
  to `system_admin_orgs.feature` (successful 204 delete, 404 for a missing org,
  and 403 for a regular org admin). The narrower license-management BDD gap was
  subsequently closed by the 2026-09-17 license walk above.

- 2026-09-12: **product-map review pass** - extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/admin/system/orgs`: the whole-page view `AdminSystemOrgsView.vue` now maps to its
  owning view so a newly shipped testid on the system-orgs page can no longer silently
  stay invisible to Assistant's docs indexer / `/api/v1/manifest`.

- 2026-09-07: **product-map review pass** - added this
  behavior-tracker for `feat-system-orgs`, which previously had no
  `docs/product-map/` entry. Behaviors verified against
  `routes/admin_orgs.py`, the admin orgs unit tests, and the system-admin BDD
  features. Status: covered.

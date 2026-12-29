---
id: feat-library-collections
prd: N/A
adr: []
code:
  - backend/src/farna/core/library_service/install.py
  - backend/src/farna/core/library_service/uninstall.py
  - backend/src/farna/core/library_service/grant.py
  - backend/src/farna/core/library_service/runnability.py
  - backend/src/farna/core/library_service/upgrade.py
  - backend/src/farna/api/routes/library.py
unit-tests:
  - backend/tests/unit/api/test_library_collection.py
  - backend/tests/integration/test_library_collection_lifecycle.py
  - backend/tests/unit/library_service/test_collection_upgrade.py
  - backend/tests/unit/library_service/test_collection_upgrade_service.py
  - backend/tests/unit/library_service/test_install_snapshot.py
bdd:
  - backend/tests/bdd/features/library/library_collections.feature
depends-on:
  - feat-library
  - feat-pipelines
  - feat-schemas
status: covered
---

# Library Collections

Library collections (FAR-760 / FAR-762 / FAR-764) let an org author a
`library_collection` primitive whose manifest pins schemas, agents, and workflows,
then install it into runnable org entities. Collection authoring lives at
`/library/collections/new` and the install/update detail view at
`/library/collections/:id`. Only AUTHORING is gated by the `library_collection`
feature flag (create, update, publish and version-create); install, uninstall,
the install reads and the update preview/upgrade are ungated, so a default
organisation can install, update and remove a shipped collection.

## Behaviors

- [x] Install resolves manifest pins to visible org primitives, materializes
      entities via `materialize_import` (with `format_version` set so the bundle
      passes validation), stamps `collection_install_id` on every created entity
      (schemas, agents, pipelines), and writes a `CollectionInstall` provenance
      record with `status=installed`
      (`core/library_service/install.py`, `test_library_collection_lifecycle.py`)
      <!-- behaviour: library-collections-01 | tests: backend/tests/integration/test_library_collection_lifecycle.py::test_full_install_verify_uninstall_round_trip, backend/tests/unit/api/test_library_collection.py::test_install_collection_success_builds_provenance -->
- [x] Uninstall deletes unmodified entities (matching `collection_install_id`) and
      detaches provenance from modified entities (already-cleared
      `collection_install_id`); the `CollectionInstall` record itself is
      SOFT-deleted (`deleted_at` stamped) and its `collection_install_entity`
      rows are retained as audit history, hidden from the normal read paths -
      so a reinstall of the same collection is permitted afterwards (the
      uniqueness is a partial unique index on `(organisation_id, collection_id)`
      `WHERE deleted_at IS NULL`) (`core/library_service/uninstall.py`)
      <!-- behaviour: library-collections-02 | tests: backend/tests/integration/test_library_collection_lifecycle.py::test_full_install_verify_uninstall_round_trip, backend/tests/integration/test_library_collection_lifecycle.py::test_uninstall_detaches_modified_entity, backend/tests/unit/library_service/test_uninstall.py::test_modified_entities_are_detached -->
- [x] Re-install of the same version is idempotent: missing entities are
      re-added via `materialize_import` without duplicating existing ones
      (`test_library_collection_lifecycle.py`)
      <!-- behaviour: library-collections-03 | tests: backend/tests/integration/test_library_collection_lifecycle.py::test_reinstall_same_version_idempotent, backend/tests/unit/api/test_library_collection.py::test_install_returns_already_installed_for_the_same_version -->
- [x] `compute_runnable` (the thin boolean view over `compute_readiness`) is a
      pure read-time check: `True` only when the install is live (not
      soft-deleted), every ungrouped `connector_checklist` entry is
      `configured+bound` with at least one member of each alternative group
      configured, every install-scoped review tier is bound to a model backend
      (when a mapping step was recorded), and - only when the installed
      pipeline graph or its `onboarding_job` policy uses a model - the org has
      at least one active model backend; `False` otherwise
      (`core/library_service/runnability.py`)
      <!-- behaviour: library-collections-04 | tests: backend/tests/unit/library_service/test_runnability.py::test_live_install_with_model_backend_is_runnable, backend/tests/unit/library_service/test_runnability.py::test_unconfigured_connector_is_not_runnable, backend/tests/unit/library_service/test_runnability.py::test_no_model_backend_is_not_runnable, backend/tests/unit/library_service/test_runnability.py::test_soft_deleted_install_is_not_runnable -->
- [x] Registry-sourced collections restrict agent
      tool/connector access until an operator explicitly grants access via
      `grant_collection_agents` (sets `agents_granted=True`, idempotent);
      non-registry (`source=local`) collections skip the gate and agents are
      immediately usable (`core/library_service/grant.py`)
      <!-- behaviour: library-collections-05 | tests: backend/tests/unit/api/test_library_collection.py::test_grant_registry_sourced, backend/tests/unit/api/test_library_collection.py::test_grant_already_granted, backend/tests/unit/api/test_library_collection.py::test_grant_not_registry_sourced, backend/tests/unit/pipeline_engine/test_registry_gate.py::test_resolve_scope_gates_registry_not_granted_install, backend/tests/unit/pipeline_engine/test_registry_gate.py::test_resolve_scope_keeps_non_registry_install_connectors, backend/tests/integration/test_library_collection_lifecycle.py::test_grant_registry_collection_agents -->
- [x] Each unique `connector_type_id` from the collection's explicit
      `connector_requirements` or any materialized agent's
      `connector_type_refs` gets a `connector_checklist` entry with
      `status=pending`; optional entries are skipped, alternative groups are
      satisfied by one configured+bound member, and the runnability check
      verifies the remaining entries are `configured+bound`
      (`core/library_service/install.py`)
      <!-- behaviour: library-collections-06 | tests: backend/tests/unit/core/library_service/test_install_coverage.py::test_dedupes_by_type, backend/tests/unit/library_service/test_runnability.py::test_unconfigured_connector_is_not_runnable -->
- [x] The install/uninstall/grant REST contract (`/api/v1/libraries/collections`):
      installing a published collection returns 201 with an `installed` install
      record + runnability verdict, a non-published collection is 400, an
      unresolvable pin is 422, a repeat install is 400; uninstall returns the
      deleted/detached split (modified entities detached, unmodified deleted,
      unknown install 404); grant flips `agents_granted` for registry-sourced
      installs (200, idempotent when already granted), 400 for local installs,
      404 for unknown installs (`library_collections.feature`,
      `steps/test_library_collections.py`)
      <!-- behaviour: library-collections-07 | tests: backend/tests/bdd/features/library/library_collections.feature, backend/tests/bdd/steps/test_library_collections.py -->
- [x] The authoring REST contract has executing BDD coverage too: creating a
      collection returns 201 with `status=draft` and echoes the manifest pins,
      a duplicate slug is 409; updating a draft replaces its pins (200) while
      updating a published collection is 400; publishing a draft collection
      validates pins - valid pins publish (200), an empty manifest / duplicate
      pins / more than the 25-pin cap / an unknown pinned primitive are all
      422, and publishing a non-draft collection is 400
      (`library_collections.feature`, `steps/test_library_collections.py`)
      <!-- behaviour: library-collections-08 | tests: backend/tests/bdd/features/library/library_collections.feature, backend/tests/bdd/steps/test_library_collections.py -->
- [x] Collection authors cut a new version via
      `POST /api/v1/libraries/collections/{id}/versions` (FAR-759): a 201
      draft copying the published row's pins through `version_group_id` (the
      library's existing version machinery, version bumped) - 400 for a
      non-collection / foreign-org / non-published row, 409 while a draft
      sibling exists. Publishing the draft back-propagates
      `update_available_version_id` to installed orgs via
      `notify_importers_of_update`
      (`api/routes/library.py` `create_collection_version_endpoint`,
      `core/library_service/__init__.py` `notify_importers_of_update`)
      <!-- behaviour: library-collections-09 | tests: backend/tests/unit/api/test_library_collection.py::test_version_bump_creates_draft_linked_by_group, backend/tests/unit/api/test_library_collection.py::test_version_rejects_non_collection, backend/tests/unit/api/test_library_collection.py::test_version_rejects_cross_org_row, backend/tests/unit/api/test_library_collection.py::test_version_rejects_draft_collection, backend/tests/unit/api/test_library_collection.py::test_version_rejects_existing_draft_sibling, backend/tests/unit/api/test_library_collection.py::test_publish_back_propagates_update_notification -->
- [x] Installed orgs preview and apply the upgrade (FAR-759, operator-initiated
      only - no auto-updates): `GET .../installs/{install_id}/update` reports
      `update_available` plus the current/available versions and the per-entity
      delta (every pin classified added / changed / unchanged / removed, with
      the installed entities each pin maps to and whether each was
      operator-modified), and `POST .../upgrade` reconciles in place and
      returns the reconciled / preserved / reported split plus warnings.
      Operator-modified entities (cleared `collection_install_id` provenance
      OR content drifted from the install-time `entity_fingerprints`
      snapshot) are NEVER clobbered - preserved and reported; unmodified
      entities whose pin changed are rewritten in place with stable ids;
      added pins are reported, not materialized; removed pins are reported,
      not deleted; structural pipeline-graph changes are reported `manual`
      (reinstalling is the operator's job). The install record then points at
      the new version row and its snapshot is refreshed. 404 unknown install,
      409 no update available
      (`api/routes/library.py` `get_collection_update_endpoint` /
      `upgrade_collection_endpoint`, `core/library_service/upgrade.py`
      `detect_collection_update` / `upgrade_collection`,
      `test_collection_upgrade.py`, `test_collection_upgrade_service.py`,
      `test_install_snapshot.py`)
      <!-- behaviour: library-collections-10 | tests: backend/tests/integration/test_library_collection_lifecycle.py::test_collection_upgrade_surfaces_delta_reconciles_and_preserves_modified, backend/tests/unit/library_service/test_collection_upgrade.py::test_added_and_removed_pins_are_reported, backend/tests/unit/library_service/test_collection_upgrade.py::test_added_agent_pin_marks_synthesized_pipeline_structural, backend/tests/unit/library_service/test_collection_upgrade.py::test_detect_404_on_unknown_install, backend/tests/unit/library_service/test_collection_upgrade.py::test_upgrade_conflict_when_no_update, backend/tests/unit/library_service/test_collection_upgrade_service.py::test_workflow_delta_reconciles_embedded_and_preserves_structural -->
- [x] The collection detail view surfaces the FAR-759 flow: an update-available
      badge on the install row plus an Upgrade button whose failures render
      through the shared `ErrorAlert` (`collection-update-available` /
      `collection-upgrade` / `collection-upgrade-error`,
      `frontend/src/views/CollectionDetailView.vue`,
      `frontend/src/__tests__/CollectionDetailView.spec.ts`)
      <!-- behaviour: library-collections-11 | tests: frontend/src/__tests__/CollectionDetailView.spec.ts::surfaces the update-available badge and Upgrade action on an install with a newer version, frontend/src/__tests__/CollectionDetailView.spec.ts::shows the upgrade error box when the upgrade API call fails -->

## Known Gaps

- **Collection authoring UI has no E2E coverage** - create/update/publish/
  version-create at `/library/collections/*` is the AUTHORING surface gated by
  the `library_collection` feature flag (install, uninstall, the install reads
  and the update preview/upgrade are ungated), and it ships an executing BDD
  contract (`library_collections.feature`), but the frontend authoring forms
  themselves remain unit/integration-covered only (no E2E).

## QA History

- 2026-12-21: **Improve Architecture product-map walk** - closed the entry's
  remaining binding gaps against the behaviour-binding gate: bound the six
  frozen behaviours (`library-collections-02`, `04`, `05`, `06`, `09`, `11`)
  to their existing proving tests (unit, integration and the
  `CollectionDetailView` update-available/upgrade-error specs) and cleared them
  from the shrink-only baseline, and strengthened the three module-only
  bindings (`01`, `03`, `10`) to named test nodes (weak bindings 234 -> 231,
  bound behaviours 786 -> 792). Corrected the stale `library-collections-04`
  prose: `compute_runnable` is a thin view over `compute_readiness` and checks
  a live install, the connector checklist, any install-scoped tier->backend
  mapping, and - only when the pipeline graph uses a model - an active model
  backend. Derived status is now `covered`.

- 2026-10-14: **Improve Architecture product-map walk** - closed the
  feature-graph gap left by FAR-759 (PR #1613): the collection
  version-upgrade / update-available flow shipped with no product-map home in
  either layer (the PR registered only the three `CollectionDetailView`
  testids in the manifest `elements:` inventory). The `POST
  .../collections/{id}/versions` author-version endpoint, the `GET
  .../installs/{install_id}/update` delta surface, the `POST .../upgrade`
  reconcile endpoint (reconciled / preserved / reported + warnings, with the
  never-clobber-modified operator guarantee), and the detail-view
  update-badge + Upgrade-button panel are now tracked here and in the
  manifest `feat-library-collections` registry, with the
  `core/library_service/upgrade.py` + `test_collection_upgrade*.py` /
  `test_install_snapshot.py` citations. Verified the error contract against
  `api/routes/library.py` (400/404/409 arms) and the preservation semantics
  against `upgrade.py`'s module docstring. `_ORPHANED_BDD_FEATURES` stays
  empty.

- 2026-09-25: **product-map walk** - closed the "authoring not BDD-exercised"
  gap: `library_collections.feature` gained 10 authoring scenarios driving the
  real `/api/v1/libraries/collections` create / update / publish routes (patched
  flag/RLS/CRUD/pin-lookup seams) covering the draft create contract, the
  duplicate-slug 409, the draft-only mutation rule (400 for published), and the
  publish-time pin-validation error contract (empty manifest 422, duplicate pins
  422, >25 pins 422, unknown primitive 422, non-draft 400).

- 2026-09-22: **product-map walk** - closed the "No BDD feature file" gap:
  shipped `backend/tests/bdd/features/library/library_collections.feature`
  wired from `steps/test_library_collections.py`, driving the real
  `/api/v1/libraries/collections` install/uninstall/grant routes (patched
  library_service functions) - the install 201/400/422 error contract,
  uninstall delete-vs-detach semantics + 404, and the registry-sourced grant
  gate (200/idempotent, 400 local, 404 unknown) with `agents_granted`.
  `_ORPHANED_BDD_FEATURES` stays empty.

- 2026-09-10: **Branch Fixer** - registered `feat-library-collections` in the
  manifest, the graph-root registry index, and this behavior tracker so the
  product-map architecture guards (route reference, registry index enumeration,
  behavior tracking) stay green.

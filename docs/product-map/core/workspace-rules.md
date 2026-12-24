---
id: feat-core-workspace-rules
prd: 7.13
adr: []
code:
  - backend/src/farna/workspace_rules.py
  - backend/src/farna/db/models/organisation.py
  - backend/src/farna/db/crud/workspace_rules.py
  - backend/src/farna/db/migrations/versions/0399_workspace_rules.py
  - backend/src/farna/composition_root/workspace_rules.py
  - backend/src/farna/api/routes/workspace_rules.py
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/binding_snapshot/mint.py
  - frontend/src/views/WorkspaceRulesView.vue
  - frontend/src/config/navigation.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/api/test_workspace_rules_endpoint.py
  - backend/tests/unit/db/test_workspace_rules.py
  - backend/tests/unit/core/binding_snapshot/test_workspace_rules_snapshot.py
  - backend/tests/architecture/test_workspace_rules_copy.py
  - backend/tests/integration/test_run_binding_snapshot.py
  - frontend/src/__tests__/WorkspaceRulesView.spec.ts
  - frontend/src/__tests__/manifestNavMembership.spec.ts
bdd: []
depends-on:
  - feat-core-rules-projection
  - feat-core-detection-only
status: covered
---

# Workspace Rules Surface

The Workspace rules page shows the read-only compiled rule artefact produced
from the repository rule source, links the repository source, and names the
drift state between them: in sync, source changed, compiled stale or source
missing. The compiled artefact is never editable in the product: the API
registers only GET routes, an edit attempt answers 405, and the
persistence model raises when a whole-value ORM update changes a recorded compiled artefact field.

The run binding snapshot records the compiled artefact digest in the
rules-projection slot at mint time. Historical reads resolve that digest from
the immutable snapshot rows only, so changing the live workspace rules state
does not alter a past run's recorded digest.

Rule projection is reported data only. The interface and API label the
compiled artefact, projected rule files and hook outputs with reported
provenance and the canonical detection-only wording. A prevention claim attached to projected rules or
hook outputs fails the copy and audit checks.

## Behaviors

- [x] The Workspace rules page renders the compiled rule artefact read-only with a link to its repository source, and the API does not accept edit attempts to the compiled artefact
      <!-- behaviour: workspace-rules-01 | tests: backend/tests/unit/api/test_workspace_rules_endpoint.py::test_get_workspace_rules_renders_read_only_artefact_and_repository_source, backend/tests/unit/api/test_workspace_rules_endpoint.py::test_edit_attempts_to_the_compiled_artefact_are_rejected, backend/tests/unit/db/test_workspace_rules.py::test_compiled_artefact_cannot_be_updated_in_place, frontend/src/__tests__/WorkspaceRulesView.spec.ts::renders the compiled rule artefact read-only and links the repository source -->
- [x] The four named drift states (in sync, source changed, compiled stale, source missing) are named and displayed, the run snapshot records the compiled artefact digest, and historical reads resolve that digest from the snapshot
      <!-- behaviour: workspace-rules-02 | tests: backend/tests/unit/api/test_workspace_rules_endpoint.py::test_each_named_drift_state_is_reported, backend/tests/unit/core/binding_snapshot/test_workspace_rules_snapshot.py::test_run_snapshot_records_compiled_rules_digest, backend/tests/integration/test_run_binding_snapshot.py::test_workspace_rules_compiled_digest_is_pinned_in_run_snapshot_and_survives_live_source_edits, backend/tests/unit/api/test_workspace_rules_endpoint.py::test_run_workspace_rules_resolves_digest_from_snapshot_after_live_change, frontend/src/__tests__/WorkspaceRulesView.spec.ts::renders each of the four named drift states -->
- [x] Rule projection is reported data only: interface and API mark projected files and hook outputs with reported provenance and detection-only wording, and a prevention claim attached to projected rules or hooks fails the copy and audit checks
      <!-- behaviour: workspace-rules-03 | tests: backend/tests/unit/api/test_workspace_rules_endpoint.py::test_api_labels_projected_files_as_reported_detection_only, backend/tests/unit/api/test_workspace_rules_endpoint.py::test_prevention_claim_in_projected_output_fails_the_response, backend/tests/architecture/test_workspace_rules_copy.py::test_workspace_rules_copy_carries_no_prevention_claim_or_excluded_buyer_term, backend/tests/architecture/test_workspace_rules_copy.py::test_workspace_rules_copy_detector_flags_injected_prevention_claims, frontend/src/__tests__/WorkspaceRulesView.spec.ts::labels projected files and hook outputs with reported provenance and detection-only wording -->

## Known Gaps

- Workspace rules rows are provisioned outside the product surface; the product
  page and API are deliberately read-only and offer no editor for the
  repository source or the compiled artefact.
- The TypeScript stack projection remains deferred to v1; the Beta surface
  supports the Python stack only.

## QA History

- 2026-12-24: Added the Workspace rules read-only page and API, the four named
  drift states, the run-snapshot compiled artefact digest with historical reads,
  reported detection-only labels for projected files and hook outputs, and
  copy/architecture prevention-claim checks.

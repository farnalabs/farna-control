---
id: feat-core-detection-only
prd: 7.6
adr: []
code:
  - backend/src/farna/detection_only.py
  - backend/src/farna/db/models/detection_only_output.py
  - backend/src/farna/db/crud/detection_only.py
  - backend/src/farna/db/migrations/versions/0388_detection_only_outputs.py
  - backend/src/farna/api/routes/detection_only.py
  - frontend/src/components/runs/RunDetectionOnlyOutputs.vue
  - frontend/src/views/RunDetailView.vue
unit-tests:
  - backend/tests/unit/core/test_detection_only_contract.py
  - backend/tests/unit/core/test_detection_only_evidence.py
  - backend/tests/unit/db/test_detection_only_outputs.py
  - backend/tests/unit/api/test_detection_only_outputs_endpoint.py
  - backend/tests/architecture/test_detection_only_copy.py
  - frontend/src/__tests__/RunDetectionOnlyOutputs.spec.ts
bdd: []
depends-on:
  - feat-core-provenance
status: partial
---

# Detection-Only Hook and Projected-Rule Outputs

In-harness hooks and projected rule files (`AGENTS.md`, `SYSTEM.md`, rules
and skills) in the Beta reference stack are detection or reported data only.
They are never sold, audited or tested as prevention. The
out-of-process sandbox is the separate floor; a hook or projected rule file is
not prevention.

`farna.detection_only` records each hook or rule-projection output with
reported provenance naming its author and the canonical `detection-only` label.
The `detection_only_outputs` table (migration 0388) carries CHECK constraints
for the closed source vocabulary, reported provenance, the true detection-only
flag and the canonical label. The run detail page renders the recorded outputs
through `GET /api/v1/runs/{run_id}/detection-only-outputs` in a detection-only
section labelled Detection only and Reported.

## Behaviors

- [x] An in-harness hook output is recorded with reported provenance naming its
      author and the canonical detection-only label
      <!-- behaviour: detection-only-01 | tests: backend/tests/unit/core/test_detection_only_contract.py::test_hook_output_records_reported_provenance_and_detection_only_label, backend/tests/unit/db/test_detection_only_outputs.py::test_records_hook_and_projected_rule_outputs_with_reported_provenance -->
- [x] A projected rule-file output is recorded with reported provenance naming
      its author and the canonical detection-only label
      <!-- behaviour: detection-only-02 | tests: backend/tests/unit/core/test_detection_only_contract.py::test_projected_rule_output_records_reported_provenance_and_detection_only_label -->
- [x] A detection-only record cannot lower or change its reported provenance
      class, detection-only flag or canonical label; the database rejects a row
      outside that contract
      <!-- behaviour: detection-only-03 | tests: backend/tests/unit/core/test_detection_only_contract.py::test_wire_labels_cannot_be_lowered_or_changed, backend/tests/unit/core/test_detection_only_contract.py::test_hook_output_cannot_claim_a_stronger_provenance_class, backend/tests/unit/db/test_detection_only_outputs.py::test_database_checks_reject_a_row_outside_the_detection_only_contract -->
- [x] A prevention claim attached to a hook or projected rule is rejected before
      recording and fails the evidence check; negated statements pass
      <!-- behaviour: detection-only-04 | tests: backend/tests/unit/core/test_detection_only_contract.py::test_prevention_claim_attached_to_hook_or_projected_rule_is_rejected, backend/tests/unit/core/test_detection_only_evidence.py::test_evidence_check_rejects_a_prevention_claim_attached_to_a_record, backend/tests/unit/core/test_detection_only_evidence.py::test_evidence_check_rejects_collapsed_provenance_labels_or_missing_author, backend/tests/unit/db/test_detection_only_outputs.py::test_prevention_claim_is_rejected_before_any_row_is_added -->
- [x] `GET /api/v1/runs/{run_id}/detection-only-outputs` returns the run's
      recorded outputs with reported provenance and the canonical detection-only
      label on the envelope and every item, resolves the run under the shared
      org-scoped run loader (404 for missing or out-of-scope), and fails the
      response when a stored record carries a prevention claim
      <!-- behaviour: detection-only-05 | tests: backend/tests/unit/api/test_detection_only_outputs_endpoint.py::test_returns_recorded_outputs_labelled_detection_only_and_reported, backend/tests/unit/api/test_detection_only_outputs_endpoint.py::test_missing_or_out_of_scope_run_returns_404_and_never_lists_outputs, backend/tests/unit/api/test_detection_only_outputs_endpoint.py::test_stored_prevention_claim_fails_the_response, backend/tests/unit/api/test_detection_only_outputs_endpoint.py::test_permission_is_run_status_and_resolves_to_viewer, backend/tests/integration/test_contract_roundtrip.py::test_live_response_matches_openapi_and_generated_type -->
- [x] The copy-prevention-claim check fails when interface copy, the
      product-map entry, the Vue component template, the API disclosure or the
      backend docstrings attach a prevention claim to hooks or projected rules
      <!-- behaviour: detection-only-06 | tests: backend/tests/architecture/test_detection_only_copy.py::test_detection_only_surface_copy_carries_no_prevention_claim, backend/tests/architecture/test_detection_only_copy.py::test_prevention_claim_detector_flags_a_mutated_copy_surface -->
- [x] The run detail page renders recorded hook and projected-rule outputs in a
      detection-only section labelled Detection only and Reported with loading,
      empty, unavailable and retry states, and its rendered copy makes no
      prevention claim
      <!-- behaviour: detection-only-07 | tests: frontend/src/__tests__/RunDetectionOnlyOutputs.spec.ts::renders every recorded output with detection-only labels and reported provenance, frontend/src/__tests__/RunDetectionOnlyOutputs.spec.ts::shows an empty state when no hook or projected rule outputs were recorded, frontend/src/__tests__/RunDetectionOnlyOutputs.spec.ts::renders an unavailable state when the fetch fails and recovers on retry, frontend/src/__tests__/RunDetectionOnlyOutputs.spec.ts::renders an unknown source kind as the translated unknown label -->
- [ ] Hook and rule-projection outputs are recorded automatically from the live
      in-harness hook or rule-projection runtime path
      <!-- behaviour: detection-only-08 | tests: -->

## Known Gaps

- The workspace rules surface (RULES-01/02/03) shipped in
  feat-core-workspace-rules and reuses this detection-only contract; this entry
  covers the detection-only recording, API, evidence check and run-detail
  rendering. The rules-projection port emits projected rule files with reported
  provenance and the canonical detection-only label.
- No in-harness hook or rule projector is wired into the sandbox execution path
  by this entry; the recording seam and its consumers are ready for the
  binding tickets. Until that runtime path lands, the recording functions have
  no live caller and the entry stays partial.

## QA History

- 2026-12-19: Added the detection-only contract, recording CRUD, migration,
  read API, run-detail section, copy check and evidence check with unit,
  database, API, architecture and frontend proofs.

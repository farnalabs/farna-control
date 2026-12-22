---
id: feat-core-provenance
prd: N/A
adr: []
code:
  - backend/src/farna/core/capability_manifest/provenance.py
  - backend/src/farna/core/capability_manifest/errors.py
  - backend/src/farna/core/capability_manifest/__init__.py
  - backend/src/farna/core/conformance_kit/contracts.py
  - backend/src/farna/core/conformance_kit/checks.py
  - backend/src/farna/ci_cell_matrix/cell_execution.py
  - backend/src/farna/core/run_field_provenance.py
  - backend/src/farna/core/evidence_pack/run_record.py
  - backend/src/farna/api/routes/runs.py
  - frontend/src/lib/fieldProvenance.ts
  - frontend/src/components/runs/RunFieldProvenance.vue
  - frontend/src/components/onboarding/FirstRunWizardResultScreen.vue
  - frontend/src/views/RunDetailView.vue
unit-tests:
  - backend/tests/unit/core/capability_manifest/test_provenance.py
  - backend/tests/unit/core/capability_manifest/test_provenance_conformance.py
  - backend/tests/unit/core/conformance_kit/test_kit_runner.py
  - backend/tests/unit/test_ci_cell_matrix_cell_execution.py
  - backend/tests/unit/core/test_run_field_provenance.py
  - backend/tests/unit/api/test_runs_endpoint.py
  - backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py
  - backend/tests/unit/core/evidence_pack/test_evidence_pack_redaction.py
  - frontend/src/__tests__/RunFieldProvenance.spec.ts
  - frontend/src/__tests__/RunDetailFieldProvenance.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts
bdd: []
depends-on: [feat-core-capability-manifest]
status: covered
---

# Provenance Classes and Adapter-Owned Facts

Per-field provenance records for the Beta reference stack distinguish four
classes that never collapse: observed, derived with a named method, reported
with an author, and unavailable with a reason. Schema validation rejects a
record that drops the discriminator its class requires or carries another
class's discriminator. Adapter-owned facts are validated at mint: a missing
required fact fails closed with a named error naming the port, contract
version, adapter and fact; a missing optional fact is recorded as unavailable
with a reason and is never zero-filled or labelled observed. The per-field
table travels unchanged through the run-detail API, the run record page, the
first-run receipt and the signed evidence-pack run record, where every class
keeps its method, author or reason. A redacted pack replaces the value of a
redacted field with the redaction sentinel but keeps its class and qualifier.

## Behaviors

- [x] Each per-field provenance record carries exactly one of the four classes and validates its required metadata
      <!-- behaviour: provenance-01 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_each_provenance_class_validates_with_required_metadata -->
- [x] Schema validation rejects a collapsed provenance record: derived without a method, reported without an author, unavailable without a reason, or a class carrying another class's discriminator
      <!-- behaviour: provenance-02 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_collapsed_provenance_record_is_rejected -->
- [x] A negative conformance case proves a collapsed adapter field is rejected with a named error
      <!-- behaviour: provenance-03 | tests: backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_collapsed_field_is_rejected -->
- [x] A missing required adapter-owned fact fails closed at mint with a named error naming port, contract version, adapter and fact
      <!-- behaviour: provenance-04 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_missing_required_adapter_fact_fails_closed_at_mint, backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_missing_required_fact_fails_closed_at_mint -->
- [x] A missing optional adapter-owned fact records unavailable provenance with a reason and is never a zero value labelled observed
      <!-- behaviour: provenance-05 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_missing_optional_adapter_fact_records_unavailable_with_reason, backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_missing_optional_fact_records_unavailable -->
- [x] Each per-field provenance class survives the run API, run record interface, first-run receipt and signed evidence-pack rendering without collapsing, keeping observed, derived with method, reported with author and unavailable with reason distinguishable
      <!-- behaviour: provenance-06 | tests: backend/tests/unit/core/test_run_field_provenance.py::test_table_carries_every_class_with_its_qualifier, backend/tests/unit/api/test_runs_endpoint.py::test_run_detail_carries_every_field_provenance_class_with_qualifier, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_signed_record_carries_every_provenance_class_and_qualifier, frontend/src/__tests__/RunFieldProvenance.spec.ts::renders observed derived reported and unavailable distinctly with qualifiers, frontend/src/__tests__/RunDetailFieldProvenance.spec.ts::renders each provenance class distinctly with its qualifier, frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts::renders each provenance class distinctly on the receipt with its qualifier -->
- [x] The run-record API response, the run record interface and the signed evidence-pack run record carry the same per-field provenance table; redacting a pack keeps each class and qualifier while replacing the value of any redacted field
      <!-- behaviour: provenance-07 | tests: backend/tests/unit/api/test_runs_endpoint.py::test_run_detail_field_provenance_round_trips_through_the_response_model, backend/tests/unit/core/evidence_pack/test_evidence_pack_redaction.py::test_redacted_run_record_preserves_provenance_metadata_and_redacts_values, backend/tests/integration/test_evidence_pack_run_record_e2e.py::test_real_run_record_verifies_offline_and_tampering_fails -->
- [x] The canonical governance envelope (schema, event names and types, policy decisions, audit events, provenance labels, identifiers, causal order and redaction markers) is diffed exactly and its canonical governance-envelope diff between the base cell and each single-seam-swap cell is empty; every conformance-kit adapter run asserts the diff, only supplied event-name order is normalized at envelope build time, and a fake that emits a renamed event, drops a causal identifier or reorders causal records fails the diff
      <!-- behaviour: provenance-08 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_canonical_governance_envelope_diff_compares_every_field_without_normalizing, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_build_governance_envelope_normalizes_only_event_declaration_order, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_every_registered_port_reference_adapter_passes_kit, backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_canonical_cell_governance_envelope_preserves_port_attribution_and_field_order, backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_cell_execution_proof_rejects_renamed_event_dropped_causal_identifier_and_reordered_causal_records -->

## Known Gaps

- Optional capability deltas (PROV-05) are tracked by their own ticket.

## QA History

- 2026-12-16: Added per-field provenance record schema, collapsed-record validation and adapter-owned fact minting with unit and conformance proofs.
- 2026-12-19: Carried observed, derived, reported and unavailable provenance classes with their method, author or reason through the run API, run record interface, first-run receipt and signed evidence record, with contract round-trip and interface proofs.
- 2026-12-22: Added the canonical governance envelope and its field-exact canonical diff, asserted across the base cell and every single-seam-swap cell and in every conformance-kit adapter run, with the renamed-event, dropped-causal-identifier and reordered-causal-records negative controls and explicit normalization documented.

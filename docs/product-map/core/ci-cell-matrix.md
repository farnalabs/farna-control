---
id: feat-core-ci-cell-matrix
prd: N/A
adr: []
code:
  - backend/src/farna/ci_cell_matrix/
  - scripts/generate_ci_cell_matrix.py
  - backend/src/farna/version_manifest/
unit-tests:
  - backend/tests/unit/test_ci_cell_matrix.py
  - backend/tests/unit/test_ci_cell_matrix_cell_execution.py
  - backend/tests/unit/test_ci_cell_matrix_live_parity.py
  - backend/tests/architecture/test_ci_cell_matrix.py
  - backend/tests/unit/test_version_manifest.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-conformance-kit
status: covered
---

# Conformance CI Cell Matrix

The conformance CI cell matrix is not a full cross-product adapter matrix. It is
generated from one declarative definition (`backend/src/farna/ci_cell_matrix/matrix.yaml`)
and the single base end-to-end cell named in the pinned version manifest:
one base end-to-end cell, one single-seam-swap cell per closed port, a
deterministic pairwise covering array over the ports that share a run path, live
parity checks for the runtime and gateway seams, and negative-control checks for
mutation runs, the import contract and redaction. The committed cells in
`docs/ci-cell-matrix.md` are drift-checked, and a meta-check asserts the matrix
shape and rejects any full cross-product job set. Infra-only surface with no UI
route.

## Behaviors

- [x] One base end-to-end cell is named in the version manifest and generated as the single base cell with its declared stack and packaging shape
      <!-- behaviour: ci-cell-matrix-01 | tests: backend/tests/unit/test_version_manifest.py::test_manifest_names_the_ci_cell_matrix_base_cell, backend/tests/architecture/test_ci_cell_matrix.py::test_meta_check_asserts_base_swaps_pairwise_live_parity_negative_controls_and_no_cross_product -->
- [x] One single-seam-swap cell exists per closed port and a swap cell that swaps zero or several ports fails the meta-check
      <!-- behaviour: ci-cell-matrix-02 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_meta_check_rejects_bad_swap_cells, backend/tests/architecture/test_ci_cell_matrix.py::test_meta_check_negative_controls_reject_a_missing_swap_a_missing_pairwise_array_and_a_full_cross_product -->
- [x] Pairwise covering array covers every combination for interacting ports that share a run path and is never the full cross-product
      <!-- behaviour: ci-cell-matrix-03 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_pairwise_covering_array_covers_every_interacting_pair_without_full_cross_product, backend/tests/unit/test_ci_cell_matrix.py::test_meta_check_rejects_missing_and_incomplete_pairwise_covering_array -->
- [x] Live parity cells cover the runtime and gateway seams only and a live parity claim for a low-risk port is rejected
      <!-- behaviour: ci-cell-matrix-04 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_meta_check_rejects_bad_live_parity_cells, backend/tests/unit/test_ci_cell_matrix.py::test_validate_definition_rejects_bad_live_parity_claims -->
- [x] Negative-control cells cover mutation runs, the import contract and redaction
      <!-- behaviour: ci-cell-matrix-05 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_build_matrix_generates_base_swaps_pairwise_live_parity_and_negative_controls, backend/tests/unit/test_ci_cell_matrix.py::test_meta_check_rejects_bad_negative_control_cells -->
- [x] The generated matrix output is committed, drift-checked against the definition and fails on a hand-edited divergence
      <!-- behaviour: ci-cell-matrix-06 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_generator_main_passes_on_real_tree_and_fails_on_hand_edit, backend/tests/architecture/test_ci_cell_matrix.py::test_hand_edited_generated_matrix_fails_the_drift_check -->
- [x] The meta-check rejects a full cross-product job set and any matrix missing the base cell or required cell classes
      <!-- behaviour: ci-cell-matrix-07 | tests: backend/tests/unit/test_ci_cell_matrix.py::test_meta_check_rejects_a_full_cross_product_job_set, backend/tests/architecture/test_ci_cell_matrix.py::test_meta_check_asserts_base_swaps_pairwise_live_parity_negative_controls_and_no_cross_product -->

- [x] One base end-to-end cell and one single-seam-swap cell per port run the identical committed pipeline definition unchanged: the definition is binding-agnostic, the base cell selects the reference contract-reference binding for every port and each swap cell selects the conformance-kit-validated reference-derived alternate contract-reference binding for exactly its one port (distinct adapter identity, digest, proof reference and wire fixture; the reference capability set, governance events and adapter inputs are reused), each node is resolved through its selected binding's capability probe and binding decision, the pipeline definition digest and governance-envelope digest match the base cell, and the generated matrix output records both cells
      <!-- behaviour: ci-cell-matrix-08 | tests: backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_cell_execution_runs_the_identical_definition_unchanged_in_base_and_every_swap_cell, backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_cell_execution_proof_rejects_a_changed_definition_between_base_and_swap, backend/tests/architecture/test_ci_cell_matrix.py::test_every_port_has_a_swap_cell_that_runs_the_identical_definition_unchanged, backend/tests/architecture/test_ci_cell_matrix.py::test_changed_pipeline_definition_fails_the_binding_swap_proof -->
- [x] The canonical governance-envelope diff between the base cell and every single-seam-swap cell is empty and recorded in the generated matrix output; the cell envelope preserves each used port's canonical envelope exactly without sorting, deduplicating or merging fields, and a swap whose envelope emits a renamed event, drops a causal identifier or reorders causal records fails the execution proof with path-qualified diff diagnostics
      <!-- behaviour: ci-cell-matrix-09 | tests: backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_canonical_cell_governance_envelope_preserves_port_attribution_and_field_order, backend/tests/unit/test_ci_cell_matrix_cell_execution.py::test_cell_execution_proof_rejects_renamed_event_dropped_causal_identifier_and_reordered_causal_records, backend/tests/unit/test_ci_cell_matrix.py::test_render_generated_block_records_canonical_governance_envelope_diff_per_cell, backend/tests/architecture/test_ci_cell_matrix.py::test_every_port_has_a_swap_cell_that_runs_the_identical_definition_unchanged -->
- [x] Live parity records one real second binding per load-bearing seam (the local-process agent-runtime adapter executing each workload in a real local subprocess for the runtime seam and the HTTP model-endpoint adapter issuing real loopback HTTP requests to an in-process loopback model-endpoint target for the gateway seam), executes a canonical workload live, compares its output with the contract-reference canonical workload output with a passing conformance kit result, records the local/in-process target limitation, validates the contract-reference identifier, digest and output digest, and rejects a live parity claim for a low-risk port
      <!-- behaviour: ci-cell-matrix-10 | tests: backend/tests/unit/test_ci_cell_matrix_live_parity.py::test_live_parity_executes_real_second_bindings_for_runtime_and_gateway, backend/tests/unit/test_ci_cell_matrix_live_parity.py::test_execute_live_parity_rejects_a_low_risk_live_parity_claim, backend/tests/unit/test_ci_cell_matrix_live_parity.py::test_meta_check_rejects_recorded_evidence_claiming_low_risk_live_parity, backend/tests/architecture/test_ci_cell_matrix.py::test_matrix_live_parity_evidence_check_rejects_a_low_risk_claim -->
- [x] Captured-wire fixture replay results are recorded for the low-risk rules-projection, tracker and source-host bindings using synthetic reference wire fixtures replayed through the real adapters and connectors without claiming live parity, and the recorded live parity and captured-wire evidence block is drift-checked
      <!-- behaviour: ci-cell-matrix-11 | tests: backend/tests/unit/test_ci_cell_matrix_live_parity.py::test_captured_wire_results_cover_low_risk_ports_without_live_parity, backend/tests/unit/core/conformance_kit/test_conformance_wire_replay.py::test_replay_low_risk_bindings_replays_every_fixture_set_deterministically, backend/tests/architecture/test_ci_cell_matrix.py::test_hand_edited_live_evidence_block_fails_the_drift_check -->

## Known Gaps

- The cell execution proof covers the base cell and each single-seam-swap cell using validated reference and reference-derived alternate contract-reference fixtures resolved through each node's capability probe and binding decision; the alternate fixture is derived from the reference fixture rather than an independently implemented adapter. The live parity evidence records one real local/in-process second binding per load-bearing seam and its output compared with the contract-reference canonical workload output (no external sandbox, external model provider, external network or credential is exercised), and the low-risk ports record synthetic captured-wire fixture replay results with no live parity claim. The pairwise covering array cells and the negative-control execution cells still ship with their own tickets; this entry does not claim those executions.

## QA History

- 2026-12-18: Added the generated CI cell matrix definition, generator, committed cells, drift check and meta-check with unit and architecture proofs.
- 2026-12-21: Added the ARCH-05 cell execution proof: the committed binding-agnostic reference pipeline definition runs unchanged in the base cell and every single-seam-swap cell against validated reference and reference-derived alternate contract-reference fixtures (the alternate reuses the reference capability set, governance events and adapter inputs and differs in adapter identity, digest, proof reference and wire fixture), the generated matrix output records both cells with the unchanged definition and governance-envelope digests, and negative controls reject changed definitions, a missing swap cell or execution and mismatched binding swaps.
- 2026-12-22: Added the canonical cell governance envelope and its field-exact canonical diff between the base cell and every single-seam-swap cell, recorded in the generated matrix output and asserted empty by the execution proof with path-qualified diagnostics, plus negative controls for renamed events, dropped causal identifiers and reordered causal records.
- 2026-12-25: Added live parity execution results for one real local/in-process second binding per load-bearing runtime and gateway seam with passing conformance-kit results and explicit target limitations, captured-wire fixture replay results for the low-risk rules-projection, tracker and source-host bindings with synthetic reference provenance and no live parity claim, low-risk live-parity claim rejection in the matrix evidence check, the recorded drift-checked evidence block and unit and architecture proofs.

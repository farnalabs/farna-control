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

## Known Gaps

- The individual swap, conformance and live parity cell executions ship with their own tickets (ARCH-05 and the conformance kit binding work). This entry covers the generated matrix definition, its drift check and its meta-check.

## QA History

- 2026-12-18: Added the generated CI cell matrix definition, generator, committed cells, drift check and meta-check with unit and architecture proofs.

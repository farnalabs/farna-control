---
id: feat-core-reference-stack-tuples
prd: N/A
adr: []
code:
  - backend/src/farna/version_manifest/
  - backend/src/farna/reference_stack.py
  - scripts/generate_version_manifest_tables.py
  - docs/version-manifest.md
unit-tests:
  - backend/tests/unit/test_version_manifest.py
  - backend/tests/unit/test_reference_stack.py
  - backend/tests/unit/test_reference_stack_package_smoke.py
  - backend/tests/architecture/test_version_manifest_tables.py
  - backend/tests/architecture/test_typescript_supported_stack.py
bdd: []
depends-on:
  - feat-core-ci-cell-matrix
  - feat-core-capability-manifest
status: covered
---

# Reference Stack Tuple and Generated Supported-Stack Tables

The pinned version manifest records the named Beta reference stack with one
default binding for every closed port, a declared stack tuple and proof cells.
The generated tables in `docs/version-manifest.md` render the reference-stack
bindings (joined with each port's adapter capability manifest), the supported
stack tuples, the supported-stack tuple versions and the proof cells. A tuple
is listed as supported only when its proof cell has passed; a tuple missing an
exact version, a support window or a passing proof cell fails generation, and
each supported tuple must ship its own dedicated end-to-end test named in its
proof cell evidence (a module-level non-skipped `def test_*` function whose name
identifies the stack and whose body asserts or calls the proof).
The TypeScript with pnpm and vitest tuple ships as the v1 supported tuple with
its exact repository pins, support window, repository probe outcome and
`typescript-pnpm-vitest-base` base end-to-end proof cell, proved by the proof
receipt minted from a real pinned TypeScript toolchain execution against the
committed fixture repository; the Beta Python tuple stays in the declared
not-yet-supported table until its own proof passes.
`python -m farna.reference_stack` installs the reference stack and lists every
bound port. Infra-only surface with no UI route.

## Behaviors

- [x] The pinned version manifest records the named Beta reference stack with one default binding for every closed port and the generated reference-stack table matches the version manifest and the adapter capability manifests
      <!-- behaviour: reference-stack-tuples-01 | tests: backend/tests/unit/test_version_manifest.py::test_packaged_manifest_declares_reference_stack_for_every_closed_port, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_reference_stack_bindings_for_every_closed_port, backend/tests/architecture/test_version_manifest_tables.py::test_reference_stack_table_lists_every_closed_port_binding -->
- [x] A package smoke test installs the reference stack and lists every bound port, and the listing entry point fails closed on an invalid manifest
      <!-- behaviour: reference-stack-tuples-02 | tests: backend/tests/unit/test_reference_stack_package_smoke.py::test_package_smoke_installs_reference_stack_and_lists_each_bound_port, backend/tests/unit/test_reference_stack.py::test_install_reference_stack_binds_every_closed_port, backend/tests/unit/test_reference_stack.py::test_reference_stack_cli_main_reports_an_invalid_manifest -->
- [x] Only named versioned supported stack tuples with a passing end-to-end proof cell are listed as supported, and an unproven tuple marked supported fails validation and generation
      <!-- behaviour: reference-stack-tuples-03 | tests: backend/tests/unit/test_version_manifest.py::test_supported_stack_with_not_run_proof_cell_fails_validation, backend/tests/unit/test_version_manifest.py::test_supported_stack_without_proof_cell_fails_validation, backend/tests/unit/test_version_manifest.py::test_generated_block_reserves_supported_tables_for_passing_proof_cells, backend/tests/architecture/test_version_manifest_tables.py::test_unsupported_tuples_are_absent_from_the_supported_and_tuple_tables, backend/tests/architecture/test_version_manifest_tables.py::test_unproven_tuple_marked_supported_fails_generation -->
- [x] The supported-stack tuple table records exact versions for language, toolchain, package manager, test and lint plus a support window and proof cell, and a tuple missing any of them or using a floating version fails generation
      <!-- behaviour: reference-stack-tuples-04 | tests: backend/tests/unit/test_version_manifest.py::test_generated_block_reserves_supported_tables_for_passing_proof_cells, backend/tests/unit/test_version_manifest.py::test_generator_fails_generation_when_supported_tuple_lacks_required_evidence, backend/tests/unit/test_version_manifest.py::test_python_tuple_versions_match_repository_pins, backend/tests/unit/test_version_manifest.py::test_validate_manifest_data_rejects_non_exact_versions -->
- [x] The generated reference-stack, supported-stack and tuple tables are drift-checked against the committed output and a hand edit fails the drift check
      <!-- behaviour: reference-stack-tuples-05 | tests: backend/tests/architecture/test_version_manifest_tables.py::test_generated_tables_match_the_manifest, backend/tests/architecture/test_version_manifest_tables.py::test_hand_edited_reference_stack_binding_fails_the_drift_check, backend/tests/unit/test_version_manifest.py::test_generator_main_passes_on_real_tree_and_fails_on_hand_edit -->
- [x] The TypeScript with pnpm and vitest tuple is listed in the generated supported-stack and tuple tables with exact versions from the repository pins, a support window, the repository probe outcome, a committed TypeScript fixture proof receipt recording real pinned pnpm, vitest, eslint and TypeScript compiler execution with exit 0 and per-field provenance, and a passing base end-to-end proof cell, while the unproven Beta Python tuple remains in the declared not-yet-supported table and a supported tuple without a passing proof cell fails validation
      <!-- behaviour: reference-stack-tuples-06 | tests: backend/tests/architecture/test_typescript_supported_stack.py::test_typescript_pnpm_vitest_supported_stack_end_to_end, backend/tests/architecture/test_typescript_supported_stack.py::test_typescript_supported_stack_live_proof_reproduces_receipt, backend/tests/architecture/test_typescript_supported_stack.py::test_typescript_supported_stack_receipt_tampering_is_rejected, backend/tests/architecture/test_typescript_supported_stack.py::test_typescript_supported_stack_proof_cell_is_required_for_supported_status, backend/tests/unit/test_version_manifest.py::test_typescript_tuple_versions_match_repository_pins, backend/tests/unit/test_version_manifest.py::test_supported_stack_rows_requires_a_passing_proof_cell, backend/tests/unit/test_version_manifest.py::test_supported_stack_rows_rejects_each_missing_required_evidence_field, backend/tests/unit/test_version_manifest.py::test_supported_stack_e2e_test_gate_requires_dedicated_cited_non_skipped_test, backend/tests/unit/test_version_manifest.py::test_generator_main_rejects_supported_stack_without_end_to_end_test, backend/tests/architecture/test_version_manifest_tables.py::test_supported_stack_end_to_end_test_gate_rejects_missing_and_accepts_dedicated_test -->

Additional named supported stacks are added only with full tuple versions, support window, probe and declined outcomes and a passing proof cell, and each supported tuple ships its own dedicated, non-skipped module-level end-to-end test with a real body (assertion or call) named in its proof cell evidence.

## Known Gaps

- The Beta Python with uv and pytest tuple's base end-to-end proof cell is declared `not_run`; the tuple stays in the declared not-yet-supported table until its proof execution passes and records evidence.
- The TypeScript tuple's base end-to-end proof cell records a proof receipt from real pinned pnpm 12.31.0, vitest 5.1.2, eslint 10.17.0 and TypeScript 6.0.2 compiler execution on Node 26 against the committed fixture plus the shared reference-stack conformance kit; the governed ticket-to-PR run (WIZ-05) and the TypeScript workspace rules projection fixture (RULES-04) are recorded as unavailable in the receipt and remain separate v1 acceptance items.

## QA History

- 2026-12-21: Added the reference-stack bindings, proof-cell status, generated reference-stack/supported-stack/tuple tables, drift checks and package smoke listing.
- 2026-12-25: Added the TypeScript with pnpm and vitest supported tuple (STACK-05) with exact frontend pins, Node 26 / TypeScript 6 support window, repository probe outcome and named `repository_unrecognised` decline explaining the missing TypeScript linkage, committed TypeScript fixture and proof receipt minted by real pinned pnpm 12.30.1, vitest 5.1.2, eslint 10.17.0 and TypeScript 6.0.2 execution on Node 26 plus the shared reference-stack conformance kit, and the passing `typescript-pnpm-vitest-base` base end-to-end proof cell listed by the regenerated supported-stack tables; the governed ticket-to-PR run and TypeScript workspace rules projection remain separate v1 items.
- 2026-12-26: Aligned the TypeScript tuple, committed fixture and proof receipt to the repository's pnpm 12.31.0 pin and re-minted the receipt with real pinned pnpm 12.31.0 on Node 26.
- 2026-12-26: Gated added supported stacks on full tuple evidence and a dedicated end-to-end test named in the proof cell evidence (STACK-07).

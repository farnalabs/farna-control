---
id: feat-core-tracker-source-host-bindings
prd: N/A
adr: []
code:
  - backend/src/farna/ports/tracker.py
  - backend/src/farna/ports/source_host.py
  - backend/src/farna/reference_bindings.py
  - backend/src/farna/adapters/tracker/__init__.py
  - backend/src/farna/adapters/tracker/captured_wire.json
  - backend/src/farna/adapters/source_host/__init__.py
  - backend/src/farna/adapters/source_host/captured_wire.json
  - backend/src/farna/composition_root/tracker.py
  - backend/src/farna/composition_root/source_host.py
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/version_manifest/manifest.yaml
  - scripts/generate_version_manifest_tables.py
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py
  - backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py
  - backend/tests/unit/composition_root/test_tracker_source_host.py
  - backend/tests/unit/db/test_run_binding_snapshot.py
  - backend/tests/unit/api/test_run_capability_deltas_surface.py
  - backend/tests/unit/test_version_manifest.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-conformance-kit
  - feat-core-run-binding-snapshot
  - feat-core-reference-stack-boundary
status: covered
---

# Tracker and Source-Host Bindings

The tracker and source-host ports carry closed capability manifests and named
Beta proof bindings. The tracker port binds `linear` (required `ticket.link`,
`ticket.read` and `ticket.write`) and records the absent optional
`work_item.list` capability as a named capability delta. The source-host port
binds `github` (required `branch.create`, `commit.create`,
`pull_request.create`, `pull_request.read` and `repo.read`; optional
`repo.write`). Both named bindings are recorded in the pinned version manifest
and its generated tables. The concrete adapters live under `farna.adapters` and
are assembled only by the composition root. Captured-wire fixtures shipped with
each adapter replay through the real Linear and GitHub connectors under the
versioned conformance kit. A single-seam swap test changes one binding on the
same binding-agnostic ticket-to-PR step definition with no pipeline change and an
identical governance envelope. At mint, a missing required tracker or
source-host capability fails closed with a named `BindingRefusedError`, an
absent optional capability is recorded as a named `CapabilityDelta` with its
display row, and the immutable run binding snapshot records both named bindings.

## Behaviors

- [x] Tracker and source-host ports have closed capability manifests and conformance fixture replay with captured-wire fixtures for the named Beta bindings, and the generated version manifest names both bindings
      <!-- behaviour: tracker-source-host-bindings-01 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_linear_tracker_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_github_source_host_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_captured_wire_fixtures_replay_through_the_real_connectors, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_captured_wire_fixture_drift_fails_the_conformance_kit, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_version_manifest_names_beta_bindings_and_records_their_conformance_proof, backend/tests/unit/test_version_manifest.py::test_manifest_names_beta_proof_tracker_and_source_host_bindings, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta -->
- [x] A single-seam swap test changes the tracker or source-host binding with no pipeline definition change and an identical governance envelope
      <!-- behaviour: tracker-source-host-bindings-02 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_tracker_binding_swap_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_source_host_binding_swap_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_base_and_swapped_bindings_share_the_canonical_governance_envelope -->
- [x] A missing required tracker or source-host capability fails closed at mint with a named error naming the port, capability and adapter
      <!-- behaviour: tracker-source-host-bindings-03 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_tracker_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_source_host_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_refuses_missing_required_tracker_capability_without_adding_rows -->
- [x] An absent optional tracker or source-host capability records a named capability delta with port, adapter identity and version, capability, optional flag, reason, effect and snapshot reference, and the delta is displayed on the run detail response and the generated version-manifest capability-delta table
      <!-- behaviour: tracker-source-host-bindings-04 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_absent_optional_tracker_capability_records_named_displayed_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_fault_injected_absent_optional_source_host_capability_records_and_displays_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_default_snapshot_binds_named_beta_tracker_and_source_host_bindings, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_persists_optional_source_host_capability_delta, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_capability_deltas_helper_reads_snapshot_rows_for_display, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_build_run_response_carries_capability_deltas_display_rows, backend/tests/unit/api/test_runs_endpoint.py::test_run_response_exposes_binding_capability_deltas, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta -->

## Known Gaps

- Governed ticket-to-PR linkage and policy-gated write execution (TRK-02), ticket-to-PR idempotency (TRK-03), additional named tracker and source-host bindings and their swap cells (TRK-05), the Components page (COMP-01/COMP-02), the broader run-record UI (RUN-01), and live parity for these low-risk ports are tracked by their own tickets. The Beta bindings use captured-wire fixtures only. The REST run detail response exposes the snapshot capability deltas as display rows; the recorded capability-delta table in the generated version manifest displays the named Beta binding's optional absence.

## QA History

- 2026-12-21: Added closed tracker and source-host capability ports, the named
  Beta `linear` tracker and `github` source-host bindings, conformance fixture
  replay with captured-wire fixtures, version-manifest binding declarations and
  generated tables, mint-time fail-closed required capability refusal and optional
  capability-delta recording, the run-detail capability-delta display rows, and
  the single-seam swap proof.

---
id: feat-core-tracker-source-host-bindings
prd: N/A
adr: []
code:
  - backend/src/farna/ports/tracker.py
  - backend/src/farna/ports/source_host.py
  - backend/src/farna/reference_bindings.py
  - backend/src/farna/adapters/tracker/__init__.py
  - backend/src/farna/adapters/tracker/reference_wire_fixtures.json
  - backend/src/farna/adapters/source_host/__init__.py
  - backend/src/farna/adapters/source_host/reference_wire_fixtures.json
  - backend/src/farna/composition_root/tracker.py
  - backend/src/farna/composition_root/source_host.py
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/binding_snapshot/mint.py
  - backend/src/farna/tracker_source_host_bindings.py
  - backend/src/farna/core/controller/binding_decision.py
  - backend/src/farna/api/services/run_binding_resolution.py
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/version_manifest/manifest.yaml
  - scripts/generate_version_manifest_tables.py
  - frontend/src/views/RunDetailView.vue
  - frontend/src/locales/en-US.js
  - frontend/src/lib/api/schema.ts
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py
  - backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py
  - backend/tests/unit/composition_root/test_tracker_source_host.py
  - backend/tests/unit/db/test_run_binding_snapshot.py
  - backend/tests/unit/api/test_run_capability_deltas_surface.py
  - backend/tests/unit/core/controller/test_binding_decision.py
  - backend/tests/unit/test_version_manifest.py
  - frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts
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
`work_item.list` capability as a named capability delta whose reason and effect
come from the declared degraded mode. The source-host port binds `github`
(required `branch.create`, `commit.create`, `pull_request.create`,
`pull_request.read` and `repo.read`; optional `repo.write`). Both named bindings
are recorded in the pinned version manifest and its generated tables. The
concrete adapters live under `farna.adapters` and are assembled only by the
composition root.

The conformance fixtures stored beside each adapter are explicitly synthetic
reference wire fixtures: hand-authored request and response shapes derived from
the connector implementation and the provider API contract, with provenance that
records `recorded_from_live_provider: false` and `live_parity_claimed: false`.
They cover every required tracker operation (`read_ticket`, `write_ticket_status`,
`write_ticket_comment`, `link_ticket`) and every required or optional source-host
capability operation (`read_repository`, `read_repository_file`,
`read_pull_request`, `create_pull_request`, `create_branch`, `create_commit`,
`write_repository_file`), replay through the real connectors under the
versioned conformance kit, and assert the request method, path, body shape and
adapter response. They are not recorded live provider captures and claim no live
parity.

Production mint resolves the tracker and source-host slots only from the
frozen graph's active, graph-bound configured connectors of type `linear` and
`github`; with no such connector the slots record the honest unbound state (no
claimed capabilities and an `unbound` delta per contract capability) instead of
claiming the reference capability surface. API-created runs resolve the concrete
adapters through the composition root and pass that resolver into run creation;
core-originated runs build the same closed manifest and structural probe facts
through the neutral shared binding module (`farna.tracker_source_host_bindings`)
so the core controller's import closure stays adapter-free; the legacy-snapshot
ensure path uses the same default resolver. The configured connector's
`allowed_operations` ACL limits the capabilities the probe observes and the
adapters gate their operations with the same ACL; a restricted connector that
cannot satisfy the port's required capabilities is not selected as the slot
binding (the slot records the honest unbound state) rather than blocking
unrelated runs. Both paths feed real manifest and probe facts into the core
controller's single `decide_binding` path. A missing required capability on an
explicitly supplied binding, port or contract-version mismatch,
undeclared observed capability, or failed probe fails closed with a named
`BindingRefusedError`; an absent optional capability records a named
`CapabilityDelta` using the decision's reason and effect (including the declared
degraded-mode reason and effect when one exists). The immutable run binding
snapshot records the resolved slot, the REST run detail response exposes the
delta display rows, and the run detail page renders a "Binding capability
deltas" section labelling port, adapter, capability, requirement, reason, effect
and snapshot reference.

The single-seam swap proof runs the production run-binding snapshot builder
(`build_slot_snapshots`) with the same binding-agnostic pipeline graph definition
and swaps one slot's binding for an explicitly reference-derived test adapter. It
proves the pipeline graph definition needs no change and the resolved
capability/decision/governance fields match; the alternate adapter is a test
binding, not a second shipped named binding and not a live end-to-end cell.

## Behaviors

- [x] Tracker and source-host ports have closed capability manifests and conformance wire-fixture replay for the named Beta bindings, with explicitly synthetic reference fixture provenance (not recorded live provider captures) covering every required operation, and the generated version manifest names both bindings
      <!-- behaviour: tracker-source-host-bindings-01 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_linear_tracker_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_github_source_host_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixtures_declare_synthetic_provenance_and_cover_required_operations, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixtures_replay_through_the_real_connectors_with_method_path_shape_and_response_assertions, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixture_drift_fails_the_conformance_kit, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_real_bindings_record_reference_wire_fixtures_with_response_shapes_and_provenance, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_version_manifest_names_beta_bindings_and_records_their_conformance_proof, backend/tests/unit/test_version_manifest.py::test_manifest_names_beta_proof_tracker_and_source_host_bindings, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta -->
- [x] The single-seam swap proof runs the production run-binding snapshot builder with the same binding-agnostic pipeline graph and an alternate reference-derived test adapter, proving no pipeline graph change and identical capability decision and governance fields (not a shipped second binding or a live cell)
      <!-- behaviour: tracker-source-host-bindings-02 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_tracker_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_source_host_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_alternate_reference_derived_binding_decision_matches_the_base_binding_decision -->
- [x] Production mint resolves tracker and source-host adapters only from active graph-bound configured connectors and otherwise records honest unbound slots, and a missing required capability (or port/contract mismatch, undeclared observed capability or failed probe) fails closed with a named error through the core controller's single decision path
      <!-- behaviour: tracker-source-host-bindings-03 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_tracker_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_source_host_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_mint_uses_the_single_core_decision_for_port_mismatch_contract_mismatch_undeclared_and_probe_failure, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_refuses_missing_required_tracker_capability_without_adding_rows, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_binds_tracker_and_source_host_from_configured_connectors, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_records_unbound_when_graph_connector_is_disabled, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_fails_closed_when_bound_tracker_adapter_lacks_required_capability -->
- [x] An absent optional tracker or source-host capability records a named capability delta with the core decision's reason and the declared degraded-mode effect where declared, the run detail UI and REST response display port, adapter, capability, requirement, reason, effect and snapshot reference, and the generated version manifest displays the named Beta binding's optional absence
      <!-- behaviour: tracker-source-host-bindings-04 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_bound_snapshot_records_named_beta_tracker_and_source_host_adapters, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_absent_optional_tracker_capability_records_named_displayed_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_declared_optional_capability_not_observed_by_probe_records_not_observed_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_fault_injected_absent_optional_source_host_capability_records_and_displays_delta, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_persists_optional_source_host_capability_delta, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_capability_deltas_helper_reads_snapshot_rows_for_display, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_build_run_response_carries_capability_deltas_display_rows, backend/tests/unit/api/test_runs_endpoint.py::test_run_response_exposes_binding_capability_deltas, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders every recorded delta field with its label, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders required and unknown requirement labels distinctly, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders no section when the run exposes no capability deltas -->

## Known Gaps

- Governed ticket-to-PR linkage and policy-gated write execution (TRK-02), ticket-to-PR idempotency (TRK-03), additional named tracker and source-host bindings and their swap cells (TRK-05), the Components page (COMP-01/COMP-02), the broader run-record UI (RUN-01), and live parity for these low-risk ports are tracked by their own tickets. The Beta bindings use synthetic reference wire fixtures only; no live provider capture or live parity is claimed. The single-seam swap proof uses a reference-derived test adapter rather than a second shipped named binding. The run detail page renders the recorded capability deltas; the recorded capability-delta table in the generated version manifest displays the named Beta binding's optional absence.

## QA History

- 2026-12-21: Added closed tracker and source-host capability ports, the named
  Beta `linear` tracker and `github` source-host bindings, synthetic
  reference-provenance wire fixtures covering the required operations,
  version-manifest binding declarations and generated tables, production
  mint-time binding from graph-bound configured connectors with honest unbound
  slots, fail-closed required capability refusal and optional capability-delta
  recording through the core controller's single decision path, the run-detail
  capability-delta display section, and the single-seam swap proof through the
  production snapshot builder.

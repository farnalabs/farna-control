---
id: feat-core-run-binding-snapshot
prd: N/A
adr: []
code:
  - backend/src/farna/binding_slots.py
  - backend/src/farna/binding_snapshot/
  - backend/src/farna/binding_slots.py
  - backend/src/farna/port_contracts.py
  - backend/src/farna/db/models/run_binding_snapshot.py
  - backend/src/farna/db/migrations/versions/0384_run_binding_snapshots.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/core/pipeline_engine/executor_parts/hubs.py
  - backend/src/farna/core/pipeline_engine/executor_parts/run_execute.py
  - backend/src/farna/core/pipeline_engine/node_runner.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
unit-tests:
  - backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py
  - backend/tests/unit/db/test_run_binding_snapshot.py
  - backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py
  - backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py
  - backend/tests/integration/test_run_binding_snapshot.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-reference-stack-boundary
status: covered
---

# Immutable Run Binding Snapshot

Each run records one immutable binding snapshot row per closed port slot at
mint, before the first node executes: contract version, adapter identifier,
version and digest, manifest digest, resolved capabilities derived from the
concrete adapter interface (the execution-environment workspace baseline every
RuntimeProvider guarantees, and the concrete model-endpoint adapter interface —
never copied wholesale from the reference adapter manifest) with named capability
deltas for contract capabilities the concrete binding does not declare, the model
requested classes and identities (recorded as separate values, never joined into
one string) with per-field provenance, served identity recorded unavailable at
mint rather than fabricated until a model call observes it, and the frozen
dispatch binding configuration (model backend membership/identity including
fallback chains, eval/model-judge and correction backends, and run-level variant
overrides; frozen agent connector-grant and conformance surfaces; frozen
connector conformance surfaces). A minted row cannot be updated (DB trigger plus
ORM listener), and dispatch/resume reads the frozen snapshot for the model
backend hub, the schema-contract provider, the sandbox execution route, the
mid-run conformance capability manifest and the graph validator's model/environment
checks, so later live model backend membership/config, agent capability/connector
grant or environment-profile changes never alter a minted run. Infra-only surface
with no UI route.

## Behaviors

- [x] Each run records an immutable binding snapshot per slot with contract version, adapter identifier, version and digest, manifest digest, resolved capabilities derived from the actual bound binding with named capability deltas/degrades, and model requested classes and identities (unjoined) with per-field provenance while served identity stays unavailable at mint until observed; a minted snapshot row cannot be updated; a base-cell run shows populated fields for every slot
      <!-- behaviour: run-binding-snapshot-01 | tests: backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_base_cell_run_populates_every_slot_field, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_concrete_execution_capabilities_use_adapter_interface_not_profile_environment_caps, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_multiple_model_classes_and_identities_are_not_collapsed, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_frozen_model_backends_include_fallback_backend_entries, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_unresolved_model_backend_pin_is_not_frozen_as_resolved, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_variant_override_model_backend_is_captured_in_snapshot_without_collapsing_identities, backend/tests/unit/db/test_run_binding_snapshot.py::test_base_cell_run_records_populated_snapshot_for_every_slot, backend/tests/unit/db/test_run_binding_snapshot.py::test_snapshot_row_cannot_be_updated_after_mint, backend/tests/integration/test_run_binding_snapshot.py::test_base_cell_run_snapshots_every_slot_and_rejects_update -->
- [x] The binding snapshot is fixed before the first node executes and dispatch/resume uses the frozen snapshot for model identity, schema-contract provider, sandbox route and mid-run conformance manifest, with no late live model/agent/environment-profile resolution path reachable for a minted run
      <!-- behaviour: run-binding-snapshot-02 | tests: backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_production_seam_resolves_route_from_run_binding_snapshot, backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py::test_frozen_model_backend_overrides_changed_live_row, backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py::test_apply_frozen_model_backends_excludes_unlisted_live_rows, backend/tests/unit/pipeline_engine/test_sandbox_agent_schema_contract.py::test_schema_contract_provider_uses_frozen_snapshot_without_live_read, backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_connector_scope_grants_use_frozen_snapshot_agents, backend/tests/unit/graph_validator/test_graph_validator.py::test_model_backend_check_uses_frozen_snapshot_when_present, backend/tests/unit/graph_validator/test_graph_validator.py::test_environment_capabilities_check_uses_frozen_profile_and_agents, backend/tests/unit/core/test_guardrail_conformance_midrun.py::test_check_node_start_uses_frozen_snapshot_without_live_manifest, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_uses_frozen_model_identity_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_sandbox_dispatch_uses_frozen_profile_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_conformance_uses_frozen_snapshot_after_live_profile_changes, backend/tests/integration/test_run_binding_snapshot.py::test_schema_contract_provider_reads_frozen_backend_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_run_snapshot_freezes_model_judge_backend_for_hub -->

## Known Gaps

- Historical reads resolving purely from the snapshot after live binding removal (SNAP-02), mint-time model class resolution and gateway fallback identity handling (SNAP-03), and snapshot inclusion in the receipt and evidence chain (SNAP-05) are tracked by their own tickets.
- Served model identity is recorded unavailable at mint (and arrives as an empty list with unavailable provenance) because no model call has happened yet; recording the observed served identity is part of SNAP-03. Concrete connector-instance credentials, health and binding/ACL validation still resolve through the live connector rows at execution setup; agent runner-binding (`AgentRunnerBinding`) env injection and finalization per-agent token-budget enforcement still read live Agent/AgentRunnerBinding rows; model-backend credentials are decrypted from the live row at hub setup (the snapshot never stores secrets). The snapshot freezes model-backend membership/config/identity (including fallbacks, eval judges and correction backends), the closed slot adapter identity, and the agent capability/connector-grant/environment binding facts — not decrypted credentials.

## QA History

- 2026-12-16: Added the per-slot immutable run binding snapshot, mint-time freeze, DB immutability trigger and snapshot-driven model/sandbox dispatch with unit and real-Postgres pause/resume integration proofs.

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
version and digest, manifest digest, resolved capabilities and capability
deltas, the model requested class and identity versus served identity with
per-field provenance, and the frozen dispatch binding configuration. A minted
row cannot be updated (DB trigger plus ORM listener), and dispatch reads the
frozen snapshot for the model backend hub and the sandbox execution route
including after pause and resume, so later live configuration changes never
alter a minted run. Infra-only surface with no UI route.

## Behaviors

- [x] Each run records an immutable binding snapshot per slot with contract version, adapter identifier, version and digest, manifest digest, resolved capabilities and degrades, and model requested class and identity versus served identity with provenance; a minted snapshot row cannot be updated; a base-cell run shows populated fields for every slot
      <!-- behaviour: run-binding-snapshot-01 | tests: backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_base_cell_run_populates_every_slot_field, backend/tests/unit/db/test_run_binding_snapshot.py::test_base_cell_run_records_populated_snapshot_for_every_slot, backend/tests/unit/db/test_run_binding_snapshot.py::test_snapshot_row_cannot_be_updated_after_mint, backend/tests/integration/test_run_binding_snapshot.py::test_base_cell_run_snapshots_every_slot_and_rejects_update -->
- [x] The binding snapshot is fixed before the first node executes and dispatch uses the frozen snapshot, including after pause and resume, with no late live-resolution path reachable for a minted run
      <!-- behaviour: run-binding-snapshot-02 | tests: backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_production_seam_resolves_route_from_run_binding_snapshot, backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py::test_frozen_model_backend_overrides_changed_live_row, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_uses_frozen_model_identity_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_sandbox_dispatch_uses_frozen_profile_after_live_change -->

## Known Gaps

- Historical reads resolving purely from the snapshot after live binding removal (SNAP-02), mint-time model class resolution and gateway fallback identity handling (SNAP-03), and snapshot inclusion in the receipt and evidence chain (SNAP-05) are tracked by their own tickets.

## QA History

- 2026-12-16: Added the per-slot immutable run binding snapshot, mint-time freeze, DB immutability trigger and snapshot-driven model/sandbox dispatch with unit and real-Postgres pause/resume integration proofs.

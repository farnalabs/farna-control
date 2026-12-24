---
id: feat-core-reference-stack-boundary
prd: N/A
adr: []
delivery-tasks: []
code:
  - backend/src/farna/ports/
  - backend/src/farna/core/controller/
  - backend/src/farna/adapters/
  - backend/src/farna/composition_root/
  - backend/src/farna/core/runtime_provider/execution_environment_capabilities.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/api/db_error_handling.py
  - backend/.importlinter
  - backend/src/farna/api/routes/environment_profiles.py
  - backend/src/farna/api/services/run_application.py
  - backend/src/farna/api/mcp_tools/runs.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/pipeline_engine/node_provider_seams.py
  - backend/src/farna/connectors/shell/__init__.py
unit-tests:
  - backend/tests/architecture/test_core_adapter_boundary.py
  - backend/tests/architecture/test_import_linter_policy.py
  - backend/tests/architecture/test_composition_root_assembly.py
  - backend/tests/unit/core/controller/test_binding_decision.py
  - backend/tests/unit/composition_root/test_execution_environment.py
  - backend/tests/unit/composition_root/test_installation_bindings.py
  - backend/tests/integration/test_composition_root_mint.py
  - backend/tests/conformance/core_boundary/test_capability_decision_conformance.py
  - backend/tests/unit/api/test_environment_profiles_routes.py
  - backend/tests/unit/api/test_run_application_mint.py
bdd:
depends-on: []
status: covered
---

# Reference Stack Core Boundary

The Beta reference stack places every layer above the core controller behind a
port contract (`farna.ports`). Concrete adapters live in `farna.adapters` and are
selected and assembled only by `farna.composition_root`; the core controller
(`farna.core.controller`) decides binding eligibility from capability manifests
and probe results alone.

## Behaviors

- [x] Core imports no concrete adapter: the `core-imports-no-adapters` import-linter contract forbids `farna.core` from importing `farna.adapters` directly or indirectly, the `adapters-imported-only-by-composition-root` protected contract allows `farna.adapters` imports only from `farna.composition_root`, and the boundary contracts carry no exceptions (zero-exception ratchet)
      <!-- behaviour: reference-stack-boundary-01 | tests: backend/tests/architecture/test_core_adapter_boundary.py::test_boundary_contract_passes_on_repository_tree, backend/tests/architecture/test_core_adapter_boundary.py::test_negative_control_core_importing_adapter_fails_contract, backend/tests/architecture/test_core_adapter_boundary.py::test_negative_control_adapter_imported_outside_composition_root_fails, backend/tests/architecture/test_core_adapter_boundary.py::test_boundary_contracts_carry_no_exceptions -->
- [x] Core binding decisions use capability manifests and probe results only: `decide_binding` never reads adapter identity, an identity alias and a renamed fault-injecting adapter produce identical decisions for the same manifest, and the core controller scanner rejects identity tokens
      <!-- behaviour: reference-stack-boundary-02 | tests: backend/tests/architecture/test_core_adapter_boundary.py::test_core_controller_consults_no_identity_token, backend/tests/conformance/core_boundary/test_capability_decision_conformance.py::test_identity_alias_produces_identical_core_decisions -->
- [x] Composition root owns binding selection and assembly at mint: `farna.composition_root.selection` is the sole production caller of runtime-provider hub binding selection (`RuntimeProviderHub.resolve` and registration lookups), `mint_installation_bindings` in `farna.composition_root.installation` selects and assembles every bound slot, and every run-creation origin converging on `create_run` passes its shared mint gate: a profile-less snapshot resolves the default `e2b` execution-environment route and fails closed with `UnboundSlotError` naming the slot and requirement only when that default provider is not configured or the hub cannot be built, while a non-UUID profile id, a missing profile row, or a provider the hub cannot resolve raises `UnboundSlotError` naming the slot and requirement, and a capability-ineligible bound provider raises `BindingRefusedError` naming the refusal and missing capabilities, with matching 409 refusals on REST surfaces, while the bound-provider sandbox dispatch route resolution stays a second fail-closed backstop before any sandbox job starts; adapter imports, adapter assembly calls and hub binding selection occur only in the composition root
      <!-- behaviour: reference-stack-boundary-03 | tests: backend/tests/integration/test_composition_root_mint.py::test_run_creation_mint_rejects_unbound_required_slot_before_any_run_or_job_exists, backend/tests/integration/test_composition_root_mint.py::test_job_dispatch_route_fails_closed_on_unbound_required_slot_naming_slot_and_requirement, backend/tests/integration/test_composition_root_mint.py::test_profile_less_installation_without_a_default_provider_is_rejected_at_mint_before_any_run_or_job_exists, backend/tests/integration/test_composition_root_mint.py::test_profile_less_pipeline_resolves_the_default_e2b_route_at_mint, backend/tests/unit/composition_root/test_installation_bindings.py::test_mint_assembles_bound_execution_environment_slot, backend/tests/unit/composition_root/test_installation_bindings.py::test_mint_rejects_unbound_required_slot_from_real_hub_naming_slot_and_requirement, backend/tests/unit/api/test_run_application_mint.py::test_mint_run_installation_bindings_resolves_the_default_e2b_route_for_a_profile_less_snapshot, backend/tests/unit/api/test_run_application_mint.py::test_mint_run_installation_bindings_rejects_a_profile_less_snapshot_without_a_default_provider, backend/tests/architecture/test_composition_root_assembly.py::test_only_composition_root_imports_concrete_adapters, backend/tests/architecture/test_composition_root_assembly.py::test_only_composition_root_assembles_concrete_adapters, backend/tests/architecture/test_composition_root_assembly.py::test_only_composition_root_selects_runtime_provider_bindings -->

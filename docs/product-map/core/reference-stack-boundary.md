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
  - backend/.importlinter
  - backend/src/farna/api/routes/environment_profiles.py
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
- [x] Composition root owns binding selection and assembly at mint: `mint_installation_bindings` assembles every bound slot in `farna.composition_root` and refuses an installation with an unbound required slot via `UnboundSlotError` naming the slot and requirement before any job starts, while adapter imports and adapter assembly calls occur only in the composition root
      <!-- behaviour: reference-stack-boundary-03 | tests: backend/tests/integration/test_composition_root_mint.py::test_missing_required_binding_fails_at_mint_before_any_job_starts, backend/tests/unit/composition_root/test_installation_bindings.py::test_mint_assembles_bound_execution_environment_slot, backend/tests/unit/composition_root/test_installation_bindings.py::test_mint_rejects_unbound_required_slot_naming_slot_and_requirement, backend/tests/architecture/test_composition_root_assembly.py::test_only_composition_root_imports_concrete_adapters, backend/tests/architecture/test_composition_root_assembly.py::test_only_composition_root_assembles_concrete_adapters -->

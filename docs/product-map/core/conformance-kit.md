---
id: feat-core-conformance-kit
prd: N/A
adr: []
code:
  - backend/src/farna/core/conformance_kit/
  - backend/src/farna/core/capability_manifest/
  - backend/src/farna/composition_root/execution_environment.py
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_kit_runner.py
  - backend/tests/unit/core/conformance_kit/test_registration.py
  - backend/tests/unit/core/conformance_kit/test_kit_conformance.py
  - backend/tests/unit/core/conformance_kit/test_contract_compat.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-reference-stack-boundary
status: covered
---

# Versioned Conformance Kit and Adapter Registration Gate

The versioned conformance kit runs one component list against every adapter under
test, real or fault-injecting fake: capability probe, canonical governance-envelope
diff, per-field provenance table, fault battery, edge battery, captured-wire
fixtures and negative controls. The execution-environment projection derives its
manifest, observed capabilities, governance envelope, provenance records, real
binding-refusal fault outcomes, probe/binding edge outcomes and live wire replays
from the real `RuntimeProviderAdapter` and its provider; the fault-injecting fake
starts from a conforming fake provider and injects one concrete defect into each of
the six adapter-output components, and the kit rejects those components. Each result
records the kit contract version,
port contract version, adapter digest and manifest digest. Contract versions are
additive within a major version: a minor-version adapter passes the kit against the
base contract, and a major-version mismatch fails closed with a named error naming
the port, contract version and adapter. Adapter registration is gated on a stored
passing kit result for a compatible contract version, adapter digest and kit
contract version; a changed adapter digest without a fresh passing result blocks
registration with a named error. Infra-only surface with no UI route.

## Behaviors

- [x] The kit runner executes the full component list against an adapter under test
      <!-- behaviour: conformance-kit-01 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_runner_executes_full_component_list, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_runner_records_failing_components_and_diagnostics, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_negative_controls_component_passes_for_reference_adapter -->
- [x] A real adapter and its fault-injecting fake run the same conformance suite
      <!-- behaviour: conformance-kit-02 | tests: backend/tests/unit/core/conformance_kit/test_kit_conformance.py::test_real_adapter_and_fake_run_the_same_suite -->
- [x] The conformance kit is versioned and its result records the adapter digest and contract version
      <!-- behaviour: conformance-kit-03 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_runner_result_digest_changes_with_recorded_result, backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_stores_kit_contract_version_result_and_digest -->
- [x] Adapter registration requires a stored passing kit result for a compatible contract version
      <!-- behaviour: conformance-kit-04 | tests: backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_requires_stored_passing_kit_result, backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_requires_complete_and_manifest_matching_kit_result -->
- [x] Adapter registration stores kit contract version, kit result and adapter digest, and changing the adapter digest without a fresh passing kit result blocks registration
      <!-- behaviour: conformance-kit-05 | tests: backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_stores_kit_contract_version_result_and_digest, backend/tests/unit/core/conformance_kit/test_registration.py::test_changing_adapter_digest_without_fresh_passing_kit_result_blocks_registration, backend/tests/unit/core/conformance_kit/test_kit_conformance.py::test_real_adapter_passing_kit_result_registers_adapter_manifest -->
- [x] Contract versions are additive within a major version so a minor-version adapter passes the kit against the base contract
      <!-- behaviour: conformance-kit-06 | tests: backend/tests/unit/core/conformance_kit/test_contract_compat.py::test_minor_version_adapter_passes_kit_against_base_contract, backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_accepts_minor_version_adapter_with_passing_kit_result -->
- [x] A major-version contract mismatch fails closed with a named error naming the port, contract version and adapter
      <!-- behaviour: conformance-kit-07 | tests: backend/tests/unit/core/conformance_kit/test_contract_compat.py::test_major_version_mismatch_fails_closed_with_named_error, backend/tests/unit/core/conformance_kit/test_registration.py::test_registration_blocks_incompatible_major_contract_version -->

## Known Gaps

- Redaction and credential-leak conformance checks and the remaining negative-control mutations for CONF-02 ship with their own ticket.
- Concrete reference-stack adapters are registered by the binding tickets that follow.

## QA History

- 2026-12-16: Added the versioned conformance kit runner, component checks, negative-control self-check and adapter registration gate with unit and real-adapter conformance proofs. Real-adapter proofs execute in the CI unit suite and derive their component outputs from the real adapter; the fault-injecting fake injects a concrete defect per component so every faulted component fails the kit.
- 2026-12-18: Added the contract-version compatibility policy proof: a minor-version adapter passes the kit against the base contract and a major-version mismatch fails closed with a named error naming the port, contract version and adapter.

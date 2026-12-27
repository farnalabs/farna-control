---
id: feat-core-capability-manifest
prd: N/A
adr: []
code:
  - backend/src/farna/core/capability_manifest/contracts.py
  - backend/src/farna/core/capability_manifest/errors.py
  - backend/src/farna/core/capability_manifest/manifest.py
  - backend/src/farna/core/capability_manifest/conformance.py
  - backend/src/farna/core/runtime_provider/execution_environment_capabilities.py
  - backend/src/farna/adapters/execution_environment/__init__.py
  - backend/src/farna/composition_root/execution_environment.py
  - backend/src/farna/execution_environment_capabilities.py
unit-tests:
  - backend/tests/unit/core/capability_manifest/test_capability_manifest.py
  - backend/tests/unit/core/capability_manifest/test_capability_conformance.py
  - backend/tests/unit/composition_root/test_execution_environment.py
  - backend/tests/conformance/core_boundary/test_capability_decision_conformance.py
bdd: []
depends-on: []
status: covered
---

# Capability Manifest and Contract-Version Fail-Closed

Closed, versioned capability manifests for every port above the core controller
(agent runtime, model endpoint, execution environment, rules projection, policy
decision, policy enforcement, tracker and source host). Each manifest declares
the port, contract version, adapter identity/version/digest, required and
optional capabilities, degraded modes, configuration schema, credential
requirements, governance events, licence metadata and proof references. Contract
versions are additive within a major version, so a minor-version adapter is
compatible with the base contract. Unknown capability names, malformed contract
versions and incompatible major contract versions fail closed with named errors
naming the port, contract version and adapter. Infra-only surface with no UI
route. The execution-environment adapter exposes this same closed manifest for
the runtime-provider port: workspace creation, execution, file read/write and
teardown are required capabilities, `log.tail` and `isolation.enforce` are
provider-declared optional capabilities (absent optional capabilities record a
named capability delta), and the capability probe covers each required
capability.

## Behaviors

- [x] Capability manifest schema round-trips JSON serialisation preserving all fields and canonical digest
      <!-- behaviour: capability-manifest-01 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_manifest_schema_round_trip_preserves_fields_and_digest -->
- [x] Unknown capability names are rejected with a named error naming port, contract version and adapter
      <!-- behaviour: capability-manifest-02 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_unknown_capability_is_rejected_with_named_context -->
- [x] Unknown contract versions are rejected with a named error naming port, contract version and adapter
      <!-- behaviour: capability-manifest-03 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_unknown_contract_version_is_rejected_with_named_context -->
- [x] A manifest with a newer major contract version is refused before mint with a named error
      <!-- behaviour: capability-manifest-04 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_newer_major_contract_version_refuses_before_mint -->
- [x] The conformance capability probe runs for every registered port and passes on the reference manifest
      <!-- behaviour: capability-manifest-05 | tests: backend/tests/unit/core/capability_manifest/test_capability_conformance.py::test_every_registered_port_has_a_contract_and_passing_probe -->
- [x] The capability probe rejects a fake that claims a capability it does not exercise
      <!-- behaviour: capability-manifest-06 | tests: backend/tests/unit/core/capability_manifest/test_capability_conformance.py::test_probe_rejects_fake_claiming_unexercised_capability -->
- [x] Missing required capability fails closed at mint while optional absence records a named capability delta
      <!-- behaviour: capability-manifest-07 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_capability_delta_records_optional_absence, backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_prepare_for_mint_requires_requested_capabilities -->
- [x] A minor contract version within the supported major version is additive and compatible with the base contract
      <!-- behaviour: capability-manifest-08 | tests: backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_minor_contract_version_within_major_is_compatible, backend/tests/unit/core/capability_manifest/test_capability_manifest.py::test_contract_version_compatibility_is_additive_within_a_major_version, backend/tests/unit/core/capability_manifest/test_capability_conformance.py::test_probe_accepts_minor_version_adapter_against_the_base_contract -->
- [x] Runtime adapters expose a closed execution-environment capability manifest per contract version covering workspace creation, execution, file operations, teardown and provider-declared optional capabilities such as log tail; an unknown capability, unknown contract version or incompatible major version is rejected with a named error naming the port, contract version and adapter, the capability probe covers each required capability and refuses its absence, and identity-alias runtime adapters produce identical core decisions
      <!-- behaviour: capability-manifest-09 | tests: backend/tests/unit/composition_root/test_execution_environment.py::test_runtime_adapter_exposes_closed_capability_manifest, backend/tests/unit/composition_root/test_execution_environment.py::test_execution_environment_manifest_rejects_unknown_capability_with_named_error, backend/tests/unit/composition_root/test_execution_environment.py::test_execution_environment_manifest_rejects_unknown_and_incompatible_contract_versions, backend/tests/unit/composition_root/test_execution_environment.py::test_runtime_provider_adapter_manifest_rejects_incompatible_contract_version, backend/tests/unit/composition_root/test_execution_environment.py::test_capability_probe_covers_each_required_capability_and_refuses_its_absence, backend/tests/unit/composition_root/test_execution_environment.py::test_execution_environment_manifest_covers_log_tail_and_records_optional_delta, backend/tests/conformance/core_boundary/test_capability_decision_conformance.py::test_identity_alias_runtime_provider_adapters_produce_identical_core_decisions -->

## Known Gaps

- Concrete adapter manifests for the remaining Beta reference-stack ports are registered by the binding tickets that follow this contract schema. The execution-environment, agent-runtime (`local-process-runtime`), model-endpoint (`loopback-http-model-endpoint`), tracker (`linear`, `jira`), source-host (`github`, `gitlab`) and rules-projection (`python-workspace-rules`) manifests are registered.

## QA History

- 2026-12-15: Added the closed manifest schema, named fail-closed contract errors, port contracts and conformance capability probe with unit proofs.
- 2026-12-18: Aligned the contract-version policy: minor versions are additive and compatible within a major version, while a major-version mismatch fails closed with a named error naming the port, contract version and adapter.
- 2026-12-22: Registered the closed rules-projection manifest (`python-workspace-rules`) with its version-manifest proof.
- 2026-12-22: Exposed the validated closed execution-environment runtime capability manifest, named contract-version/capability refusals, per-required-capability probe proofs, optional log-tail capability delta recording and runtime adapter identity-alias conformance decisions.

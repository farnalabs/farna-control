---
id: feat-core-capability-manifest
prd: N/A
adr: []
code:
  - backend/src/farna/core/capability_manifest/contracts.py
  - backend/src/farna/core/capability_manifest/errors.py
  - backend/src/farna/core/capability_manifest/manifest.py
  - backend/src/farna/core/capability_manifest/conformance.py
unit-tests:
  - backend/tests/unit/core/capability_manifest/test_capability_manifest.py
  - backend/tests/unit/core/capability_manifest/test_capability_conformance.py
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
requirements, governance events, licence metadata and proof references. Unknown
capability names, unknown contract versions and incompatible major contract
versions fail closed with named errors naming the port, contract version and
adapter. Infra-only surface with no UI route.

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

## Known Gaps

- Concrete adapter manifests for the Beta reference stack are registered by the binding tickets that follow this contract schema.

## QA History

- 2026-12-15: Added the closed manifest schema, named fail-closed contract errors, port contracts and conformance capability probe with unit proofs.

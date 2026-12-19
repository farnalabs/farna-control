---
id: feat-core-provenance
prd: N/A
adr: []
code:
  - backend/src/farna/core/capability_manifest/provenance.py
  - backend/src/farna/core/capability_manifest/errors.py
  - backend/src/farna/core/capability_manifest/__init__.py
unit-tests:
  - backend/tests/unit/core/capability_manifest/test_provenance.py
  - backend/tests/unit/core/capability_manifest/test_provenance_conformance.py
bdd: []
depends-on: [feat-core-capability-manifest]
status: covered
---

# Provenance Classes and Adapter-Owned Facts

Per-field provenance records for the Beta reference stack distinguish four
classes that never collapse: observed, derived with a named method, reported
with an author, and unavailable with a reason. Schema validation rejects a
record that drops the discriminator its class requires or carries another
class's discriminator. Adapter-owned facts are validated at mint: a missing
required fact fails closed with a named error naming the port, contract
version, adapter and fact; a missing optional fact is recorded as unavailable
with a reason and is never zero-filled or labelled observed. Infra-only surface
with no UI route.

## Behaviors

- [x] Each per-field provenance record carries exactly one of the four classes and validates its required metadata
      <!-- behaviour: provenance-01 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_each_provenance_class_validates_with_required_metadata -->
- [x] Schema validation rejects a collapsed provenance record: derived without a method, reported without an author, unavailable without a reason, or a class carrying another class's discriminator
      <!-- behaviour: provenance-02 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_collapsed_provenance_record_is_rejected -->
- [x] A negative conformance case proves a collapsed adapter field is rejected with a named error
      <!-- behaviour: provenance-03 | tests: backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_collapsed_field_is_rejected -->
- [x] A missing required adapter-owned fact fails closed at mint with a named error naming port, contract version, adapter and fact
      <!-- behaviour: provenance-04 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_missing_required_adapter_fact_fails_closed_at_mint, backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_missing_required_fact_fails_closed_at_mint -->
- [x] A missing optional adapter-owned fact records unavailable provenance with a reason and is never a zero value labelled observed
      <!-- behaviour: provenance-05 | tests: backend/tests/unit/core/capability_manifest/test_provenance.py::test_missing_optional_adapter_fact_records_unavailable_with_reason, backend/tests/unit/core/capability_manifest/test_provenance_conformance.py::test_negative_control_adapter_missing_optional_fact_records_unavailable -->

## Known Gaps

- Governance-envelope equality across bindings (PROV-02), provenance rendering across API and evidence surfaces (PROV-04) and optional capability deltas (PROV-05) are tracked by their own tickets.

## QA History

- 2026-12-16: Added per-field provenance record schema, collapsed-record validation and adapter-owned fact minting with unit and conformance proofs.

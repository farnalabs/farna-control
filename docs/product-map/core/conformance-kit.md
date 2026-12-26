---
id: feat-core-conformance-kit
prd: N/A
adr: []
code:
  - backend/src/farna/core/conformance_kit/
  - backend/src/farna/core/capability_manifest/
  - backend/src/farna/composition_root/execution_environment.py
  - backend/src/farna/composition_root/conformance_wire_replay.py
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_kit_runner.py
  - backend/tests/unit/core/conformance_kit/test_registration.py
  - backend/tests/unit/core/conformance_kit/test_kit_conformance.py
  - backend/tests/unit/core/conformance_kit/test_contract_compat.py
  - backend/tests/unit/core/conformance_kit/test_conformance_wire_replay.py
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-reference-stack-boundary
status: covered
---

# Versioned Conformance Kit and Adapter Registration Gate

The versioned conformance kit runs one component list against every adapter under
test, real or fault-injecting fake: capability probe, canonical governance-envelope
diff (field-exact comparison of schema, event identifiers, names, types and causal
identifiers, policy decisions, audit events, provenance labels, identifiers, causal
order and redaction markers against the port contract-reference envelope; only
supplied event-name order is normalized at envelope build time), per-field provenance table, fault battery, edge battery, wire fixtures
(the kit's captured-wire component; the tracker, source-host and
rules-projection bindings supply explicitly synthetic reference wire fixtures
with provenance, not recorded live captures), redaction and credential checks and negative controls. The execution-environment projection derives its
manifest, observed capabilities, governance envelope, provenance records, real
binding-refusal fault outcomes, probe/binding edge outcomes and live wire replays
from the real `RuntimeProviderAdapter` and its provider; the fault-injecting fake
starts from a conforming fake provider and injects one concrete defect into each of
the seven adapter-output components, and the kit rejects those components. The
redaction and credential component rejects a credential leaked into an event field
or an error message while allowing redaction markers and short ordinary Bearer
prose words; provenance validation requires observed-field backing for observed
records and rejects an observed record whose field is not backed by an observed
fact (a zero-filled missing fact).
Negative controls inject each CONF-02 violation (zero-filled provenance, renamed
event name, dropped causal identifier, reordered causal records, leaked
credential, claimed absent capability) plus the per-component defects and each
mutation must fail the kit with a named diagnostic; each control is itself
mutation-tested so a kit component that cannot fail is detected. Each result
records the kit contract version,
port contract version, adapter digest and manifest digest. Contract versions are
additive within a major version: a minor-version adapter passes the kit against the
base contract, and a major-version mismatch fails closed with a named error naming
the port, contract version and adapter. Adapter registration is gated on a stored
passing kit result for a compatible contract version, adapter digest and kit
contract version; a changed adapter digest without a fresh passing result blocks
registration with a named error, and a deliberately broken fake cannot register or
claim capability support before a recorded passing proof. Infra-only surface with no UI route.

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
- [x] Redaction and credential checks reject a credential leaked in an event field or an error message
      <!-- behaviour: conformance-kit-08 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_redaction_and_credential_check_passes_for_reference_adapter, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_redaction_check_rejects_credential_in_event_field, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_redaction_check_rejects_credential_in_error_message -->
- [x] Mutation negative controls cover every CONF-02 violation and each fails the kit with a named diagnostic
      <!-- behaviour: conformance-kit-09 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_negative_controls_cover_every_conf_02_violation_with_named_diagnostics -->
- [x] Each negative control is mutation-tested so a kit component that cannot fail is detected
      <!-- behaviour: conformance-kit-10 | tests: backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_each_negative_control_detects_a_kit_component_that_cannot_fail, backend/tests/unit/core/conformance_kit/test_kit_runner.py::test_negative_controls_component_detects_a_control_that_is_not_rejected -->
- [x] A deliberately broken fake cannot pass kit registration or claim capability support before a recorded passing proof
      <!-- behaviour: conformance-kit-11 | tests: backend/tests/unit/core/conformance_kit/test_kit_conformance.py::test_deliberately_broken_fake_cannot_pass_kit_registration -->

## Known Gaps

- Concrete adapters for the remaining ports are registered by the binding tickets that follow. The execution-environment, agent-runtime (`local-process-runtime`, local-subprocess live target), model-endpoint (`loopback-http-model-endpoint`, loopback HTTP live target), tracker (`linear`, with synthetic reference wire fixtures), source-host (`github`, with synthetic reference wire fixtures) and rules-projection (`python-workspace-rules`, with synthetic reference wire fixtures) adapters are registered; the agent-runtime and model-endpoint bindings are recorded as additional named bindings and the low-risk tracker (`linear`, `jira`), source-host (`github`, `gitlab`) and rules-projection bindings use synthetic reference fixtures, not recorded live captures, and claim no live parity. Their captured-wire fixture replay (`backend/src/farna/composition_root/conformance_wire_replay.py`) replays each synthetic fixture set through the real adapters and connectors when the CI matrix check and architecture suite run, and `scripts/generate_ci_cell_matrix.py --write` records the results in `docs/ci-cell-matrix.md` without a live provider call or live parity claim.

## QA History

- 2026-12-25: Added captured-wire fixture replay for the low-risk rules-projection, tracker (`linear`, `jira`) and source-host (`github`, `gitlab`) bindings through the real adapters and connectors, recording deterministic synthetic-fixture replay results with no live parity claim in the CI cell matrix evidence; unit and architecture proofs reject drift and low-risk live parity claims.

- 2026-12-18: Added the redaction and credential conformance check, zero-fill provenance validation, the full CONF-02 negative-control mutation set (renamed event, dropped and reordered causal records, zero-filled and collapsed provenance, credential leak in event field and error message, capability overclaim), per-control mutation tests and the broken-fake registration refusal proof.

- 2026-12-16: Added the versioned conformance kit runner, component checks, negative-control self-check and adapter registration gate with unit and real-adapter conformance proofs. Real-adapter proofs execute in the CI unit suite and derive their component outputs from the real adapter; the fault-injecting fake injects a concrete defect per component so every faulted component fails the kit.
- 2026-12-18: Added the contract-version compatibility policy proof: a minor-version adapter passes the kit against the base contract and a major-version mismatch fails closed with a named error naming the port, contract version and adapter.

---
id: feat-core-policy-decision-boundary
prd: N/A
adr: []
code:
  - backend/src/farna/core/policy_bundle/
  - backend/src/farna/core/policy_decision/
  - backend/src/farna/core/policy_enforcement/
  - backend/src/farna/db/models/policy_decision.py
  - backend/src/farna/db/migrations/versions/0389_policy_decisions.py
unit-tests:
  - backend/tests/architecture/test_policy_decision_boundary.py
  - backend/tests/integration/test_policy_decision_control_plane.py
  - backend/tests/unit/core/bundled_runner/test_policy_gate.py
  - backend/tests/unit/core/policy_bundle/test_policy_bundle.py
  - backend/tests/unit/core/policy_decision/test_control_plane.py
  - backend/tests/unit/core/policy_decision/test_policy_decision_point.py
  - backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py
  - backend/tests/unit/db/test_journey_create_run.py
bdd: []
depends-on: []
status: covered
---

# Policy Decision Point and Enforcement Point Split

The policy decision point in the control plane owns policy authoring, policy
decisions and their evidence. It records each decision with the policy bundle
identity, version and canonical digest in the `policy_decisions` table. The
thin policy enforcement point in the runtime or runner consumes a read-only or
baked policy bundle and applies only a control-plane outcome bound to that exact
bundle version and digest. It performs no policy authoring and owns no policy
decision store. This infra-only surface has no UI route.

## Behaviors

- [x] The control-plane policy decision point records a policy decision with the policy bundle identity, version and digest, and the recorded row stays unchanged when a later bundle version differs
      <!-- behaviour: policy-decision-boundary-01 | tests: backend/tests/integration/test_policy_decision_control_plane.py::test_control_plane_records_policy_decision_with_bundle_version_and_digest -->
- [x] The enforcement point performs no policy authoring or decision ownership and imports only the read-only policy bundle contract
      <!-- behaviour: policy-decision-boundary-02 | tests: backend/tests/architecture/test_policy_decision_boundary.py::test_enforcement_point_performs_no_policy_authoring_or_decision_ownership, backend/tests/architecture/test_policy_decision_boundary.py::test_enforcement_point_imports_only_read_only_bundle_contract, backend/tests/architecture/test_policy_decision_boundary.py::test_architecture_scanners_reject_authoring_and_decision_ownership -->
- [x] The baked policy bundle consumed by the enforcement point is read-only and rejects assignment or tampering
      <!-- behaviour: policy-decision-boundary-03 | tests: backend/tests/architecture/test_policy_decision_boundary.py::test_baked_policy_bundle_is_read_only, backend/tests/unit/core/policy_bundle/test_policy_bundle.py::test_parse_rejects_tampered_digest -->
- [x] The enforcement point applies a control-plane outcome only when it matches the baked bundle version and digest and agrees with the bundle rule effect, and fails closed otherwise
      <!-- behaviour: policy-decision-boundary-04 | tests: backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py::test_enforcement_point_fails_closed_on_outcome_bundle_mismatch, backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py::test_enforcement_point_applies_matching_control_plane_outcome, backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py::test_enforcement_point_fails_closed_when_outcome_disagrees_with_bundle, backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py::test_enforcement_point_fails_closed_on_unlisted_action_allow -->
- [x] Policy evaluation fails closed to deny when no authored bundle rule matches the requested action
      <!-- behaviour: policy-decision-boundary-05 | tests: backend/tests/unit/core/policy_decision/test_policy_decision_point.py::test_evaluate_defaults_to_deny_when_no_rule_matches -->
- [x] The run-mint control-plane path records a policy decision for every run created, bound to the authored control-plane bundle version and digest
      <!-- behaviour: policy-decision-boundary-06 | tests: backend/tests/unit/db/test_journey_create_run.py::test_create_run_records_control_plane_policy_decision, backend/tests/unit/core/policy_decision/test_control_plane.py::test_record_run_dispatch_policy_decision_records_bundle_identity_and_digest, backend/tests/integration/test_policy_decision_control_plane.py::test_run_mint_decision_surfaces_through_enforcement_read -->
- [x] The runner dispatch path enforces the recorded control-plane outcome against the read-only baked policy bundle before a job starts, failing closed when the decision is absent, mismatched or denied
      <!-- behaviour: policy-decision-boundary-07 | tests: backend/tests/unit/core/bundled_runner/test_policy_gate.py::test_runner_dispatch_enforces_recorded_control_plane_allow_decision, backend/tests/unit/core/bundled_runner/test_policy_gate.py::test_runner_dispatch_fails_closed_without_a_control_plane_decision, backend/tests/unit/core/bundled_runner/test_policy_gate.py::test_runner_dispatch_fails_closed_on_bundle_mismatch, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_bundled_runner_node_fails_closed_without_policy_decision, backend/tests/integration/test_policy_decision_control_plane.py::test_run_mint_decision_surfaces_through_enforcement_read, backend/tests/integration/test_policy_decision_control_plane.py::test_enforcement_fails_closed_on_bundle_version_and_digest_mismatch -->

## Known Gaps

- The run-mint control-plane path records a policy decision for every created run and the Bundled Runner dispatch path enforces it against the read-only baked policy bundle. The legacy E2B sandbox route does not yet call the enforcement point; runner-image policy bundle bake, pinning the bundle digest in the run snapshot and in-container enforcement (including rejection of writes to the bundle) are delivered by the follow-on FLOOR requirements.

## QA History

- 2026-12-15: Added the control-plane policy decision point, read-only policy bundle contract, thin enforcement point, policy_decisions persistence and proofs; wired the run-mint decision recording and Bundled Runner enforcement call sites with unit proofs.

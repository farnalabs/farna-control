---
id: feat-core-policy-decision-boundary
prd: N/A
adr: []
code:
  - backend/src/farna/floor_components.py
  - backend/src/farna/core/policy_bundle/
  - backend/src/farna/policy_bundle_pin.py
  - backend/src/farna/core/policy_decision/
  - backend/src/farna/core/policy_enforcement/
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/core/bundled_runner/policy_gate.py
  - backend/src/farna/core/bundled_runner/policy_bundle_guard.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/pipeline_engine/node_sandbox_commands.py
  - backend/src/farna/core/pipeline_engine/sandbox_agent/entrypoint.py
  - backend/src/farna/core/pipeline_engine/error_codes.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/api/db_error_handling.py
  - backend/src/farna/db/models/policy_decision.py
  - backend/src/farna/db/migrations/versions/0389_policy_decisions.py
unit-tests:
  - backend/tests/architecture/test_floor_fail_closed_boundary.py
  - backend/tests/architecture/test_policy_decision_boundary.py
  - backend/tests/integration/test_floor_fail_closed.py
  - backend/tests/integration/test_policy_decision_control_plane.py
  - backend/tests/integration/test_policy_bundle_immutability.py
  - backend/tests/unit/core/test_floor_components.py
  - backend/tests/unit/core/bundled_runner/test_policy_gate.py
  - backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py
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
identity, version and canonical digest in the `policy_decisions` table. The run
binding snapshot pins the read-only baked control-plane policy bundle in its
`policy_decision` and `policy_enforcement` slots (identity, version, canonical
digest and read-only marker), and changing the baked bundle later leaves the
historical snapshot and decision rows unchanged while dispatch fails closed on
the pin mismatch. The thin policy enforcement point in the runtime or runner
accepts only a read-only or baked bundle and applies only a control-plane
outcome bound to that exact bundle version and digest. It performs no policy
authoring and owns no policy decision store. The runner provisions the bundle
into the job workspace as a read-only artefact, refuses runner-managed writes to
the protected path and re-verifies mode and digest before and after the job
command; a modification or replacement that lands is recorded as a
`policy.violation.recorded` audit event and fails the node closed. This is an
in-container artefact control, not host-compromise protection. This infra-only
surface has no UI route.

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
- [x] The policy bundle used by the enforcement point is pinned in the run binding snapshot and its digest is recorded with policy decisions; changing the bundle does not alter the historical snapshot or decision record and dispatch fails closed on the pin mismatch
      <!-- behaviour: policy-decision-boundary-08 | tests: backend/tests/integration/test_policy_bundle_immutability.py::test_snapshot_and_decision_pin_bundle_and_changed_bundle_leaves_history_unchanged, backend/tests/unit/core/bundled_runner/test_policy_gate.py::test_runner_dispatch_fails_closed_when_baked_bundle_changes_after_mint, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_policy_slots_pin_the_bundle_identity_and_digest, backend/tests/unit/core/policy_decision/test_control_plane.py::test_control_plane_policy_pin_matches_authored_and_baked_bundle -->
- [x] The enforcement point accepts only a read-only or baked policy bundle; job-container write or replace attempts are denied by the read-only artefact, runner-managed writes to the protected path are refused, and any landed modification or replacement is detected, rejected and recorded as a `policy.violation.recorded` audit event
      <!-- behaviour: policy-decision-boundary-09 | tests: backend/tests/integration/test_policy_bundle_immutability.py::test_job_container_write_and_replace_attempts_are_rejected_and_recorded, backend/tests/unit/core/policy_enforcement/test_policy_enforcement.py::test_enforcement_point_rejects_invalid_outcome_and_non_baked_bundle, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_context_file_targeting_policy_bundle_is_refused_before_exec -->
- [x] Removal of the policy decision point fails closed at mint with the named failure code `floor.policy_decision_point_absent` and one sentence, refusing the run before any run row or job exists
      <!-- behaviour: policy-decision-boundary-10 | tests: backend/tests/integration/test_floor_fail_closed.py::test_policy_decision_point_absence_fails_closed_at_mint_before_any_job_starts, backend/tests/integration/test_floor_fail_closed.py::test_rest_run_creation_refuses_absent_policy_decision_point_with_named_code_and_sentence, backend/tests/unit/core/test_floor_components.py::test_removing_each_component_raises_named_failure_code_and_one_sentence, backend/tests/architecture/test_floor_fail_closed_boundary.py::test_run_mint_creation_requires_every_floor_component_before_insert -->
- [x] Removal of the policy enforcement point fails closed at mint and at dispatch with the named failure code `floor.policy_enforcement_point_absent` and one sentence before any job starts or continues
      <!-- behaviour: policy-decision-boundary-11 | tests: backend/tests/integration/test_floor_fail_closed.py::test_policy_enforcement_point_absence_fails_closed_at_mint_and_before_dispatch_continues, backend/tests/unit/core/test_floor_components.py::test_enforce_runner_dispatch_policy_refuses_absent_enforcement_point_before_db_read, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_bundled_runner_node_fails_closed_before_any_job_when_floor_component_absent, backend/tests/architecture/test_floor_fail_closed_boundary.py::test_policy_gate_requires_the_enforcement_point_and_env_builder_the_egress_mediator -->
- [x] Removal of the egress mediator fails closed at mint and at dispatch with the named failure code `floor.egress_mediator_absent` and one sentence before any job starts, with no unmediated fallback
      <!-- behaviour: policy-decision-boundary-12 | tests: backend/tests/integration/test_floor_fail_closed.py::test_egress_mediator_absence_fails_closed_at_mint_and_dispatch_before_any_job_starts, backend/tests/unit/core/test_floor_components.py::test_build_sandbox_envs_refuses_absent_egress_mediator_before_minting, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_bundled_runner_node_fails_closed_before_any_job_when_floor_component_absent, backend/tests/architecture/test_floor_fail_closed_boundary.py::test_dispatch_seams_require_every_floor_component_before_a_job_starts -->

## Known Gaps

- The run-mint control-plane path records a policy decision for every created run, pins the policy bundle in the run binding snapshot and the Bundled Runner dispatch path enforces the pinned outcome against the read-only baked policy bundle. The runner provisions a read-only bundle copy into the job workspace and verifies it before and after the job command, recording a violation event on tamper; this is an in-container artefact control and not a host-compromise boundary. Absence of the policy decision point, the policy enforcement point or the egress mediator now fails closed at mint and at each dispatch seam before any job starts, but the legacy E2B sandbox route does not yet call the enforcement point to apply a recorded control-plane decision. The local Docker runner starts each run's job container together with an enforcement sidecar container that shares the job container's network namespace and carries the pinned policy bundle identity; runner-image bundle bake and the packaging enforcement sidecar remain with the follow-on FLOOR requirements.

## QA History

- 2026-12-15: Added the control-plane policy decision point, read-only policy bundle contract, thin enforcement point, policy_decisions persistence and proofs; wired the run-mint decision recording and Bundled Runner enforcement call sites with unit proofs.
- 2026-12-23: Pinned the read-only baked policy bundle (identity, version, canonical digest and read-only marker) in the run binding snapshot's policy decision and enforcement slots, verified the pin against the baked bundle and decision on the Bundled Runner dispatch path, and added the job-workspace read-only bundle provisioning and pre/post-exec integrity guard that rejects runner-managed writes and records `policy.violation.recorded` audit events on a same-user modification or replacement. Added the integration proofs for historical snapshot/decision invariance after a bundle change and for rejected job-container write/replace attempts with the recorded audit event.
- 2026-12-28: Added the EXEC-04 local Docker enforcement sidecar: the runner starts the digest-pinned job container together with a hardened enforcement sidecar that shares the job container's network namespace and carries the pinned policy bundle identity, and the live base-cell inspection asserts the six-name enforcement floor over the running pair.
- 2026-12-29: Added the fail-closed policy-floor component presence checks (FLOOR-04) so removal of the policy decision point, the policy enforcement point or the egress mediator refuses the run at mint and at each dispatch seam with its named failure code and one sentence before any run or job starts or continues, with no silent fallback to unguarded or unmediated execution. Added the per-component fault-injection integration proofs, unit checks and the call-site architecture guard, and registered the `floor.*` failure codes in the error-code taxonomy.

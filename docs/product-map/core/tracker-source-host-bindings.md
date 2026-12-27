---
id: feat-core-tracker-source-host-bindings
prd: N/A
adr: []
code:
  - backend/src/farna/ports/tracker.py
  - backend/src/farna/ports/source_host.py
  - backend/src/farna/reference_bindings.py
  - backend/src/farna/adapters/tracker/__init__.py
  - backend/src/farna/adapters/tracker/reference_wire_fixtures.json
  - backend/src/farna/adapters/tracker/jira_reference_wire_fixtures.json
  - backend/src/farna/adapters/source_host/__init__.py
  - backend/src/farna/adapters/source_host/reference_wire_fixtures.json
  - backend/src/farna/adapters/source_host/gitlab_reference_wire_fixtures.json
  - backend/src/farna/connectors/gitlab/__init__.py
  - backend/src/farna/composition_root/tracker.py
  - backend/src/farna/composition_root/source_host.py
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/binding_snapshot/mint.py
  - backend/src/farna/tracker_source_host_bindings.py
  - backend/src/farna/core/controller/binding_decision.py
  - backend/src/farna/core/ticket_to_pr/__init__.py
  - backend/src/farna/core/ticket_to_pr/config.py
  - backend/src/farna/core/ticket_to_pr/policy.py
  - backend/src/farna/core/ticket_to_pr/evidence.py
  - backend/src/farna/core/ticket_to_pr/service.py
  - backend/src/farna/api/services/ticket_to_pr_delivery.py
  - backend/src/farna/api/routes/webhooks.py
  - backend/src/farna/api/routes/triggers.py
  - backend/src/farna/core/trigger_engine/__init__.py
  - backend/src/farna/core/check_engine/evidence_layer.py
  - backend/src/farna/db/models/ticket_to_pr.py
  - backend/src/farna/db/migrations/versions/0402_ticket_to_pr_deliveries.py
  - backend/src/farna/api/services/run_binding_resolution.py
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/version_manifest/manifest.yaml
  - scripts/generate_version_manifest_tables.py
  - frontend/src/views/RunDetailView.vue
  - frontend/src/locales/en-US.js
  - frontend/src/lib/api/schema.ts
unit-tests:
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py
  - backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py
  - backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py
  - backend/tests/unit/composition_root/test_tracker_source_host.py
  - backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py
  - backend/tests/unit/connectors/test_gitlab_issues.py
  - backend/tests/unit/db/test_run_binding_snapshot.py
  - backend/tests/unit/api/test_run_capability_deltas_surface.py
  - backend/tests/unit/core/controller/test_binding_decision.py
  - backend/tests/unit/core/ticket_to_pr/test_policy.py
  - backend/tests/unit/core/ticket_to_pr/test_evidence.py
  - backend/tests/unit/core/ticket_to_pr/test_service.py
  - backend/tests/unit/api/test_ticket_to_pr_delivery_service.py
  - backend/tests/unit/api/test_tracker_to_pr_delivery_route.py
  - backend/tests/integration/test_ticket_to_pr_governed_loop.py
  - backend/tests/unit/test_version_manifest.py
  - frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-conformance-kit
  - feat-core-run-binding-snapshot
  - feat-core-reference-stack-boundary
status: covered
---

# Tracker and Source-Host Bindings

The tracker and source-host ports carry closed capability manifests and named
bindings. The Beta proof tracker binding is `linear` and the added named tracker
binding is `jira`; both require `ticket.link`, `ticket.read` and `ticket.write`
and record the absent optional `work_item.list` capability as a named capability
delta whose reason and effect come from the declared degraded mode. The Beta
proof source-host binding is `github` and the added named source-host binding is
`gitlab`; both require `branch.create`, `commit.create`,
`pull_request.create`, `pull_request.read` and `repo.read` and support optional
`repo.write`. All named bindings are recorded in the pinned version manifest and
its generated tables with matching capability declarations, digests and
conformance proof references. The concrete adapters live under `farna.adapters`
(`TrackerAdapter`/`JiraTrackerAdapter` and
`SourceHostAdapter`/`GitLabSourceHostAdapter`) and are assembled only by the
composition root; the added adapters use the existing real `JiraConnector` and
`GitLabConnector`.

The conformance fixtures stored beside each adapter are explicitly synthetic
reference wire fixtures: hand-authored request and response shapes derived from
the connector implementation and the provider API contract, with provenance that
records `recorded_from_live_provider: false` and `live_parity_claimed: false`.
They cover every required tracker operation (`read_ticket`, `write_ticket_status`,
`write_ticket_comment`, `link_ticket`, `find_ticket_link`) and every required or
optional source-host capability operation (`read_repository`,
`read_repository_file`, `read_pull_request`, `find_pull_request`,
`create_pull_request`, `create_branch`, `read_branch`, `create_commit`,
`write_repository_file`) for both the Beta bindings (`reference_wire_fixtures.json`)
and the added bindings (`jira_reference_wire_fixtures.json` and
`gitlab_reference_wire_fixtures.json`), replay through the real connectors under
the versioned conformance kit, and assert the request method, path, body shape and
adapter response. They are not recorded live provider captures and claim no live
parity.

Production mint resolves the tracker and source-host slots only from the
frozen graph's active, graph-bound configured connectors of any named binding
type for that port (`linear` or `jira` for tracker; `github` or `gitlab` for
source-host); with no such connector the slots record the honest unbound state (no
claimed capabilities and an `unbound` delta per contract capability) instead of
claiming the reference capability surface. API-created runs resolve the concrete
adapters through the composition root and pass that resolver into run creation;
core-originated runs build the same closed manifest and structural probe facts
through the neutral shared binding module (`farna.tracker_source_host_bindings`)
so the core controller's import closure stays adapter-free; the legacy-snapshot
ensure path uses the same default resolver. The configured connector's
`allowed_operations` ACL limits the capabilities the probe observes and the
adapters gate their operations with the same ACL; a restricted connector that
cannot satisfy the port's required capabilities is not selected as the slot
binding (the slot records the honest unbound state) rather than blocking
unrelated runs. Both paths feed real manifest and probe facts into the core
controller's single `decide_binding` path. A missing required capability on an
explicitly supplied binding, port or contract-version mismatch,
undeclared observed capability, or failed probe fails closed with a named
`BindingRefusedError`; an absent optional capability records a named
`CapabilityDelta` using the decision's reason and effect (including the declared
degraded-mode reason and effect when one exists). The immutable run binding
snapshot records the resolved slot, the REST run detail response exposes the
delta display rows, and the run detail page renders a "Binding capability
deltas" section labelling port, adapter, capability, requirement, reason, effect
and snapshot reference.

The single-seam swap proof runs the production run-binding snapshot builder
(`build_slot_snapshots`) with the same binding-agnostic pipeline graph definition
and swaps one slot's binding for an explicitly reference-derived test adapter. It
proves the pipeline graph definition needs no change and the resolved
capability/decision/governance fields match; the alternate adapter is a test
binding, not a shipped named binding and not a live end-to-end cell. Each added
named binding (`jira` for tracker and `gitlab` for source-host) also has a
single-seam swap cell that resolves through the production configured-connector
resolver and swaps only its own slot through the production snapshot builder with
no pipeline change; no live parity is claimed for these low-risk ports.

The governed ticket-to-PR loop (`farna.core.ticket_to_pr`) runs against the run
created by the tracker event intake path. A tracker `webhook` trigger opts in
through `config_json.ticket_to_pr` naming the repository, base branch and the
tracker and source-host connector instances; the tracker-intake route schedules
the delivery after acceptance, the delivery service resolves those connectors
through `ConnectorHub` (credentials decrypted once for the delivery and
discarded), selects the named composition-root adapter for each bound connector
type (`linear`/`jira` for tracker, `github`/`gitlab` for source host) and
honours the run's mint snapshot binding, refusing a configured connector whose
type conflicts with the bound slot. Before any external write, the control-plane policy
decision point evaluates and records a decision for each write action
(`source_host.branch.create`, `source_host.pull_request.create`,
`tracker.ticket.link`) against the `farna-control-ticket-to-pr-writes` bundle,
and the thin enforcement point verifies the outcome against the exact baked
bundle version and digest. Only an allowing decision authorises the write; a
deny or a missing matching rule refuses before any branch, pull request or
tracker linkage write executes. The pending delivery claim is committed in its
own transaction before the external writes and holds a write lease that is
refreshed while the run is active, so a concurrent trigger records a pending
deduplicated outcome instead of executing a second write. The claimed
repository and base branch are stored on the delivery so a resume uses the
original base branch. Before each external write the loop records
a durable per-step intent on the delivery row (branch, pull request or ticket
link), and each completed step is recorded in its own transaction, so a partial
failure leaves a visible pending claim that refuses a duplicate write instead of
creating another branch or pull request. For the GitHub binding, creating the branch seeds an initial
empty commit above the base commit (the `source_host.branch.create` write action
covers the branch and that initial commit) so the branch differs from its base
before the pull request is opened. Tracker `ticket_to_pr` connector references
are team-gated at trigger save time against the pipeline owner team and
re-checked against the run's pipeline owner team before credentials are
decrypted. An explicit policy gate resumes a
pending delivery only after re-verifying the recorded policy decisions: each
recorded decision id must exist in the organisation with an allowing outcome
covering all three write actions, and the supplied gate is evaluated freshly
for the resuming run, so a deny, missing record or fabricated decision id
refuses the resume before any write. When a write succeeded externally but its
completion marker was not persisted, the resumed run reads the existing branch
ref, the open pull request for the branch and base, or the existing tracker
linkage comment before creating anything, reconciling the step instead of
duplicating it; if a lookup fails the delivery stays pending and no duplicate
write is attempted. A successful delivery records
ticket linkage and pull-request
evidence as per-field provenance records in the append-only evidence store (keys
`ticket_to_pr_ticket_linkage`, `ticket_to_pr_pull_request_evidence` and
`ticket_to_pr_dedupe_outcome` under the `run` producer's `ticket_to_pr_`
namespace) and in one `ticket_to_pr_deliveries` row, with observed provider
fields, the derived branch name and unavailable reasons for omitted provider
response fields; classes are never collapsed. The unique
`(organisation, ticket_ref, repository)` delivery key makes the loop idempotent:
a repeated trigger for a completed ticket returns the existing delivery,
records a `deduplicated` outcome on the repeating run and performs no second
branch, pull-request or tracker linkage write. A trigger on a pending delivery
without a resuming explicit gate records a `pending` outcome (`deduplicated`
true) and performs no write, while a trigger with an explicit gate resumes the
remaining steps under the verified policy gate and lease, returning
`deduplicated` false with a `created` outcome when it completes. The end-to-end proof run uses the real
tracker-intake route and background delivery, real Postgres, the real
composition-root tracker and source-host adapters and the real policy decision
and enforcement points with in-process provider HTTP wire fixtures; no live
provider parity is claimed.

## Behaviors

- [x] Tracker and source-host ports have closed capability manifests and conformance wire-fixture replay for the named Beta bindings, with explicitly synthetic reference fixture provenance (not recorded live provider captures) covering every required operation, and the generated version manifest names both bindings
      <!-- behaviour: tracker-source-host-bindings-01 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_linear_tracker_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_github_source_host_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixtures_declare_synthetic_provenance_and_cover_required_operations, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixtures_replay_through_the_real_connectors_with_method_path_shape_and_response_assertions, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_reference_wire_fixture_drift_fails_the_conformance_kit, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_real_bindings_record_reference_wire_fixtures_with_response_shapes_and_provenance, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_version_manifest_names_beta_bindings_and_records_their_conformance_proof, backend/tests/unit/test_version_manifest.py::test_manifest_names_beta_proof_tracker_and_source_host_bindings, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta -->
- [x] The single-seam swap proof runs the production run-binding snapshot builder with the same binding-agnostic pipeline graph and an alternate reference-derived test adapter, proving no pipeline graph change and identical capability decision and governance fields (not a shipped second binding or a live cell)
      <!-- behaviour: tracker-source-host-bindings-02 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_tracker_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_source_host_binding_swap_through_the_production_snapshot_seam_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_alternate_reference_derived_binding_decision_matches_the_base_binding_decision -->
- [x] Production mint resolves tracker and source-host adapters only from active graph-bound configured connectors and otherwise records honest unbound slots, and a missing required capability (or port/contract mismatch, undeclared observed capability or failed probe) fails closed with a named error through the core controller's single decision path
      <!-- behaviour: tracker-source-host-bindings-03 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_tracker_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_missing_required_source_host_capability_fails_closed_at_mint_with_named_error, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_mint_uses_the_single_core_decision_for_port_mismatch_contract_mismatch_undeclared_and_probe_failure, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_refuses_missing_required_tracker_capability_without_adding_rows, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_binds_tracker_and_source_host_from_configured_connectors, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_records_unbound_when_graph_connector_is_disabled, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_fails_closed_when_bound_tracker_adapter_lacks_required_capability -->
- [x] An absent optional tracker or source-host capability records a named capability delta with the core decision's reason and the declared degraded-mode effect where declared, the run detail UI and REST response display port, adapter, capability, requirement, reason, effect and snapshot reference, and the generated version manifest displays the named Beta binding's optional absence
      <!-- behaviour: tracker-source-host-bindings-04 | tests: backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_bound_snapshot_records_named_beta_tracker_and_source_host_adapters, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_absent_optional_tracker_capability_records_named_displayed_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_declared_optional_capability_not_observed_by_probe_records_not_observed_delta, backend/tests/unit/core/binding_snapshot/test_tracker_source_host_bindings.py::test_fault_injected_absent_optional_source_host_capability_records_and_displays_delta, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_persists_optional_source_host_capability_delta, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_capability_deltas_helper_reads_snapshot_rows_for_display, backend/tests/unit/api/test_run_capability_deltas_surface.py::test_build_run_response_carries_capability_deltas_display_rows, backend/tests/unit/api/test_runs_endpoint.py::test_run_response_exposes_binding_capability_deltas, backend/tests/unit/test_version_manifest.py::test_generated_block_renders_beta_proof_bindings_and_capability_delta, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders every recorded delta field with its label, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders required and unknown requirement labels distinctly, frontend/src/__tests__/RunDetailCapabilityDeltas.spec.ts::renders no section when the run exposes no capability deltas -->
- [x] The governed ticket-to-PR loop records ticket linkage and pull-request evidence with per-field provenance on the run created by the real tracker-intake path, and every write passes an allowing control-plane policy decision and enforcement check before execution; a write without an allowing policy decision is refused before any external write, and a resumed pending delivery must verify existing allowing decisions and pass a fresh gate evaluation before any write
      <!-- behaviour: tracker-source-host-bindings-05 | tests: backend/tests/unit/core/ticket_to_pr/test_policy.py::test_authorize_records_an_allowing_decision_and_enforces_it, backend/tests/unit/core/ticket_to_pr/test_policy.py::test_authorize_refuses_write_when_no_rule_matches, backend/tests/unit/core/ticket_to_pr/test_evidence.py::test_ticket_linkage_evidence_observes_provider_fields_without_collapsing_classes, backend/tests/unit/core/ticket_to_pr/test_evidence.py::test_pull_request_evidence_records_derived_branch_and_observed_provider_fields, backend/tests/unit/core/ticket_to_pr/test_evidence.py::test_ticket_linkage_evidence_records_unavailable_with_reason_for_missing_fields, backend/tests/unit/core/ticket_to_pr/test_service.py::test_execute_records_linkage_pr_evidence_and_policy_decisions, backend/tests/unit/core/ticket_to_pr/test_service.py::test_execute_refuses_write_without_an_allowing_policy_decision, backend/tests/unit/core/ticket_to_pr/test_service.py::test_resume_refuses_a_fabricated_policy_decision_id_before_any_write, backend/tests/unit/core/ticket_to_pr/test_service.py::test_resume_refuses_a_missing_policy_decision_record_before_any_write, backend/tests/unit/core/ticket_to_pr/test_service.py::test_resume_refuses_recorded_decisions_that_do_not_cover_every_write_action, backend/tests/unit/core/ticket_to_pr/test_service.py::test_resume_refuses_when_the_explicit_gate_denies_valid_recorded_decisions, backend/tests/unit/api/test_ticket_to_pr_delivery_service.py::test_execute_trigger_delivery_resolves_connectors_and_runs_governed_loop, backend/tests/unit/api/test_tracker_to_pr_delivery_route.py::test_finish_tracker_intake_schedules_ticket_to_pr_when_configured, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_governed_ticket_to_pr_proof_run_records_evidence_with_provenance, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_write_without_an_allowing_policy_decision_is_refused_before_any_write, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_resume_refuses_fabricated_and_denied_policy_decisions_on_real_postgres -->
- [x] A repeated trigger for a completed ticket produces one branch and one pull request and records the deduplicated outcome without another external write; a trigger on a pending delivery records a pending outcome without a write unless an explicit verified gate resumes the remaining steps; a concurrent trigger cannot execute a second write and a failed completion marker is reconciled by lookup without duplicating the branch, pull request or ticket link
      <!-- behaviour: tracker-source-host-bindings-06 | tests: backend/tests/unit/core/ticket_to_pr/test_service.py::test_repeated_execution_deduplicates_to_one_delivery_and_records_outcome, backend/tests/unit/core/ticket_to_pr/test_service.py::test_pending_existing_delivery_without_branch_records_pending_outcome, backend/tests/unit/core/ticket_to_pr/test_service.py::test_concurrent_claim_conflict_returns_the_competing_delivery, backend/tests/unit/core/ticket_to_pr/test_service.py::test_branch_marker_failure_is_reconciled_by_lookup_without_a_second_branch, backend/tests/unit/core/ticket_to_pr/test_service.py::test_pull_request_marker_failure_is_reconciled_by_lookup_without_a_second_pull_request, backend/tests/unit/core/ticket_to_pr/test_service.py::test_ticket_link_marker_failure_is_reconciled_by_lookup_without_a_second_comment, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_jira_adapter_uses_the_canonical_ticket_tracker_comment_marker, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_jira_find_ticket_link_paginates_all_comment_pages, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_gitlab_find_pull_request_paginates_and_matches_later_pages, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_gitlab_read_branch_verifies_project_access_and_fails_closed, backend/tests/unit/core/ticket_to_pr/test_service.py::test_concurrent_trigger_returns_pending_and_performs_no_second_write, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_repeated_trigger_for_same_ticket_produces_one_branch_and_one_pull_request, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_ticket_to_pr_delivery_lookup_is_tenant_isolated_on_real_postgres -->

- [x] Additional named tracker and source-host bindings (`jira` and `gitlab`) ship closed capability manifests, passing conformance-kit results with synthetic reference wire-fixture replay through the real Jira and GitLab connectors, version-manifest declarations with matching digests and proofs, and single-seam swap cells proving selectability with no pipeline change; no live parity is claimed for these low-risk ports
      <!-- behaviour: tracker-source-host-bindings-07 | tests: backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_jira_tracker_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_gitlab_source_host_binding_passes_full_conformance_kit_and_registers, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_added_named_binding_reference_wire_fixtures_replay_through_real_connectors, backend/tests/unit/core/conformance_kit/test_tracker_source_host_conformance.py::test_version_manifest_names_additional_named_bindings_with_consistent_conformance_proofs, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_added_jira_tracker_binding_swap_cell_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_added_gitlab_source_host_binding_swap_cell_requires_no_pipeline_change, backend/tests/unit/core/conformance_kit/test_tracker_source_host_single_seam_swap.py::test_added_named_bindings_resolve_from_configured_connectors_without_pipeline_change, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_composition_root_selects_added_bindings_by_connector_type, backend/tests/unit/composition_root/test_tracker_source_host_added_bindings.py::test_configured_binding_builders_select_added_bindings_and_respect_acl, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_binds_added_named_bindings_from_configured_connectors, backend/tests/unit/api/test_ticket_to_pr_delivery_service.py::test_execute_trigger_delivery_selects_jira_and_gitlab_named_builders, backend/tests/unit/api/test_ticket_to_pr_delivery_service.py::test_execute_trigger_delivery_honours_mint_snapshot_bindings, backend/tests/unit/api/test_ticket_to_pr_delivery_service.py::test_execute_trigger_delivery_accepts_unbound_mint_snapshot_and_rejects_conflicts, backend/tests/unit/api/test_ticket_to_pr_delivery_service.py::test_execute_trigger_delivery_builds_real_named_jira_and_gitlab_adapters, backend/tests/unit/core/ticket_to_pr/test_service.py::test_execute_governed_loop_with_real_jira_and_gitlab_adapters, backend/tests/integration/test_ticket_to_pr_governed_loop.py::test_governed_ticket_to_pr_selects_jira_and_gitlab_bindings_with_no_pipeline_change -->

## Known Gaps

- The Components page (COMP-01/COMP-02) and the broader run-record UI (RUN-01) are tracked by their own tickets, and live parity for these low-risk ports is not claimed. The tracker, source-host and rules-projection named bindings use synthetic reference wire fixtures only; the additional agent-runtime and model-endpoint bindings record local live targets only (a local subprocess and an in-process loopback HTTP service), and the governed ticket-to-PR proof run exercises the real composition-root adapters over in-process provider HTTP wire fixtures; no live provider capture is claimed. The TRK-01 single-seam swap proof uses a reference-derived test adapter, while the added named bindings have their own single-seam swap cells through the production snapshot builder. The run detail page renders the recorded capability deltas; the recorded capability-delta table in the generated version manifest displays the named bindings' optional absence.

## QA History

- 2026-12-24: Fixed the QA findings on the added bindings: the governed
  ticket-to-PR delivery now selects the named `jira`/`gitlab` adapters from the
  bound connector types and honours the run's mint snapshot binding (with a
  real Jira/GitLab end-to-end proof run through the tracker-intake route and
  no pipeline change); Jira ticket-link lookup paginates all comment pages,
  GitLab pull-request lookup filters and paginates merge requests, GitLab
  branch reads verify project access and fail closed on a non-confirmed 404,
  and the Jira adapter uses the canonical tracker comment marker.
- 2026-12-24: Added the conformance-proven `jira` tracker binding over the real
  `JiraConnector` and `gitlab` source-host binding over the real
  `GitLabConnector` (the connector gained single-project read and branch-create
  resources), their closed capability manifests and degraded-mode declarations,
  synthetic reference wire fixtures for every required/optional port operation,
  configured-connector selection for the added connector types at mint, version
  manifest bindings/capabilities/deltas with matching digests, and single-seam
  swap cells proving selectability with no pipeline change and no live parity
  claim.
- 2026-12-23: Added the governed ticket-to-PR loop
  (`farna.core.ticket_to_pr`): a tracker `config_json.ticket_to_pr` opt-in and
  background delivery wired through `ConnectorHub` and the composition-root
  adapters; a control-plane write-policy bundle and decision-then-enforcement
  gate for branch, pull-request and ticket-linkage writes that refuses before
  external execution without an allowing decision; per-field provenance
  evidence for ticket linkage and pull-request facts; the
  `ticket_to_pr_deliveries` unique-delivery record (migration 0393, RLS enabled
  and forced, pending claim committed before external writes) and run evidence
  keys; and unit, real-Postgres integration and end-to-end proof-run tests
  covering evidence recording, policy refusal and repeated-trigger idempotency.
- 2026-12-21: Added closed tracker and source-host capability ports, the named
  Beta `linear` tracker and `github` source-host bindings, synthetic
  reference-provenance wire fixtures covering the required operations,
  version-manifest binding declarations and generated tables, production
  mint-time binding from graph-bound configured connectors with honest unbound
  slots, fail-closed required capability refusal and optional capability-delta
  recording through the core controller's single decision path, the run-detail
  capability-delta display section, and the single-seam swap proof through the
  production snapshot builder.

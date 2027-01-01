---
id: feat-core-run-binding-snapshot
prd: N/A
adr: []
code:
  - backend/src/farna/binding_slots.py
  - backend/src/farna/policy_bundle_pin.py
  - backend/src/farna/binding_snapshot/
  - backend/src/farna/binding_snapshot_identity.py
  - backend/src/farna/canonical_json.py
  - backend/src/farna/core/binding_snapshot_render.py
  - backend/src/farna/execution_environment_capabilities.py
  - backend/src/farna/composition_root/binding_validation.py
  - backend/src/farna/core/runtime_provider/execution_environment_capabilities.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/pipeline_engine/sandbox_agent/dispatch.py
  - backend/src/farna/core/pipeline_engine/error_codes.py
  - backend/src/farna/model_endpoint_capabilities.py
  - backend/src/farna/model_class_resolution.py
  - backend/src/farna/core/model_class_registry.py
  - backend/src/farna/port_contracts.py
  - backend/src/farna/db/models/run_binding_snapshot.py
  - backend/src/farna/db/migrations/versions/0385_run_binding_snapshots.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/core/pipeline_engine/executor_parts/hubs.py
  - backend/src/farna/core/pipeline_engine/executor_parts/run_execute.py
  - backend/src/farna/core/pipeline_engine/node_runner.py
  - backend/src/farna/core/runner_bindings.py
  - backend/src/farna/core/graph_validator/__init__.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/evidence_pack/run_record.py
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/api/routes/audit.py
  - frontend/src/components/runs/RunBindingSnapshot.vue
  - frontend/src/components/runs/RunBindingSnapshotCard.vue
  - frontend/src/components/onboarding/FirstRunWizardResultScreen.vue
  - frontend/src/views/RunDetailView.vue
unit-tests:
  - backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py
  - backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py
  - backend/tests/unit/core/binding_snapshot/test_model_class_resolution_conformance.py
  - backend/tests/unit/core/test_model_class_resolution.py
  - backend/tests/unit/core/binding_snapshot/test_binding_snapshot_historical.py
  - backend/tests/unit/core/binding_snapshot/test_binding_snapshot_identity.py
  - backend/tests/unit/core/binding_snapshot/test_agent_components.py
  - backend/tests/unit/db/test_run_binding_snapshot.py
  - backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py
  - backend/tests/unit/pipeline_engine/test_error_codes.py
  - backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py
  - backend/tests/unit/core/evidence_pack/test_run_record_route_helper.py
  - backend/tests/unit/api/test_runs_endpoint.py
  - backend/tests/integration/test_run_binding_snapshot.py
  - backend/tests/integration/test_evidence_pack_run_record_e2e.py
  - frontend/src/__tests__/RunBindingSnapshot.spec.ts
  - frontend/src/__tests__/RunDetailBindingSnapshot.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-reference-stack-boundary
status: covered
---

# Immutable Run Binding Snapshot

Each run records one immutable binding snapshot row per closed port slot at
mint, before the first node executes: contract version, adapter identifier,
version and digest, manifest digest, resolved capabilities derived from the real
bound concrete adapter where one exists (the concrete runtime-provider class for
the execution-environment port, including its provider-declared optional
capabilities such as `log.tail` and `isolation.enforce`; and the concrete
model-endpoint adapter's declared capabilities, including
`completion.structured` when native structured output is declared) with named
capability deltas for genuinely absent contract capabilities, the default
execution-environment provider adapter pinned in a profile-less run (the same
provider the hub resolves for the legacy default route), an honest unbound
adapter state with no claimed capabilities and an `unbound` delta per contract
capability when no concrete adapter is bound (including the tracker and
source-host slots when the run's frozen graph has no active configured connector
of the matching type; when one is bound, API-created runs resolve the concrete
adapter through the composition root and core-originated runs build the same
closed manifest and probe facts through the neutral shared binding module,
feeding the core controller's binding decision; the `policy_decision` and
`policy_enforcement` slots pin the read-only baked control-plane policy bundle's
identity, version and canonical digest with its read-only marker, and the
snapshot's policy rows stay unchanged when the bundle changes later), the model
requested classes and
identities (recorded as separate values, never joined into one string) with
per-field provenance, served identity resolved at mint for requested model
classes against the gateway's declared served classes (a served class records
its concrete served identity with the `gateway_served_class` origin; a class the
gateway does not serve with a declared fallback proceeds only through that
declared fallback and records its distinct served identity with the
`declared_fallback` origin; an unserved class with no declared fallback is
refused at mint with the named `model_endpoint.model_class_not_served` error and
no substitution; runs with no requested model class record served identity
unavailable with a reason), and the frozen
dispatch binding configuration (model backend membership/identity/config/name including fallback
chains, check/model-judge and correction backends, and run-level variant
overrides; frozen agent connector-grant, capability, conformance and
runner-binding definitions; frozen runner-binding backend identity/config;
frozen environment profile including its Local-tier opt-in; frozen connector
conformance surfaces). A minted row cannot be updated (DB trigger plus ORM
listener), and dispatch/resume reads the frozen snapshot for the model backend
hub, the schema-contract provider, the sandbox execution route, the runner
binding resolution (definitions, opt-in decision and bound backend identity),
the mid-run conformance capability manifest and the graph validator's
model/environment checks, so later live model backend membership/config,
agent capability/connector-grant/runner-binding or environment-profile
changes/deletion never alter a minted run's dispatch facts. Historical reads —
the run-detail response (which feeds the run record page and the first-run
receipt) and the signed evidence-pack run record — render the frozen slot
values (adapter identity, capabilities and deltas, model identity with its
per-field provenance, and the frozen binding configuration) from the immutable
`run_binding_snapshots` rows only: they never read a live adapter, binding or
configuration row and never mint a snapshot on a read path; a legacy run with no
minted snapshot renders a null snapshot on the run record (the signed record
omits the field). Operator controls
stay live and fail closed (disabled or unhealthy model backends block minted
runs at validation; the hub loads only active backends; bound runner-binding
backends must exist and be active). Decrypted model-backend credentials and
runner-binding secret values remain live-only reads from the secrets backend and
live secret store and are not copied into the snapshot; the frozen binding
configuration itself is stored verbatim in the immutable rows (including any
credential-shaped values in an environment profile's `config_json` or a
model-backend's `default_params`), and historical render paths mask those values
through the canonical config mask so the run-detail response, receipt source and
signed run record never render them raw. The rendered snapshot payload also
carries a snapshot-level identity — the owning run id and mint timestamp read
from the immutable rows plus a derived canonical content digest
(`sha256:…` over the schema version, the identity values and the ordered
slots) — and its per-field
provenance (`snapshot_identity_provenance`: observed for the row-sourced run id
and mint timestamp, derived with `binding_snapshot.canonical_digest` for the
digest) alongside each slot's model identity provenance. The published digest is
sealed over the masked rendered snapshot bytes (and resealed over the redacted
bytes in a redacted evidence pack), so no raw credential-bearing value is
hashed for a rendered surface and an auditor can recompute the digest from the
signed record. The frozen binding snapshot is
rendered on the run-detail page (`/runs/:id`) and in the first-run receipt
(`FirstRunWizardResultScreen`), and travels in the signed evidence-pack run
record (SNAP-05). Dispatch also validates required execution-environment
capabilities before any route is returned: the run-scoped dispatch seam refuses
a run snapshot whose pinned execution-environment slot lacks a required
capability (a profile-less snapshot pins the default execution-environment
provider adapter) and route resolution refuses a selected provider whose probe
lacks one, both as the named `SandboxCapabilityRefusedError` (code
`missing_required_capability`, mapped to the `sandbox.dispatch_unbound` run
error code) before any workspace or job is created (a selected live provider is
probed only, never provisioned). Changing the live environment binding after
mint leaves the pinned execution-environment snapshot unchanged.

The `agent_runtime` slot records no bound adapter, but its frozen binding
configuration carries `agent_components`: for each `sandbox_agent` node, the
skills and MCP servers that the node's pinned agent bundle offers (FAR-3612).
A skill has its source (`agent_bundle`), revision (the bundle digest), declaring
version ids and a `derived` content digest over its bundled files. An MCP server
has its transport and bundle id; its implementation content and revision are
`unavailable`. The bundled client configuration digest is `derived` and excludes
URL userinfo, query strings and fragments, the values of secret-named
arguments, and `-u` and `-p` values other than a port mapping, script path, flag
or runner package name, so it cannot be used to confirm a guessed secret there; URL paths are
included. A URL whose prefix before a `?` or `#` reads as a valid host with a
port and whose query or fragment contains an `@` is excluded whole, because
that prefix cannot be distinguished from userinfo whose password contains the
delimiter; this also excludes some harmless host-and-port URLs whose query string or
fragment contains an `@`. The tool-definition digest is `reported` because Farna receives it from
whoever submits the tool observation, and it dates from when the agent version
was published, not from the run. Endpoints, commands, arguments, headers and
environment values are not recorded. A node with no pinned version, or whose
bundle cannot be verified against its published digest, is `not_observed` with a
reason. When a version's stored resolved metadata does not match its published
resolved digest, the node's MCP server ids, transports and tool-definition
digests are recorded as unavailable and the rest of the node is kept; a version
with no resolved digest is not checked. Use of a skill or server, and anything configured by the sandbox image,
workspace repository or node commands, is recorded as not observed. Snapshots
minted before this record have an empty configuration on the slot and are
rendered and verified unchanged.

## Behaviors

- [x] Each run records an immutable binding snapshot per slot with contract version, adapter identifier, version and digest, manifest digest, resolved capabilities derived from the real bound adapter/provider/model backend with named capability deltas for absent capabilities (the execution-environment slot pins the bound profile's provider, or the default provider adapter for a profile-less run; an honest unbound state with no claimed capabilities covers slots with no concrete adapter, including tracker and source-host slots unless an active graph-bound configured connector supplies the adapter and probe facts), and model requested classes and identities (unjoined) with per-field provenance while served identity is resolved at mint for requested model classes (or recorded unavailable with a reason when no class is resolved); a minted snapshot row cannot be updated; a base-cell run shows populated fields for every slot
      <!-- behaviour: run-binding-snapshot-01 | tests: backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_base_cell_run_populates_every_slot_field, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_concrete_execution_capabilities_use_adapter_interface_not_profile_environment_caps, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_multiple_model_classes_and_identities_are_not_collapsed, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_frozen_model_backends_include_fallback_backend_entries, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_unresolved_model_backend_pin_is_not_frozen_as_resolved, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_variant_override_model_backend_is_captured_in_snapshot_without_collapsing_identities, backend/tests/unit/db/test_run_binding_snapshot.py::test_base_cell_run_records_populated_snapshot_for_every_slot, backend/tests/unit/db/test_run_binding_snapshot.py::test_snapshot_row_cannot_be_updated_after_mint, backend/tests/integration/test_run_binding_snapshot.py::test_base_cell_run_snapshots_every_slot_and_rejects_update, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_execution_environment_capabilities_follow_concrete_provider_class, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_unresolved_execution_environment_provider_records_unbound_state, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_model_endpoint_capabilities_include_structured_when_adapter_declares_it, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_model_endpoint_capabilities_intersect_mixed_bound_providers, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_default_run_pins_default_execution_adapter_and_records_honest_unbound_slots, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_frozen_runner_binding_helpers_read_only_execution_slot, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_excludes_disabled_model_backend, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_freezes_runner_binding_definitions_and_backend_facts -->
- [x] The binding snapshot is fixed before the first node executes and dispatch/resume uses the frozen snapshot for model identity, schema-contract provider, sandbox route, runner-binding definitions/opt-in/backend facts and mid-run conformance manifest, so live model/agent/environment-profile config changes or deletion do not alter a minted run while live deactivation/health controls still fail closed
      <!-- behaviour: run-binding-snapshot-02 | tests: backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_production_seam_resolves_route_from_run_binding_snapshot, backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py::test_frozen_model_backend_overrides_changed_live_row, backend/tests/unit/pipeline_engine/test_model_hub_binding_snapshot.py::test_apply_frozen_model_backends_excludes_unlisted_live_rows, backend/tests/unit/pipeline_engine/test_sandbox_agent_schema_contract.py::test_schema_contract_provider_uses_frozen_snapshot_without_live_read, backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_connector_scope_grants_use_frozen_snapshot_agents, backend/tests/unit/graph_validator/test_graph_validator.py::test_model_backend_check_uses_frozen_snapshot_when_present, backend/tests/unit/graph_validator/test_graph_validator.py::test_environment_capabilities_check_uses_frozen_profile_and_agents, backend/tests/unit/core/test_guardrail_conformance_midrun.py::test_check_node_start_uses_frozen_snapshot_without_live_manifest, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_uses_frozen_model_identity_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_sandbox_dispatch_uses_frozen_profile_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_conformance_uses_frozen_snapshot_after_live_profile_changes, backend/tests/integration/test_run_binding_snapshot.py::test_schema_contract_provider_reads_frozen_backend_after_live_change, backend/tests/integration/test_run_binding_snapshot.py::test_run_snapshot_freezes_model_judge_backend_for_hub, backend/tests/unit/graph_validator/test_graph_validator.py::test_model_backend_check_frozen_snapshot_blocks_inactive_live_row, backend/tests/unit/graph_validator/test_graph_validator.py::test_model_backend_check_frozen_snapshot_blocks_unhealthy_live_row, backend/tests/unit/graph_validator/test_graph_validator.py::test_model_backend_check_frozen_snapshot_missing_live_row_is_not_found, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_uses_frozen_profile_bindings_and_backend_facts, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_local_profile_without_opt_in_refuses_without_live_reads, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_missing_profile_for_bound_profile_refuses, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_missing_agent_or_bindings_returns_empty, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_missing_backend_metadata_refuses, backend/tests/unit/core/test_runner_bindings_resolution.py::test_resolve_frozen_backend_must_be_live_and_active, backend/tests/unit/pipeline_engine/test_sandbox_agent_bindings.py::test_sandbox_runner_binding_resolution_receives_active_frozen_snapshot, backend/tests/unit/pipeline_engine/test_sandbox_agent_bindings.py::test_sandbox_runner_binding_resolution_refuses_live_fallback_on_mismatched_snapshot, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_resume_fails_closed_when_frozen_model_backend_is_disabled, backend/tests/integration/test_run_binding_snapshot.py::test_paused_run_runner_bindings_use_frozen_facts_after_live_profile_deletion_and_backend_change -->
- [x] Historical run record, receipt source and evidence export resolve their frozen binding snapshot values from the immutable snapshot rows only, so changing or removing live binding configuration after mint leaves the rendered slot adapter identity, capabilities, model identity and frozen binding configuration unchanged and no live binding or configuration lookup is required
      <!-- behaviour: run-binding-snapshot-03 | tests: backend/tests/integration/test_run_binding_snapshot.py::test_historical_reads_resolve_from_snapshot_after_live_config_update_and_removal, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_historical.py::test_payload_renders_every_slot_in_closed_slot_order, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_historical.py::test_payload_is_none_when_no_snapshot_was_minted, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_historical.py::test_payload_fails_closed_on_an_incomplete_snapshot, backend/tests/unit/core/evidence_pack/test_run_record_route_helper.py::test_signed_record_carries_the_snapshot_values_from_the_snapshot_rows, backend/tests/unit/api/test_runs_endpoint.py::test_get_run_returns_the_minted_binding_snapshot_from_the_historical_loader, frontend/src/__tests__/RunBindingSnapshot.spec.ts::renders every slot with adapter identity capabilities and model identity, frontend/src/__tests__/RunDetailBindingSnapshot.spec.ts::renders the frozen binding snapshot values on the run record, frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts::renders the frozen binding snapshot values on the receipt -->
- [x] The execution-environment binding is pinned in the run snapshot with adapter identity, digest, contract version, resolved capabilities and named capability deltas (degrades), including the default provider adapter for a profile-less run, and dispatch fails closed before any workspace or job starts when a required capability is absent from the pinned snapshot or the selected provider, raising the named `SandboxCapabilityRefusedError` naming port, capability and adapter; changing the live environment binding after mint leaves the historical snapshot unchanged
      <!-- behaviour: run-binding-snapshot-07 | tests: backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_execution_environment_slot_pins_identity_digest_contract_capabilities_and_degrades, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_schema.py::test_default_run_pins_default_execution_adapter_and_records_honest_unbound_slots, backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_snapshot_missing_required_capability_fails_before_dispatch_with_named_error, backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_profile_less_snapshot_missing_required_capability_fails_before_dispatch_with_named_error, backend/tests/unit/core/bundled_runner/test_dispatch_route_snapshot.py::test_dispatch_route_refuses_provider_missing_required_capability_with_named_error, backend/tests/integration/test_run_binding_snapshot.py::test_live_environment_binding_change_after_mint_does_not_alter_execution_snapshot, backend/tests/unit/pipeline_engine/test_error_codes.py::test_sandbox_capability_refused_exception_class_name_maps_to_dispatch_unbound -->
- [x] Model class resolution happens at mint: a served class records its concrete served identity with the gateway_served_class origin; an unserved class with no declared fallback is refused at mint with the named model_endpoint.model_class_not_served error and no substitution; a declared fallback proceeds only through the declared fallback and records a distinct served identity and declared_fallback origin with derived provenance
      <!-- behaviour: run-binding-snapshot-04 | tests: backend/tests/unit/core/binding_snapshot/test_model_class_resolution_conformance.py::test_model_class_resolution_conformance, backend/tests/unit/core/binding_snapshot/test_model_class_resolution_conformance.py::test_declared_fallback_records_distinct_served_identity_and_origin, backend/tests/unit/core/test_model_class_resolution.py::test_resolve_graph_model_classes_bakes_served_identity_and_origin_for_served_class, backend/tests/unit/core/test_model_class_resolution.py::test_resolve_graph_model_classes_bakes_distinct_fallback_identity_and_origin, backend/tests/unit/core/test_model_class_resolution.py::test_resolve_graph_model_classes_unserved_class_raises_named_error_without_substitution, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py::test_snapshot_records_served_identity_with_derived_provenance, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py::test_snapshot_records_declared_fallback_as_distinct_served_identity_and_origin, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py::test_snapshot_records_each_nodes_served_identity_and_origin_aggregates, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py::test_legacy_node_preserves_baked_resolved_identity_and_origin, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_model_class.py::test_snapshot_without_resolved_served_identity_records_unavailable_with_reason -->
- [x] The receipt and the signed evidence-pack run record carry the snapshot identity (owning run id, mint timestamp, derived canonical snapshot digest) and its per-field provenance, the digest is sealed over the masked rendered snapshot bytes and resealed after evidence redaction, and offline verification confirms the signed artefact's snapshot identity and provenance match the run record with no raw credential values
      <!-- behaviour: run-binding-snapshot-05 | tests: backend/tests/integration/test_evidence_pack_run_record_e2e.py::test_snapshot_identity_and_provenance_travel_in_signed_pack_and_match_run_record, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_identity.py::test_seal_derives_a_canonical_digest_and_observed_provenance, backend/tests/unit/core/binding_snapshot/test_binding_snapshot_historical.py::test_render_masks_credentials_and_seals_the_digest_over_the_masked_content, backend/tests/unit/core/evidence_pack/test_run_record_route_helper.py::test_signed_record_carries_snapshot_identity_and_provenance_from_the_rows, backend/tests/unit/api/test_runs_endpoint.py::test_get_binding_snapshot_masks_credential_binding_config_and_leaves_rows_raw, frontend/src/__tests__/RunBindingSnapshot.spec.ts::renders the snapshot identity and slot model identity provenance without collapsing classes, frontend/src/__tests__/RunBindingSnapshot.spec.ts::shows only snapshot and model endpoint provenance on a full eight-slot record, frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts::renders the frozen binding snapshot values on the receipt -->
- [x] Key lifecycle changes (key rotation or revocation) never alter a minted
      run's binding snapshot: a historical run keeps rendering its original
      snapshot provenance after its key is rotated or revoked
      <!-- behaviour: run-binding-snapshot-06 | tests: backend/tests/integration/test_key_lifecycle_snapshot.py::test_revoked_key_cannot_mint_broker_token_and_historical_snapshot_is_unchanged, backend/tests/integration/test_key_lifecycle_snapshot.py::test_key_rotation_revokes_previous_key_immediately -->
- [x] The agent runtime slot records each sandbox agent node's offered skills and MCP servers with source, revision, provenance class and content digest or an explicit unavailable value, a changed skill yields a different digest, no MCP endpoint is recorded, and the signed evidence pack carrying the record verifies offline
      <!-- behaviour: run-binding-snapshot-08 | tests: backend/tests/unit/core/binding_snapshot/test_agent_components.py::test_changed_skill_yields_a_different_digest, backend/tests/unit/core/binding_snapshot/test_agent_components.py::test_mcp_server_content_is_unavailable_and_tool_definitions_are_reported, backend/tests/unit/core/binding_snapshot/test_agent_components.py::test_unpinned_node_is_not_observed, backend/tests/unit/core/binding_snapshot/test_agent_components.py::test_signed_pack_lists_components_without_endpoints_and_verifies_offline -->

## Known Gaps

- Served model identity is the mint-resolved class identity (derived with provenance); a run with no requested model class records it unavailable with a reason, and per-call observed served identity metadata belongs to the model-call observation path. Concrete connector-instance credentials, health and binding/ACL validation still resolve through the live connector rows at execution setup. Model-backend credentials are decrypted from the live secrets backend/live ciphertext at hub setup and runner-binding credential values come from the live secret store (not copied into the snapshot: the frozen configuration is stored verbatim in the immutable row, including any credential-shaped values in the environment profile's `config_json` or a model-backend's `default_params`, and masked only at render time); finalization per-agent token-budget enforcement still reads live Agent/token-budget configuration. Operator controls remain live by design: model-backend deactivation/health is enforced at validation and active-only hub loading for minted runs, and a bound runner-credential backend must still exist and be active at dispatch. The snapshot freezes model-backend membership/config/identity/name (including fallbacks, check judges and correction backends), runner-binding definitions and bound backend identity/config, the frozen environment profile and Local-tier opt-in, the closed slot adapter identity/capabilities, and the agent capability/connector-grant/conformance facts — it does not store decrypted credentials.

## QA History

- 2026-12-27: Recorded the skills and MCP servers offered by pinned agent bundles in the `agent_runtime` slot configuration, with content digests or explicit not-observed values (FAR-3612).
- 2026-12-23: The `policy_decision` and `policy_enforcement` slots now pin the read-only baked control-plane policy bundle (identity, version, canonical digest and read-only marker) instead of recording an unbound state; the policy decision and enforcement boundary proof covers historical invariance after a bundle change and rejection of in-workspace writes (FAR-3361 / FLOOR-05 / FLOOR-06).
- 2026-12-22: Pinned the execution-environment slot fields (adapter identity, digest, contract version, resolved capabilities and named degrades), added fail-closed dispatch capability checks for the pinned snapshot and the selected live provider with the named `SandboxCapabilityRefusedError`, and added the integration proof that a live environment-binding change after mint leaves the historical snapshot unchanged.
- 2026-12-22: Added the snapshot-level identity (owning run id, mint timestamp and derived canonical snapshot digest) and its per-field provenance to the rendered binding-snapshot payload (SNAP-05), sealed over the masked rendered snapshot bytes and resealed after evidence redaction; rendered the identity and provenance on the run record and first-run receipt; added the real-Postgres evidence-export + separate-process offline-verification proof (identity/provenance match the run record; tampering either fails offline verification; redacted pack stays verifiable and credential-free) plus unit proofs for the digest, masking and provenance classes.
- 2026-12-22: Key lifecycle changes (rotation or revocation) leave a minted run's binding snapshot untouched: a real-Postgres integration proof rotates and revokes keys, denies new broker token minting, and asserts the historical run detail and signed evidence record still render the original snapshot provenance and model identity (KEYS-04).

- 2026-12-21: Added mint-time model class resolution against the gateway's declared served classes (SNAP-03): served-class identity with derived provenance, named fail-closed refusal for an unserved class with no declared fallback, declared-fallback distinct served identity/origin recording, legacy `_resolved_model` fallback preservation, and conformance plus unit proofs. Updated the base-cell snapshot expectations now that served identity is resolved at mint.

- 2026-12-16: Added the per-slot immutable run binding snapshot, mint-time freeze, DB immutability trigger and snapshot-driven model/sandbox dispatch with unit and real-Postgres pause/resume integration proofs. QA iteration 2 replaced fabricated capabilities with concrete adapter/provider/model-backend derivation and honest unbound states, restored fail-closed model-backend deactivation/health checks for minted runs, and froze runner-binding definitions/opt-in/backend facts so paused-run resume does not depend on live profile/agent/binding config.
- 2026-12-21: Historical reads (run record API, first-run receipt, signed evidence-pack run record) now render the frozen binding snapshot values from the immutable snapshot rows only, with a real-Postgres integration proof that updating and removing live model-backend, environment-profile, agent, runner-binding and connector configuration leaves the rendered snapshot unchanged and that no live binding/config table is queried.

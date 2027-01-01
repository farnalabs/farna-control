---
id: feat-core-egress-broker
prd: 7.7
adr: []
code:
  - backend/src/farna/endpoint_profiles.py
  - backend/src/farna/adapters/model_endpoint/__init__.py
  - backend/src/farna/composition_root/model_endpoint.py
  - backend/src/farna/binding_snapshot/build.py
  - backend/src/farna/binding_snapshot/mint.py
  - backend/src/farna/api/routes/pipelines.py
  - backend/src/farna/core/egress_broker.py
  - backend/src/farna/core/egress_mediation.py
  - backend/src/farna/core/egress_mediator.py
  - backend/src/farna/core/model_call_capture.py
  - backend/src/farna/api/routes/egress_broker.py
  - backend/src/farna/core/egress_metrics.py
  - backend/src/farna/core/pipeline_engine/egress.py
  - backend/src/farna/core/pipeline_engine/node_sandbox_commands.py
  - backend/src/farna/core/pipeline_engine/node_runner.py
  - backend/src/farna/core/pipeline_engine/sandbox_mode.py
  - backend/src/farna/core/bundled_runner/runner_dispatch.py
  - backend/src/farna/core/runtime_provider/docker.py
  - backend/src/farna/core/runtime_provider/k8s.py
unit-tests:
  - backend/tests/unit/api/test_egress_broker_proxy.py
  - backend/tests/unit/core/test_egress_broker.py
  - backend/tests/unit/core/test_egress_mediation.py
  - backend/tests/unit/core/test_egress_mediator.py
  - backend/tests/unit/core/test_model_call_capture.py
  - backend/tests/unit/core/test_egress_metrics.py
  - backend/tests/unit/core/test_endpoint_profiles.py
  - backend/tests/unit/core/test_endpoint_profile_single_seam_swap.py
  - backend/tests/unit/graph_validator/test_endpoint_profile_config_gate.py
  - backend/tests/unit/test_ci_cell_matrix_live_parity.py
  - backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py
  - backend/tests/integration/test_egress_broker_base_cell.py
  - backend/tests/integration/test_egress_broker_mediation.py
  - backend/tests/integration/test_key_lifecycle_snapshot.py
bdd:
  - backend/tests/bdd/features/security/egress_broker.feature
depends-on: []
status: covered
---

# Egress Broker Tokens

The control-plane egress broker mints an opaque, short-lived, audience-bound
token for each run. The job container receives only that token; provider
credentials are sealed inside the authenticated-encryption token payload and
stay host-side — they never enter the container environment, mounted files or
visible configuration. The production consumer is the control-plane proxy
route ``POST /api/v1/egress/broker/{run_id}/proxy/{credential_env}/{upstream_path:path}``: it
accepts the token from ``Authorization: Bearer`` or from ``x-api-key`` (the
header Anthropic SDK clients send the configured provider API key in), verifies
it against the run, the ``model-egress`` audience and expiry, resolves the
host-side credential and injects it on the outbound upstream request. Token
verification denies reuse from another run, from the wrong audience and after
expiry, recording each denial in the bounded broker ledger, the structured log
and the denied-token metric. Broker token minting is gated on the run's live
key state before any token is issued: a security-revoked run key (for example
operator revocation), a revoked owner state or a revoked grant denies the mint
fail-closed with `egress.broker_token_denied` (KEYS-04); a key revoked only by
the run-teardown seal still allows a recovered run to rotate to a fresh
credential.

Mediation (EGRESS-02 / EGRESS-04) routes broker-enabled Docker jobs through a
self-hosted egress mediator by default (`FARNA_CONTROL_EGRESS_MEDIATION=required`).
Only the Docker tier uses this mediator: E2B enforces node-level selected
egress in-sandbox with the fail-closed policy script, while Kubernetes and local
runners refuse `selected`.
The job attaches only to the internal mediated network, receives proxy variables
carrying a separate general-egress token, and fails closed before a container is
created or a token is minted when the mediator is missing or unhealthy
(`egress.mediator_unavailable`). A custom workspace network or a container with
another attached network is refused as an unmediated path
(`egress.workspace_network_unmediated` / `egress.unmediated_path`). The mediator
authenticates the per-run token, refuses destinations outside the sealed policy
(`egress.destination_denied`), resolves and pins public addresses, and relays
the connection. Every proxied model call writes one `model_call_metadata`
observation-capture record with observed provenance, the served model identity
and token counts, never prompt or response content.

## Behaviors

- [x] The job container receives a per-run opaque short-lived audience-bound
      broker token and no provider credential in its environment, mounted files
      or visible configuration; provider credentials are retained host-side and
      a seeded provider key fails closed
      <!-- behaviour: egress-broker-01 | tests: backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py::test_build_sandbox_envs_issues_broker_token_instead_of_runner_bindings, backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py::test_build_sandbox_envs_rejects_provider_key_in_node_env_vars, backend/tests/integration/test_egress_broker_base_cell.py::test_live_base_cell_carries_broker_token_and_no_provider_credential, backend/tests/unit/core/bundled_runner/test_runner_dispatch_node.py::test_run_bundled_runner_node_rejects_seeded_provider_key_before_exec -->
- [x] Broker tokens are scoped to run and audience, expire, and cannot be
      replayed by another run or audience; each denial is recorded
      <!-- behaviour: egress-broker-02 | tests: backend/tests/unit/core/test_egress_broker.py::test_broker_token_replay_is_denied_and_recorded_for_run_audience_and_expiry -->
- [x] The control-plane broker consumer redeems the per-run token on the
      mediated proxy path and injects the host-side provider credential; a
      token minted by one broker process is redeemable by a restarted or fresh
      broker process, and a denied replay is rejected by the consumer route
      <!-- behaviour: egress-broker-03 | tests: backend/tests/unit/api/test_egress_broker_proxy.py::test_minted_token_is_redeemed_and_host_credential_injected, backend/tests/unit/api/test_egress_broker_proxy.py::test_replayed_wrong_audience_and_expired_tokens_are_denied_and_recorded, backend/tests/unit/core/test_egress_broker.py::test_host_credentials_resolve_across_broker_instances_and_after_restart -->
- [x] A security-revoked run key — or a revoked owner state or grant state —
      denies a new broker token BEFORE any token is minted (fail closed), while
      a run-teardown-seal revocation still allows a recovered run to rotate;
      every async dispatch seam gates minting on the run's live key state and
      propagates the typed `egress.broker_token_denied` denial before any
      script or LLM command runs
      <!-- behaviour: egress-broker-05 | tests: backend/tests/unit/core/test_egress_broker.py::test_assert_run_broker_token_mintable_denies_revoked_key_before_mint, backend/tests/integration/test_key_lifecycle_snapshot.py::test_revoked_key_cannot_mint_broker_token_and_historical_snapshot_is_unchanged, backend/tests/integration/test_key_lifecycle_snapshot.py::test_revoked_owner_state_and_grant_deny_broker_token_minting, backend/tests/unit/pipeline_engine/test_sandbox_agent_script_mode.py::test_revoked_key_denies_broker_token_mint_before_sandbox_command, backend/tests/unit/pipeline_engine/test_sandbox_agent_script_mode.py::test_revoked_key_denies_broker_token_mint_before_llm_sandbox_command -->
- [x] The model-endpoint port exposes the direct-provider and external-gateway
      endpoint profiles as real named bindings behind one closed configuration
      schema; the profile is selected per pipeline through
      `config_json.endpoint_profile`, validated at bind time (pipeline API and
      GraphValidator) and again at run-binding mint time, frozen onto the run
      snapshot and pinned in the model_endpoint slot snapshot, sealed into the
      per-run broker token, and used by the broker to route the mediated call
      to the bound profile URL and timeout with the same allowed loopback
      networks the validator granted; the observed model call capture records
      the profile name only when a profile was sealed (never a fabricated
      default), and both profiles pass the conformance kit, real loopback live
      parity and a single-seam swap proof that changes only the model-endpoint
      slot
      <!-- behaviour: egress-broker-06 | tests: backend/tests/unit/core/test_endpoint_profiles.py::test_endpoint_profile_adapters_bind_and_round_trip_the_model_endpoint_contract, backend/tests/unit/core/test_endpoint_profile_single_seam_swap.py::test_endpoint_profile_swap_changes_only_the_model_endpoint_slot, backend/tests/unit/test_ci_cell_matrix_live_parity.py::test_gateway_live_result_records_the_actual_conformance_kit_digest, backend/tests/unit/api/test_pipeline_graph_roundtrip.py::test_pipeline_create_validates_and_normalizes_endpoint_profile, backend/tests/unit/api/test_pipeline_graph_roundtrip.py::test_patch_graph_and_endpoint_profile_freezes_selection_in_snapshot, backend/tests/unit/db/test_run_binding_snapshot.py::test_mint_pins_the_endpoint_profile_frozen_in_the_pipeline_config, backend/tests/unit/db/test_run_binding_snapshot.py::test_ensure_mints_the_endpoint_profile_from_the_frozen_snapshot_config, backend/tests/unit/core/pipeline_engine/test_runner_binding_env_injection.py::test_build_sandbox_envs_seals_the_frozen_run_endpoint_profile, backend/tests/unit/api/test_egress_broker_proxy.py::test_sealed_endpoint_profile_routes_upstream_and_records_its_name, backend/tests/unit/api/test_egress_broker_proxy.py::test_loopback_gateway_profile_reaches_the_loopback_target_through_the_ssrf_floor, backend/tests/unit/api/test_egress_broker_proxy.py::test_route_records_the_sealed_endpoint_profile_name -->
- [x] Broker-enabled Docker job egress is mediated by default (Docker tier
      only; E2B enforces selected egress in-sandbox, Kubernetes/local refuse it):
      proxy traffic carries a per-run general-egress token whose sealed policy
      the mediator enforces, every proxied model call records observed
      `model_call_metadata` (served model identity and token counts, never
      prompt or response content), disallowed destinations and unmediated
      network paths are refused with named codes, and a missing or unhealthy
      mediator fails closed before a container is created or a token is minted
      <!-- behaviour: egress-broker-04 | tests: backend/tests/integration/test_egress_broker_mediation.py::test_mediation_model_call_traverses_broker_with_observed_metadata, backend/tests/integration/test_egress_broker_mediation.py::test_model_call_traverses_real_mediator_into_broker_and_postgres, backend/tests/unit/core/test_egress_mediator.py::test_socket_disallowed_destination_is_denied_without_resolving, backend/tests/unit/core/test_egress_mediation.py::test_assert_mediator_available_retries_then_fails_closed, backend/tests/unit/runtime_provider/test_docker_provider.py::test_create_workspace_mediated_refuses_custom_workspace_network -->

## QA History

- 2027-01-01: Closed the pre-PR review findings on EGRESS-03: wired the production selection path end to end through the pipeline `config_json.endpoint_profile` (validated at the pipeline API and GraphValidator, frozen onto the pipeline snapshot, re-validated and pinned at run-binding mint, read from the frozen model_endpoint slot when sealing the broker token), removed the fabricated default profile name from the observed call capture (recorded only when a profile was sealed), aligned the broker proxy's pinned-client loopback allowlist with the profile validator's permitted networks, and deduplicated the live-parity limitation bullets per seam. Added production-path API, mint, dispatch-token, SSRF-floor and broker tests.
- 2026-12-29: **Improve Architecture product-map walk** - closed the BDD
  coverage gap (`bdd: []`): added
  `backend/tests/bdd/features/security/egress_broker.feature` with executing
  step definitions in `backend/tests/bdd/steps/test_egress_broker_bdd.py`. The scenarios
  drive the real broker mint/verify/deny ledger (run/audience/expiry/tamper
  denials), host-side credential sealing, the container credential guard
  (environment name and secret-value findings, mounted files), the OpenCode
  egress config routing and foreign-apiKey guard, and the HTTP proxy route
  (minted-token redemption with host credential injection and wrong-run
  denial). No product code changed.

- 2026-12-28: Added default mediated egress for broker-enabled Docker jobs (EGRESS-02 / EGRESS-04): the egress mediator applies sealed destination policies, destination refusals and unmediated-path refusals use named codes, mint and dispatch fail closed when the mediator is absent, and every proxied model call writes observed `model_call_metadata` captures. Added unit and real-Postgres integration proofs.
- 2026-12-22: Added the KEYS-04 key-state gate before broker token minting: every async dispatch seam validates the run's live key state (revoked key / revoked owner state / revoked grant state) and denies minting before any token is issued. The E2B dispatch seam propagates the typed `EgressTokenMintDeniedError` as `egress.broker_token_denied` before any script or LLM command runs (never a `ScriptFailedError` or retryable `sandbox.no_output_json`). Added unit and real-Postgres integration proofs (including the denied token-minting negative case and historical snapshot invariance).

---
id: feat-deployment-drain
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/deployment.py
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/api/routes/triggers.py
  - backend/src/farna/api/mcp_tools/runs.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/db/models/run.py
  - backend/src/farna/db/migrations/versions/0381_runs_admission_deferred.py
  - backend/src/farna/core/dispatch.py
  - backend/src/farna/core/pipeline_execution.py
  - backend/src/farna/core/deploy_drain_gate.py
  - backend/src/farna/db/crud/_gate_advisory_lock.py
  - deploy/supervisor/supervisord.conf
  - deploy/compose/docker-compose.prod.yml
  - backend/src/farna/db/models/system_config.py
  - backend/src/farna/core/system_audit_logger.py
  - backend/src/farna/core/exceptions.py
  - backend/src/farna/api/db_error_handling.py
  - backend/src/farna/api/main.py
  - .github/workflows/deploy.yml
unit-tests:
  - backend/tests/unit/api/test_deployment_endpoint.py
  - backend/tests/unit/api/test_db_error_handling.py
  - backend/tests/unit/api/test_runs_endpoint.py
  - backend/tests/unit/api/test_runs_rerun_endpoint.py
  - backend/tests/unit/api/test_triggers_routes_coverage.py
  - backend/tests/unit/api/test_mcp_server_coverage_gaps.py
  - backend/tests/unit/db/test_journey_create_run.py
  - backend/tests/unit/db/test_deployment_drain_deferral.py
  - backend/tests/unit/test_dispatch.py
  - backend/tests/unit/core/test_deploy_drain_gate.py
  - backend/tests/architecture/test_compose_stop_grace.py
  - backend/tests/integration/test_far1862_pending_reclaim_coverage.py
  - backend/tests/integration/test_runner_capacity_gate.py
  - backend/tests/integration/test_deploy_drain_claim_gate.py
bdd: []
depends-on: [feat-container-deployment, feat-runs, feat-core-runtime-provider-core]
status: covered
---

# Deployment Drain

The operational control plane a deploy pipeline uses to freeze new sandbox work
before replacing a running instance. Two REST endpoints ship under
`/api/v1/deployment`: an unauthenticated, public-safe build/runtime readout
that the CI/CD pipelines poll to confirm which build is live, and a
token-guarded drain toggle that writes an instance-wide admission flag read by
every run-creation path. A composed deploy enters the drain, waits for the live
sandbox population to converge, replaces the instance, then clears the drain
(`.github/workflows/deploy.yml`). The surface ships REST only, with no manifest
route, no admin screen and no MCP tool, so it is tracked here rather than in the
manifest `features:` registry.

## Behaviors

- [x] `GET /api/v1/deployment` is deliberately UNAUTHENTICATED so the deploy
      pipelines (`deploy.yml`, `rc-validate.yml`, `deploy-watchdog.yml`,
      `deploy-staleness-check.yml`) can verify the live build with no
      principal, and a request carrying no `Authorization` header answers
      `200` (`api/routes/deployment.py`;
      `test_deployment_endpoint.py::TestDeploymentInfo::test_unauthenticated_reachable_returns_200`).
      <!-- behaviour: deployment-drain-01 | tests: backend/tests/unit/api/test_deployment_endpoint.py, backend/tests/unit/api/test_deployment_endpoint.py::test_unauthenticated_reachable_returns_200 -->
- [x] The readout returns `version`, `uptime_seconds`, `started_at` (tz-aware
      ISO-8601 UTC), `python_version`, `environment` (defaulting to
      `development`), `git_sha`, `git_commit_timestamp`, `build_timestamp`,
      `active_sandbox_runs` and `deployment_drain`. Absent build identifiers
      fall back to empty strings so the endpoint is always safe to call
      (`test_response_has_required_fields`,
      `test_environment_defaults_to_development`,
      `test_build_metadata_falls_back_to_empty`,
      `test_started_at_is_valid_iso_datetime`).
      <!-- behaviour: deployment-drain-02 | tests: backend/tests/unit/api/test_deployment_endpoint.py::test_response_has_required_fields, backend/tests/unit/api/test_deployment_endpoint.py::test_environment_defaults_to_development, backend/tests/unit/api/test_deployment_endpoint.py::test_build_metadata_falls_back_to_empty, backend/tests/unit/api/test_deployment_endpoint.py::test_started_at_is_valid_iso_datetime -->
- [x] The response is public-safe by construction: it omits `hostname` and
      `ci_job_url` and the deployment source repository's free text
      (`git_branch`, `git_commit_message`), because a self-hosted operator may
      build from a private fork and no consumer reads them (FAR-1975).
      `test_sensitive_fields_absent`, `test_source_repo_free_text_absent`,
      `test_no_tenant_or_credential_fields`.
      <!-- behaviour: deployment-drain-03 | tests: backend/tests/unit/api/test_deployment_endpoint.py::test_sensitive_fields_absent, backend/tests/unit/api/test_deployment_endpoint.py::test_source_repo_free_text_absent, backend/tests/unit/api/test_deployment_endpoint.py::test_no_tenant_or_credential_fields -->
- [x] `active_sandbox_runs` is the instance-wide deploy-drain population: every
      `running` run with a live `sandbox_dispatch_state` marker, excluding
      `cleared_at_hitl` tombstones and carrying no tenant filter. It is the same
      live-marker population the per-org capacity gate uses, so capacity
      accounting and the drain wait cannot disagree
      (`db/crud/run.py::count_active_runner_dispatches_for_deployment`;
      `test_active_sandbox_runs_is_reported`,
      `test_active_sandbox_query_excludes_non_running_runs`;
      `test_runner_capacity_gate.py` F6).
      <!-- behaviour: deployment-drain-04 | tests: backend/tests/integration/test_runner_capacity_gate.py, backend/tests/unit/api/test_deployment_endpoint.py::test_active_sandbox_runs_is_reported, backend/tests/unit/api/test_deployment_endpoint.py::test_active_sandbox_query_excludes_non_running_runs -->
- [x] `POST /api/v1/deployment/drain?active=<bool>` is guarded by a bearer
      credential compared in constant time (`hmac.compare_digest`) against
      `FARNA_CONTROL_DEPLOY_DRAIN_TOKEN`. The route answers `503` when the
      environment variable is unset or the header is not a bearer token, `403`
      when the supplied token is wrong, and `200 {"active": <bool>}` when it is
      accepted (`_require_drain_token`;
      `test_missing_or_invalid_token_is_rejected`,
      `test_unconfigured_token_is_rejected`,
      `test_valid_token_persists_value_and_audits`).
      <!-- behaviour: deployment-drain-05 | tests: backend/tests/unit/api/test_deployment_endpoint.py::test_missing_or_invalid_token_is_rejected, backend/tests/unit/api/test_deployment_endpoint.py::test_unconfigured_token_is_rejected, backend/tests/unit/api/test_deployment_endpoint.py::test_valid_token_persists_value_and_audits -->
- [x] A toggle takes the transaction-scoped Postgres advisory lock
      `deployment_drain`, writes the `system_config` key `deployment_drain` to
      `{active, updated_at, source: "deploy-workflow"}` and appends the system
      audit event `deployment_drain_changed` (resource `deployment`) in the same
      transaction (`_set_drain`, `db/crud/_gate_advisory_lock.py`;
      `test_set_drain_writes_config_and_audit`). The lock is a no-op off
      Postgres, which is why the sqlite-backed tests exercise the write without
      it.
      <!-- behaviour: deployment-drain-06 | tests: backend/tests/unit/api/test_deployment_endpoint.py::test_set_drain_writes_config_and_audit -->
- [x] Run admission enforces the flag with an ORIGIN-AWARE decision (FAR-3135).
      `create_run` calls `_deployment_drain_defers` after the org-deleted,
      capacity and pipeline-state gates; it acquires the SAME advisory lock
      BEFORE reading the flag, so a drain activation cannot commit between the
      admission decision and the run insert. Only an exact `active is True`
      holds anything. A fire-originated run (cron, polling, ongoing, webhook,
      agent_signal, slack_app_mention) is ADMITTED and stamped
      `admission_deferred_at`; an interactive origin (manual, rerun, correction)
      raises `DeploymentDrainError`. A non-sandbox graph is admitted either way.
      (`db/crud/run.py::DRAIN_DEFERRABLE_TRIGGER_TYPES`;
      `test_deployment_drain_deferral.py::test_each_fire_origin_is_persisted_not_refused`,
      `test_journey_create_run.py::test_active_drain_refuses_sandbox_graph`).
      <!-- behaviour: deployment-drain-07 | tests: backend/tests/unit/db/test_deployment_drain_deferral.py::test_each_fire_origin_is_persisted_not_refused, backend/tests/unit/db/test_journey_create_run.py::test_active_drain_refuses_sandbox_graph -->
- [x] The drain targets SANDBOX work only: a run is held only when its frozen
      snapshot graph contains a top-level `sandbox_agent` node, and a
      non-sandbox graph is admitted during an active drain. Composite snapshots
      are expanded at creation time, so a sandbox sub-node of a composite
      appears at the top level and is found
      (`_graph_contains_sandbox_agent`;
      `test_active_drain_admits_non_sandbox_graph`,
      `test_non_sandbox_graph_is_admitted_during_a_drain`).
      <!-- behaviour: deployment-drain-08 | tests: backend/tests/unit/db/test_journey_create_run.py::test_active_drain_admits_non_sandbox_graph, backend/tests/unit/db/test_deployment_drain_deferral.py::test_non_sandbox_graph_is_admitted_during_a_drain -->
- [x] The admission read fails CLOSED: a `SQLAlchemyError` reading the drain
      flag propagates rather than silently admitting a sandbox run while a
      drain may be active (`test_drain_flag_read_failure_propagates`).
      <!-- behaviour: deployment-drain-09 | tests: backend/tests/unit/db/test_journey_create_run.py::test_drain_flag_read_failure_propagates -->
- [x] An INTERACTIVE refusal is mapped to a typed outcome by every origin that
      catches it, and by the shared error table: the manual run/rerun and
      test-trigger REST routes answer a typed `409` (`deployment_drain_http` /
      `triggers_paused_http` in `api/routes/runs.py`), the MCP `trigger_pipeline`
      tool returns a branchable `deployment_drain` envelope, and
      `handle_db_errors` classifies the drain BEFORE the
      `TriggersPausedError` base it subclasses. A drain raises
      `DeploymentDrainError`, whose message names the drain, so a background
      origin that still catches the base type keeps treating it as a typed
      refusal rather than a crash. Fire origins never reach this mapping any
      more — they are deferred instead (behaviour 12).
      <!-- behaviour: deployment-drain-10 | tests: backend/tests/unit/api/test_db_error_handling.py, backend/tests/unit/api/test_runs_endpoint.py::test_trigger_run_deployment_drain_returns_typed_409, backend/tests/unit/api/test_runs_rerun_endpoint.py::test_rerun_deployment_drain_returns_typed_409, backend/tests/unit/api/test_triggers_routes_coverage.py::test_test_trigger_deployment_drain_returns_typed_409, backend/tests/unit/api/test_mcp_server_coverage_gaps.py::test_deployment_drain_error_mapping, backend/tests/unit/db/test_deployment_drain_deferral.py::test_interactive_origin_gets_the_retryable_refusal -->
- [x] The production deploy composes the control: it enters the drain before
      pre-deploy migrations, waits for `active_sandbox_runs` to converge, and
      clears the drain after the deploy; a genuine control failure refuses the
      deploy, while the first bootstrap deploy (no token or no live route)
      degrades to the legacy active-run wait gate with a loud warning
      (`.github/workflows/deploy.yml`).
      <!-- behaviour: deployment-drain-11 | tests: backend/tests/architecture/test_workflow_structure.py::test_production_drain_never_stalls_with_a_deploy, backend/tests/architecture/test_workflow_structure.py::test_production_drain_clears_only_after_all_post_deploy_gates, backend/tests/architecture/test_workflow_structure.py::test_production_drain_bootstrap_does_not_deadlock_the_deploy -->

- [x] A drained FIRE is persisted, not dropped. A cron/polling/ongoing/webhook/
      agent_signal/slack_app_mention run whose sandbox graph is held is created
      `pending` with its origin and payload intact and
      `admission_deferred_at` set. The marker is a DEDICATED column, never an
      `error_code` sentinel: a queued run must not read as a failure. The run has
      executed no node (no `dispatched_at`, no dispatch phase, no claim), so
      re-dispatching it cannot repeat an external side effect.
      <!-- behaviour: deployment-drain-12 | tests: backend/tests/unit/db/test_deployment_drain_deferral.py::test_cron_fire_deferred_so_the_consumed_epoch_still_runs, backend/tests/unit/db/test_deployment_drain_deferral.py::test_webhook_fire_deferred_so_the_delivery_is_not_acked_away, backend/tests/unit/db/test_deployment_drain_deferral.py::test_agent_signal_child_deferred_so_it_is_not_dropped, backend/tests/unit/db/test_deployment_drain_deferral.py::test_deferred_run_never_dispatched_a_node -->
- [x] `dispatch_run` is the single hold/release decision point for a deferred
      run. While the drain is active it returns `deferred` with no enqueue and
      no `dispatched_at` (the marker stays); once the drain releases it clears
      `admission_deferred_at` in the same admission transaction and enqueues. An
      unreadable drain flag at dispatch fails closed (stays held, retried by the
      next reconcile tick).
      <!-- behaviour: deployment-drain-13 | tests: backend/tests/unit/test_dispatch.py::test_held_without_enqueue_while_the_drain_is_active, backend/tests/unit/test_dispatch.py::test_dispatched_and_marker_cleared_once_the_drain_releases, backend/tests/unit/test_dispatch.py::test_a_run_without_the_marker_never_reads_the_drain -->
- [x] The deferred population is operable: `GET /api/v1/deployment` reports
      `deferred_admission_runs` and `deferred_admission_oldest_at`, so an
      operator sees the drain is holding work and for how long, and releasing
      the drain reports `admission_deferred_runs_released` on its response and in
      the `deployment_drain_changed` audit payload. A released drain nudges
      `dispatcher_reconcile` immediately, so the deferred fires re-dispatch on
      one nudge rather than one cron cadence.
      <!-- behaviour: deployment-drain-14 | tests: backend/tests/unit/api/test_deployment_endpoint.py::test_deferred_admission_population_is_reported, backend/tests/unit/api/test_deployment_endpoint.py::test_release_nudges_the_reconcile_and_reports_the_released_count, backend/tests/unit/core/test_takeover_redispatch.py::test_releasing_the_drain_nudges_and_entering_it_does_not -->
- [x] The dispatcher reconcile does not misreport a drain hold as capacity
      backpressure: an admission-deferred pending row is NOT stamped with the
      `pipeline_capacity` marker; it is handed straight to `dispatch_run`, which
      owns the hold/release decision.
      <!-- behaviour: deployment-drain-15 | tests: backend/tests/unit/cron_helpers/test_dispatcher_reconcile.py::test_admission_deferred_row_is_not_capacity_marked -->
- [x] A deferred run is excluded from the stale-run `never_dispatched`
      terminalizer (exactly like the capacity markers), so a deploy longer than
      the 300s window cannot silently kill the work the deferral preserved. The
      neighbouring control run without the marker is still swept.
      <!-- behaviour: deployment-drain-16 | tests: backend/tests/integration/test_far1862_pending_reclaim_coverage.py::test_deferred_admission_run_is_never_terminalised_as_never_dispatched -->
- [x] Every Compose stop window outlasts the SAQ worker drain: `saq-runner` /
      `saq-system` / the all-in-one `farna-control` declare a
      `stop_grace_period` above the 30s job-drain grace + 60s cancellation
      ceiling + handback, the all-in-one container additionally exceeds the SUM
      of supervisord's per-program `stopwaitsecs` (which it applies
      sequentially), and the packaged release bundle carries the window through.
      A floor pin fails if any window shrinks.
      <!-- behaviour: deployment-drain-17 | tests: backend/tests/architecture/test_compose_stop_grace.py::test_every_worker_service_stop_window_outlasts_the_drain, backend/tests/architecture/test_compose_stop_grace.py::test_all_in_one_container_window_exceeds_supervisords_sequential_budget, backend/tests/architecture/test_compose_stop_grace.py::test_release_bundle_keeps_the_stop_window, backend/tests/architecture/test_compose_stop_grace.py::test_supervisord_worker_stop_window_outlasts_the_drain -->

- [x] While a deployment drain is active the SAQ runs worker does not CLAIM new
      sandbox-graph executions: `execute_run` calls the claim-time gate before
      claiming, which parks a `pending`, non-cancelled run whose frozen snapshot
      graph contains a `sandbox_agent` node (`admission_deferred_at` stamped,
      `dispatched_at` / `dispatcher` / `heartbeat_at` cleared, status still
      `pending`) and returns `deferred_deploy_drain`; an inactive or absent
      drain is one flag read with no run query, a non-sandbox graph,
      non-pending status, cancellation request or missing run proceeds to the
      ordinary claim path, and a flag read error propagates (fail hard). The
      parked row is released after the drain clears by the existing drain
      mechanics (`dispatch_run`'s hold, the reconcile pending leg, the FAR-3149
      nudge); in-flight runs finish untouched and the FAR-1627 shutdown handback
      is unchanged (FAR-3841).
      <!-- behaviour: deployment-drain-18 | tests: backend/tests/unit/core/test_deploy_drain_gate.py::test_active_drain_with_pending_sandbox_run_defers_and_parks_row, backend/tests/unit/core/test_deploy_drain_gate.py::test_execute_run_returns_deferred_without_claiming, backend/tests/unit/core/test_deploy_drain_gate.py::test_flag_read_error_propagates_fail_hard, backend/tests/unit/core/test_deploy_drain_gate.py::test_inactive_drain_returns_false_without_any_run_row, backend/tests/integration/test_deploy_drain_claim_gate.py::test_active_drain_defers_pending_sandbox_run, backend/tests/integration/test_deploy_drain_claim_gate.py::test_deferred_row_survives_the_never_dispatched_sweep_and_is_reconciled -->

## Known Gaps


- **No manifest route, admin UI or MCP tool.** The drain is a `curl`-only
  operational control consumed by the deploy workflow, so an operator can only
  inspect or toggle it with the bearer token and the endpoint.
- **The drain does not cancel running work.** It refuses new sandbox pipeline
  runs (an interactive one), defers a fire-originated one, and since FAR-3841
  the SAQ runs worker's claim-time gate stops it CLAIMING a new sandbox-graph
  execution while the drain is active (parking the pending row with
  `admission_deferred_at`). Already-running sandbox runs keep going until they
  finish, and the workflow separately waits for the live population to drain
  (bounded by the deploy step's own timeout). There is no cancel-on-drain.
- **The sandbox-node scan is top-level and fail-open.** `_graph_contains_sandbox_agent`
  returns `False` for a non-dict graph or a missing `nodes` list, so a malformed
  snapshot would be admitted during a drain. Normal creation always expands a
  well-formed graph, so this is a defensive-only hole.
- **Instance-wide, not per-organisation.** The flag lives in `system_config`
  and freezes every org's sandbox admission at once; there is no per-org or
  per-team drain scope and no scheduled/automatic drain window.

## QA History

- 2026-12-20: **Improve Architecture product-map walk**: closed the production
  deploy orchestration behaviour (`deployment-drain-11`) by binding it to the
  real `deploy.yml` structure tests and adding
  `test_production_drain_never_stalls_with_a_deploy`, which pins the step
  ordering (`Enter production sandbox drain` precedes `Pre-deploy migrations
  (one-off machine)`). Combined with the existing post-deploy clear ordering and
  bootstrap-degradation tests, every clause is now proven; the entry's derived
  status is `covered` and the baseline entry is cleared.

- 2026-11-29: **Improve Architecture walk** - closed the two recorded refusal
  gaps. The drain now raises `DeploymentDrainError` (a `TriggersPausedError`
  subclass carrying its own "Deployment drain is active" message) instead of
  the bare base error, and the shared `handle_db_errors` table classifies it
  before its pause base. The manual trigger/rerun routes, the test-trigger
  route's in-body chain and the MCP `trigger_pipeline` tool now catch it and
  answer a typed 409 / `deployment_drain` envelope rather than
  `500`/`server_error`. Background origins keep catching the base type
  unchanged. Pinned by `TestDeploymentDrainMapping`, the three route-level
  drain tests, `TestTriggerPipelinePaths::test_deployment_drain_error_mapping`
  and the updated `TestDeploymentDrainAdmission` (asserts the new type).
- 2026-11-24: **Improve Architecture product-map walk** - entry added for a
  shipped but untracked operational surface. The public readout, the
  bearer-token drain toggle, the advisory-lock plus audit write, the
  `sandbox_agent`-scoped admission gate (and its fail-closed flag read), and the
  deploy-workflow composition were verified against `api/routes/deployment.py`,
  `db/crud/run.py`, `db/crud/_gate_advisory_lock.py`,
  `.github/workflows/deploy.yml` and the cited unit/integration suites. The
  per-origin refusal mapping was checked across `api/routes/runs.py`,
  `api/routes/triggers.py`, `api/routes/webhooks.py`, `api/routes/slack.py`,
  `core/cron_helpers.py` and `core/trigger_engine/agent_signal.py`; the
  test-trigger, manual run/rerun and MCP `trigger_pipeline` `500`/`server_error`
  refusals are recorded as a gap rather than fixed in this docs-only walk.
  Status: covered, with the CI-only control, no cancel-on-drain,
  `TriggersPausedError` reuse, test-trigger/manual-run/MCP `500`/`server_error`,
  fail-open malformed-graph scan and instance-wide scope recorded as honest
  gaps.
- 2026-12-14: **FAR-3135 drain and shutdown semantics** - the drain's refusal
  became origin-aware. A fire-originated run is persisted `pending` with
  `runs.admission_deferred_at` and re-dispatched after the release (nothing
  lost), an interactive one keeps the typed refusal, and `dispatch_run` owns the
  hold/release decision. The marker is excluded from the `never_dispatched`
  terminalizer, the deferred population is visible on the deployment endpoint,
  and every Compose shape now declares a stop window above the SAQ drain (the
  all-in-one bundle also raised supervisord's per-program `stopwaitsecs`, which
  capped the drain at 10s regardless of the container window).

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
  - backend/src/farna/db/crud/_gate_advisory_lock.py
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
  - backend/tests/integration/test_runner_capacity_gate.py
bdd: []
depends-on: [feat-container-deployment, feat-runs, feat-core-runtime-provider-core]
status: partial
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
- [x] Run admission enforces the flag. `create_run` calls
      `_enforce_deployment_drain_gate` after the org-deleted, capacity and
      pipeline-state gates; the gate acquires the SAME advisory lock BEFORE
      reading the flag, so a drain activation cannot commit between the
      admission decision and the run insert. Only an exact `active is True`
      refuses anything (`db/crud/run.py`;
      `test_journey_create_run.py::TestDeploymentDrainAdmission`).
      <!-- behaviour: deployment-drain-07 | tests: backend/tests/unit/db/test_journey_create_run.py -->
- [x] The drain blocks new sandbox pipelines, not every run: it raises
      `TriggersPausedError` only when the run's frozen snapshot graph contains a
      top-level `sandbox_agent` node, and admits non-sandbox graphs during an
      active drain. Composite snapshots are expanded at creation time, so a
      sandbox sub-node of a composite appears at the top level and is found
      (`_graph_contains_sandbox_agent`; `test_active_drain_refuses_sandbox_graph`,
      `test_active_drain_admits_non_sandbox_graph`).
      <!-- behaviour: deployment-drain-08 | tests: backend/tests/unit/db/test_journey_create_run.py::test_active_drain_refuses_sandbox_graph, backend/tests/unit/db/test_journey_create_run.py::test_active_drain_admits_non_sandbox_graph -->
- [x] The admission read fails CLOSED: a `SQLAlchemyError` reading the drain
      flag propagates rather than silently admitting a sandbox run while a
      drain may be active (`test_drain_flag_read_failure_propagates`).
      <!-- behaviour: deployment-drain-09 | tests: backend/tests/unit/db/test_journey_create_run.py::test_drain_flag_read_failure_propagates -->
- [x] The refusal is mapped to a typed outcome by every origin that catches it:
      the cron, polling and agent-signal fire jobs return a typed
      `{status: skipped}` result (`core/cron_helpers.py`,
      `core/trigger_engine/agent_signal.py`), the webhook and Slack routes
      return their own paused payload (`api/routes/webhooks.py`,
      `api/routes/slack.py`), the manual run/rerun and test-trigger REST routes
      answer a typed `409` (`deployment_drain_http` / `triggers_paused_http` in
      `api/routes/runs.py`), and the MCP `trigger_pipeline` tool returns a
      branchable `deployment_drain` envelope. A drain raises
      `DeploymentDrainError`, a `TriggersPausedError` subclass whose message
      names the drain, so the background origins keep catching the base type
      while REST/MCP callers no longer read "triggers are paused for
      organisation None".
      <!-- behaviour: deployment-drain-10 | tests: backend/tests/unit/api/test_db_error_handling.py, backend/tests/unit/api/test_runs_endpoint.py::test_trigger_run_deployment_drain_returns_typed_409, backend/tests/unit/api/test_runs_rerun_endpoint.py::test_rerun_deployment_drain_returns_typed_409, backend/tests/unit/api/test_triggers_routes_coverage.py::test_test_trigger_deployment_drain_returns_typed_409, backend/tests/unit/api/test_mcp_server_coverage_gaps.py::TestTriggerPipelinePaths::test_deployment_drain_error_mapping, backend/tests/unit/db/test_journey_create_run.py::TestDeploymentDrainAdmission -->
- [x] The production deploy composes the control: it enters the drain before
      pre-deploy migrations, waits for `active_sandbox_runs` to converge, and
      clears the drain after the deploy; a genuine control failure refuses the
      deploy, while the first bootstrap deploy (no token or no live route)
      degrades to the legacy active-run wait gate with a loud warning
      (`.github/workflows/deploy.yml`).
      <!-- behaviour: deployment-drain-11 | tests: none -->

## Known Gaps

- **No manifest route, admin UI or MCP tool.** The drain is a `curl`-only
  operational control consumed by the deploy workflow, so an operator can only
  inspect or toggle it with the bearer token and the endpoint.
- **The drain does not stop running work.** It only refuses new sandbox
  pipeline runs. Already-running sandbox runs keep going, and the workflow
  separately waits for the live population to drain (bounded by the deploy
  step's own timeout). There is no cancel-on-drain.
- **The sandbox-node scan is top-level and fail-open.** `_graph_contains_sandbox_agent`
  returns `False` for a non-dict graph or a missing `nodes` list, so a malformed
  snapshot would be admitted during a drain. Normal creation always expands a
  well-formed graph, so this is a defensive-only hole.
- **Instance-wide, not per-organisation.** The flag lives in `system_config`
  and freezes every org's sandbox admission at once; there is no per-org or
  per-team drain scope and no scheduled/automatic drain window.

## QA History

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

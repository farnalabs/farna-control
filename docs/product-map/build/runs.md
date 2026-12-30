---
id: feat-runs
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/runs.py
  - backend/src/farna/api/routes/run_ws.py
  - backend/src/farna/api/routes/viewmodel.py
  - backend/src/farna/api/routes/dashboard.py
  - backend/src/farna/api/routes/lifecycle_maps.py
  - backend/src/farna/api/routes/analytics.py
  - backend/src/farna/db/crud/run.py
  - backend/src/farna/core/pipeline_engine/classify.py
  - backend/src/farna/core/pipeline_execution.py
  - backend/src/farna/core/exceptions.py
  - backend/src/farna/db/models/run.py
  - backend/src/farna/lifecycle.py
  - backend/src/farna/db/migrations/versions/0350_baseline_schema.py
  - backend/src/farna/db/models/run_attempt.py
  - backend/src/farna/db/crud/run_attempts.py
  - backend/src/farna/db/crud/run_node_outputs.py
  - backend/src/farna/db/models/run_node_outputs.py
  - backend/src/farna/core/pipeline_engine/executor.py
  - frontend/src/components/runs/RunAttemptHistory.vue
  - backend/src/farna/core/run_field_provenance.py
  - backend/src/farna/core/evidence_pack/run_record.py
  - backend/src/farna/core/release_evidence/collect.py
  - frontend/src/components/runs/RunAgentProvenance.vue
  - frontend/src/components/runs/agentProvenance.ts
  - frontend/src/views/AgentVersionView.vue
  - backend/src/farna/api/routes/agent_versions.py
  - backend/src/farna/core/line_diff.py
  - backend/src/farna/core/run_not_proven.py
  - backend/src/farna/core/run_authored_values.py
  - backend/src/farna/core/governance_posture.py
  - frontend/src/components/runs/governancePosture.ts
  - backend/src/farna/core/cost_controller
  - frontend/src/utils/runUtils.ts
  - frontend/src/lib/api/runs.ts
  - frontend/src/views/RunsListView.vue
  - frontend/src/utils/runsListFilters.ts
  - frontend/src/utils/runGroups.ts
  - frontend/src/components/runs/RunNotProven.vue
  - frontend/src/components/runs/AgentActivityRecord.vue
  - frontend/src/views/RunAgentActivityView.vue
  - backend/src/farna/capture/activity.py
  - backend/src/farna/api/routes/agent_activity.py
  - backend/src/farna/db/crud/observation_capture.py
  - frontend/src/views/RunDetailView.vue
unit-tests:
  - backend/tests/unit/api/test_runs_endpoint.py
  - backend/tests/unit/api/test_runs_rerun_endpoint.py
  - backend/tests/unit/api/test_runs_rerun_team_gate.py
  - backend/tests/integration/test_pipeline_state_gate_rls.py
  - backend/tests/unit/api/test_run_events_endpoint.py
  - backend/tests/unit/api/test_run_ws.py
  - backend/tests/unit/api/test_run_api_key_auth.py
  - backend/tests/unit/api/test_runs_team_scope.py
  - backend/tests/unit/pipeline_engine/test_run_classification.py
  - backend/tests/unit/core/test_watchdog_firing_record_writer.py
  - backend/tests/unit/core/test_pipeline_execution_watchdog_retry.py
  - backend/tests/unit/core/cost_controller/test_run_warnings.py
  - backend/tests/unit/core/cost_controller/test_cost_aggregate.py
  - backend/tests/unit/api/test_run_attempts_endpoint.py
  - backend/tests/unit/db/crud/test_run_attempts.py
  - backend/tests/unit/core/test_far2078_attempt_instrumentation.py
  - backend/tests/unit/core/test_per_node_completion.py
  - backend/tests/unit/db/test_migration_0337_per_node_completion.py
  - frontend/src/__tests__/RunAttemptHistory.spec.ts
  - backend/tests/unit/core/test_run_agent_provenance.py
  - backend/tests/unit/api/test_runs_agent_provenance.py
  - backend/tests/integration/test_run_agent_provenance_e2e.py
  - frontend/src/__tests__/RunAgentProvenance.spec.ts
  - frontend/src/__tests__/RunDetailAgentProvenance.spec.ts
  - frontend/src/__tests__/AgentVersionView.spec.ts
  - backend/tests/unit/api/test_agent_version_read_endpoint.py
  - backend/tests/unit/api/test_run_start_team_gate.py
  - backend/tests/unit/mcp/test_trigger_pipeline_team_gate.py
  - backend/tests/unit/core/test_run_not_proven.py
  - backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py
  - frontend/src/__tests__/RunDetailNotProven.spec.ts
  - backend/tests/unit/core/test_agent_activity_capture_scope.py
  - backend/tests/unit/api/test_agent_activity_endpoint.py
  - backend/tests/architecture/test_agent_activity_copy.py
  - backend/tests/architecture/test_agent_activity_permission_matrix.py
  - backend/tests/integration/test_observation_capture.py
  - frontend/src/__tests__/RunAgentActivityView.spec.ts
  - backend/tests/unit/core/test_governance_posture.py
  - backend/tests/unit/core/test_run_authored_values.py
  - backend/tests/unit/api/test_run_authored_values_endpoint.py
  - backend/tests/unit/mcp/test_get_run_authored_values.py
  - backend/tests/unit/mcp/test_mcp_governance_posture.py
  - frontend/src/__tests__/RunGovernancePosture.spec.ts
  - frontend/src/__tests__/RunDetailGovernancePosture.spec.ts
  - backend/tests/unit/db/crud/test_runs_list_created_after_filter.py
  - frontend/src/__tests__/runsListFilters.spec.ts
  - frontend/src/__tests__/runGroups.spec.ts
  - frontend/src/__tests__/RunsListLegibility.spec.ts
bdd:
  - backend/tests/bdd/features/errors
  - backend/tests/bdd/features/pipelines/run_lifecycle.feature
  - backend/tests/bdd/features/pipelines/run_sequential.feature
  - backend/tests/bdd/features/users/runner_role.feature
  - backend/tests/bdd/features/observability/active_run_observability.feature
  - backend/tests/bdd/steps/test_pipelines.py
  - backend/tests/bdd/steps/test_alpha_users.py
depends-on:
  - feat-pipelines
status: partial
---

# Run Execution, History & Detail

The `/runs` surface: triggering runs (with thread/runner identity), org-scoped run
listing, stats and heatmaps, run detail with terminal status and guardrail/gate
summaries, cancellation, node-level output and IO inspection, workspace events and
leases, live event polling, node recovery / observation / guardrail-override /
prompt-reveal actions, and error-state recovery BDD (`failed_state` / `recovery`).

The runs list is legible at 20+ concurrent runs without Workspaces (FAR-3683):
pipeline grouping, collapsible groups with per-group active/completed/failed
counts, status grouping, a compact summary scoped to the loaded page (active and
queue counts on this page, loaded count against the list-wide filtered total),
URL + last-used filters (pipeline/status/trigger type/time) and distinct empty
states.

## Run lifecycle state model

`backend/src/farna/lifecycle.py` is the single source of truth for the
run statuses and the legal transitions between them (`TRANSITIONS`:
`(from_status, action, to_status)`, each action documented on one line). Every
derived status set is a projection of that table - `ACTIVE_RUN_STATUSES`,
`EXECUTING_STATUSES` / `PIPELINE_CAPACITY_STATUSES`, `LIVE_STATUSES`,
`TRIGGER_SLOT_HOLDING_STATUSES`, `HITL_CLAIMABLE_RUN_STATUSES`,
`HITL_ACTIONABLE_RUN_STATUSES`, `REDISPATCHABLE_STATUSES` and
`ONGOING_ACTIVE_STATUSES` - so two consumers
can no longer disagree about what "executing" means (the 26-hour capacity
incident was exactly that disagreement).

A non-terminal run is in exactly one class: `queued` (`pending`), `in_flight`
(`running`, `claimed`), `recovering` (`unknown`, holds its slot but is not fresh
work) or `parked` (`awaiting_human`, `hitl_parked`). A terminal status has no
outgoing transition except a declared `reopens_terminal` operator-recovery edge
(only `failed` / `check_failed` may be re-opened, and only back into `running` /
`pending`); every non-terminal status has at least one.

Every entry into execution is capacity-admitted against the pipeline's
`max_concurrent_runs`: the executor's `_check_capacity` on a queued claim, the
HITL claim route's `evaluate_gate_claim_admission` on a gate claim
(`awaiting_human` -> `claimed`), and - FAR-2705 - the capacity predicate inside
the RESUME claim UPDATE (`claim_resume_run_async`). A resume refused at cap
matches no row, so the run keeps its committed decision in
`awaiting_human`/`hitl_parked` and `dispatcher_reconcile` re-dispatches the
resume once a slot frees (a committed human decision is queued, never failed).

The table is pinned by `backend/tests/unit/core/test_run_lifecycle.py` (frozen
literal snapshots of every documented projection, the parsed `ck_runs_status`
constraint asserted equal to the vocabulary, and the proof that a seventh
non-terminal status - or a projection that drops one - fails the pins) and
exercised against the real functions by the Hypothesis state machine in
`backend/tests/integration/test_run_lifecycle_stateful.py` (its own isolated
database, non-superuser RLS, real capacity admission and the real
`dispatcher_reconcile` tick). The PR run uses a small deterministic budget; a
larger budget runs nightly in `.github/workflows/lifecycle-stateful-nightly.yml`.

## Behaviors

- [x] `POST /api/v1/runs` triggers a run (202) carrying `thread_id`; 404 for a missing
      pipeline, 409 for a deleted org, 422 for unknown fields, and 429 on
      rate-limit/capacity conflict (`test_runs_endpoint.py`)
      <!-- behaviour: runs-01 | tests: backend/tests/unit/api/test_runs_endpoint.py -->
- [x] `GET /api/v1/runs` lists org-scoped runs with actor/trigger labels and
      pagination; `GET /stats` and `GET /stats/heatmap` power the run stats/heatmap
      views
      <!-- behaviour: runs-02 | tests: none -->
- [x] Viewer run reads are team-membership bounded (PR #2552): `run.list` floors at
      `viewer`, but a caller whose org role is `viewer` is clamped to the teams its
      account belongs to. The effective owner is
      `COALESCE(runs.owner_team_id, pipelines.owner_team_id)`, so an org-level run
      stays visible to every viewer and a team-private run is visible only to a
      member of the owning team (never an unscoped read). The same predicate applies
      to `GET /runs`, `GET /stats` (on both the Postgres and the portable path) and
      `GET /stats/heatmap`; higher org roles keep the org-wide read
      (`backend/src/farna/db/crud/run.py` `list_runs` / `get_run_stats` /
      `get_run_heatmap`, `db/crud/team_scope.account_team_scope_clause`,
      `backend/tests/unit/test_runs_stats.py`,
      `backend/tests/unit/api/test_runs_endpoint.py`)
      <!-- behaviour: runs-03 | tests: backend/tests/unit/test_runs_stats.py, backend/tests/unit/api/test_runs_endpoint.py -->
- [x] A connector node that reports failure is a failed RUN, not a completed run with
      a failed node (FAR-2090): a `connector` or `dispatch` node envelope whose
      artifact has `status: failed` (or the legacy `connector_failure: true` marker)
      is latched, and finalization downgrades an otherwise-`complete` run to
      `failed` with error code `connector.failed` – or
      `connector.side_effect_unknown` when any observed failure is a cancelled or
      raised write whose upstream effect is unknowable – joining the distinct
      reasons into `error_detail`. Only `connector`/`dispatch` nodes are inspected,
      so an agent output that merely embeds a failed artifact never downgrades a run
      (`backend/src/farna/core/pipeline_engine/executor.py`
      `_downgrade_connector_failures`,
      `backend/tests/unit/pipeline_engine/test_executor.py`)
      <!-- behaviour: runs-04 | tests: backend/tests/unit/pipeline_engine/test_executor.py -->
- [x] `GET /runs/{id}` returns run detail including current status, blocked partial
      summaries (with `null` for non-dicts), guardrail summaries (absent/malformed →
      `null`), `gate_fired` (idempotency gate, email classification, marker delivery
      and success-path markers) and serialized error detail
      <!-- behaviour: runs-05 | tests: none -->
- [x] `POST /runs/{id}/cancel` cancels a run (202); already-terminal and
      `budget_exceeded` runs conflict (409); missing runs 404
      <!-- behaviour: runs-06 | tests: none -->
- [x] `GET /runs/{id}/io`, `GET /runs/{id}/export-fixture`, `GET
      /runs/{id}/nodes/{node_id}/output` expose input/output and fixture export;
      `GET /workspace-lease` and `GET /workspace-events` track the run workspace
      <!-- behaviour: runs-07 | tests: none -->
- [x] `GET /runs/{id}/events` streams chunked run events since a sequence number
      (404 when the run is unknown, node-id filterable) with a WebSocket event surface
      under `run_ws.py` (`test_run_events_endpoint.py`, `test_run_ws.py`)
      <!-- behaviour: runs-08 | tests: backend/tests/unit/api/test_run_events_endpoint.py, backend/tests/unit/api/test_run_ws.py -->
- [x] Run actions: `POST /runs/{id}/nodes/{node_id}/observe` records observations,
      `POST /nodes/{node_id}/recover` recovers a failed node, `POST
      /guardrail-override` overrides a fired guardrail gate, and `POST
      /nodes/{node_id}/prompt/reveal` reveals a node's prompt
      <!-- behaviour: runs-09 | tests: none -->
- [x] Only authenticated/authorized principals can trigger/inspect runs; api-key
      principals are scoped per key policy (`test_run_api_key_auth.py`)
      <!-- behaviour: runs-10 | tests: backend/tests/unit/api/test_run_api_key_auth.py -->
- [x] `POST /api/v1/runs` team-scope gate (FAR-946): team-private pipelines
      (`visibility='team'`) require membership in the owning team or org-admin
      role; org-visible pipelines remain open to any runner.  Uses the shared
      `require_team_membership_or_admin_any_credential` gate with a body-based
      resolver that reads `pipeline_id` from the JSON request (`test_runs_team_scope.py`,
      `runner_role.feature`). `POST /api/v1/runs/{run_id}/rerun` applies the same
      team check (FAR-2908): the shared `evaluate_team_gate` matrix, evaluated on
      the pipeline's current owner and visibility rather than the source run's
      stamped owner (`test_runs_rerun_team_gate.py`)
      <!-- behaviour: runs-11 | tests: backend/tests/unit/api/test_runs_team_scope.py, backend/tests/unit/api/test_runs_rerun_team_gate.py, backend/tests/bdd/features/users/runner_role.feature -->
- [x] Run-level cost warnings (missing self-report surfacing, FAR-1305): a
      `self_reported` cost component with an eligible sandbox node but no
      accepted agent report stays visible in the run-detail breakdown – never
      rendered as a phantom `$0.000000` money line – and the response's
      structured `warnings` list (GET /api/v1/runs/{id}) carries a
      `missing_self_report` entry whose `missing_self_report_reason`
      distinguishes the THREE missing states truthfully: `agent_not_reported`
      (no cost key ever presented), `zero_report_unproven` (a node DID
      present an explicit `model_cost_usd: 0.0` but the trust boundary
      refused it as unproven – token usage not all-zero), and
      `sub_floor_rejected` (FAR-1308: a node PRESENTED a positive value
      below the countable minimum and the trust boundary refused it – the
      agent DID report, it was simply not countable). The run-detail,
      compute-run-warnings and MCP compact-line copy render the three states
      distinctly (a rejected zero or sub-floor report is never described as
      "not reported by the agent"), the reason rides the MCP breakdown wire
      (`_MCP_BREAKDOWN_KEYS`), and GET
      /api/v1/runs carries `warnings_count` (a deferred single
      `cost_breakdown` load, never N+1) so the list renders a warning badge
      (`core/cost_controller/breakdown/params.py`,
      `core/cost_controller/breakdown/aggregate.py`,
      `test_run_warnings.py`, `test_runs_endpoint.py`,
      `test_mcp_server_coverage_gaps.py`)
      <!-- behaviour: runs-12 | tests: backend/tests/unit/core/cost_controller/test_run_warnings.py, backend/tests/unit/api/test_runs_endpoint.py, backend/tests/unit/api/test_mcp_server_coverage_gaps.py -->
- [x] Run-execution service identity (ADR 038): a run executes with the
      pipeline owner's authority (service identity scoped to `owner_team_id`),
      not the triggering user's grants. Referenced resources (schema, connector,
      model backend, agent) are usable by the run regardless of the triggerer's
      direct access; the only user-facing check is "can you trigger this
      pipeline?" (`trigger_run` team gate). Secrets are brokered – injected by
      the engine, never readable by the user. `runs.owner_team_id` is metadata
      (dashboard aggregation), not a security control.
      <!-- behaviour: runs-13 | tests: none -->
- [x] Error-state handling: failed states and node recovery flows are covered by
      `backend/tests/bdd/features/errors/{failed_state,recovery}.feature`. The
      recovery scenarios drive the REAL `POST /runs/{id}/nodes/{node_id}/recover`
      route (replay-with-`input_data` 200 / skip 200 / HITL-gate-node 422 /
      node-missing 404 / already-completed 409 / non-recoverable-state 409 /
      concurrent-recovery 409 / failed-resume-enqueue 500 / non-operator 403)
      with only the `recover_node` DB seam and the `dispatch_run` resume seam
      patched (`steps/test_alpha_errors.py`)
      <!-- behaviour: runs-14 | tests: backend/tests/bdd/steps/test_alpha_errors.py -->
- [x] Run lifecycle is BDD-exercised end to end: a manual trigger creates a pending run
      (202), the engine moves it pending → running, a clean completion lands on
      the terminal `complete` status, an unhandled node exception lands on `failed`
      with an `error_detail`, and a mid-run cancellation is terminal (`cancelled`, no
      further nodes execute). A node that returns `None` output is a normal empty
      result – the run continues to the next node with no error – and sequential
      pipelines complete nodes strictly in order. A rate-limit conflict on the
      manual-trigger route surfaces 429 through the typed `RateLimitConflictError`
      path, while the pipeline `max_concurrent_runs` cap is enforced at dispatch (an
      over-capacity run parks with the `pipeline_capacity` marker rather than 429 at
      trigger time) (`run_lifecycle.feature`, `run_sequential.feature`, registered for
      execution by `steps/test_pipelines.py`)
      <!-- behaviour: runs-15 | tests: backend/tests/bdd/features/pipelines/run_lifecycle.feature, backend/tests/bdd/features/pipelines/run_sequential.feature, backend/tests/bdd/steps/test_pipelines.py -->
- [x] Run-outcome delivery signal (FAR-189/228): every terminal run carries a
      `run_classification` JSON record written atomically with terminalization by
      the shared fenced terminal write – `value` (`delivered` / `no_delivery` /
      `excluded` / `benign` / `unclassified`), a stored `reason` (`pr_delivered` /
      `email_delivered` / `no_work` / `no_delivery` / `needs_human` /
      `source_error` / `parse_error` / `operator_or_hitl_cancelled` /
      `hitl_timeout` / `budget_exceeded` / `compensation_failed` /
      `router_no_match` / `hitl_rejected` / `hitl_superseded` / `queue_expired` /
      `benign_outcome` / `classifier_error`), `delivered_pr_urls`, `computed_at`,
      and the `work_intact` / `declared_success_nodes` terminalization-fact
      metadata. A classifier/persist failure writes a fail-closed `unclassified`
      marker (`crud/run.py` `_write_unclassified_classification`, SAVEPOINT-fenced
      and bounded) – a terminal run NEVER commits with a NULL record – and the
      periodic reconciliation sweep (`reconcile_missing_classifications`, wired into
      `dispatcher_reconcile`) backfills raw-SQL terminalizers within a minute
      (`pipeline_engine/classify.py`, `test_run_classification.py`). A
      `queue_expired` reason marks a run superseded because it waited in a
      capacity queue past its pipeline's `queue_timeout_seconds` – a
      supersession, not a failure.
      <!-- behaviour: runs-16 | tests: backend/tests/unit/pipeline_engine/test_run_classification.py -->
- [x] Business-expected run outcomes (FAR-707): a pipeline may declare explicit
      benign signatures (`benign_signatures` JSON column on `pipelines`, migration
      0296 – a list of `{"error_code": "<canonical runs.error_code spelling>", "error_detail_contains":
      "<case-insensitive substring, optional>"}` entries) via
      `PATCH /api/v1/pipelines/{id}`, whose wire validation is STRICT: a non-list
      value, a missing/non-string `error_code`, a non-string detail, or any key
      outside the accepted pair is a 422 (a typo'd key must never silently widen
      a signature to match any detail); `null` clears the config. At
      terminalization a countable failure (`failed` / `check_failed` / `stalled` /
      `compensation_failed`) whose `(error_code, error_detail)` matches a
      signature (the code comparison canonicalises legacy and raw exception-class
      spellings to the same dotted code) classifies `benign` (reason `benign_outcome`) INSTEAD of
      `no_delivery` – checked only in that branch, so `excluded` / `delivered` /
      non-terminal verdicts are never re-routed by a signature. A pipeline with
      no signatures (NULL / `[]`) classifies identically to the pre-FAR-707
      decision table; the stored config is read leniently at match time
      (`normalize_benign_signatures` drops malformed entries and logs – a config
      defect degrades to "no benign outcomes", never blocking terminalization).
      The verdict is copied to `run_daily_facts.benign` (`record_run_facts` /
      `_fact_is_benign`; NULL = written before the classification landed, read as
      "not benign" fail-open) so analytics failure readers drop benign runs from
      the rate's numerator AND denominator and from error-code failure clusters
      without joining `runs` (ADR 020) – volume/cost/token totals still include
      them. The reconciliation sweep re-records the fact when it lands a `benign`
      verdict, because raw-SQL terminalizers write the fact before the
      classification exists (`pipeline_engine/classify.py`
      `classify_run`/`matches_benign_signature`/`_reconcile_classify_run`,
      `api/routes/pipelines.py` `PipelineUpdate`, `core/analytics/`
      `record_run_facts`, `core/analytics/builder.py`, `db/crud/run.py` run-stats
      paths, migration `0296_benign_run_outcomes.py`;
      `test_run_classification.py`, `test_pipelines_endpoint.py`,
      `test_analytics_builder.py`, `test_analytics_record_facts.py`,
      `test_runs_stats.py`)
      <!-- behaviour: runs-17 | tests: backend/tests/unit/pipeline_engine/test_run_classification.py, backend/tests/unit/api/test_pipelines_endpoint.py, backend/tests/unit/test_analytics_builder.py, backend/tests/unit/test_analytics_record_facts.py, backend/tests/unit/test_runs_stats.py -->
- [x] The delivery signal is agent-reported and honestly labelled (FAR-1336,
      vocabulary renamed from `self_reported` by FAR-1388):
      `delivered_pr_urls` are harvested in one walk from each node's structured
      return, the node telemetry value, and every FAR-188 raw-output marker's
      `pr_url` (deduplicated, validated) – and nothing cross-checks the URLs
      against an SCM of record. The record's `pr_url_provenance` map records per
      URL how it entered the record (`declared` = the run's output contract
      asserted it; `matched` = it merely appears in emitted output; `declared`
      wins when both routes see the URL) and `delivery_confidence` states plainly
      that every record written today is `agent_reported` (`verified` is reserved
      for a future SCM-confirmed source). Rows stored before the FAR-1388 rename
      carry the deprecated `self_reported` alias, are never backfilled, and
      readers tolerate either spelling (that old spelling must not be confused
      with the unrelated cost-provenance `self_reported` component kind).
       Both keys are ADDITIVE metadata – they
       never change the verdict. This retention also applies when a run fails
       before a final node envelope is written: URLs observed in the stored
       return/telemetry/marker evidence remain attached to the countable
       `no_delivery` record, with their provenance unchanged. The eight-key
       shape is forward-only:

      pre-FAR-1336 six-key rows are never backfilled and readers treat an absent
      key as legacy/unknown, never an error (`classify.py`, `test_run_classification.py`)
      <!-- behaviour: runs-18 | tests: backend/tests/unit/pipeline_engine/test_run_classification.py -->
- [x] Run detail serializes the stored classification record and the derived
      gate-fired flag (FAR-228): `GET /api/v1/runs/{id}` returns
      `run_classification` (defensive-coerced – a non-dict degrades to null, never
      a 500) and `gate_fired` (True when the idempotency gate suppressed a delivery
      retry, the classification reason is `email_delivered`, or a raw-output marker
      carries `delivery_done`) (`test_runs_endpoint.py`)
      <!-- behaviour: runs-19 | tests: backend/tests/unit/api/test_runs_endpoint.py -->
- [x] Node-deadline watchdog firings are recorded distinctly from terminal
      failures (FAR-1463): `pipeline_execution._fail_overdue_node` durably
      increments `runs.node_deadline_watchdog_fired_count` on its OWN
      connection BEFORE the shared retry consult, so BOTH outcomes count - the
      re-dispatch (which otherwise leaves ZERO analytics fingerprint, because
      the fenced pending-reset nulls `error_code`) and the terminal fail. The
      marker deliberately survives the re-dispatch (neither the atomic claim
      nor the pending-reset names the column), so a run that never dispatched a
      node reads 0 while `error_code` separates a genuine terminal failure from
      a firing. Internal/analytics-only - never projected onto `RunResponse` or
      the MCP run payloads; migration 0280 adds the column NOT NULL DEFAULT 0
      and it is copied onto `run_daily_facts` at finalize so the analytics read
      path never joins `runs` (ADR 020) and the marker outlives the run purge
      (`core/pipeline_execution.py`, `db/models/run.py`,
      `test_watchdog_firing_record_writer.py`,
      `test_pipeline_execution_watchdog_retry.py`)
      <!-- behaviour: runs-20 | tests: backend/tests/unit/core/test_watchdog_firing_record_writer.py, backend/tests/unit/core/test_pipeline_execution_watchdog_retry.py -->
- [x] The node-deadline watchdog gates re-dispatch on durable forward progress
      (FAR-2050): every node family's completion writes
      `run_node_outputs.completed_at` exactly once at the single
      `_on_node_completed` chokepoint, on the node's claim-token-derived attempt
      row (migration 0337 adds the nullable column), and `_fail_overdue_node`
      consults `has_completed_nodes_in_attempt()` BEFORE the retry policy. An
      attempt with no completed node terminal-fails `node_deadline_exceeded`
      without re-dispatch; an attempt that completed at least one node still
      needs the pipeline's `retry_policy` to cover `timeout`. The probe counts
      only the CURRENT attempt (a superseded attempt's completions never
      count); a missing claim token or a probe failure is fail-CLOSED
      (terminal-fail, never a blind re-dispatch). The completion write is
      best-effort - a failed write is logged and swallowed, so its absence can
      only veto a re-dispatch, never fail a node. The gate is unconditional and
      has no configuration (`core/pipeline_execution.py`,
      `db/crud/run_node_outputs.py`, `db/models/run_node_outputs.py`,
      migration `0337_per_node_completion`, `docs/troubleshooting.md`;
      `test_per_node_completion.py`, `test_pipeline_execution_watchdog_retry.py`,
      `test_migration_0337_per_node_completion.py`)
      <!-- behaviour: runs-21 | tests: backend/tests/unit/core/test_per_node_completion.py, backend/tests/unit/core/test_pipeline_execution_watchdog_retry.py, backend/tests/unit/db/test_migration_0337_per_node_completion.py -->
- [x] A run is refused for a pipeline that may not run (FAR-1528, extended by
      FAR-1530): `create_run` raises `PipelineNotRunnableError` when the
      pipeline is archived, soft-deleted OR paused (`run_enabled=false` - the
      FAR-1530 Paused execution state), and every REST entry point that can
      reach it (manual trigger, rerun, test trigger, webhook, replay, slack,
      variant runs, feedback correction) maps the refusal to 409 Conflict
      through the shared `pipeline_not_runnable_http` helper naming the pipeline
      id and state - never a generic 500 - while the cron/polling/ongoing fire
      jobs handle the same refusal without crashing. The archived / soft-deleted
      / paused precedence is resolved by the shared state classifier (deleted
      outranks archived outranks paused) and the state gate reads org-scoped and
      is RLS-fenced. A pipeline that does not exist is still refused upstream by
      the route's own 404 entry filter, so the state gate only ever turns an
      existing-but-not-runnable pipeline into a 409 (`api/routes/runs.py`,
      `db/crud/run.py` state classifier, `core/exceptions.py`,
      `test_runs_endpoint.py`, `test_runs_rerun_endpoint.py`,
      `test_pipeline_state_gate.py`, `test_pipeline_state_gate_rls.py`)
      <!-- behaviour: runs-22 | tests: backend/tests/unit/api/test_runs_endpoint.py, backend/tests/unit/api/test_runs_rerun_endpoint.py, backend/tests/unit/db/test_pipeline_state_gate.py, backend/tests/integration/test_pipeline_state_gate_rls.py -->
- [x] Every run carries WHERE its work was executed (FAR-1141, ADR-042):
      `runs.execution_origin` (migration `0288_runs_execution_origin`)
      is stamped `dispatched` by `create_run` when the run's frozen snapshot
      graph contains at least one `dispatch` node - part of the work ran
      OUTSIDE Farna Control and was only witnessed/triggered by it (`db/models/run.py`
      single-sources the closed `EXECUTION_ORIGIN_DISPATCHED` vocabulary);
      `NULL` means Farna Control-executed or legacy (never backfilled). The provenance
      rides every run-rendering surface - RunResponse, the `/api/v1/viewmodel`
      runs, the dashboard and lifecycle-map rows, the runs-list detail, and the
      analytics `execution_origin` dimension whose label utility keeps the raw
      key out of the table/chart - and the run-detail page renders a
      "Dispatched" badge (`frontend/src/utils/runUtils.ts`,
      `frontend/src/lib/api/runs.ts`, `api/routes/{runs,viewmodel,dashboard,
      lifecycle_maps,analytics}.py`)
      <!-- behaviour: runs-23 | tests: none -->
- [x] The governed-run provenance VOCABULARY is ONE taxonomy (FAR-1693,
      ADR-042 unified 2026-10-12): `core/provenance.py` single-sources the
      closed four-class set - `observed` (Farna Control observed it through a
      credential it holds), `derived` (Farna Control computed it from observed facts),
      `reported` (arrived from ANY external surface, incl. a dispatched runtime,
      stamped `witnessed_via: <connector/channel>`), `attested` (governance
      events Farna Control records natively). The dispatch arm's `witnessed_via` is the
      CHANNEL STAMP of a `reported` datum, not a class of its own: a dispatch
      node's folded-back data is stamped `provenance: reported` (NEVER
      `attested` - the binding foreclosure is that substrate data stays the
      substrate's report, and no governed badge implies anything about a
      customer's CI internals). Every claim-ready run payload composes the
      `provenance` class alongside `execution_origin` from the ONE serializer
      (`core/run_provenance.py`), engine-derived (`reported` for a dispatched
      run, `NULL` for an executed/legacy run - never a guessed `observed`); the
      class is engine-assigned, never self-asserted, so a prompt-injected
      substrate result cannot claim a stronger provenance
      (`core/provenance.py`, `core/run_provenance.py`,
      `core/pipeline_engine/node_runner.py`, `core/node_output_split.py`,
      `api/routes/runs.py`, `tests/unit/core/test_provenance_taxonomy.py`)
      <!-- behaviour: runs-24 | tests: backend/tests/unit/core/test_provenance_taxonomy.py -->
- [x] Durable per-attempt execution history (FAR-2078): every execution ATTEMPT
      of a run is recorded, not only the final one. `run_attempts` (migration
      `0329`, org-scoped with the `rls_org_isolation` policy, `run_id` /
      `organisation_id` FKs `ON DELETE CASCADE` so retention inherits the parent
      run with no separate sweep) carries a 0-based, per-run contiguous
      `attempt_index` (unique with `run_id`; the `COALESCE(MAX, -1) + 1`
      allocator is serialized on Postgres by a transaction-scoped per-run
      advisory lock), `started_at`, nullable `ended_at`, `model_used`,
      `error_code` and a CLOSED `terminal_reason` vocabulary (`deadline` /
      `stall` / `guard_cap` / `worker_lost` / `provider_error` / `completed` /
      `reset`; `NULL` means OPEN, enforced by
      `ck_run_attempts_terminal_reason`). The executor opens a row on admission
      (a demoted claim or fence-rejected budget bump opens none; an attempt-row
      write failure never fails admission) and closes the latest open row on a
      terminal outcome – an awaiting-human attempt stays OPEN, a retry/watchdog
      re-dispatch and a handed-back worker loss close as `reset`, and a
      fenced-out terminal write closes nothing – so the intermediate attempts
      that previously left no durable record are diagnosable
      (`db/models/run_attempt.py`, `db/crud/run_attempts.py`,
      `core/pipeline_execution.py`, `test_run_attempts.py`,
      `test_far2078_attempt_instrumentation.py`)
      <!-- behaviour: runs-25 | tests: backend/tests/unit/db/crud/test_run_attempts.py, backend/tests/unit/core/test_far2078_attempt_instrumentation.py -->
- [x] `GET /api/v1/runs/{run_id}/attempts` returns the run's attempt history
      ordered by `attempt_index` ascending, gated on the SAME viewer-level
      `run.status` permission as run detail (`require_permission_any_credential`,
      so JWT and org API-key callers both work, deliberately not a new
      permission key). The run is loaded org-scoped behind `set_rls_org`, so a
      missing run AND another organization's run both answer 404 – never an
      empty list, which would leak existence semantics. `items` is capped at
      100 while `total` carries the run's true attempt count, so a truncated
      page is visible rather than silently reported as complete
      (`test_run_attempts_endpoint.py`)
      <!-- behaviour: runs-26 | tests: backend/tests/unit/api/test_run_attempts_endpoint.py -->
- [x] The run detail page renders the attempt history
      (`RunAttemptHistory.vue`) as a STATIC record, deliberately NOT an
      `aria-live` region: 1-based attempt numbers over the 0-based wire index,
      started time, duration (an OPEN attempt reads as running, an unparseable
      interval as a dash, never a fabricated duration), the translated closed
      terminal-reason vocabulary (an unrecognized value reads as a translated
      Unknown, never the raw enum), model and error code. Loading, empty (older
      runs with no recorded attempts) and an inline unavailable + Retry state
      are handled without breaking the rest of the page (a 404 or generic fetch
      failure degrades to unavailable), a monotonic request id discards a stale
      response when the run id changes mid-flight, and a truncation note appears
      when `total` exceeds the returned items (`RunAttemptHistory.spec.ts`)
      <!-- behaviour: runs-27 | tests: frontend/src/__tests__/RunAttemptHistory.spec.ts::renders every attempt in order with the terminal reason translated, frontend/src/__tests__/RunAttemptHistory.spec.ts::renders the start time as accessible text with a machine-readable datetime, frontend/src/__tests__/RunAttemptHistory.spec.ts::shows an open attempt as running instead of inventing an end state, frontend/src/__tests__/RunAttemptHistory.spec.ts::shows the model and error code when the attempt carries them, frontend/src/__tests__/RunAttemptHistory.spec.ts::states plainly that an older run has no recorded attempts, frontend/src/__tests__/RunAttemptHistory.spec.ts::renders the unavailable state when the request throws, frontend/src/__tests__/RunAttemptHistory.spec.ts::recovers from a failed fetch when the retry affordance is used, frontend/src/__tests__/RunAttemptHistory.spec.ts::discloses when the attempt list is truncated rather than presenting it as complete, frontend/src/__tests__/RunAttemptHistory.spec.ts::tolerates a payload that omits items and total, frontend/src/__tests__/RunAttemptHistory.spec.ts::renders a dash when an attempt carries no model, frontend/src/__tests__/RunAttemptHistory.spec.ts::ignores a stale success response when the run changes mid-flight, frontend/src/__tests__/RunAttemptHistory.spec.ts::ignores a stale rejection when the run changes mid-flight -->
- [x] `GET /api/v1/runs/{run_id}/schema-enforcement` returns the run's per-node
      schema enforcement records, gated on the same viewer-level `run.status`
      permission as run detail and attempts
      (`require_permission_any_credential`, so JWT and `mk_` org API-key callers
      both work). The org-wide flip guard
      (`GET /api/v1/runs/schema-enforcement/flip-guard`) takes the viewer-level
      `run.list` floor with a JWT-only `require_permission`, so neither read can
      sit below the run surface it derives from (FAR-2683;
      `test_runs_schema_enforcement.py`). Response shape and the enforcement
      data model are documented in `docs/operations/schema-enforcement.md`
      <!-- behaviour: runs-28 | tests: backend/tests/unit/api/test_runs_schema_enforcement.py -->
- [x] Starting or resuming a run applies the pipeline's team check (FAR-2910).
      Besides `POST /api/v1/runs`, it covers the MCP `trigger_pipeline` tool,
      variant group run and batch run, variant batch re-fire, the correction run
      started by AI feedback or by the feedback inbox, signed-in webhook replay,
      node recovery and guardrail override. A team-private pipeline may be run by
      members of the owning team and by org admins; the decision is
      `evaluate_team_gate` on the pipeline's current owner and visibility
      (`api/team_scope.enforce_run_start_team_gate` on REST,
      `_pipeline_team_gate` on MCP). Actions that start nothing (recording human
      feedback, resolving or dismissing a record) are not gated, and runs started
      with no acting user (cron, polling, signed inbound webhooks and Slack
      events, agent signals) are unaffected. HITL decisions keep their own claim
      authorization
      <!-- behaviour: runs-29 | tests: backend/tests/unit/api/test_run_start_team_gate.py::test_non_member_cannot_start_a_run_on_a_team_private_pipeline, backend/tests/unit/api/test_run_start_team_gate.py::test_run_start_stays_allowed, backend/tests/unit/mcp/test_trigger_pipeline_team_gate.py::test_trigger_pipeline_by_non_member_of_team_private_pipeline_is_refused -->
- [x] Run detail and the signed evidence-pack run record expose Farna Agent
      pin provenance for the run's frozen snapshot (FAR-3530). `RunResponse.agent_provenance`
      carries three separate blocks: `pins` are derived snapshot facts from
      `agent_pins_json` and `environment_profile_pins_json` (agent name/id,
      exact version id/version_no, parent version, `resolved_digest`,
      `bundle_digest`, harness, model class/id, bootstrapper requirement/target,
      effective environment profile id/scope/digest, capabilities and
      snippet/file/MCP summaries with no secret references or values);
      `observed` holds run status/error code, the typed bootstrap failure code
      and stage (`agent_bundle.*` fetch stage vs `bootstrap.*` bootstrap stage)
      plus observed runner exit codes from stored node telemetry; `reported`
      holds the agent's own `output.json` status/summary/PR URL with author
      `agent`, masked for secret values, and is never styled as observed. The
      evidence `run-record.json` carries the same derived pins and run-level
      observed facts (run status, error code and bootstrap failure; the
      evidence path loads neither node telemetry nor outputs so
      `exit_codes` and `reported.outputs` are empty there; the block is
      omitted when the run has no pins) and canonicalises
      bootstrap-domain error codes while keeping legacy/non-bootstrap codes
      verbatim (pin-less records omit the `agent_provenance` block), verifies offline, and
      the release-evidence collector hashes that same pinned record. The run detail "Dispatched with" card
      renders the three classes with distinct provenance badges, links to the
      viewer-permitted Agent Version read view
      (`/agents/:id/version?version=<agent_version_id>`, `agent.list`) when the
      caller holds `agent.list`, shows the exact pinned version id, and shows
      typed bootstrap/mismatch failures and stages (`RunAgentProvenance.vue`,
      `AgentVersionView.vue`, `AgentVersionView.spec.ts`; the read view reads
      the existing viewer-level `GET /api/v1/agents/{agent_id}/versions/{version_id}`
      and renders only its immutable version metadata fields)
      (`test_run_agent_provenance.py`, `test_runs_agent_provenance.py`,
      `test_agent_version_read_endpoint.py`,
      `test_run_agent_provenance_e2e.py`, `test_collect.py`,
      `RunAgentProvenance.spec.ts`, `RunDetailAgentProvenance.spec.ts`)
      <!-- behaviour: runs-31 | tests: backend/tests/unit/core/test_run_agent_provenance.py::test_derived_pin_carries_resolved_metadata_and_pin_summaries, backend/tests/unit/core/test_run_agent_provenance.py::test_pin_allowlist_never_leaks_secret_references_or_values, backend/tests/unit/core/test_run_agent_provenance.py::test_observed_bootstrap_failure_is_derived_from_run_error_code, backend/tests/unit/core/test_run_agent_provenance.py::test_reported_block_carries_agent_output_fields, backend/tests/integration/test_run_agent_provenance_e2e.py::test_failed_bootstrap_run_provenance_in_detail_and_evidence, frontend/src/__tests__/RunAgentProvenance.spec.ts::renders derived observed and reported provenance in separate blocks, frontend/src/__tests__/RunAgentProvenance.spec.ts::never styles agent reported output as observed, frontend/src/__tests__/RunDetailAgentProvenance.spec.ts::renders the dispatched with provenance card from run detail -->
- _Output Diff (`/runs/diff`, `POST /runs/diff`, `core/line_diff.py`) deferred from the
  MVP nav (hidden via `visibility: unreleased`). Behavior detail removed for the
  MVP cut – restore from git history when re-enabling. See FAR-542._
- [x] A run summary and its compliance evidence export carry a first-class NOT PROVEN field listing what the run did not cover or verify: every seam-coverage statement resolved from the persisted record whose state is not enforced (with its recorded reason, including synthesized missing or malformed coverage), a legacy row with no recorded seam coverage as an explicit unrecorded-coverage entry rather than full coverage, and every reported or unavailable per-field provenance fact; the list is deterministic (`[]` only when the composer finds nothing uncovered or unverified — in Alpha `runtime_loop` is always `not_applicable`, so a stored run normally reports at least that entry), is additive on `RunResponse` and the signed `run-record.json` (an omitted `RunResponse` field stays `null`, never collapsed to `[]`), and run detail renders the items with an explicit empty state for `[]` and a distinct unavailable state when the field is absent or null (`backend/src/farna/core/run_not_proven.py`, `backend/src/farna/core/evidence_pack/run_record.py`, `backend/src/farna/api/routes/runs.py`, `frontend/src/components/runs/RunNotProven.vue`, `frontend/src/views/RunDetailView.vue`; `test_run_not_proven.py`, `test_runs_endpoint.py`, `test_run_record_extra_file.py`, `RunDetailNotProven.spec.ts`)
      <!-- behaviour: runs-30 | tests: backend/tests/unit/core/test_run_not_proven.py::test_compose_not_proven_is_empty_when_nothing_is_uncovered_or_unverified, backend/tests/unit/core/test_run_not_proven.py::test_compose_not_proven_lists_non_enforced_seams_in_order, backend/tests/unit/core/test_run_not_proven.py::test_compose_not_proven_reports_legacy_coverage_and_unverified_fields, backend/tests/unit/core/test_run_not_proven.py::test_build_run_not_proven_reads_persisted_coverage_and_provenance, backend/tests/unit/core/test_run_not_proven.py::test_build_run_not_proven_reports_missing_coverage_on_legacy_row, backend/tests/unit/api/test_runs_endpoint.py::test_run_detail_not_proven_lists_uncovered_items_and_keeps_existing_fields, backend/tests/unit/api/test_runs_endpoint.py::test_run_detail_not_proven_reports_missing_coverage_for_legacy_run, backend/tests/unit/api/test_runs_endpoint.py::test_run_response_not_proven_absence_is_not_collapsed_to_empty_list, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_signed_record_carries_not_proven_and_keeps_existing_fields, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_signed_record_reports_missing_seam_coverage_as_not_proven, frontend/src/__tests__/RunDetailNotProven.spec.ts::renders every not proven item the run did not cover or verify, frontend/src/__tests__/RunDetailNotProven.spec.ts::renders an explicit empty state when there is nothing to report, frontend/src/__tests__/RunDetailNotProven.spec.ts::renders an unavailable state when the field is missing rather than claiming nothing -->
- [x] The metadata-only Agent activity view reads `GET /api/v1/runs/{run_id}/agent-activity` behind the dedicated non-delegable `runs.agent_activity.read` permission key (admin floor; viewer, runner and operator denied): the shared org-scoped run loader resolves missing or out-of-scope runs to 404, stored `observation_captures` rows are re-validated through the closed capture allowlist on read and grouped into configuration snapshots, governance events, tool-call and model-call metadata, approvals and policy decisions (a stored capture-degraded row or any non-allowlisted, forbidden or malformed field is withheld with empty fields and marks the view capture-degraded, never emitted), capability deltas come from the run's frozen binding snapshot rows (a failed capability-delta read surfaces as unavailable, distinct from no deltas recorded), and the response is metadata and configuration only with no raw capture store (today run creation writes the configuration snapshot capture and the egress broker writes model-call metadata; governance events, tool-call metadata, approvals and policy decisions are rendered when recorded and have no production writer yet)
      <!-- behaviour: runs-32 | tests: backend/tests/unit/core/test_agent_activity_capture_scope.py::test_agent_activity_capture_scope_rejects_non_allowlisted_raw_fields, backend/tests/unit/api/test_agent_activity_endpoint.py::test_agent_activity_returns_only_allowlisted_metadata_and_configuration, backend/tests/unit/api/test_agent_activity_endpoint.py::test_agent_activity_permission_is_dedicated_admin_and_non_delegable -->
- [x] The `/runs/:id/activity` route renders `RunAgentActivityView.vue` with a linked entry from run detail (`run-detail-agent-activity-link`, admin only): loading, error-with-retry and empty states, a metadata-and-configuration-only scope card, a capture-degraded warning naming affected capture classes, per-section record cards with provenance labels and allowlisted fields, withheld degraded records, and frozen capability deltas; interface copy never uses the excluded phrase "see every internals" or any equivalent raw-internals claim, enforced by the copy/architecture check
      <!-- behaviour: runs-33 | tests: backend/tests/architecture/test_agent_activity_copy.py::test_agent_activity_interface_copy_has_no_raw_internals_claim, backend/tests/architecture/test_agent_activity_copy.py::test_raw_internals_detector_flags_excluded_phrase_and_equivalents, frontend/src/__tests__/RunAgentActivityView.spec.ts::renders only allowlisted metadata sections with provenance and capture-degraded state -->
- [x] The redacted operator view's dedicated permission key is enforced as a role and key matrix and every privileged view read is attributable (OBS-04): only the dedicated non-delegable `runs.agent_activity.read` key admits the view (the admin role passes; viewer, runner and operator are denied; no general read key or credential grant set implies it), the route declares that key as its only permission tag, the manifest route requires that permission with no general role fallback, a stored credential in an allowlisted capture field is withheld and the view marked capture-degraded so a seeded credential is absent from the rendered response, and every successful view read records a `run_agent_activity_viewed` audit event naming the acting account and the run (fail-closed: an audit append failure refuses the view)
      <!-- behaviour: runs-34 | tests: backend/tests/architecture/test_agent_activity_permission_matrix.py::test_role_matrix_allows_only_admin_for_the_dedicated_key, backend/tests/architecture/test_agent_activity_permission_matrix.py::test_agent_activity_route_is_gated_only_by_the_dedicated_key, backend/tests/architecture/test_agent_activity_permission_matrix.py::test_manifest_route_requires_only_the_dedicated_permission, backend/tests/unit/api/test_agent_activity_endpoint.py::test_agent_activity_access_is_attributed_to_the_actor_and_run, backend/tests/unit/api/test_agent_activity_endpoint.py::test_agent_activity_view_is_refused_when_audit_append_fails, backend/tests/unit/core/test_agent_activity_capture_scope.py::test_agent_activity_projection_withholds_stored_credential_and_marks_degraded, backend/tests/integration/test_observation_capture.py::test_real_postgres_agent_activity_view_shows_no_seeded_credentials -->
- [x] The runs list is legible at 20+ concurrent runs without Workspaces (FAR-3683): the loaded page is grouped by pipeline by default with collapsible group headers (native button, `aria-expanded`, `aria-controls`) and per-group active/completed/failed counts, and can instead be grouped by status or shown ungrouped; a compact summary header scopes active and queue counts to the loaded page and shows the loaded run count against the list-wide filtered total; filters cover pipeline, status, trigger type and time, where the time window maps to the `GET /api/v1/runs` `created_after` lower bound; the filter state persists in the URL query (a URL carrying any filter param is the complete shareable filter set) and in the user's last-used filter set (localStorage), with clear-filters affordances and distinct empty states for no runs versus no matches; loading skeleton, error retry and existing run actions are unchanged (`frontend/src/views/RunsListView.vue`, `frontend/src/utils/runsListFilters.ts`, `frontend/src/utils/runGroups.ts`, `backend/src/farna/api/routes/runs.py`, `backend/src/farna/db/crud/run.py`; `runsListFilters.spec.ts`, `runGroups.spec.ts`, `RunsListLegibility.spec.ts`, `test_runs_endpoint.py`, `test_runs_list_created_after_filter.py`)
      <!-- behaviour: runs-36 | tests: backend/tests/unit/api/test_runs_endpoint.py::test_list_runs_passes_created_after_through_to_crud, backend/tests/unit/api/test_runs_endpoint.py::test_list_runs_rejects_malformed_created_after, backend/tests/unit/db/crud/test_runs_list_created_after_filter.py::test_created_after_adds_a_created_at_lower_bound, frontend/src/__tests__/runsListFilters.spec.ts::treats a URL carrying any filter param as the complete shared filter set, frontend/src/__tests__/runsListFilters.spec.ts::restores the last-used filter set from storage on a bare URL, frontend/src/__tests__/runsListFilters.spec.ts::maps each time window to its cutoff, frontend/src/__tests__/runGroups.spec.ts::groups in first-seen order and carries per-group counts, frontend/src/__tests__/runGroups.spec.ts::creates only the present categories in display order, frontend/src/__tests__/RunsListLegibility.spec.ts::groups runs by pipeline by default with per-group active completed and failed counts, frontend/src/__tests__/RunsListLegibility.spec.ts::collapses and expands a group with aria-expanded and keyboard-activatable button, frontend/src/__tests__/RunsListLegibility.spec.ts::shows active and total counts plus queue state for the loaded page, frontend/src/__tests__/RunsListLegibility.spec.ts::clears every filter from the clear control and reloads the unfiltered list, frontend/src/__tests__/RunsListLegibility.spec.ts::distinguishes no runs yet from no runs matching the active filters -->

- [x] Run-frozen authored parameter values are readable by checks from the run's immutable snapshot (FAR-1397): `GET /api/v1/runs/{run_id}/authored-values` (viewer `run.status`, JWT or org API key, org- and team-scoped like run detail) and MCP `get_run_authored_values` return `run_id`, `pipeline_id`, `snapshot_id`, `snapshot_version`, `provenance: "run_snapshot"` and per-node `agent_id`/`parameter_schema_id`/`parameter_set_id`/`resolved_values`; values come only from `parameter_bindings_json` (or the frozen graph's `_resolved_parameters` for legacy snapshots) and never change when the live parameter set is edited. Credential-shaped keys and values are masked on every read; snapshot detail (REST and MCP resource) exposes masked `parameter_bindings_json` and strips/masks `_resolved_parameters` in the historic graph. The composed prompt is deliberately not stored (prompt/reveal reconstructs it from frozen configuration); `prompt_pins_json` records snapshot-minted template digests without read-time verification
      <!-- behaviour: runs-35 | tests: backend/tests/unit/core/test_run_authored_values.py::test_editing_live_parameter_set_after_capture_does_not_change_frozen_read, backend/tests/unit/api/test_run_authored_values_endpoint.py::test_returns_frozen_authored_values_with_explicit_provenance, backend/tests/unit/mcp/test_get_run_authored_values.py::test_returns_run_frozen_authored_values_with_masking, backend/tests/unit/api/test_pipeline_graph_masking.py::test_snapshot_detail_strips_resolved_parameters_and_exposes_masked_bindings -->
- Run detail, the MCP run status and the signed evidence-pack run record carry a read-time `governance_posture` record composed by one shared composer from the frozen snapshot-pin provenance and the rendered binding snapshot (no persistence, write path or migration) (FAR-1706). Every field is its own provenance-typed `ProvenanceRecord` (observed / derived with a named method / reported with an author / unavailable with a reason) so no aggregate projection collapses a class and filters compare the per-fact typed fields: `credential_scope` exposes the frozen agent connector grants and bound connector surfaces (registry-gated agents carry no grant), `run_scope` exposes the granted connector types, bound connector instance ids and registry-gated agent ids, `launched_config_verification` carries the frozen snapshot pins and binding snapshot identity with a `consistent` / `mismatch` / `unverifiable` state (never a fabricated verified state), and `egress_posture` resolves the frozen environment profile network policy and runtime tier through the FAR-1690 typed posture resolver while stating that node-level egress overrides are not part of the binding snapshot. `requested_target` is `unavailable` because ADR 055 records no `authorized_targets` run-fact on this release, and `node_start_conformance_revalidation` is `unavailable` because node-start re-validation writes run-scoped audit events and no outcome on the run-record read contract; the run-detail card renders each field with its provenance class and method/reason qualifier (`backend/src/farna/core/governance_posture.py`, `backend/src/farna/api/routes/runs.py`, `backend/src/farna/api/mcp_tools/runs.py`, `backend/src/farna/core/evidence_pack/run_record.py`, `frontend/src/components/runs/governancePosture.ts`, `frontend/src/views/RunDetailView.vue`; `test_governance_posture.py`, `test_mcp_governance_posture.py`, `test_runs_agent_provenance.py`, `test_runs_endpoint.py`, `test_run_record_extra_file.py`, `RunGovernancePosture.spec.ts`, `RunDetailGovernancePosture.spec.ts`)
      Tests: backend/tests/unit/core/test_governance_posture.py::test_absent_sources_produce_honest_unavailable_fields_and_no_fake_verified_state, backend/tests/unit/core/test_governance_posture.py::test_credential_scope_derived_from_frozen_binding_snapshot, backend/tests/unit/core/test_governance_posture.py::test_run_scope_aggregates_grants_bound_ids_and_gated_agents_as_per_fact_fields, backend/tests/unit/core/test_governance_posture.py::test_launched_config_verification_is_consistent_when_pins_and_binding_agree, backend/tests/unit/core/test_governance_posture.py::test_launched_config_verification_mismatch_when_binding_snapshot_belongs_to_other_run, backend/tests/unit/core/test_governance_posture.py::test_egress_posture_uses_far_1690_typed_enum_for_restrictive_profile, backend/tests/unit/core/test_governance_posture.py::test_serialized_posture_round_trips_as_per_field_provenance_records, backend/tests/unit/mcp/test_mcp_governance_posture.py::test_load_governance_posture_reads_frozen_snapshot_and_binding_records, backend/tests/unit/mcp/test_mcp_governance_posture.py::test_load_governance_posture_logs_and_degrades_when_the_frozen_read_fails, backend/tests/unit/api/test_runs_agent_provenance.py::test_build_run_response_exposes_governance_posture_from_frozen_records, backend/tests/unit/api/test_runs_endpoint.py::test_get_run_carries_the_read_time_governance_posture, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_signed_record_carries_governance_posture_from_frozen_inputs, backend/tests/unit/core/evidence_pack/test_run_record_extra_file.py::test_signed_record_governance_posture_matches_the_shared_composer, frontend/src/__tests__/RunGovernancePosture.spec.ts::builds per-field rows with distinct provenance classes and qualifiers, frontend/src/__tests__/RunDetailGovernancePosture.spec.ts::renders the governance posture card from the run response

## Known Gaps

- **Allowlisted capture writers beyond configuration snapshots and model-call metadata:** run creation records the `configuration_snapshot` capture and the egress broker records `model_call_metadata`; governance events, tool-call metadata, approvals and policy decisions render in the Agent activity view when recorded (and are covered by seeded capture tests) but no production writer emits them yet.
- **No PRD section reference** – the run execution/detail surfaces have no single PRD
  section mapped in code or ADRs.
- **Wasm/Sandbox surfaces are split** – workspace leases/events live here, but the
  run sandbox lifecycle is tracked under `feat-environments`; cross-cutting coverage
  is not unified in one tracker.

## QA History

- 2026-12-29: Added runs-list legibility (FAR-3683) - default pipeline grouping with collapsible groups and active/completed/failed counts, status grouping, compact active/total/queue summary header, pipeline/time filter controls mapped to the API `created_after` lower bound, URL + last-used filter persistence, clear-filters and distinct empty states; unit specs and a Playwright desktop/mobile legibility spec cover it.
- 2026-12-27: Added the per-run read-time governance posture record (FAR-1706) composed from the frozen snapshot pins and binding snapshot, surfaced on run detail, MCP run status and the signed evidence-pack run record, with per-field provenance types and honest unavailable records for the absent authorized_targets fact and the unpersisted node-start conformance re-validation outcome.
- 2026-12-04: **Improve Architecture product-map walk** - bound `runs-27` to the
  `RunAttemptHistory.spec.ts` node tests (ordered attempts and terminal reasons,
  open-attempt state, unavailable/retry handling, truncation disclosure and the
  stale-response guards). No product behaviour changed; the shrink-only baseline
  and generated unbound report were regenerated.
- 2026-10-29: **Improve Architecture product-map walk** – closed the untracked
  FAR-2050 sub-surface. The durable per-node completion record and the
  deadline re-dispatch gate shipped in PR #2283 with a single
  `docs/troubleshooting.md` section but no home in either product-map layer,
  so the new `run_node_outputs.completed_at` contract, the completion writer /
  reader, the no-forward-progress terminal-fail rule and the fail-closed probe
  were invisible to the feature graph and to Assistant's
  `search_documentation` indexer. Added the checked behavior line, the
  `db/crud/run_node_outputs.py` / `db/models/run_node_outputs.py` / migration
  `0337` code citations and the `test_per_node_completion.py` /
  `test_migration_0337_per_node_completion.py` test citations. It sits beside
  the FAR-1463 firing-record behavior, which it complements: FAR-1463 records
  that the watchdog fired, FAR-2050 decides whether the fire may re-dispatch.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-25: **Improve Architecture product-map walk** – closed the untracked
  FAR-2078 per-attempt execution history surface. It shipped in three slices
  (storage `#2238`, read API `#2265`, run-detail view `#2291`) with registered
  `run-attempt-history*` testids but no home in either product-map layer, so the
  whole diagnostic surface – the `run_attempts` table and its
  `attempt_index`/`terminal_reason` contracts, the executor instrumentation
  (open on admission, close-on-terminal, `reset` on re-dispatch, open while
  awaiting a human) and the `GET /runs/{id}/attempts` read + run-detail table –
  was invisible to the feature graph and to Assistant's
  `search_documentation` indexer. Added three checked behavior lines, the
  `db/models/run_attempt.py` / `db/crud/run_attempts.py` / migration `0329` /
  executor / `RunAttemptHistory.vue` code citations and the four backend suites
  plus the frontend spec. `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-08: **Improve Architecture product-map walk** – closed the untracked
  FAR-1141 run-provenance half: `runs.execution_origin` (ADR-042) and the
  `dispatched` stamp shipped in PR #1370 with only a testid in the product map,
  nowhere in the feature registry or this tracker. Added the checked behavior
  line (closed vocabulary, frozen-graph derivation, legacy-never-backfilled,
  the run-rendering surfaces and the analytics dimension) plus the
  `db/models/run.py` / migration `0288_runs_execution_origin` /
  `frontend/src/utils/runUtils.ts` citations already in the frontmatter.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-07: **Improve Architecture product-map walk (follow-up)** – closed the
  `feat-runs` tracker gap for FAR-1530: the manifest `feat-runs` registry entry
  was extended to name the `paused` state (`run_enabled=false`), but this
  tracker still described only archived / soft-deleted pipelines. Extended the
  checked behavior line to include the paused refusal, the
  deleted-outranks-archived-outranks-paused state classifier
  (`db/crud/run.py`), the RLS-fenced org-scoped state gate, and the
  `test_pipeline_state_gate.py` citation, matching the manifest layer.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-07: **Improve Architecture product-map walk** – closed the untracked
  FAR-1528 sub-surface: `create_run` now refuses an archived or soft-deleted
  pipeline with a typed `PipelineNotRunnableError` mapped to 409 Conflict
  across every REST entry point (manual trigger, rerun, test trigger, webhook,
  replay, slack, variant runs, feedback correction) through the shared
  `pipeline_not_runnable_http` helper, and the cron/polling/ongoing fire jobs
  handle the same refusal without crashing. Added the checked behavior line,
  the `core/exceptions.py` code citation and the `test_runs_rerun_endpoint.py`
  / `test_pipeline_state_gate_rls.py` citations. `_ORPHANED_BDD_FEATURES`
  stays empty.
- 2026-10-05: **Improve Architecture product-map walk** – closed the untracked
  FAR-1463 sub-surface: the node-deadline watchdog now durably records each
  firing on `runs.node_deadline_watchdog_fired_count` (and copies it onto
  `run_daily_facts`), so a firing is observable in analytics even when the kill
  re-dispatches and nulls `error_code`, and the count is distinct from a genuine
  terminal failure. Added the checked behavior line plus the
  `core/pipeline_execution.py` / `db/models/run.py` / migration-0280 code
  citations and the `test_watchdog_firing_record_writer.py` /
  `test_pipeline_execution_watchdog_retry.py` unit citations. The analytics
  read surface (bucket metric + export field) is cited under `feat-analytics`.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-04: **FAR-1308 three-state missing-cost truth** – a positive
  self-reported cost below the countable floor was being labelled
  `agent_not_reported` ("the agent did not report"), which is false: the
  node DID report, the trust boundary refused the value as sub-floor.
  Added the third `missing_self_report_reason` value `sub_floor_rejected`
  alongside `zero_report_unproven` and `agent_not_reported`, surfaced it in
  the run-detail warnings strip, the compute-run-warnings copy, the manifest
  `feat-runs` registry entry, and the MCP compact-line renderer
  (`_format_breakdown_line` now prints
  "(reported a value below the countable minimum)" instead of
  "(not reported)").
- 2026-10-01: **Improve Architecture product-map walk** – closed the
  sub-surface gap left by FAR-1336 (delivery-signal provenance/confidence,
  merged as run classification record addenda) and FAR-228: the run-outcome
  delivery signal (`run_classification` record, fail-closed `unclassified`
  marker + reconciliation sweep, run-detail serialization + derived
  `gate_fired`) had NO product-map home in either layer – invisible to the
  feature graph and to Assistant's `search_documentation` indexer. Added the
  three checked behavior lines above plus the `pipeline_engine/classify.py`
  code and `test_run_classification.py` unit-test citations. The FAR-1373
  streak-readout half is tracked under `feat-triggers`.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-09-30: **Improve Architecture product-map walk** – reconciled this
  tracker with the shipped FAR-1305 missing-cost surface (merged 2026-09-30):
  the manifest `feat-runs` registry tracks the truthful
  `missing_self_report_reason` (at the time two states:
  `agent_not_reported` vs `zero_report_unproven`; a third,
  `sub_floor_rejected`, was added 2026-10-04 by FAR-1308 – see above)
  but the human-readable graph entry was stale. Added the checked behavior
  line and the `core/cost_controller/` code + `test_run_warnings.py` /
  `test_cost_aggregate.py` / `test_runs_endpoint.py` unit citations.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-09-24: **product-map walk** – closed the deferred run recovery/retry
  BDD drafts (`build/runs.md` error-state coverage). The run-level `/resume` /
  `/retry` endpoints those scenarios targeted never shipped – recovery is
  per-node via `POST /runs/{id}/nodes/{node_id}/recover` – so
  `errors/retry.feature` was deleted (its retry-from-node / retry-on-success
  semantics are the replay / already-completed-409 cases now locked by the
  recovery surface) and `errors/recovery.feature` was rewritten to drive the
  REAL recover-node route with only the `recover_node` + `dispatch_run` seams
  patched: replay/skip resume (200 with the resume dispatch carrying the
  recovery output), the HITL-gate-node refusal (422), node-missing (404),
  already-completed (409), non-recoverable state (409), concurrent recovery
  (409), failed-resume-enqueue (500) and the non-operator 403 gate. Removed
  both files from `PINNED_AWAITING_IMPLEMENTATION`; the scenarios now execute
  in CI. `_ORPHANED_BDD_FEATURES` stays empty.

- 2026-09-21: **product-map walk** – closed the active-run observability BDD gap
  (tracked under `feat-observability`): `active_run_observability.feature` is no
  longer `@awaiting-implementation`. The two scenarios now drive the REAL
  `GET /api/v1/runs/{id}` / `GET /api/v1/runs/{id}/events` routes with only the
  `_do_*` DB-fetch seams patched, asserting the detail contract
  (`trigger_actor` / `heartbeat_at` / `capacity` / `work_item_refs` /
  `child_runs`) and the node lifecycle events end to end (real `RunEventBroker`
  replay + filter). Cited here and in `observability.md`.

- 2026-09-12: **product-map review pass** – registered the shared
  `JsonViewer` surface (`components/shared/JsonViewer.vue` static testids
  `json-viewer` / `json-viewer-{copy,expand-all,collapse-all,string-expand,string-collapse}`)
  in the manifest `elements:` inventory for `/runs/diff`: the compared run-output
  legs render inline with `<JsonViewer :show-toolbar="true">`
  (`AgentOutputDiffView.vue`), so the viewer shipped in the DOM while staying
  invisible to Assistant's docs indexer / `/api/v1/manifest`. The component is now part
  of the route's reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`).

- 2026-09-12: **product-map review pass** – registered the shared
  `PageHeader` right-slot surface (`components/shared/PageHeader.vue`, static testid
  `page-header-right`) in the manifest `elements:` inventory for `/runs`, which
  renders the header's `#right` action slot, and wired the component into the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) so the
  header action surface stays visible to Assistant's docs indexer / `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – registered the shared
  search-bar surface (`components/shared/FilterBar.vue` static testids
  `filter-bar-search` / `filter-bar-search-wrapper`) in the `/runs` manifest
  `elements:` inventory and wired the component into the reverse testid-coverage
  guard, so the runs-list search control the page ships stays visible to Assistant's
  docs indexer and `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/runs/diff`: the whole-page view(s) `AgentOutputDiffView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – closed the
  `/runs/:id` element-inventory drift for the HitlBriefing surface embedded in
  `hitl/HitlReviewCard.vue`: the gate card renders `HitlBriefing.vue` (the
  gate reason/context briefing with its collapse toggle and condition-result
  detail), so its shipped static testids (`hitl-briefing*`) are part of the Run
  Detail page surface. They are now registered on `/runs/:id`, and
  `test_mapped_route_elements_cover_owning_view_testids` maps the route to
  `HitlBriefing.vue` alongside the previously-closed shared components, so a
  newly shipped briefing testid can no longer drift invisible to Assistant's docs
  indexer / `/api/v1/manifest`.
- 2026-09-11: **product-map review pass** – closed the
  `/runs/:id` element-inventory drift for the shared components the Run Detail
  page renders: `shared/JsonViewer.vue` (the collapsible JSON explorer used for
  IO/output/telemetry inspection), `shared/ErrorAlert.vue` (its dismiss
  affordance) and `hitl/HitlReviewCard.vue` (the run-link and foreign-claim
  surfaces for a run gate). Their shipped testids (`json-viewer*`,
  `error-alert-dismiss`, `hitl-gate-run-link`, `hitl-gate-foreign-claim`) are
  now registered on `/runs/:id`, and
  `test_mapped_route_elements_cover_owning_view_testids` now maps that route to
  the layout + those shared owning components, so a newly shipped run-detail /
  json-viewer / gate testid can no longer drift invisible to Assistant's docs
  indexer / `/api/v1/manifest`.
- 2026-09-09: **product-map review pass** – closed the dead-BDD-file
  Known Gap recorded here on 2026-09-08: `run_lifecycle.feature` / `run_sequential.feature`
  are no longer orphaned – they were wired into `steps/test_pipelines.py` (12 scenarios)
  when the same gap was closed on the `feat-pipelines` tracker, but this entry was not
  updated. Both files are now cited in `bdd:` and the run-lifecycle / sequential-ordering
  behavior is ticked. Status: covered.
- 2026-09-08: **product-map review pass** – recorded `run_lifecycle.feature`
  / `run_sequential.feature` as a dead-BDD-file known gap (run-time surfaces owned here that
  no step module registers). Superseded by the 2026-09-09 closure above once
  `steps/test_pipelines.py` registered both files.
- 2026-08-28: **product-map review pass** – added this behavior-tracker
  for the registered manifest feature `feat-runs`, which previously had no
  `docs/product-map/` entry. Behaviors verified against `api/routes/runs.py`,
  `api/routes/run_ws.py`, `db/crud/run.py`, `core/line_diff.py` and the runs unit/BDD
  suites. Status: covered.

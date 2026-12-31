---
id: feat-triggers
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/triggers.py
  - backend/src/farna/api/mcp_server.py
  - backend/src/farna/api/routes/webhooks.py
  - backend/src/farna/api/routes/slack.py
  - backend/src/farna/core/trigger_engine/__init__.py
  - backend/src/farna/core/trigger_engine/polling.py
  - backend/src/farna/core/trigger_engine/agent_signal.py
  - backend/src/farna/core/trigger_engine/slack_app_mention.py
  - backend/src/farna/core/trigger_engine/observability_alert.py
  - backend/src/farna/connectors/sentry/__init__.py
  - backend/src/farna/connectors/datadog/__init__.py
  - backend/src/farna/core/trigger_streak.py
  - backend/src/farna/core/cron_helpers.py
  - backend/src/farna/api/team_scope.py
  - backend/src/farna/db/crud/team_scope.py
  - backend/src/farna/db/crud/row_lock.py
  - backend/src/farna/db/models/trigger.py
  - backend/src/farna/db/models/trigger_event.py
  - frontend/src/views/SettingsTriggersView.vue
  - frontend/src/views/SettingsTriggerEventLogView.vue
unit-tests:
  - backend/tests/unit/trigger_engine/test_trigger_engine.py
  - backend/tests/unit/trigger_engine/test_polling.py
  - backend/tests/unit/trigger_engine/test_polling_acl.py
  - backend/tests/unit/trigger_engine/test_polling_connector_drift.py
  - backend/tests/unit/trigger_engine/test_polling_shared_redis.py
  - backend/tests/unit/trigger_engine/test_agent_signal.py
  - backend/tests/unit/trigger_engine/test_slack_app_mention.py
  - backend/tests/unit/trigger_engine/test_observability_alert.py
  - backend/tests/unit/connectors/test_observability_webhook_signatures.py
  - backend/tests/unit/api/test_observability_alert_route.py
  - backend/tests/unit/api/test_observability_trigger_config.py
  - backend/tests/unit/db/test_migration_0405_observability_alert_trigger.py
  - backend/tests/unit/core/test_trigger_streak_engine.py
  - backend/tests/unit/cron_scheduler/test_cron_validation.py
  - backend/tests/unit/api/test_triggers_endpoint.py
  - backend/tests/unit/api/test_admin_triggers.py
  - backend/tests/unit/api/test_webhooks_endpoint.py
  - backend/tests/unit/test_run_admission.py
  - backend/tests/unit/core/test_cron_helpers_residual.py
  - backend/tests/unit/api/test_webhook_replay.py
  - backend/tests/unit/api/test_trigger_config_secrets.py
  - backend/tests/unit/api/test_team_scope_dependencies.py
  - backend/tests/unit/api/test_triggers_routes_coverage.py
  - backend/tests/unit/mcp/test_trigger_crud_tools.py
  - backend/tests/unit/mcp/test_trigger_mgmt_tools.py
  - backend/tests/integration/test_trigger_run_team_gate.py
  - frontend/src/__tests__/SettingsTriggersView.spec.ts
bdd:
  - backend/tests/bdd/features/triggers/manual.feature
  - backend/tests/bdd/features/triggers/cron.feature
  - backend/tests/bdd/features/triggers/webhook_hmac.feature
  - backend/tests/bdd/features/triggers/webhook_payload_mapping.feature
  - backend/tests/bdd/features/triggers/flood_protection.feature
  - backend/tests/bdd/features/triggers/polling.feature
  - backend/tests/bdd/features/triggers/ongoing.feature
  - backend/tests/bdd/features/triggers/agent_signal.feature
  - backend/tests/bdd/features/triggers/pause.feature
  - backend/tests/bdd/features/triggers/trigger_event_log.feature
  - backend/tests/bdd/features/triggers/slack_app_mention.feature
  - backend/tests/bdd/steps/test_cron_triggers.py
  - backend/tests/bdd/steps/test_polling_triggers.py
  - backend/tests/bdd/steps/test_ongoing_triggers.py
depends-on: []
status: partial
---

# Triggers

Manual, webhook, cron, polling, ongoing, agent-signal, Slack app-mention and
observability-alert triggers that start pipeline runs on demand or on a
schedule, plus the org-wide pause kill-switch and the immutable per-trigger
event log. Configured via `/settings/triggers`;
webhook delivery is HMAC-authenticated, timestamp-bounded, deduplicated, and
rate-limited by the `TriggerEngine`.

## Behaviors

- [x] Per-funnel queueing is bounded per state class, and the capacity queue
      waits INDEFINITELY by default (FAR-1883): the old instance-wide
      120-minute `capacity_timeout` terminalization is retired. An operator may
      set the pipeline's nullable `queue_timeout_seconds` (anchored on
      `created_at`, "time queued"); on expiry the capacity-queued run is ENDED
      as a supersession - status `rejected`, code `queue.expired` - which is
      visible/filterable and counted in its own analytics bucket but is NOT a
      failure and pages nobody (the queue-state alert is the escalation path,
      and fires whether or not a timeout is configured). Never-dispatched rows
      keep their own 300s path and enqueue-failed rows their own TTL. Guidance:
      a cron pipeline should set the timeout to its period (a 1h cron → `3600`)
      so a stale fire self-drops; webhook pipelines leave it NULL (each
      delivery is discrete and coalescing folds repeats); manual/MCP pipelines
      leave it NULL (a human action)
      <!-- behaviour: trigger-engine-01 | tests: none -->
- [x] A **wedged** pipeline (queued runs, no progress) stops accepting NEW
      work, refused per funnel (FAR-1342, the FAR-604 D3 backpressure guard):
      **webhook** → HTTP 429 and no run (the sender retries); **cron** → the
      fire is CONSUMED and RECORDED: a `backpressure_skipped` TriggerEvent
      plus `last_fired_at` stamped, with `next_fire_at` already advanced at
      enqueue time, so the fire is a documented loss, never a silent one;
      **polling** → skipped and recorded, and the next poll interval re-fires
      naturally; **manual / MCP** → exempt (no backpressure check; capacity
      gates may still DEFER its dispatch but never refuse it). The invariant:
      *a pending run may wait indefinitely while its pipeline makes progress; a
      pipeline making NO progress stops accepting new work.* An admitted
      delivery is never silently lost to a queue timeout: a capacity-queued run
      waits indefinitely by default (FAR-1883), and only the pipeline's opt-in
      `queue_timeout_seconds` ends it - as a `queue.expired` supersession, not a
      failure. Every refusal is operator-visible: the `backpressure_skipped`
      event appears in
      `/api/v1/admin/trigger-events` and the per-trigger event log, is counted
      in the capacity-outcome summary, and the FAR-1344 wedge alert evaluates
      the SAME predicate on every dispatcher-reconcile tick, so a skip is
      paired with a notification. Detection is the interim shape-based guard:
      pending depth over `max(3 x max_concurrent_runs, 5)`, or the oldest
      genuinely-wedged pending run older than
      `TRIGGER_BACKPRESSURE_MAX_AGE_SECONDS` (default 60 min;
      `org_capacity_limited` rows are excluded from the age leg, while
      `pipeline_capacity` rows still count), so a slow-but-progressing
      pipeline can still be refused until FAR-1355's progress-based detection
      replaces it. The check fails OPEN (admits, with a warning) on a read
      error, and webhook replays bypass it (an intentional re-fire is never
      refused) (`core/run_admission.py` `evaluate_backpressure`,
      `core/trigger_engine/__init__.py` webhook admission,
      `core/cron_helpers.py` `_backpressure_skip` / `_polling_pre_fire_gate`;
      `unit-tests: test_run_admission.py,
      core/test_cron_helpers_residual.py, api/test_webhooks_endpoint.py`)
      <!-- behaviour: trigger-engine-02 | tests: backend/tests/unit/test_run_admission.py, backend/tests/unit/core/test_cron_helpers_residual.py, backend/tests/unit/api/test_webhooks_endpoint.py -->
- [x] Trigger CRUD via `/api/v1/triggers` (list, create, PUT update, delete,
      restore) with per-type config (webhook / cron / polling / ongoing);
      secret fields are encrypted at rest and never returned
      (`test_trigger_config_secrets`, `test_triggers_endpoint`)
      <!-- behaviour: trigger-engine-03 | tests: backend/tests/unit/api/test_triggers_endpoint.py::test_list_triggers_returns_200, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_returns_201, backend/tests/unit/api/test_triggers_endpoint.py::test_update_trigger_returns_200, backend/tests/unit/api/test_triggers_endpoint.py::test_delete_trigger_returns_204, backend/tests/unit/api/test_triggers_endpoint.py::test_restore_trigger_returns_200, backend/tests/unit/api/test_triggers_endpoint.py::test_update_trigger_preserves_secret_when_masked_config_round_tripped, backend/tests/unit/api/test_trigger_config_secrets.py::test_encrypt_trigger_config_secrets_encrypts_both_secret_keys -->
- [x] Trigger reads are viewer-level and team-bounded (PR #2552): `trigger.list` and
      `trigger.events.list` floor at `viewer`. A caller whose org role is `viewer`
      is clamped by `account_team_scope_clause(Pipeline.owner_team_id, account_id)`,
      so a trigger on an org-level pipeline stays visible while a trigger on a
      team-private pipeline is visible only to a member of the owning team. The same
      predicate applies to the list, the cron preview and the event listing, every
      read joins `pipelines` and excludes soft-deleted pipelines, and higher org
      roles keep the org-wide read (`backend/src/farna/api/routes/triggers.py`,
      `backend/tests/unit/api/test_triggers_routes_coverage.py`)
      <!-- behaviour: trigger-engine-04 | tests: backend/tests/unit/api/test_triggers_routes_coverage.py -->
- [x] MCP trigger reads carry the same viewer clamp (PR #2552):
      `get_trigger` loads the trigger with the account-team scope, `list_triggers`
      and `list_trigger_events` apply the membership clause (with the pipeline join
      filtered on `deleted_at`), and a viewer read whose account context is unset
      fails closed with `McpAuthContextError` rather than degrading to an org-wide
      read (`backend/src/farna/api/mcp_server.py`,
      `backend/tests/unit/mcp/test_get_trigger_events.py`,
      `backend/tests/unit/mcp/test_team_scope_enforcement.py`)
      <!-- behaviour: trigger-engine-05 | tests: backend/tests/unit/mcp/test_get_trigger_events.py, backend/tests/unit/mcp/test_team_scope_enforcement.py -->
- [x] Every trigger has a REQUIRED name (FAR-2227): trimmed, 1-255 characters,
      unique among a pipeline's live triggers. Creating without one is a 422
      (REST and the MCP `create_trigger` tool alike, plus the UI form and
      declarative apply); a duplicate is a 409 with a clear message, not a raw
      DB error. `name` is returned by every REST and MCP list / get / create /
      update response, shown first in the Settings > Triggers table, and can be
      changed through `PUT /api/v1/triggers/{id}` and MCP `update_trigger`
      (same uniqueness check). Migration 0339 backfilled pre-existing unnamed
      rows as `<trigger_type>-<first 8 id chars>` and made the column NOT NULL
      (`test_migration_0339_triggers_name_not_null`)
      <!-- behaviour: trigger-engine-06 | tests: backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_without_name_returns_422, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_with_whitespace_only_name_returns_422, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_with_overlong_name_returns_422, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_strips_name_and_returns_it, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_duplicate_name_returns_409, backend/tests/unit/api/test_triggers_endpoint.py::test_update_trigger_renames_and_returns_new_name, backend/tests/unit/api/test_triggers_endpoint.py::test_update_trigger_rename_to_taken_name_returns_409, backend/tests/unit/api/test_triggers_endpoint.py::test_update_trigger_rejects_blank_name -->
- [x] Manual run trigger: `POST /api/v1/runs` returns 202 and starts a pending
      run carrying caller-supplied `run_context`
      <!-- behaviour: trigger-engine-07 | tests: backend/tests/bdd/features/triggers/manual.feature, backend/tests/unit/api/test_triggers_endpoint.py::test_test_trigger_manual_run_stamps_account_id -->
- [x] Webhook delivery (`POST /api/v1/triggers/{id}/webhook`): HMAC-SHA256
      signature and `X-Farna-Control-Timestamp` freshness (±300s replay window) are
      required – missing/invalid HMAC or stale timestamp → 401, unknown trigger
      → 404, accepted → 202
      <!-- behaviour: trigger-engine-08 | tests: backend/tests/bdd/features/triggers/webhook_hmac.feature, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_returns_202, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_hmac_failure_returns_401, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_trigger_not_found_returns_404 -->
- [x] Webhook delivery also accepts GitHub's `X-Hub-Signature-256`
      (`sha256=` HMAC-SHA256 of the exact raw body, keyed by the trigger's
      `hmac_secret`) when NO `X-Farna-Control-*` header is sent, so a native GitHub
      repo webhook can post straight to a trigger. Mismatch, wrong prefix or
      non-hex → 401. If any Farna Control header is present the Farna Control scheme is used
      with no fallback. GitHub's scheme has no timestamp, so there is no replay
      window; the payload-hash dedup (400 on repeat) is the only replay bound
      The replay route (`/webhook/replay/{event_id}`) applies the same rule to an
      unauthenticated replay, verifying the signature over the STORED body
      <!-- behaviour: trigger-engine-09 | tests: backend/tests/unit/api/test_webhooks_endpoint.py::test_github_signature_valid_returns_202_and_marks_engine, backend/tests/unit/api/test_webhooks_endpoint.py::test_github_signature_wrong_secret_returns_401, backend/tests/unit/api/test_webhooks_endpoint.py::test_github_signature_over_different_body_returns_401, backend/tests/unit/api/test_webhooks_endpoint.py::test_github_signature_malformed_returns_401, backend/tests/unit/api/test_webhooks_endpoint.py::test_farna_control_headers_win_when_both_present_and_github_signature_valid, backend/tests/unit/api/test_webhooks_endpoint.py::test_farna_control_timestamp_alone_does_not_fall_back_to_github_signature, backend/tests/unit/api/test_webhook_replay.py::test_replay_webhook_github_signature_valid_returns_202, backend/tests/unit/api/test_webhook_replay.py::test_replay_webhook_github_signature_bad_returns_401 -->
- [x] Flood protection: a duplicate payload hash → 400 and rapid duplicates are
      rate-limited → 429
      <!-- behaviour: trigger-engine-10 | tests: backend/tests/bdd/features/triggers/flood_protection.feature, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_duplicate_returns_400, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_rate_limited_persists_event_and_returns_429 -->
- [x] Webhook payload mapping: event filters (`event_filters` allowlist and
      `event_exclude_filters` exclusion list, including list-projected dotted
      paths) and field mappings are applied to build the run context before dispatch
      <!-- behaviour: trigger-engine-11 | tests: backend/tests/bdd/features/triggers/webhook_payload_mapping.feature, backend/tests/unit/trigger_engine/test_trigger_engine.py::test_matches_event_filters_helper, backend/tests/unit/trigger_engine/test_trigger_engine.py::test_handle_webhook_event_value_filter_rejects, backend/tests/unit/trigger_engine/test_trigger_engine.py::test_passes_event_exclude_filters_helper, backend/tests/unit/trigger_engine/test_trigger_engine.py::test_handle_webhook_event_exclude_filter_rejects_excluded_label -->
- [x] Cron triggers: cron expression + IANA timezone are validated (invalid
      → 422), `next_fire_at` is computed and advanced after a fire, and the
      scheduler creates runs with `trigger_type cron`
      <!-- behaviour: trigger-engine-12 | tests: backend/tests/bdd/features/triggers/cron.feature, backend/tests/unit/api/test_triggers_endpoint.py::test_create_trigger_invalid_cron_returns_422, backend/tests/unit/api/test_triggers_endpoint.py::test_update_cron_config_invalid_cron_returns_422 -->
- [x] Cron preview (`GET /api/v1/triggers/{id}/cron/preview`) returns the
      upcoming scheduled fires for an expression/timezone without persisting
      <!-- behaviour: trigger-engine-13 | tests: backend/tests/unit/api/test_triggers_endpoint.py::test_preview_cron_schedule_returns_fire_times, backend/tests/unit/api/test_triggers_endpoint.py::test_preview_cron_schedule_not_found_returns_404 -->
- [x] Polling triggers evaluate a connector condition on a schedule (JMESPath),
      record a `TriggerEvent` with result `condition_met` / `no_match`, fire a
      run when met, and respect `max_concurrent_runs`
      <!-- behaviour: trigger-engine-14 | tests: backend/tests/bdd/features/triggers/polling.feature -->
- [x] Ongoing triggers top the pipeline up toward a target in-flight count,
      respecting `max_concurrent_runs` and the org daily spend limit
      <!-- behaviour: trigger-engine-15 | tests: backend/tests/bdd/features/triggers/ongoing.feature -->
- [x] Agent-signal triggers fire a child pipeline when a watched node
      completes (`trigger_type agent_signal`), respecting the concurrency limit.
      The child's `node_output` is the watched node's **PURE RETURN** – never the
      legacy mixed envelope – for any splittable type (`sandbox_agent`, `agent`,
      `connector`, `dispatch`, `manual`, `gate`), whatever the return's shape
      (dict, scalar, list, or absent), resolved through the SAME
      `split_node_output` the write-side splitter uses. The node-type map is
      EXTENDED from the snapshot edges, so an edge-synthesized HITL gate node
      (absent from `graph_json.nodes`) resolves to `gate`. An unknown/unsplittable
      type – or a caller that supplies no type – keeps the value verbatim
      (pre-split legacy behavior), and a splittable type with no contract output
      OMITS the `node_output` key (never a bare `None`) (FAR-131)
      <!-- behaviour: trigger-engine-16 | tests: backend/tests/bdd/features/triggers/agent_signal.feature, backend/tests/unit/trigger_engine/test_agent_signal.py::test_child_payload_carries_the_pure_return, backend/tests/unit/trigger_engine/test_agent_signal.py::test_non_dict_pure_returns_never_leak_the_envelope -->
- [x] Org-wide pause kill-switch (`PUT /api/v1/admin/orgs/{org}/triggers/pause`):
      webhooks delivered to a paused org are dropped with a paused response and
      create no runs
      <!-- behaviour: trigger-engine-17 | tests: backend/tests/bdd/features/triggers/pause.feature, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_paused_org_returns_202_paused -->
- [x] Every delivery/evaluation is recorded to an immutable `TriggerEvent` log;
      `GET /api/v1/triggers/{id}/events` is paginated
      <!-- behaviour: trigger-engine-18 | tests: backend/tests/bdd/features/triggers/trigger_event_log.feature, backend/tests/unit/api/test_triggers_endpoint.py::test_trigger_events_returns_200, backend/tests/unit/api/test_triggers_endpoint.py::test_trigger_events_not_found_returns_404 -->
- [x] Webhook replay (`POST /api/v1/triggers/{id}/webhook/replay/{event_id}`)
      re-fires a prior event, skipping HMAC/timestamp validation while
      preserving dedup and flood protection
      <!-- behaviour: trigger-engine-19 | tests: backend/tests/unit/api/test_webhook_replay.py::test_replay_webhook_returns_202, backend/tests/unit/api/test_webhook_replay.py::test_replay_webhook_unauthenticated_without_hmac_returns_401, backend/tests/unit/api/test_webhook_replay.py::test_replay_webhook_unauthenticated_with_valid_hmac_returns_202, backend/tests/unit/api/test_webhooks_endpoint.py::test_receive_webhook_duplicate_returns_400 -->
- [x] Streak/outcomes readout surfaces delivery health per trigger (`streak_status`:
      enabled / streak / threshold / state / deactivated_reason / last_outcomes)
      derived from the run-outcome classification records (≤5 outcomes, newest
      first) (`core/trigger_streak.py`); each outcome's agent-reported confidence
      rides the wire (FAR-1373, vocabulary renamed from `self_reported` by
      FAR-1388): `last_outcomes` entries carry
      `delivery_confidence` (`agent_reported` on post-FAR-1336 records,
      including the pre-rename `self_reported` alias which stored rows still
      carry and which is never backfilled – readers treat either spelling as
      agent-reported; `None` –
      never "verified" – on pre-FAR-1336 six-key rows), and
      `SettingsTriggersView` renders an "Agent-reported" confidence qualifier chip
      ONLY on a `delivered` outcome whose confidence is `agent_reported` or that
      deprecated alias – a
      no_delivery / excluded / unclassified row, a non-agent-reported confidence,
      or an unknown/absent key renders no qualifier
      (`test_trigger_streak_engine.py`, `SettingsTriggersView.spec.ts`)
      <!-- behaviour: trigger-engine-20 | tests: backend/tests/unit/core/test_trigger_streak_engine.py -->
- [x] The no-delivery streak engine covers cron triggers as well as ongoing
      (FAR-1387): the sweep walks cron triggers' terminal classifications with
      the SAME streak walk and GREATEST(last_delivery_at, streak_epoch)
      boundary, `streak_status` returns real values for a covered cron (never
      the unconfigured base), and a cron trip NOTIFIES and SURFACES
      (append-only `cron_trigger.no_delivery_streak_alert` record + sweep
      "tripped" count) WITHOUT auto-deactivating - deactivation is opt-in per
      cron via `config_json no_delivery_auto_deactivate` (default OFF), cron
      applies its own 48h minimum wall-clock window
      (FARNA_CONTROL_CRON_STREAK_MIN_WINDOW_HOURS override), and cron audit records
      use `cron_trigger.*` event types, never the `ongoing_trigger.*` stream
      (`core/trigger_streak.py`, `test_trigger_streak_engine.py`)
      <!-- behaviour: trigger-engine-21 | tests: backend/tests/unit/core/test_trigger_streak_engine.py -->
- [x] The streak walk treats a `no_delivery` run with reason `no_work` (a
      poller that had nothing to do) as NEUTRAL (FAR-2276): it is not counted
      toward the streak, the cron alert or auto-deactivation, and it does not
      reset an existing streak of real failures. Any other no_delivery reason
      still counts
      (`core/trigger_streak.py`, `test_trigger_streak_engine_sql.py`)
      <!-- behaviour: trigger-engine-22 | tests: backend/tests/integration/test_trigger_streak_engine_sql.py -->
- [x] The streak badge in `SettingsTriggersView` renders for every trigger type
      the engine covers - ongoing AND cron - via ONE mirrored constant
      (`STREAK_COVERED_TRIGGER_TYPES`, pointing at the backend
      `STREAK_TRIGGER_TYPES` in `core/trigger_streak.py`), and the "Deactivated"
      badge + re-enable action are driven by `streak_status.state ===
      'deactivated'` (`deactivated_reason`), NEVER by the trigger type: a
      notify-only cron trip (state `ok`, `deactivated_reason` null) shows only
      "No-delivery streak x/N" with `role=status`/aria-live, while "Deactivated"
      wording appears only when the backend reports the deactivated state
      (FAR-1405; `SettingsTriggersView.vue`,
      `frontend/src/__tests__/SettingsTriggersView.spec.ts`)
      <!-- behaviour: trigger-engine-23 | tests: none -->
- [x] Trigger mutation against a team-private pipeline enforces the team gate
      (FAR-1513): access derives from the trigger's owning pipeline (triggers
      carry no team columns of their own - same derivation as runs, ADR 038) via
      `resolve_trigger_team_scope`, which INNER JOINs pipelines so RLS parity is
      free (a non-member of a team-private pipeline sees the trigger as absent →
      404, never a boundary/enumeration signal). The single `evaluate_team_gate`
      matrix (shared by the REST `require_team_membership_or_admin` dependency
      and the MCP per-row trigger guards) evaluates absent row → 404, org admin
      → allowed, org/team-private row → allowed, a team-scoped API-key bound to
      the wrong team → 403 boundary, and a user principal with no membership row
      in the owning team → 403 membership (an unset identity denies - it cannot
      prove membership, matching the RLS unknown-user posture). The check is
      re-run INSIDE the mutation transaction with the row FOR UPDATE (no TOCTOU)
      and a bounded `set_mutation_row_lock_timeout` row-lock wait. A soft-deleted
      PIPELINE denies; a soft-deleted TRIGGER still resolves so
      `POST /triggers/{id}/restore` reaches the gate - a team-private trigger
      must not become restorable by deletion (`api/team_scope.py`
      `evaluate_team_gate` / `resolve_trigger_team_scope`,
      `db/crud/team_scope.py`, `db/crud/row_lock.py`;
      `unit-tests: test_team_scope_dependencies.py,
      test_triggers_routes_coverage.py`,
      `integration: test_trigger_run_team_gate.py`,
      `bdd: features/teams/team_pipeline_visibility.feature`)
      <!-- behaviour: trigger-engine-24 | tests: backend/tests/unit/api/test_team_scope_dependencies.py, backend/tests/unit/api/test_triggers_routes_coverage.py, backend/tests/integration/test_trigger_run_team_gate.py, backend/tests/bdd/features/teams/team_pipeline_visibility.feature -->
- [x] A polling trigger's connector reference is team-scoped at BOTH save and
      read (FAR-1595): a trigger's `config_json.connector_instance_id` was never
      team-validated - the fire job reads the connector row team-blind
      (`cron_helpers` sets the execution context) with only the allowlist gate,
      so a team-A trigger could name and poll a team-B connector and read its
      team-private credentials. SAVE-time: the shared
      `_validate_connector_instance_team_scope` gate is called from the REST
      `create_trigger` / `update_trigger` / `update_polling_config` paths AND the
      MCP `create_trigger` / `update_trigger` tools, judging the reference with
      `find_connector_team_mismatches`'s team-blind org-scoped read (FAR-1515
      CRITICAL 1) against the trigger's owning-pipeline `owner_team_id` (the
      value the FAR-1513 team gate already resolved, so no second
      caller-facing read), returning the named 409 `connector_team_mismatch`
      detail; only the TEAM-PRIVATE direction is refused (an org-visible
      connector is usable by any team's pipeline), an unresolvable reference
      fails CLOSED as `ConnectorBindingMissingError`, a non-UUID value is a loud
      no-op warning, and the check is a NEW-binding check (an unchanged
      `connector_instance_id` is not re-judged). READ-time defense-in-depth:
      `trigger_engine.polling.enforce_polling_team_scope` runs BEFORE any
      credential is decrypted (alongside `enforce_polling_read_acl`) and
      re-validates the connector's team scope against the owning trigger's
      pipeline through the SAME shared `connector_team_mismatch` predicate,
      DENYING fail-closed when there is no pipeline context to verify (every
      production caller forwards it: the SAQ cron fire job and
      `TriggerEngine.evaluate_condition`)
      (`backend/src/farna/api/routes/triggers.py`,
      `backend/src/farna/api/mcp_server.py`,
      `backend/src/farna/core/trigger_engine/polling.py`,
      `backend/src/farna/core/trigger_engine/__init__.py`,
      `backend/src/farna/core/cron_helpers.py`;
      `unit-tests: test_polling_acl.py, test_triggers_routes_coverage.py,
      test_trigger_crud_tools.py, test_trigger_mgmt_tools.py`)
      <!-- behaviour: trigger-engine-25 | tests: backend/tests/unit/trigger_engine/test_polling_acl.py, backend/tests/unit/api/test_triggers_routes_coverage.py, backend/tests/unit/mcp/test_trigger_crud_tools.py, backend/tests/unit/mcp/test_trigger_mgmt_tools.py -->

- [x] Observability alert triggers (FAR-59): the first-class
      `observability_alert` trigger type (stored as `webhook` + `alert_provider`
      inside the frozen CHECK vocabulary, migration 0405) is created through
      POST `/api/v1/pipelines/{pipeline_id}/triggers`, which refuses an unknown
      or cross-team connector binding with 409 (`connector_team_mismatch`) and a
      non-Sentry/Datadog connector with 422. Migration 0405 also adds a nullable
      `alert_provider` column to `runs`, `trigger_events` and
      `run_daily_facts`, so accepted and refused runs, trigger events and
      analytics facts persist the alert provider and the API projects the
      logical `observability_alert` trigger type on trigger, run,
      trigger-event and analytics lists and filters
      (`?trigger_type=observability_alert`).
      Sentry and Datadog
      alert webhooks on the trigger's webhook URL authenticate the raw body with
      a dedicated connector `webhook_signing_secret` credential on the same
      connector credential path (no second credential path): the Sentry Internal
      Integration Client Secret for `Sentry-Hook-Signature`, or a dedicated
      Datadog signing secret for `X-Datadog-Webhook-Signature` (separate from the
      REST auth token / `DD-API-KEY`, which are never used). Datadog's webhook
      integration can send that secret as a custom header via a hidden custom
      variable (constant-time match), or a signing relay can send an HMAC-SHA256
      digest of the body with the same secret. Verification runs through the real
      SentryConnector / DatadogConnector `verify_webhook_signature` helpers,
      rejects a missing or invalid signature with 401 and no run, and maps alert fields
      (`error_group`, `severity`, `stack_trace_ref`, plus
      alert_id/title/url/action) into the run input
      <!-- behaviour: trigger-engine-26 | tests: backend/tests/unit/trigger_engine/test_observability_alert.py::test_handle_sentry_alert_starts_run_with_mapped_fields, backend/tests/unit/api/test_observability_alert_route.py::test_observability_invalid_signature_returns_401_and_no_run -->

## Known Gaps

- **Trigger config secrets use a single fernet key** – at-rest encryption
  depends on the environment `FERNET_KEY`; key rotation is handled as a domain
  operation (audited), not per-trigger.

## QA History
- 2026-12-05: **Improve Architecture product-map walk** - bound fifteen trigger
  behaviours to their existing proving tests: REST trigger CRUD and secret
  encryption (`trigger-engine-03`), the required-name contract
  (`trigger-engine-06`), manual-run dispatch (`trigger-engine-07`), webhook HMAC
  and GitHub-signature delivery (`trigger-engine-08`, `trigger-engine-09`), flood
  protection (`trigger-engine-10`), payload mapping (`trigger-engine-11`), cron
  validation and preview (`trigger-engine-12`, `trigger-engine-13`), polling
  (`trigger-engine-14`), ongoing top-up (`trigger-engine-15`), agent-signal
  pure-return (`trigger-engine-16`), the org pause kill-switch
  (`trigger-engine-17`), the immutable event log (`trigger-engine-18`), and
  webhook replay (`trigger-engine-19`). The registered
  `triggers/*.feature` suites plus the named endpoint/engine tests are cited on
  each line; no product behaviour changed. The shrink-only baseline and the
  generated unbound report were regenerated.
- 2026-10-14: **FAR-131 fix** – recorded the decided agent-signal child
  contract: the child run receives the watched node's PURE RETURN (not the
  legacy mixed envelope) for any splittable type, resolved via
  `split_node_output`; the node-type map is extended from the snapshot edges so
  an edge-synthesized HITL gate resolves as `gate`; unknown/unsplittable types
  keep the value verbatim and a splittable type with no contract output omits
  the key. A multi-lens review had found the child still received the full
  envelope when a splittable node's pure return was a scalar/list/None, and that
  the executor→`fire_agent_signal` wiring was untested. Both are now pinned by
  `test_agent_signal.py` (non-dict pure-return + gate) and
  `test_executor.py` (executor-level child-payload + extended-map threading).
- 2026-10-09: **Improve Architecture product-map walk** – closed the untracked
  FAR-1595 sub-surface (polling connector team-scope gate, merged in PR #1451):
  the middle of the connector team-scope rule - a polling trigger naming a
  team-private connector from another team - shipped with NO coverage in either
  product-map layer. The manifest `feat-triggers` registry and this tracker
  carried the FAR-1513 team-gate-but-not-connector half but not the FAR-1595
  save-time (`_validate_connector_instance_team_scope` over REST create/update/
  polling-config and the MCP trigger tools, 409 `connector_team_mismatch`,
  NEW-binding-only) or read-time (`enforce_polling_team_scope`, fail-closed on a
  missing pipeline context) halves. Added the checked behavior line plus the
  `polling.py` / `mcp_server.py` / `cron_helpers.py` code and
  `test_polling_acl.py` / `test_triggers_routes_coverage.py` /
  `test_trigger_crud_tools.py` / `test_trigger_mgmt_tools.py` unit-test
  citations.
- 2026-10-08: **Improve Architecture product-map walk** – closed the untracked
  FAR-1513 sub-surface (team-gate trigger create/update/delete/toggle/restore
  against a team-private pipeline, merged in PR #1376): the trigger team-gate
  shipped with NO coverage in either product-map layer - the manifest
  `feat-triggers` registry and this tracker both predated it. Added the checked
  behavior line (owning-pipeline derivation, the single `evaluate_team_gate`
  matrix, the in-transaction FOR UPDATE re-check, the restore-resolution rule)
  plus the `api/team_scope.py` / `db/crud/team_scope.py` / `db/crud/row_lock.py`
  code citations and the unit/integration/BDD citations.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-03: **Improve Architecture product-map walk** – closed the
  `feat-triggers` tracker lag left by FAR-1387 (cron no-delivery streak
  engine, merged 2026-09-26) and FAR-1405 (no-delivery streak badge,
  merged 2026-09-27): the manifest `feat-triggers` registry carried the
  shipped cron-streak behavior and the badge rendering rule, but the
  human-readable graph entry lagged behind (no behavior line for either,
  and the `SettingsTriggersView.spec.ts` unit citation was absent from the
  frontmatter). Added the two checked behaviors - the notify-only-by-default
  cron streak trip (opt-in `no_delivery_auto_deactivate`, the 48h minimum
  window, `cron_trigger.*` audit event types) and the
  `STREAK_COVERED_TRIGGER_TYPES` badge rule where "Deactivated" wording is
  driven by backend state, never trigger type - plus the
  `core/trigger_streak.py` code citation and the
  `SettingsTriggersView.spec.ts` unit citation.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-01: **Improve Architecture product-map walk** – closed the
  sub-surface gap left by FAR-1373 (merged as the streak-outcome confidence
  qualifier): the streak/outcomes readout's per-outcome `delivery_confidence`
  wire surface and the `SettingsTriggersView` "Agent-reported" qualifier chip
  (vocabulary renamed from `self_reported` by FAR-1388)
  shipped with no product-map home – the manifest registry only mentioned the
  streak UI and the tracker not at all. Added the checked behavior line plus
  the `core/trigger_streak.py` code and `test_trigger_streak_engine.py` /
  `SettingsTriggersView.spec.ts` unit-test citations. The run-outcome
  classification record the streak derives from is tracked under `feat-runs`.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-09-27: **Improve Architecture product-map walk** – closed the
  reverse-coverage guard gap for the org-wide trigger event log page
  (`/admin/trigger-events`, FAR-1255): the route's whole-page view
  `SettingsTriggerEventLogView.vue` was the last manifest route not mapped in
  `OWNED_PAGES` of `test_product_map_consistency.py`, so its six documented
  elements (`settings-trigger-event-log-*`) were invisible to the
  manifest→frontend and reverse testid drift guards. The route now maps to its
  owning view, making the reverse-coverage guard complete across every manifest
  route (a newly shipped testid on the page can no longer silently stay
  invisible to Assistant's docs indexer / `/api/v1/manifest`).
- 2026-09-23: **product-map review pass** – absorbed the last two
  `@awaiting-implementation` trigger drafts that lived under the pipelines
  directory. `pipelines/webhook_trigger.feature` (deleted) duplicated this
  entry's executing `triggers/webhook_hmac.feature` / `triggers/flood_protection.feature`
  surfaces, and `pipelines/scheduling.feature`'s cron-fire + polling scenarios
  duplicated `triggers/cron.feature` / `triggers/polling.feature` (the file now
  ships only its cron-CRUD scenarios). The webhook expired-timestamp rejection
  (`TimestampExpiredError` → 400, ±300s replay window) remains unit-pinned by
  `test_trigger_engine.py`. All trigger-delivery behavior stays cited from this
  entry; `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-09-17: **product-map review pass** – closed the
  "Slack app-mention triggering is unit-tested only" gap: registered
  ``triggers/slack_app_mention.feature`` into the executing BDD suite from the
  new ``steps/test_slack_app_mention_triggers.py``, driving the real
  ``slack_app_mention.py`` seams – signed-request verification
  (``X-Slack-Signature`` HMAC-SHA256 + ±300s ``X-Slack-Request-Timestamp``
  replay window, wrong-secret and expired-timestamp refusals), the
  ``url_verification`` challenge echo, envelope parsing / payload mapping,
  Slack ``event_id`` deduplication, concurrency-queuing, pipeline rate
  limiting, and the advisory-lock busy refusal – each delivery audited to a
  TriggerEvent result (``accepted`` / ``hmac_failed`` / ``deduplicated`` /
  ``event_type_not_accepted`` / ``parse_failed`` /
  ``concurrency_limit_reached`` / ``rate_limited``).
  ``_ORPHANED_BDD_FEATURES`` stays empty.
- 2026-09-12: **product-map review pass** – registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/settings/triggers`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/settings/triggers`: the whole-page view(s) `SettingsTriggersView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-08-29: **product-map review pass** – new behavior
  tracker for the registered `feat-triggers` manifest feature (route
  `/settings/triggers`, previously absent from the feature graph). Behaviors
  verified against `api/routes/triggers.py`, `api/routes/webhooks.py`, the
  `core/trigger_engine/*` package, `core/cron_helpers.py`, and the trigger
  unit/BDD suites. Status: covered.
- 2026-08-30: **duplicate-entry reconciliation** – a parallel product-map walk
  had added a second `feat-triggers` tracker at `configure/triggers.md`, breaking
  the one-entry-per-feature invariant. This entry is the superset and is
  retained; the duplicate's unique citations (`api/routes/slack.py`, the polling
  connector-drift and shared-redis unit suites) were folded in here. Status:
  covered.

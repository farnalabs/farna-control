---
id: feat-observability
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/errors.py
  - backend/src/farna/api/routes/observability.py
  - backend/src/farna/api/routes/error_forwarder_config.py
  - backend/src/farna/api/routes/admin_monitor_config.py
  - backend/src/farna/api/routes/error_notification_rules.py
  - backend/src/farna/api/middleware/rate_limiter.py
  - backend/src/farna/api/models/problem.py
  - backend/src/farna/core/error_tracking/
  - backend/src/farna/otel_bridge/
  - backend/src/farna/db/crud/error_tracking.py
  - backend/src/farna/db/crud/observability.py
  - backend/src/farna/db/models/error_event.py
  - backend/src/farna/db/models/error_group.py
  - frontend/src/views/SettingsObservabilityView.vue
  - frontend/src/views/SettingsErrorForwardersView.vue
  - frontend/src/views/SettingsMonitorConfigView.vue
  - frontend/src/views/AdminErrorsView.vue
  - frontend/src/views/AdminErrorDetailView.vue
  - frontend/src/lib/api/formatError.ts
unit-tests:
  - backend/tests/unit/api/test_observability_routes.py
  - backend/tests/unit/api/models/test_problem.py
  - backend/tests/unit/api/test_error_forwarder_config.py
  - backend/tests/unit/api/test_admin_monitor_config.py
  - backend/tests/unit/api/test_error_notification_rules_route.py
  - backend/tests/unit/error_tracking/test_error_ingestion.py
  - backend/tests/unit/error_tracking/test_error_dashboard.py
  - backend/tests/unit/error_tracking/test_error_alerting.py
  - backend/tests/unit/error_tracking/test_error_metrics.py
  - backend/tests/unit/error_tracking/test_alert_dispatcher.py
  - backend/tests/unit/error_tracking/test_forwarders.py
  - backend/tests/unit/error_tracking/test_saq_hooks.py
  - backend/tests/unit/error_tracking/test_error_instance_scope.py
  - frontend/src/__tests__/AdminErrorsView.spec.ts
  - frontend/src/__tests__/AdminErrorDetailView.spec.ts
bdd:
  - backend/tests/bdd/features/observability/metrics.feature
  - backend/tests/bdd/features/observability/error_forwarders.feature
  - backend/tests/bdd/features/observability/monitor_config.feature
  - backend/tests/bdd/features/observability/otel_traces.feature
  - backend/tests/bdd/features/observability/active_run_observability.feature
  - backend/tests/bdd/features/errors/failed_state.feature
  - backend/tests/bdd/features/errors/recovery.feature
  - backend/tests/bdd/features/error_tracking/error_dashboard.feature
  - backend/tests/bdd/features/error_tracking/error_ingestion.feature
  - backend/tests/bdd/features/error_tracking/error_notifications.feature
depends-on: []
status: partial
---

# Observability

Error tracking (ingestion, grouping, dashboard, alerting) plus infrastructure
observability exports (OTLP metrics/traces, frontend browser-monitoring config
and error forwarders). Surfaces: `/admin/errors`, `/admin/errors/:id`,
`/settings/observability`, `/settings/monitoring`, `/settings/error-forwarders`
(`feat-observability`). Both settings pages are re-enabled for instance
administrators: they sit in the SYSTEM sidebar group (system-admin-only).
`/settings/monitoring` API routes require `system.config.manage` (strict
system admin) and the `error_tracking` behaviour flag;
`/settings/error-forwarders` API routes require `error_forwarder.manage` and
the `error_forwarders` feature flag.

## Behaviors

- [x] Error ingestion: two ingest surfaces with different trust boundaries. The
      authenticated `POST /api/v1/errors/ingest` requires a per-session HMAC key
      (`POST /api/v1/errors/session-key`, 1-hour TTL) with the HMAC-SHA256 of
      the raw body sent as `X-Farna-Control-Error-Token`; a missing or invalid signature
      is a 401 and the middleware caps callers at 10 requests/minute. The
      unauthenticated `POST /api/v1/errors/ingest/public` deliberately takes NO
      HMAC: it accepts only `source == "frontend"` and non-critical levels,
      rejects a body over 10,000 bytes (413), admits one request per 60 seconds
      per IP, caps a client at 100 events/day (429), and writes into the
      `SYSTEM_ORG_ID` sentinel partition (never a tenant org). Both paths
      deduplicate into groups by fingerprint, accept batches, persist
      breadcrumbs inside `context_json`, reject malformed payloads with 422, and
      map DB outages to 503/501 (`error_ingestion.feature`, `routes/errors.py`,
      `api/middleware/rate_limiter.py`,
      `core/error_tracking.ErrorIngestionService`,
      `unit/error_tracking/test_error_ingestion.py`)
      <!-- behaviour: observability-01 | tests: backend/tests/bdd/features/error_tracking/error_ingestion.feature, backend/tests/unit/error_tracking/test_error_ingestion.py -->
- [x] Error dashboard: list groups, filter by status, view group detail, resolve a
      group, and 404 on a missing group (`error_dashboard.feature`,
      `routes/errors.py` + `db/crud/error_tracking.py`)
      <!-- behaviour: observability-02 | tests: backend/tests/bdd/features/error_tracking/error_dashboard.feature -->
- [x] Error reads and error mutations are separate permissions (FAR-2373 /
      FAR-2374): every tenant read route requires `errors.resolve`, which viewers
      hold, while acknowledging, resolving, archiving and reassigning a group
      require `errors.manage` (admin-only). A viewer keeps the whole read
      surface but no write control is actionable: the detail view disables the
      status and assignee controls and explains why through an
      `aria-describedby` help line plus the shared tooltip affordance
      (`api/routes/errors.py`, `AdminErrorDetailView.vue`,
      `__tests__/AdminErrorDetailView.spec.ts`)
      <!-- behaviour: observability-03 | tests: backend/tests/unit/error_tracking/test_error_dashboard.py::test_viewer_can_list_error_groups, backend/tests/unit/error_tracking/test_error_dashboard.py::test_viewer_can_read_group_detail, backend/tests/unit/error_tracking/test_error_dashboard.py::test_viewer_can_list_error_events, backend/tests/unit/error_tracking/test_error_dashboard.py::test_viewer_patch_is_forbidden_and_never_reaches_the_write, backend/tests/unit/error_tracking/test_error_dashboard.py::test_admin_patch_applies_status_and_assignment, frontend/src/__tests__/AdminErrorDetailView.spec.ts::admin: the write controls stay enabled and the assignee picker loads users (FAR-2374) -->
- [x] Scheduler-starvation detection (FAR-604):
      `GET /api/v1/errors/scheduler-starvation` surfaces pipelines whose
      unstarted pending runs (`status='pending'`, `started_at IS NULL`) carry a
      capacity-marker `error_code` and whose age anchor is older than the
      10-minute threshold - pre-terminal runs that never produce an error event,
      so a pipeline wedged at its concurrency cap is otherwise invisible on the
      dashboard. The age anchor is the run's earliest trigger-event receipt
      (`MIN(trigger_events.received_at)`), falling back to `created_at`, so a
      coalescing re-delivery cannot reset a days-long wedge to "minutes old".
      The aggregate is one row per starved pipeline (pending count + oldest age,
      tenant-RLS-pinned), and the dashboard banner polls it every 60 seconds,
      is suppressed in instance scope, and fails open (no banner) when the
      fetch fails (`routes/errors.py`, `db/crud/error_tracking.py`,
      `unit/error_tracking/test_error_dashboard.py`, `AdminErrorsView.vue`,
      `__tests__/AdminErrorsView.spec.ts`)
      <!-- behaviour: observability-04 | tests: backend/tests/unit/error_tracking/test_error_dashboard.py -->
- [x] Two-partition read boundary (FAR-1547): error rows live in two partitions
      that never leak into each other. Every tenant read route is pinned to
      `principal.organisation_id`, so instance-level rows written by the public
      frontend ingest path into the `SYSTEM_ORG_ID` sentinel partition were
      write-only. Three system-admin read routes now expose that partition -
      `GET /api/v1/errors/instance`, `/instance/{error_id}` and
      `/instance/{error_id}/events` - each gated by the system permission
      `errors.resolve_instance` as a route-level dependency (a tenant principal
      is refused 403 before any query runs, with or without a forged scope
      parameter) and each RLS-pinning its transaction to the sentinel org so the
      org-only policies pass. The instance read is deliberately read-only:
      there is no instance-scope PATCH. On the frontend, `/admin/errors`
      switches scope through a toggle rendered only for a system admin
      (`is_system_admin` claim) and a scope-aware detail view that renders the
      sentinel group read-only; a forged `?scope=instance` falls back to the
      tenant scope client-side (`routes/errors.py`, `AdminErrorsView.vue` /
      `AdminErrorDetailView.vue`,
      `unit/error_tracking/test_error_instance_scope.py`,
      `__tests__/AdminErrorsView.spec.ts` / `AdminErrorDetailView.spec.ts`;
      also recorded in the manifest `feat-observability` registry)
      <!-- behaviour: observability-05 | tests: backend/tests/unit/error_tracking/test_error_instance_scope.py -->
- [x] Alerting + notification rules: a critical error fires an alert, a cooldown
      prevents alert storms, a condition window counts only recent events (with a
      lifetime-count fallback at window 0), and notification rules are
      configurable up to 10 per org on every plan; there is no
      licence-differentiated cap. `error_tracking` is a Community behaviour flag
      (FAR-2665), so it governs availability only: switching it off returns 402
      and never lowers the cap, and webhook rules are available on every plan
      (FAR-2698) (`error_notifications.feature`,
      `api/routes/error_notification_rules.py`,
      `core/error_tracking/alerting.py`). Notification-rule configuration is
      admin-class on every operation, including the list read: the rule set and
      each rule's `webhook_url` are delivery configuration, so the read reuses
      the same `error_notification.manage` admin floor as create/update/delete
      (FAR-2683/FAR-2685); the sibling outbound-endpoint surface is admin-class
      as well (`admin.notification.manage`, `GET /api/v1/admin/notifications`),
      and no operator-facing surface reads the rules, so there is no operator
      need that would justify a separate read key. Operators run pipelines and
      receive the alerts; they do not own where those alerts are delivered.
      <!-- behaviour: observability-06 | tests: backend/tests/bdd/features/error_tracking/error_notifications.feature -->
- [x] Error forwarders: `GET /api/v1/errors/forwarders` lists all known types
      (sentry / datadog / loki / opsgenie / pagerduty / rollbar) with configured
      status; config validation rejects an unknown type (404) and enforces
      per-type required/optional credential keys (422 on a missing, blank or
      wrong-type value); configure/test/delete/restore manage the per-org
      configuration, and forwarders dispatch on ingest
      (`error_forwarders.feature`, `unit/api/test_error_forwarder_config.py`,
      `unit/error_tracking/test_forwarders.py`,
      `core/error_tracking/forwarders/`)
      <!-- behaviour: observability-13 | tests: backend/tests/bdd/features/observability/error_forwarders.feature, backend/tests/unit/api/test_error_forwarder_config.py::test_list_returns_all_types, backend/tests/unit/api/test_error_forwarder_config.py::test_configure_missing_required_field_returns_422, backend/tests/unit/api/test_error_forwarder_config.py::test_restore_forwarder_returns_200, backend/tests/unit/error_tracking/test_forwarders.py::test_dispatch_forwarders_prefers_org_config_over_default -->
- [x] The forwarder and notification-rule LIST reads are admin-gated, not just
      their writes: `GET /api/v1/errors/forwarders` requires
      `error_forwarder.manage` and `GET /api/v1/errors/notification-rules`
      requires `error_notification.manage` (both admin, `require_permission`),
      so a member who may not manage delivery cannot enumerate the forwarder
      configuration, the rule set, or each rule's `webhook_url` (FAR-2683;
      `test_error_forwarder_config.py`, `test_error_notification_rules_route.py`)
      <!-- behaviour: observability-07 | tests: backend/tests/unit/api/test_error_forwarder_config.py, backend/tests/unit/api/test_error_notification_rules_route.py -->
- [x] OTLP observability export: `GET/PUT /api/v1/settings/observability`
      reads/updates the OTel endpoint + export interval (and the LangSmith key),
      serves stale cache on DB outage (degraded response, never hangs), masks
      sensitive headers, and a test endpoint validates an OTLP endpoint
      reachability. `GET /api/v1/settings/observability/preview` returns a
      sample span plus the effective config (headers masked) for the current
      settings, falling back to the last cache or defaults on a DB timeout /
      outage rather than failing (`metrics.feature`,
      `unit/api/test_observability_routes.py`)
      <!-- behaviour: observability-08 | tests: backend/tests/bdd/features/observability/metrics.feature, backend/tests/unit/api/test_observability_routes.py -->
- [x] Browser monitoring config: `GET/PUT /api/v1/admin/monitor-config` manages
      backend selection (builtin default / Sentry / Datadog RUM / Grafana Faro)
      with per-backend credential validation (422 when an enabled backend's
      required key is missing - `dsn` for Sentry, `clientToken` for Datadog RUM,
      `url` for Grafana Faro - and for an unknown or empty backend list), is
      gated on `require_system_permission("system.config.manage")` (strict
      system admin, 403 otherwise) plus the `error_tracking` behaviour flag, and
      merges stored configuration over the builtin defaults
      (`monitor_config.feature`, `unit/api/test_admin_monitor_config.py`)
      <!-- behaviour: observability-14 | tests: backend/tests/bdd/features/observability/monitor_config.feature, backend/tests/unit/api/test_admin_monitor_config.py::test_admin_gets_default_config_when_unset, backend/tests/unit/api/test_admin_monitor_config.py::test_admin_gets_stored_config_merged_with_defaults, backend/tests/unit/api/test_admin_monitor_config.py::test_admin_updates_config, backend/tests/unit/api/test_admin_monitor_config.py::test_sentry_enabled_without_dsn_rejected_422, backend/tests/unit/api/test_admin_monitor_config.py::test_datadog_enabled_without_client_token_rejected_422, backend/tests/unit/api/test_admin_monitor_config.py::test_grafana_enabled_without_url_rejected_422, backend/tests/unit/api/test_admin_monitor_config.py::test_unknown_backend_rejected_422, backend/tests/unit/api/test_admin_monitor_config.py::test_empty_backends_rejected_422 -->
- [x] Frontend views behind the shipped routes render the settings, monitor
      configuration, forwarder configuration, and the admin error
      dashboard/detail surfaces (`SettingsObservabilityView.vue`,
      `SettingsMonitorConfigView.vue`, `SettingsErrorForwardersView.vue`,
      `AdminErrorsView.vue`, `AdminErrorDetailView.vue`)
      <!-- behaviour: observability-09 | tests: none -->
- [x] Active-run observability contract: run detail exposes `trigger_actor`,
      `heartbeat_at`, `capacity`, `work_item_refs` and `child_runs`, and the run
      event stream exposes `node_started` / `node_completed` / `node_failed`
      lifecycle events (`active_run_observability.feature`, `routes/runs.py` on
      `GET /api/v1/runs/{id}` / `GET /api/v1/runs/{id}/events`)
      <!-- behaviour: observability-10 | tests: backend/tests/bdd/features/observability/active_run_observability.feature -->
- [x] OTel *trace* span capture is BDD-exercised against the REAL
      `LangGraphOtelBridge` seams network-free and DB-free
      (`otel_traces.feature`): chain spans carry the org/pipeline
      `set_run_context` attribute stamps (truncated SHA-256 hashes, never the raw
      ids, matching the consent copy) and appear for each node execution,
      tool callbacks become child spans under their parent node span (real
      parent/child wiring), connector callbacks stamp no credential fields in
      span attributes, and a telemetry-disabled provider (no span processor)
      exports no spans at all
      <!-- behaviour: observability-11 | tests: backend/tests/bdd/features/observability/otel_traces.feature -->
- [x] HTTP errors carry route-specific RFC 9457 problem types (FAR-1545): the
      wire `type` becomes `urn:problem:modulo:<code>` for route error codes that
      name a genuinely distinct problem (`invalid_token`, `token_mismatch`,
      `already_configured`, `encryption_config_error`, `encryption_error`,
      `update_failed`) while the `code` extension member keeps the same value;
      the code→type map is deliberately sparse per RFC §4 (a plain resource 404
      and `database_error`/`conflict`/`internal_error`/`migration_required`
      stay status-derived - same type, so no minting), each type's `status`
      equals the HTTP status the raising route declares (§3.1.2) and carries a
      short per-type title (§3.1.3), and the frontend error formatter mirrors
      the per-type titles so a surfaced problem title matches the backend
      (`backend/src/farna/api/models/problem.py`,
      `backend/tests/unit/api/models/test_problem.py`,
      `frontend/src/lib/api/formatError.ts`)
      <!-- behaviour: observability-12 | tests: backend/tests/unit/api/models/test_problem.py -->
- [x] Pre-auth and unhandled no-organisation errors are retained as explicitly
      unattributed records (never a borrowed or sentinel organisation id):
      the unattributed aggregate is the record of truth with no `error_events`
      row. The aggregate stores normalised route (UUID and long hex segments,
      trailing numeric identifiers and slug-shaped final segments collapse to
      `{id}`), method, status, error class, level, source, environment, version,
      a message sample capped at 2048 bytes, a stack sample capped at 8192 bytes
      and a context sample capped at 4096 bytes, alongside the dedupe key,
      cumulative occurrence count, monotonic first/last seen and a separate
      write-rate window start. The hard 1000-row cap evicts the oldest
      aggregates; identical failures are suppressed for 5 seconds and distinct
      key admissions are capped at 120 per 60 seconds per process, with writes
      locked per dedupe key. Rows written with an organisation set
      `attribution='organisation'`; existing rows with a NULL marker remain
      legal because the migration does not backfill. Both attribution CHECK
      constraints are validated in the migration. A pre-auth 500 or unhandled
      exception persists through the system session and is never mixed into
      tenant error lists; `GET /api/v1/errors/instance` and
      `GET /api/v1/errors/instance/{error_id}` accept `scope=organisation`
      (default, existing sentinel view) or `scope=unattributed` for a system
      admin only (`errors.resolve_instance`). Unattributed reads support exact
      numeric HTTP `status`, exact `level`, `source`, `environment` and
      case-insensitive message `search`. The `farna_unattributed_error_events_total`
      counter distinguishes persisted, discarded, suppressed and rate-limited
      outcomes. The dedicated admin UI list is not yet
      built; operators read the system-admin API surface
      (`db/migrations/versions/0419_unattributed_preauth_errors.py`,
      `db/models/error_event.py`, `db/crud/error_tracking.py`,
      `core/logging_config.py`, `api/middleware/catch_all.py`,
      `api/routes/errors.py`, `unit/error_tracking/test_unattributed_errors.py`)
      <!-- behaviour: observability-15 | tests: backend/tests/unit/api/test_org_context_wiring.py::test_unauthenticated_request_inherits_nothing_and_is_retained_as_unattributed, backend/tests/unit/api/routes/test_health_error_org_context.py::test_divergence_guard_failure_is_retained_as_unattributed, backend/tests/integration/crud/test_error_tracking.py::test_unattributed_record_is_hidden_from_tenant_rls_and_readable_by_system -->

## Known Gaps

- **Unattributed pre-auth errors have no dedicated viewer page yet** - the
  records are persisted and readable through the system-admin API
  (`/api/v1/errors/instance?scope=unattributed` and
  `/api/v1/errors/instance/{error_id}?scope=unattributed`), but
  `AdminErrorsView.vue` does not yet render an unattributed scope/table or
  detail view; the viewer UI work is a follow-up.
- **The unattributed pre-auth migration is `0420_unattributed_preauth_errors.py`**
  in the combined tree - it was renumbered from `0419` because tool event ingest
  owns `0419`; the `0419` filename in the `observability-15` behaviour prose is
  the recorded baseline text and the current migration filename is
  `0420_unattributed_preauth_errors.py`.
- **Forwarder end-to-end delivery is not BDD-exercised per provider** - the
  forwarder config contract is locked; actual outbound delivery to each vendor
  is unit-tested at the dispatcher boundary.
- **No E2E browser-monitoring smoke test** - browser-monitor config is
  unit/BDD-verified at the API layer only.

## QA History
- 2026-12-04: **Improve Architecture product-map walk** - bound
  `observability-03` to the viewer/admin permission tests in
  `test_error_dashboard.py` and the admin write-control spec in
  `AdminErrorDetailView.spec.ts`. No product behaviour changed; the shrink-only
  baseline and generated unbound report were regenerated.
- 2026-10-27: **improve-codebase walk** - closed two untracked shipped
  sub-surfaces and one drifted ingestion claim, each re-verified against the
  code. The ingestion bullet said the public API uses a per-org session-key +
  HMAC, but `/api/v1/errors/ingest/public` explicitly requires NO HMAC and is
  limited per IP (1 request/60s, 100 events/day, 10KB body, frontend/non-critical
  only, sentinel-org partition) - the HMAC contract belongs to the authenticated
  `/api/v1/errors/ingest`; both paths are now documented distinctly. Added the
  scheduler-starvation surface (`GET /api/v1/errors/scheduler-starvation`,
  FAR-604), which ships with its own unit suite and dashboard banner but was
  absent from both this tracker and the manifest registry. Added the OTLP export
  preview endpoint to the observability bullet. Also corrected "deferred
  entirely" for the forwarders / browser-monitoring pages: their routes, views
  and API surfaces ship, hidden only by `visibility: unreleased`. Mirrored
  the starvation and preview behaviors into the manifest `feat-observability`
  registry. Product-map architecture suite re-run green.
- 2026-10-08: **Improve Architecture product-map walk** – closed the untracked
  FAR-1545 sub-surface (route-specific RFC 9457 problem types, merged in PR
  #1375): the specific `urn:problem:modulo:<code>` problem types shipped while
  neither the manifest `feat-observability` registry nor this tracker mentioned
  the error-envelope contract. Added the checked behavior line plus the
  `api/models/problem.py` / `formatError.ts` / `test_problem.py` citations, and
  recorded the deliberate no-mint guards (status-derived generics) so the sparse
  code→type map is auditable.
- 2026-10-07: **FAR-1556 follow-up to FAR-1547 (PR #1353)** - registered the
  instance-errors surface the feature PR's allowlist excluded: the three
  system-admin sentinel-partition read routes (`GET /api/v1/errors/instance`,
  `/instance/{error_id}`, `/instance/{error_id}/events` in
  `backend/src/farna/api/routes/errors.py`, already cited above), the
  `backend/tests/unit/error_tracking/test_error_instance_scope.py` suite and the
  two frontend scope-toggle spec files, plus a ticked behavior bullet for the
  two-partition boundary. Behavior and `status: covered` re-verified against
  `routes/errors.py`, the test suite and the manifest `feat-observability`
  registry (which already carries the matching FAR-1547 behavior line and the
  `admin-errors-scope*` / `admin-error-detail-instance-readonly` testids) - no
  drift found, so the manifest needed no change.

- 2026-09-22: **product-map walk** - closed the "No BDD for OTel *trace* span
  capture" gap. Re-anchored `otel_traces.feature` so its four scenarios drive
  the REAL `LangGraphOtelBridge` seams network-free and DB-free (the
  InMemorySpanExporter pattern of `tests/unit/otel_bridge/test_handler.py`):
  run-root trace seeding via `start_run_root`, chain callbacks per node
  execution with the org/pipeline `set_run_context` stamps, a tool callback
  parented under its agent node span (child `parent.span_id` == parent
  `context.span_id`), connector chain callbacks whose attributes carry no
  credential fields, and a telemetry-disabled provider registered with NO span
  processor so nothing reaches the exporter. The previous steps fabricated span
  dicts in `ctx` and never touched the bridge.

- 2026-09-21: **product-map walk** - closed the "`active_run_observability.feature`
  is deselected from CI" gap. Un-gated the two scenarios and re-anchored them so
  they drive the REAL `GET /api/v1/runs/{id}` and `GET /api/v1/runs/{id}/events`
  routes with only the `_do_*` DB-fetch seams patched (the route handler, the
  `require_permission_any_credential` authz dependency, and `RunResponse` /
  `RunEventsResponse` serialization run for real). The event-stream scenario
  additionally drives the REAL per-run `RunEventBroker` in the shared registry,
  so `replay_since` and the node-lifecycle filter are asserted end to end.
  Removed the two scenarios from
  `PINNED_AWAITING_IMPLEMENTATION`; the feature is now executing BDD coverage.

- 2026-09-12: **product-map review pass** - registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/admin/errors`, `/admin/errors/:id`, `/settings/error-forwarders`,
  `/settings/monitoring`, `/settings/observability`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded. Also fixed the browser-monitoring page
  (`/settings/monitoring`): `SettingsMonitorConfigView.vue` opened `<FeatureGate>`
  without importing it, so the entitlement gate could not resolve and the whole
  page surface silently degraded to an unresolved custom element.

- 2026-09-12: **product-map review pass** - registered the shared
  surface the `/admin/errors/:id`, `/settings/error-forwarders` and
  `/settings/monitoring` whole-page views render (`components/shared/JsonViewer.vue`
  and `components/shared/ErrorAlert.vue` static testids `json-viewer*` /
  `error-alert-dismiss`) in the manifest `elements:` inventory for
  `/admin/errors/:id` and `/settings/error-forwarders`, and wired the three routes
  into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`) mapped to
  `AdminErrorDetailView.vue`, `SettingsErrorForwardersView.vue` and
  `SettingsMonitorConfigView.vue`, so the error-detail / forwarders / browser-monitor
  surfaces stay visible to Assistant's docs indexer and `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** - registered the shared
  search-bar surface (`components/shared/FilterBar.vue` static testids
  `filter-bar-search` / `filter-bar-search-wrapper`) in the `/admin/errors` manifest
  `elements:` inventory and wired the component into the reverse testid-coverage
  guard, so the error-list search control the page ships stays visible to Assistant's
  docs indexer and `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** - extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/settings/observability`: the whole-page view(s) `SettingsObservabilityView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-08-27: **product-map review pass** - added this entry to
  close the coverage gap for the registered `feat-observability` feature (no
  behavior-tracker existed). Behaviors verified against `core/error_tracking/`,
  the `/api/v1/errors*` + `/api/v1/settings/observability` +
  `/api/v1/admin/monitor-config` routes, the error-observability BDD features,
  and the observability-forwarder-monitor unit suites. Status: covered.
- 2026-08-30: **duplicate-entry reconciliation** - a parallel product-map walk
  had added a second `feat-observability` tracker at `monitor/observability.md`,
  breaking the one-entry-per-feature invariant. This entry is retained; the
  duplicate's unique citations (`otel_bridge/`, the seven `error_tracking` unit
  suites, and the `otel_traces` / `errors/failed_state` / `errors/recovery` BDD
  features) were folded in here. Status: covered.

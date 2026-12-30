---
id: feat-costs
prd: 8.10, 9.3
adr: []
code:
  - backend/src/farna/api/routes/costs.py
  - backend/src/farna/api/routes/cost_components.py
  - backend/src/farna/core/cost_controller
  - backend/src/farna/core/cost_settings.py
  - backend/src/farna/core/spend_ceiling.py
  - backend/src/farna/db/crud/scheduled_report.py
  - backend/src/farna/db/crud/spend_anomaly.py
  - backend/src/farna/db/models/spend_anomaly.py
  - backend/src/farna/db/migrations/versions/0350_baseline_schema.py
unit-tests:
  - backend/tests/unit/api/test_costs.py
  - backend/tests/unit/api/test_cost_controls_bdd.py
  - backend/tests/unit/api/test_admin_spend_limits_gating.py
  - backend/tests/unit/api/test_costs_routes_coverage.py
  - backend/tests/unit/core/test_cost_settings.py
  - backend/tests/unit/core/test_spend_ceiling.py
  - backend/tests/unit/core/cost_controller/test_cost_components_crud.py
  - backend/tests/unit/core/cost_controller/test_cost_finalize.py
  - backend/tests/unit/core/cost_controller/test_cost_finalize_ceiling.py
  - backend/tests/unit/core/cost_controller/test_circuit_breaker.py
  - backend/tests/unit/db/crud/test_spend_anomaly.py
bdd:
  - backend/tests/bdd/features/costs/cost_controls.feature
depends-on:
  - feat-pipelines
status: covered
---

# Cost Tracking, Spend Limits & Cost Controls

Admin cost management: per-entity cost reporting over a period, org and per-team
daily spend limits, FAR-391 hard spend ceilings (`max_run_cost` / `spend_ceiling`,
stored as integer cents and enforced at the run gate), alert thresholds, a
per-pipeline cost circuit breaker (§8.10), cost-component attribution, CSV export,
scheduled cost reports, rolling spend-anomaly detection, and terminal-only spend
recording / refusal windows (spec §9.3 / §4.6) on the `core/cost_controller/*`
side. Surfaces: `/admin/costs`, `/admin/costs/limits`, `/admin/costs/controls`,
`/admin/costs/components`.

## Behaviors

- [x] `GET /api/v1/admin/costs?group_by=team|org&period=day|week|month|year` returns
      per-entity cost-report rows (`total_spend_usd`, `total_runs`, component
      breakdown, refused/clamped annotations) plus Decimal-string reporting buckets
      (`org_total`, `legacy_total`, `org_unassigned_components`) and `has_more`
      (`test_costs.py::TestGetCostsReport`, `cost_controller/breakdown/*`)
      <!-- behaviour: costs-01 | tests: backend/tests/unit/api/test_costs.py -->
- [x] The `/admin/costs` "Per-Team Cost Breakdown" card is supported and reads the
      `group_by=team&period=month` report: it renders the team-attributed ledger
      rows, refused/clamped annotations and a client-computed average per run, and
      discloses the response's `org_unassigned_components` (component spend from
      runs with no team) – with an explicit unavailable state when that bucket is
      absent or corrupt – so the bucket is not silently omitted from the card
      (`AdminCostBreakdownView.vue`,
      `frontend/src/__tests__/AdminCostBreakdownView.spec.ts`)
      <!-- behaviour: costs-02 | tests: frontend/src/__tests__/AdminCostBreakdownView.spec.ts::requests the team grouping and discloses spend with no team attribution, frontend/src/__tests__/AdminCostBreakdownView.spec.ts::renders refused/clamped annotations and falls back to 0 for a zero-run team -->
- [x] The four Costs pages are navigable from each other by CLICKING the page tabs
      (Overview / Spend Limits / Cost Components / Cost Controls) rendered by
      `PageHeader` from `useCostPageTabs`: each tab is a router-link to its own
      route, the destination renders its own `<h1>` and marks the clicked tab
      `aria-selected`, and a click whose route chunk the running bundle can no
      longer fetch (a tab left open across a deploy) retries once then performs a
      full document load to the destination instead of silently doing nothing,
      bounded to one reload per tab: if the freshly loaded bundle is missing the
      same chunk the user is told and returned to the dashboard rather than
      reloading in a loop (`frontend/tests/e2e/costs-tabs.spec.ts`,
      `frontend/src/__tests__/routerChunkRecovery.spec.ts`,
      `frontend/src/router/index.ts`)
      <!-- behaviour: costs-03 | tests: frontend/tests/e2e/costs-tabs.spec.ts::every Costs tab click renders its own page, frontend/src/__tests__/routerChunkRecovery.spec.ts::does not reload forever when the destination chunk is still missing after the reload, frontend/src/__tests__/routerChunkRecovery.spec.ts::navigates the document through window.location.assign by default -->
- [x] `GET/PUT /limits/org` and `PUT /limits/teams/{id}` read and set daily spend
      limits (null clears, negative rejected 422, cross-org team 404s untouched)
      <!-- behaviour: costs-04 | tests: backend/tests/unit/api/test_costs.py::test_returns_limits, backend/tests/unit/api/test_costs.py::test_sets_limit, backend/tests/unit/api/test_costs.py::test_clears_limit, backend/tests/unit/api/test_costs.py::test_sets_team_limit, backend/tests/unit/api/test_costs.py::test_cross_org_team_returns_404_and_is_not_mutated -->
- [x] `GET/PUT /controls` read/update the full cost-controls payload: budget,
      `max_run_cost` + `spend_ceiling` (explicit null clears a ceiling, 0 is a
      kill-switch that blocks all runs), cumulative spend, alert thresholds (written
      via a 1..100 validator, read through a corrupted-value-defensive fallback),
      circuit-breaker toggle, currency (USD/EUR/GBP), billing period
      (monthly/quarterly/annual)
      <!-- behaviour: costs-05 | tests: backend/tests/unit/api/test_costs.py::test_controls_defaults_when_unset, backend/tests/unit/api/test_costs.py::test_update_persists_currency_and_settings, backend/tests/unit/api/test_costs.py::test_update_rejects_unknown_currency, backend/tests/unit/api/test_costs.py::test_update_rejects_unknown_billing_period -->
- [x] `GET/PUT /ceiling` expose the dedicated FAR-391 hard-ceiling surface with
      `remaining_budget_usd = max(spend_ceiling - cumulative, 0)`
      <!-- behaviour: costs-06 | tests: backend/tests/unit/api/test_costs.py::test_get_returns_ceilings_and_remaining, backend/tests/unit/api/test_costs.py::test_put_persists_cents, backend/tests/unit/api/test_costs.py::test_put_clears_ceiling_with_explicit_null, backend/tests/unit/api/test_costs.py::test_put_zero_org_ceiling_is_a_kill_switch, backend/tests/unit/api/test_costs.py::test_put_zero_per_run_ceiling_is_a_kill_switch, backend/tests/unit/api/test_costs.py::test_get_zero_ceiling_reports_exhausted_not_unlimited -->
- [x] Terminal-only spend recording: `check_and_record_spend` (spec §9.3) records on
      terminal statuses and enforces refusal windows (spec §4.6) returning
      `daily_limit_exceeded: organisation` / `daily_limit_exceeded: team` reasons
      without incrementing the org run count (`cost_controller/__init__.py`,
      `cost_controls.feature`)
      <!-- behaviour: costs-07 | tests: backend/tests/bdd/features/costs/cost_controls.feature -->
- [x] Per-agent token budget: a run crossing its agent token budget transitions to the
      `budget_exceeded` terminal state with "This run exceeded its token budget."
      (`cost_controller/finalize.py`, `cost_controls.feature`)
      <!-- behaviour: costs-08 | tests: backend/tests/bdd/features/costs/cost_controls.feature -->
- [x] Declared (self-reported) agent cost is DISPLAYED but never billed (FAR-1780):
      a `self_reported` component carrying a report is rendered in the breakdown with
      `provenance: reported` + `billable: false`, and `build_cost_breakdown`'s total
      sums BILLABLE components only - so a run whose only cost content is the agent's
      declared report totals `0.000000`, the spend gate (`check_and_record_spend`)
      consumes the caller-computed billable total and a declared-only run approves even
      at a saturated limit, the far circuit breaker reads the same billable-only total,
      and the verification probe (`_evaluate_run`) compares `total_cost_usd` to the
      billable sum only (skipping `billable: false` entries, so a declared-only run is
      never a false mismatch). Per-datum provenance stamps (sandbox envelopes: which
      envelope datum carries the producer's own report) propagate onto the union's
      folded keys (`provenance` map on the run-output node entry; token datums via the
      shared reported-token chain, refusals never stamped) and persist through the
      sparse-entry write-back (`build_cost_breakdown`, `finalize.py`,
      `node_runner.py`, `probe.py`; `test_sandbox_envelope_provenance.py`,
      `test_cost_finalize.py`, `test_cost_probe.py`, `test_cost_controller.py`)
      <!-- behaviour: costs-09 | tests: backend/tests/unit/core/test_sandbox_envelope_provenance.py, backend/tests/unit/core/cost_controller/test_cost_finalize.py, backend/tests/unit/core/cost_controller/test_cost_probe.py, backend/tests/unit/core/cost_controller/test_cost_controller.py -->
- [x] Pipeline cost circuit breaker (§8.10): a pipeline crossing its monthly spend
      threshold trips the breaker and permanently pauses triggers until an admin
      re-enables it via `POST /circuit-breaker/{pipeline_id}/reset`. Since FAR-1530 the
      trip also FOLDS INTO the unified per-pipeline Paused execution state - it sets
      `run_enabled=false, run_disabled_reason='circuit_breaker', run_disabled_at` only
      when the pipeline is not already disabled (a first-cause operator pause keeps
      its `'operator'` reason), while `circuit_breaker_tripped(_at)` stays the
      breaker's witness. The reset clears the unified state ONLY when its reason is
      `'circuit_breaker'` (an operator pause survives a reset) and re-activates the
      pipeline's non-deleted triggers; an operator
      `POST /api/v1/pipelines/{id}/resume` is REFUSED 409 while the witness holds, so
      a resume can never revive a tripped pipeline
      (`backend/tests/unit/core/cost_controller/test_circuit_breaker.py`,
      `backend/tests/unit/api/test_pipelines_routes_coverage.py`)
      <!-- behaviour: costs-10 | tests: backend/tests/unit/core/cost_controller/test_circuit_breaker.py, backend/tests/unit/api/test_pipelines_routes_coverage.py -->
- [x] The breaker threshold is user-configurable and Community-tier (FAR-1182):
      `circuit_breaker_threshold` (USD, `null` = disabled, `> 0` when set) is
      settable on pipeline create / `PATCH /api/v1/pipelines/{id}` and read back on
      `GET` (with `circuit_breaker_tripped` / `circuit_breaker_tripped_at`), via the
      MCP `create_pipeline` + `set_pipeline_circuit_breaker` tools, in `farna-control
      apply` (managed only when declared), and in the pipeline editor toolbar
      ("Monthly spend circuit breaker (USD)" + a tripped badge with an admin-only
      Reset). Neither setting nor resetting it has a plan gate; the reset stays
      behind the org-admin `cost.manage` permission. Threshold changes follow the
      FAR-1184 rule: lowering the threshold or setting one where none existed
      needs only `pipeline.update`, while raising it or clearing an existing one
      requires `cost.manage` - a refused change returns 403 (REST; the MCP tools
      return a `permission_denied` result instead) and writes a
      `pipeline.circuit_breaker_threshold_change_denied` audit event. Every
      accepted change is audited as `pipeline.circuit_breaker_threshold_changed`
      (previous / new / actor) and every reset as `pipeline.circuit_breaker_reset`.
      Enforcement reads the live pipeline row (not the run snapshot), so a change
      applies to the next run.
      The org-level "Auto-stop on budget exceeded" (`circuit_breaker_enabled`)
      cost-control toggle is a separate, org-scope control (FAR-1183): when it is
      on and a run crosses the org DAILY spend limit (org-scope refusal) or the
      org spend ceiling, the org-wide trigger pause engages automatically on that
      run - in-flight runs finish, a per-run-ceiling or team-scope-only refusal
      never pauses, an `org.triggers_auto_paused` audit event (reason
      `daily_spend_limit` | `spend_ceiling`, the spend + limit cents, run id) is
      written plus an `org_triggers_auto_paused` admin notification, the pause is
      idempotent (never auto-un-pauses; resuming stays the manual, audited admin
      toggle), and the whole step is fail-open. Toggle-off behavior is unchanged
      (test_org_auto_pause.py, test_cost_finalize_auto_pause.py).
      <!-- behaviour: costs-11 | tests: backend/tests/unit/core/cost_controller/test_org_auto_pause.py, backend/tests/unit/core/cost_controller/test_cost_finalize_auto_pause.py -->
- [x] `GET /export?period=this_month|last_month|7d|30d|90d&group_by=team|pipeline|model`
      streams a CSV attachment with a `costs-export-{period}.csv` disposition;
      `team` reuses the daily-ledger grouping (historical shape), `pipeline`
      aggregates `Σ runs.total_cost_usd` per pipeline over the window
      (`cost_controller/_cost_export_by_pipeline`), and `model` aggregates the
      runs' `cost_breakdown` per `self_reported` cost component (the model/LLM
      spend sources; `cost_controller/_cost_export_by_model`). The pre-2026-09
      explicit-422 refusal for `pipeline`/`model` is retired - the enum values
      now stream real rows.
      <!-- behaviour: costs-12 | tests: backend/tests/unit/api/test_costs.py::test_export_csv, backend/tests/unit/api/test_costs.py::test_export_pipeline_grouping_streams_csv, backend/tests/unit/api/test_costs.py::test_export_model_grouping_streams_csv, backend/tests/unit/api/test_costs.py::test_export_invalid_period_returns_422 -->
- [x] Scheduled cost reports: `POST/GET/DELETE /reports` manage org-owned
      daily/weekly/monthly, team/org, csv/json, one-time/recurring reports with
      `recipients` (email) required (min 1)
      <!-- behaviour: costs-13 | tests: backend/tests/unit/api/test_costs.py::test_creates_report, backend/tests/unit/api/test_costs.py::test_create_report_missing_recipients_returns_422, backend/tests/unit/api/test_costs.py::test_list_reports, backend/tests/unit/api/test_costs.py::test_deletes_report, backend/tests/unit/api/test_costs.py::test_delete_report_not_found -->
- [x] Rolling spend-anomaly detection: days whose org spend exceeds 2x the trailing
      7-day average are detected from `OrgDailyRunCount`, each fresh detection is
      persisted on first sight (`record_or_get_anomaly`, unique per detected
      org-day via `uq_spend_anomalies_org_date`) so it carries a real id and is
      dismissible via `POST /anomalies/dismiss/{id}`, repeat detections inherit
      the saved dismissal state, and previously stored still-flagged rows are
      merged into the response (`test_costs_routes_coverage.py`,
      `test_spend_anomaly.py`)
      <!-- behaviour: costs-14 | tests: backend/tests/unit/api/test_costs_routes_coverage.py, backend/tests/unit/db/crud/test_spend_anomaly.py -->
- [x] Cost-component admin CRUD (attribution of spend to named components) in
      `api/routes/cost_components.py` + `cost_controller/test_cost_components_crud.py`
      <!-- behaviour: costs-15 | tests: backend/tests/unit/core/cost_controller/test_cost_components_crud.py -->
- [x] The verification canary (`cost_controller/probe.py`, spec §4.7) and system
      config are unit-covered alongside the gate itself
      <!-- behaviour: costs-16 | tests: backend/tests/unit/core/cost_controller/test_cost_probe.py::test_evaluate_run_ok_when_total_matches_sum, backend/tests/unit/core/cost_controller/test_cost_probe.py::test_evaluate_run_mismatch_when_total_differs, backend/tests/unit/core/cost_controller/test_cost_probe.py::test_evaluate_run_excludes_non_billable_components -->
## Known Gaps

- **`model` export granularity is per cost-component, not per model-backend
  identifier** - the runs table records spend via `cost_breakdown` components
  (the org's named spend contributors), so `group_by=model` aggregates per
  `self_reported` component (the model/LLM spend sources). A truly per-model
  split requires the producer to record a stable model identifier per run,
  which is not yet shipped; orgs that configure per-model `self_reported`
  components get that granularity today. `pipeline` granularity is fully
  implemented from `runs` (per-pipeline sums of `total_cost_usd`).

## QA History
- 2026-10-26: **FAR-2175 Costs metric-heading typography review** – verified the
  `/admin/costs` summary headings (`Total Spend (This Month)`, `Avg Cost per Run`,
  `Cost per Successful Run`, `Total Runs`) are not a typography regression. Each
  label uses the same shared metric-label contract as the Dashboard's `StatCard`
  label (`text-sm font-medium text-muted-foreground`), deliberately smaller and
  muted beneath the page and card titles, so the difference is intentional
  hierarchy. The page-level monospace font family this review noted came from the
  per-view agent theme, retired in FAR-2756 - `/admin/costs` now inherits the app's
  standard theme. No visual change was made by that review; a focused regression
  test pins the metric-label classes to the `StatCard` contract
  (`frontend/src/__tests__/AdminCostBreakdownView.spec.ts`).
- 2026-10-26: **FAR-2170 costs-page investigation** – confirmed team-level cost
  attribution remains supported (`get_cost_report(group_by="team")` over the
  `OrgDailyRunCount` team rows, plus `group_by=team|org` on
  `GET /api/v1/admin/costs`). The Costs page card was kept and its data contract
  corrected: the team table now discloses the `org_unassigned_components` spend
  it does not contain (runs with no team write only the org ledger row), with an
  explicit unavailable state when that bucket is missing, and the copy says the
  rows are team-attributed runs. Frontend regression coverage added.
- 2026-10-07: **Improve Architecture product-map walk** – tracked the FAR-1530
  unified per-pipeline Paused execution state fold into the cost circuit breaker
  (`feat-costs`): a trip now sets the unified `run_enabled` state when the
  pipeline is not already disabled (first-cause reason preserved), the admin
  reset clears it only for a `'circuit_breaker'` cause, and an operator resume
  409s while the witness holds. Manifest `feat-costs` registry + this tracker
  updated, citing `core/cost_controller/__init__.py` and
  `test_circuit_breaker.py`.
- 2026-09-20: **product-map review pass** - closed the "No BDD for
  the ceiling / scheduled-report / anomaly / cost-component surfaces" gap.
  `cost_controls.feature` gained executing scenarios for the FAR-391 `/ceiling`
  surface (GET remaining-budget arithmetic, PUT set/clear semantics with explicit
  null preserving the other ceiling, negative 422, cents-stored write), the
  run-finalize ceiling gate (`_ledger_block`: org ceiling -> `cost_ceiling_exceeded`
  with `org_spend_ceiling_exceeded`, per-run ceiling -> `run_cost_ceiling_exceeded`,
  within-ceiling cumulative increment), scheduled-report CRUD (create 201 / missing
  recipients 422 / list / delete 204 / missing 404), spend-anomaly detection
  (fresh spike persisted with a real dismissible id, dismiss 204, missing 404) and
  cost-component CRUD (create 201 / duplicate 409 / self_reported-with-formula 422 /
  list / delete 204). Steps drive the real routes/controllers with mocked DB reads
  (`test_cost_controls.py`).
- 2026-09-12: **product-map review pass** - registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/admin/costs`, `/admin/costs/components`, `/admin/costs/controls`,
  `/admin/costs/limits`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass** - extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/admin/costs, /admin/costs/components, /admin/costs/controls`: the whole-page view(s) `AdminCostBreakdownView.vue, CostComponentsView.vue, AdminCostControlsView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-08-28: **product-map review pass** - added this behavior-tracker
  for the registered manifest feature `feat-costs`, which previously had no
  `docs/product-map/` entry. Behaviors verified against `api/routes/costs.py`,
  `api/routes/cost_components.py`, `core/cost_controller/*` and the costs unit/BDD
  suites. Status: covered.
- 2026-09-08: **product-map review pass** - closed the anomaly
  persistence gap: freshly detected anomalies are now written on first sight
  (`record_or_get_anomaly`) and uniqueness per detected org-day is enforced
  (`uq_spend_anomalies_org_date`, migration 0201_spend_anomaly_unique_org_date), so every returned anomaly has a
  stable id that `POST /anomalies/dismiss/{id}` can target and dismissal state
  survives repeat detection. Endpoint + CRUD unit suites updated.
- 2026-09-09: **product-map review pass** - closed the export
  façade gap: `GET /export` no longer silently maps `model` -> team nor crashes
  (`500`) on `pipeline`; unimplemented granularities now fail with an explicit
  422 naming `team` as the supported export grouping. `api/routes/costs.py` +
  `test_costs.py` / `test_costs_routes_coverage.py` updated.
- 2026-09-10: **product-map review pass** - closed the export
  granularity gap: `GET /export` now implements `pipeline` (per-pipeline
  `Σ runs.total_cost_usd` aggregation over the window) and `model` (per
  `self_reported` cost-component aggregation over the runs' `cost_breakdown`)
  on top of the existing `team` ledger export; the retired 422 for those enum
  values streams real CSV rows instead. `cost_controller.get_cost_export_rows`
  (+ `_cost_export_by_pipeline` / `_cost_export_by_model`) is unit-covered
  (`test_cost_controller.py::TestGetCostExportRows`); `test_costs.py` and
  `test_costs_routes_coverage.py` updated for the new granularities and the
  error matrix now patches `get_cost_export_rows`. The residual narrowing gap
  ("model granularity is per cost-component, not per model-backend identifier")
  is tracked in Known Gaps above.
- 2026-12-28: **FAR-3613 budget reservation at admission** - org and team daily
  spend limits now also reserve an estimated amount atomically when a run is
  admitted, refuse with `budget.reservation_exceeded` (REST 409 problem carries
  `code` plus a human-readable `detail` string embedding the scope and amounts
  for authenticated callers; unauthenticated webhook delivery refusals strip
  the amounts and keep only the scope; MCP carries the full structured detail
  dict; trigger paths record a `spend_limit_reached` TriggerEvent skip), release
  or settle the reservation at
  terminal state, and sweep terminal/missing-run reservations in the dispatcher
  reconcile pass. Admission uses the invariant
  `spent + reserved + estimate <= limit + tolerance` per org/team scope. The
  estimate defaults to `1.000000` USD via
  `FARNA_CONTROL_RUN_BUDGET_RESERVATION_USD` and tolerance defaults to `0.000000`
  via `FARNA_CONTROL_RUN_BUDGET_OVERSHOOT_TOLERANCE_USD` (both read per call; an
  absent or blank value falls back silently to the default, while malformed,
  non-finite or negative values log a warning and fall back to the default).
  Actual run spend can still exceed the reserved estimate and is settled to the
  real amount; the tolerance is zero by default so no overshoot is admitted
  without explicit configuration.
- 2026-12-30: **FAR-3700 prune terminal budget reservations and run-purge cleanup** -
  the dispatcher reconcile sweep now prunes terminal (`settled`/`released`)
  `run_budget_reservations` rows once `COALESCE(settled_at, created_at)` is older
  than the 90-day retention window (`RUN_BUDGET_RESERVATION_RETENTION_DAYS`,
  aligned with the run-retention and trigger-event cleanup windows), in bounded
  locks-skipping batches, never touching `active` rows; migration
  `0413_run_budget_reservations_terminal_prune_index` adds the matching partial
  expression index. Run-retention purges (`purge_runs`,
  `batch_delete_old_terminal_runs`) release any still-active reservation for the
  purged run ids and delete those runs' reservation rows before deleting the
  runs. `run_id` deliberately stays a plain key with no foreign key to `runs`:
  an admission reservation is flushed before its run row is inserted, and a
  reservation whose run is missing is a releasable orphan, whereas an
  `ON DELETE CASCADE` would drop an active row without decrementing the daily
  reserved counter.

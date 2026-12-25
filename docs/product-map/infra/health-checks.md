---
id: feat-infra-health
prd: N/A
adr: [ADR 021 (worker-resilience)]
delivery-tasks: []
code:
  - backend/src/farna/api/routes/health.py
  - backend/src/farna/core/health.py
  - backend/src/farna/core/health_alerts.py
  - backend/src/farna/core/alert_context.py
  - backend/src/farna/core/watchdog/worker_liveness.py
  - backend/src/farna/core/saq_worker.py
  - deploy/watchdog/config.yaml
  - fly.toml
unit-tests:
  - backend/tests/unit/api/test_health.py
  - backend/tests/unit/api/routes/test_health.py
  - backend/tests/unit/core/test_health_alerts.py
  - backend/tests/unit/core/test_health_branches.py
  - backend/tests/unit/core/test_alert_context.py
  - backend/tests/unit/core/watchdog/test_worker_liveness.py
  - backend/tests/unit/test_watchdog_config.py
  - backend/tests/docker/test_watchdog_container.py
bdd:
  - backend/tests/bdd/features/infra/health.feature
  - backend/tests/bdd/features/infra/test_health_steps.py
depends-on: []
status: covered
---

# Health Checks

Liveness and readiness endpoints for deployment health monitoring, plus production
alerting – now entirely the PRODUCT's own in-app alerting, the external
`.github/workflows/uptime-monitor.yml` GitHub probe (FAR-400 / FAR-1156) having been
removed in its favor: the `health_readiness_alert` system-cron email (FAR-1446), the
in-process worker-liveness watchdog (ADR 021 worker-resilience, email + generic
webhook / Teams) and the compose deployment's out-of-process Gatus sentinel (PR #1260).
The advisory / dead-sweep class that removed workflow used to scan now alerts
in-app too (FAR-1571): the readiness-degradation cron treats a sustained failure of
the real-failure advisory sweeps as alert-worthy even while the readiness aggregate
still reads `ok`. A TOTAL app outage cannot be alerted from in-app at all, and
`deploy.yml`'s `--auto-rollback` runs only around a deploy - see Known Gaps. Every
operator alert – the readiness cron and the watchdog, across
email, generic webhook and Teams – identifies the deployment environment and carries the
operator's `ALERT_CONTEXT` free text through one shared renderer (`core/alert_context.py`,
FAR-1495 / FAR-1499). Liveness (`/healthz`) is advisory – it never flips readiness.
Readiness (`/healthz/ready`) aggregates database, Redis, checkpointer schema, Alembic
migration status, database hygiene (dead-tuple bloat + wraparound age, when the probe
completes), worker/cron/scheduler liveness and returns 503 whenever any traffic-gating
check is unavailable. The system queue worker and the `fire_due_triggers` cron heartbeat
are background-plane: their absence reports `degraded` (HTTP 200) and never removes
Service endpoints (FAR-3507). The AI agent can also be redirected to this infra-health
surface via `feat-infra-health`.

## Behaviors

- [x] `GET /healthz` returns `{"status": "ok"}` and is advisory only (never flips readiness)
      <!-- behaviour: health-checks-01 | tests: backend/tests/bdd/features/infra/health.feature -->
- [x] `GET /healthz/ready` checks database connectivity (SELECT 1)
      <!-- behaviour: health-checks-02 | tests: backend/tests/unit/api/test_health.py::test_database_check_ok_reports_latency, backend/tests/unit/api/test_health.py::test_database_check_times_out -->
- [x] Redis connectivity check (degraded when not configured)
      <!-- behaviour: health-checks-03 | tests: backend/tests/unit/api/test_secret_hygiene.py::test_redis_check_preserves_degraded_semantics, backend/tests/integration/test_far1128_cap_infra_health.py::test_unreachable_redis_dependency_reports_degraded -->
- [x] Checkpointer schema check — always probes the database regardless of the
      process-local boot state, reporting database-vs-image migration version skew
      (direction and distance) or an inaccessible table as `degraded`, never
      `unavailable` (ADR 072); boot state only enriches the detail
      <!-- behaviour: health-checks-04 | tests: backend/tests/unit/api/test_health.py::test_checkpointer_check_times_out, backend/tests/unit/api/test_health.py::test_checkpointer_check_uses_engine_pool_not_fresh_connection, backend/tests/unit/api/test_health.py::test_checkpointer_skew_ahead_is_degraded_with_distance_and_logged, backend/tests/unit/api/test_health.py::test_checkpointer_skew_behind_is_degraded_with_distance, backend/tests/unit/api/test_health.py::test_checkpointer_missing_recorded_version_is_degraded, backend/tests/unit/api/test_health.py::test_checkpointer_boot_failure_still_probes_and_enriches_detail, backend/tests/unit/api/test_health.py::test_checkpointer_boot_not_run_still_probes_db, backend/tests/unit/api/test_health.py::test_fresh_process_default_boot_state_readiness_is_not_degraded -->
- [x] Alembic migration status check (degraded when migrations are pending)
      <!-- behaviour: health-checks-05 | tests: backend/tests/unit/api/test_health.py::test_migrations_report_pending_and_divergence, backend/tests/unit/api/test_health.py::test_migrations_check_times_out -->
- [x] Database-hygiene sub-check (FAR-1445) – worst-table dead-tuple ratio
      (`n_dead_tup / (n_live_tup + n_dead_tup)` from `pg_stat_user_tables`, over a
      configurable dead-tuple floor, zero-size relations excluded from the pick) plus
      `age(datfrozenxid)` against the server's own `autovacuum_freeze_max_age`;
      degrades (never `unavailable`, so never 503s readiness alone) on bloat at/above
      the configured ratio or on freeze age past 50% of the ceiling; thresholds via
      `FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES` / `FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO`
      <!-- behaviour: health-checks-06 | tests: backend/tests/unit/api/test_health.py::test_dead_rows_exactly_at_floor_are_degraded, backend/tests/unit/api/test_health.py::test_ratio_exactly_at_threshold_is_degraded, backend/tests/unit/api/test_health.py::test_freeze_age_exactly_at_warning_tier_is_degraded, backend/tests/unit/api/test_health.py::test_probe_binds_the_configured_dead_tuple_floor, backend/tests/unit/api/test_health.py::test_healthy_database_grades_ok -->
- [x] A database-hygiene probe that does NOT complete within its budget (timeout, or the
      probe raising) reports `degraded` – "database-hygiene probe did not complete within
      Ns (likely an event-loop stall; see event_loop_lag) - hygiene not measured" – but is
      ADVISORY (FAR-1510): still listed in the body, never gating the aggregate and never
      firing the readiness alert, because no hygiene reading was taken. Only a completed
      reading graded over a threshold gates.
      <!-- behaviour: health-checks-07 | tests: backend/tests/unit/api/test_health.py::test_timeout_reports_degraded_never_unavailable, backend/tests/unit/api/test_health.py::test_timeout_keeps_overall_ok_while_the_sub_check_stays_visible, backend/tests/unit/api/test_health.py::test_evaluate_readiness_does_not_degrade_on_a_timeout_alone, backend/tests/unit/api/test_health.py::test_crashed_probe_alone_leaves_aggregate_ok_with_visible_sub_check -->
- [x] SAQ worker liveness check – a stopped runs-queue worker pool for 4+ consecutive confirmed-empty probe ticks 503s readiness (Plan F7); a missing or unreadable system queue reports `degraded` (advisory, HTTP 200) and never 503s (FAR-3507). An unreadable runs-queue store read is undeterminable: `degraded` and never advancing the confirmed-empty counter, escalating to `unavailable` only once the store outage has been sustained for 300s (FAR-3491); a confirmed-empty read inside the 240s Redis store-restart grace is `degraded` (worker heartbeats may not have re-registered yet), then confirmed-empty gates normally after the grace (FAR-3491)
      <!-- behaviour: health-checks-08 | tests: backend/tests/unit/api/test_health.py::test_stale_four_probes_unavailable_when_gated, backend/tests/unit/api/test_health.py::test_dead_queue_escalates_to_unavailable, backend/tests/unit/api/test_health.py::test_missing_system_queue_stays_degraded_never_unavailable, backend/tests/unit/api/test_health.py::test_system_queue_read_failure_is_advisory, backend/tests/unit/api/test_health.py::test_live_runs_queue_resets_counter_after_system_advisory, backend/tests/unit/api/test_health.py::test_undeterminable_degrades_then_escalates_only_after_sustained_outage, backend/tests/unit/api/test_health.py::test_a_successful_read_resets_the_undeterminable_store_outage_timer, backend/tests/unit/api/test_health.py::test_undeterminable_does_not_touch_the_confirmed_empty_counter, backend/tests/unit/api/test_health.py::test_confirmed_empty_inside_redis_restart_grace_degrades_without_gating, backend/tests/unit/api/test_health.py::test_confirmed_empty_outside_redis_restart_grace_still_escalates, backend/tests/unit/api/test_health.py::test_within_grace_true_only_below_the_threshold -->
- [x] System-cron liveness watchdog – fire_due_triggers missing past 2x its cadence reports `degraded` (advisory, HTTP 200) and never 503s (FAR-3507)
      <!-- behaviour: health-checks-09 | tests: backend/tests/unit/api/test_health.py::test_stale_heartbeat_degrades_never_unavailable, backend/tests/unit/api/test_health.py::test_no_heartbeat_anywhere_degrades_never_unavailable, backend/tests/unit/api/test_health.py::test_redis_read_error_degrades_never_unavailable -->
- [x] Stale-run recovery sweep outcome – ADVISORY, never gates readiness: a missing or
      >15min-stale sweep reports `degraded` to alert operators while the app stays
      healthy (`_check_stale_run_recovery`, health.py)
      <!-- behaviour: health-checks-10 | tests: backend/tests/unit/api/routes/test_health.py::test_never_run_degraded, backend/tests/unit/api/routes/test_health.py::test_stale_run_degraded -->
- [x] Dispatcher reconcile staleness – two tiers: `degraded` after 180s (3x the 60s
      system-cron cadence, so a single slow or missed tick alone never pages)
      is advisory (never flips readiness), `unavailable` past 5 minutes – the system
      worker's cron is silently dead and the fleet can no longer terminalize
      stalled/never-dispatched runs – 503s readiness. The never-run tier reports `ok`
      during the first 120s boot grace (first-boot warm-up, FAR-3482) and
      `unavailable` after it; a missing stats key inside the 240s Redis store-restart
      grace reports `degraded` (the volatile key may not have been rewritten yet,
      FAR-3491); the >300s stale tier is NEVER graced (a present key is
      a content reading, so it always gates)
      <!-- behaviour: health-checks-11 | tests: backend/tests/unit/api/routes/test_health.py::test_single_slow_tick_is_not_stale, backend/tests/unit/api/routes/test_health.py::test_just_past_unavailable_tier_is_unavailable, backend/tests/unit/api/routes/test_health.py::test_long_stale_unavailable, backend/tests/unit/api/routes/test_health.py::test_missing_stats_inside_boot_grace_ok, backend/tests/unit/api/routes/test_health.py::test_missing_stats_outside_boot_grace_unavailable, backend/tests/unit/api/routes/test_health.py::test_stale_beyond_unavailable_inside_boot_grace_still_unavailable, backend/tests/unit/api/routes/test_health.py::test_missing_stats_inside_redis_restart_grace_degrades_without_gating, backend/tests/unit/api/routes/test_health.py::test_missing_stats_past_redis_restart_grace_still_gates, backend/tests/unit/api/routes/test_health.py::test_present_but_stale_stats_are_never_graced -->
- [x] Dispatcher reconcile detail counters (FAR-1621) – `_format_reconcile_detail`
      renders the outcome counters on every tier, including the per-org
      bounded-failure family so an alert email can tell the cases apart without
      reading logs: `org_timeouts` (the FAR-1525 30s per-org cut), `orgs_deferred`
      (orgs never started because only the reserved tick tail remained),
      `org_lock_timeouts` (FAR-1601 SQLSTATE 55P03 skip), `org_pool_timeouts`
      (system-engine pool checkout), `org_connect_timeouts` (asyncpg's TCP
      connect bound during session acquisition) and `org_statement_timeouts`
      (FAR-1621 SQLSTATE 57014 statement bound). Each defaults to 0 so a
      payload written before the counter existed still renders. Only the
      outcomes counted in `org_timeouts` also land in the tick's `last_error` -
      the per-org TIME cut and an in-pass `TimeoutError` fired before the slice
      deadline - each carrying the exact `stage=` the org pass had reached; the
      lock/pool/connect/statement SKIPs deliberately leave `status="ok"` and
      `last_error=None` and carry their stage in the matching WARNING log line
      instead
      <!-- behaviour: health-checks-12 | tests: backend/tests/unit/api/routes/test_health.py::test_fresh_run_detail_surfaces_per_org_bounded_failure_counters, backend/tests/unit/api/routes/test_health.py::test_fresh_run_detail_defaults_the_per_org_counters_to_zero -->
- [x] Fleet worker / fleet system-cron aggregation (deployment-scoped worker health, ADR 043; the system queue and cron heartbeat are degraded-advisory per FAR-3507; the runs queue gates on confirmed-empty, or on an unreadable store sustained for 300s — a brief unreadable-read blip and a post-Redis-restart empty read inside the 240s grace are degraded per FAR-3491)
      <!-- behaviour: health-checks-13 | tests: backend/tests/unit/api/test_health.py::test_any_live_worker_on_each_queue_ok, backend/tests/unit/api/test_health.py::test_fresh_heartbeat_on_any_machine_ok, backend/tests/unit/api/test_health.py::test_fleet_outage_unavailable_on_any_process_group, backend/tests/unit/api/test_health.py::test_fleet_wide_cron_death_degrades_never_unavailable_on_any_process_group -->
- [x] Break-glass watchdog exposure is advisory and never contributes to readiness
      <!-- behaviour: health-checks-14 | tests: backend/tests/unit/api/test_health.py::test_healthz_ready_break_glass_degraded_stays_advisory -->
- [x] Per-check timeout limits, configurable via `modulo_health_*_timeout_seconds` settings
      <!-- behaviour: health-checks-15 | tests: backend/tests/unit/api/test_health.py::test_settings_defaults_apply, backend/tests/unit/api/test_health.py::test_per_check_timeout_falls_back_to_global, backend/tests/unit/api/test_health.py::test_per_check_timeout_override_wins, backend/tests/unit/api/test_health.py::test_database_check_times_out -->
- [x] Overall status: `unavailable` if any gate is `unavailable`, `degraded` if any gate
      is `degraded`. Gates are `database`, `redis`, `checkpointer`, `migrations`,
      `saq_workers` (the runs queue's confirmed-empty state; the system queue is
      degraded-advisory, an undeterminable store read is degraded until sustained
      for 300s, and a post-Redis-restart empty read inside the store-restart grace
      is degraded non-gating per FAR-3491),
      a COMPLETED `db_hygiene` reading, and `dispatcher_reconcile` at its
      `unavailable` tier only (a missing key inside the Redis store-restart grace is
      degraded, FAR-3491). `system_crons` and the system-queue arm of `saq_workers`
      can report `degraded` but never `unavailable` (FAR-3507). Advisory
      checks are listed in the body but excluded from the aggregate: `break_glass`,
      `event_loop_lag`, `stale_run_recovery`, `slot_reconciliation`, `hitl_park_sweep`,
      `runner_workspace_reconcile`, `runner_marker_sweep`, `runner_health_probe`, the
      `degraded` tier of `dispatcher_reconcile`, and a database-hygiene probe that did
      not complete (FAR-1510). Source of truth: `evaluate_readiness` in `core/health.py`
      <!-- behaviour: health-checks-16 | tests: backend/tests/unit/api/test_health.py::test_healthz_ready_all_ok, backend/tests/unit/api/test_health.py::test_healthz_ready_degraded_overall, backend/tests/unit/api/test_health.py::test_healthz_ready_unavailable_overall, backend/tests/unit/api/test_health.py::test_healthz_ready_system_worker_lag_is_degraded_200, backend/tests/unit/api/test_health.py::test_healthz_ready_dispatcher_degraded_stays_advisory, backend/tests/unit/api/test_health.py::test_hygiene_cannot_supply_the_503 -->
- [x] 503 status code when overall unavailable
      <!-- behaviour: health-checks-17 | tests: backend/tests/unit/api/test_health.py::test_healthz_ready_unavailable_overall -->
- [x] Latency tracked per check
      <!-- behaviour: health-checks-18 | tests: backend/tests/unit/api/test_health.py::test_database_check_ok_reports_latency, backend/tests/unit/api/test_health.py::test_healthz_ready_check_keys_present, backend/tests/bdd/features/infra/health.feature -->
- [x] Fly.io deployment wiring – `fly.toml` `[[http_service.checks]]` probes `/healthz/ready`
      <!-- behaviour: health-checks-19 | tests: backend/tests/architecture/test_health_probe_deployment_wiring.py::test_fly_http_service_check_probes_readiness -->
- [x] Worker process-group health check via top-level `[checks]` (ADR 021)
      <!-- behaviour: health-checks-20 | tests: backend/tests/architecture/test_health_probe_deployment_wiring.py::test_fly_worker_process_group_has_a_toplevel_health_check -->
- [x] External uptime monitoring is GONE – `.github/workflows/uptime-monitor.yml`
      (the 10-minute off-platform probe of `control.farna.dev/healthz/ready` that failed
      and opened a Linear ticket on outage or on a degraded sub-check, FAR-400 /
      FAR-1156) has been removed in favor of dogfooding the product's own alerting:
      GitHub's scheduler was dropping its `*/10` cron (FAR-492) and it false-fired
      (FAR-1512). Its alerting role is taken by the in-app legs below; the
      ADVISORY / dead-sweep class only the workflow covered is now covered by the
      FAR-1571 real-failure advisory classification (see below)
      <!-- behaviour: health-checks-21 | tests: backend/tests/architecture/test_health_probe_deployment_wiring.py::test_external_uptime_monitor_workflow_is_removed -->
- [x] Readiness-degradation email alert (FAR-1446): the `health_readiness_alert`
      system cron runs every 5 minutes and emails `ALERT_EMAIL_TO` when readiness
      CONFIRMEDLY transitions into `degraded`/`unavailable` (edge-triggered with a
      2-tick `CONFIRM_TICKS` hysteresis, so a one-tick blip/flap never emails),
      then sends one matching recovery email when it returns to `ok` – never one
      per tick. It evaluates the SAME `evaluate_readiness` code the HTTP route
      runs (no reimplemented checks) and keeps its dedup/confirmation state in
      Redis (one JSON doc, `STATE_TTL_SECONDS` 7 days; NOT the database, since a
      down database is one of the states being alerted about), send-then-commit
      so a failed SMTP send retries next tick. Quiet (never raises, hourly INFO
      log) when `SMTP_HOST`/`ALERT_EMAIL_TO` are unconfigured – the compose
      default – and the `unique=True` cron slot bounds fleet ticks to one
      execution per slot. Gated by the `ALERT_ENVIRONMENTS` env allowlist
      (shared `core/alert_context.alerting_enabled_for_environment`): in an
      excluded environment health is still evaluated and the state machine
      still advances but NO email is sent (one rate-limited notice per hour),
      except that a confirmed RECOVERY edge while excluded closes the incident
      record silently so a distinct later incident can alert after
      re-inclusion (`core/health_alerts.py`, `core/saq_worker.py`,
      `core/health.py` `evaluate_readiness`, `test_health_alerts.py`)
      <!-- behaviour: health-checks-22 | tests: backend/tests/unit/core/test_health_alerts.py -->
- [x] Advisory / dead-sweep failures alert in-app (FAR-1571): the readiness
      aggregate deliberately EXCLUDES the advisory checks, so keying
      alert-worthiness on the aggregate alone left a dead or erroring system sweep
      invisible in-app once the external uptime monitor went away.
      `REAL_FAILURE_ADVISORY_CHECKS` (`core/health_alerts.py`) names the advisory
      checks whose non-`ok` result IS real breakage - `dispatcher_reconcile` at its
      `degraded` tier, `stale_run_recovery`, `slot_reconciliation`,
      `hitl_park_sweep`, `runner_workspace_reconcile`, `runner_marker_sweep` and
      `runner_health_probe` - and a non-`ok` result on any of them makes
      `HealthObservation.observed_state` `unhealthy` even while the aggregate reads
      `ok`, so the SAME `health_readiness_alert` cron now emits the sustained-failure
      alert (and its matching recovery) it already emitted for a gating failure. The
      hysteresis is unchanged, so a single transient advisory blip still never emails
      (FAR-1512). The benign/other-channel advisories are deliberately NOT in the
      set: `break_glass` (an expected config posture) and `db_hygiene` (a GRADED
      failure already gates the aggregate, while its not-measured probe is advisory
      per FAR-1510) never page, and `event_loop_lag` (a transient stall diagnostic)
      is gated by magnitude rather than silenced outright (FAR-1771): under 250 ms
      (`_LOOP_LAG_DEGRADED_MS`, `core/health.py`) it reads `ok` and stays
      quiet, 250 ms to 1 s reads `degraded` and is visible in the readiness payload
      but never pages, and 1 s or above (`SEVERE_EVENT_LOOP_STALL_MS`,
      `core/health_alerts.py`) reads `degraded`, flips `observed_state` and is
      listed as a failing check so the incident email fires. Every band stays out
      of the readiness aggregate, so it never gates bluegreen.
      `reported_status` never renders the misleading aggregate `ok` - an advisory
      alert reads `degraded`, `unavailable` when the aggregate is `unavailable` - and
      `_split_cleared_conditions` / `_recovery_summary` report only the alert-time
      conditions that actually cleared, so a still-degraded benign advisory is never
      falsely claimed resolved (`core/health_alerts.py`, `test_health_alerts.py`)
      <!-- behaviour: health-checks-23 | tests: backend/tests/unit/core/test_health_alerts.py -->
- [x] Out-of-process Gatus health sentinel in the compose deployment (PR #1260):
      `deploy/watchdog/` ships a non-root Gatus container wired into
      `docker-compose.yml` (on by default, quiet without email creds) that probes
      the app's health surface independently of the system worker the in-band
      cron depends on, closing the full-outage case the FAR-1446 cron cannot
      cover (`deploy/watchdog/config.yaml`, `deploy/watchdog/Dockerfile`,
      `test_watchdog_config.py`, `test_watchdog_container.py`)
      <!-- behaviour: health-checks-24 | tests: backend/tests/unit/test_watchdog_config.py, backend/tests/docker/test_watchdog_container.py -->
- [x] In-process worker-liveness watchdog (ADR 021): a plain asyncio task in the
      web-process FastAPI lifespan – deliberately NOT an SAQ cron, so the alert
      cannot depend on the worker path it watches – reads SAQ worker_info and the
      `fire_due_triggers` cron heartbeats DIRECTLY from Redis every
      `watchdog_tick_seconds` (default 30s). "All workers dead" must hold for
      `watchdog_worker_stale_seconds` (default 180s = 2x the 90s worker_info TTL)
      across BOTH conditions before anything fires; a `_WATCHDOG_BOOT_GRACE_SECONDS`
      (120s) boot grace suppresses alerts AND recoveries on a fresh start. Alerting
      is edge-triggered and multi-machine safe: the incident edge is claimed with
      `SET ... NX` and the recovery edge with `GETDEL` (state survives app restarts
      in Redis with a TTL), so exactly one alert and one recovery email are sent per
      incident, never one per tick. On fire it fans out to EVERY configured channel
      in isolation – generic webhook (Slack-compatible JSON), Microsoft Teams
      MessageCard and email – default-off until at least one channel is set, and
      fails open on Redis read errors (cannot confirm death => never alert). The
      `ALERT_ENVIRONMENTS` env allowlist (shared
      `core/alert_context.alerting_enabled_for_environment`, same gate as the
      readiness cron) suppresses the whole fan-out in an excluded environment:
      no channel fires and no incident is claimed, a healthy tick is SILENT
      (nothing logged – the gate runs every ~30s), an active condition logs the
      suppression at most once per hour, and a healthy tick still clears any
      incident claim left from an included window – without sending – so a
      later re-included incident can win the `SET NX` claim instead of being
      silently unalerted until the state TTL
      (`core/watchdog/worker_liveness.py`, `test_worker_liveness.py`)
      <!-- behaviour: health-checks-25 | tests: backend/tests/unit/core/watchdog/test_worker_liveness.py -->
- [x] Shared operator-alert context (FAR-1495 / FAR-1499): every operator alert
      identifies the deployment environment (`Environment: <FARNA_CONTROL_ENV>`, empty ->
      `unknown`) and appends the operator's `ALERT_CONTEXT` free text (runbook links,
      escalation notes, ticket pointers – one item per line, blank lines dropped).
      The format is SINGLE-sourced in `core/alert_context.py` (environment line,
      text part, escaped HTML list, and the best-effort stdout stamp) so the
      readiness-degradation cron (`core/health_alerts.py`) and the worker-liveness
      watchdog (`core/watchdog/worker_liveness.py`) can never drift, and the
      webhook/Teams channels carry the SAME suffix as the email text part
      (`_alert_context_suffix`), not just email. The context is bounded
      (`MAX_CONTEXT_LINES` 20, `MAX_CONTEXT_LINE_CHARS` 300, environment line always
      survives) and escaped in HTML (operator free text is untrusted); `ALERT_CONTEXT`
      is `repr=False` so it never enters a log or the stdout stamp
      (`core/alert_context.py`, `test_alert_context.py`, `test_health_alerts.py`,
      `test_worker_liveness.py`)
      <!-- behaviour: health-checks-26 | tests: backend/tests/unit/core/test_alert_context.py, backend/tests/unit/core/test_health_alerts.py, backend/tests/unit/core/watchdog/test_worker_liveness.py -->

## Known Gaps

- **A TOTAL app outage has no operator channel and no ticket (untracked).**
  In-app alerting cannot fire from inside an app that is down, and `deploy.yml`'s
  `--auto-rollback` plus its post-deploy gate run only around a deploy - a runtime
  crash or hang with no deploy in flight (the ~7h unalerted connection-refused
  incident that motivated FAR-400) reaches no channel. FAR-1571 explicitly excludes
  this case, so it needs its own tracked ticket (an external / off-platform probe);
  this entry records it as a gap rather than an accepted residual.
- **No PRD section reference.** The health endpoints are an internal infrastructure
  concern spanning deployment, monitoring, and operations; no single PRD section covers
  liveness/readiness.

## QA History

- 2026-12-06: **Improve Architecture product-map walk** – closed the remaining
  five unbound behaviours and derived `status: covered`. Bound the Redis-degraded
  probe (03) to the existing unit and integration cases; added
  `test_healthz_ready_break_glass_degraded_stays_advisory` for the break-glass
  advisory (14); and added
  `backend/tests/architecture/test_health_probe_deployment_wiring.py` to pin the
  deployment wiring with no unit-test home: the Fly `[[http_service.checks]]`
  `/healthz/ready` probe (19), the top-level `[checks.worker_health]` worker
  probe (20), and the removal of the external `uptime-monitor` workflow (21).
  No product code changed; the shrink-only baseline drops from 657 to 662 bound
  behaviours.

- 2026-11-26: **Improve Architecture product-map walk** – bound sixteen ticked but
  previously unbound behaviours (01, 02, 04-13, 15-18) to their existing, running
  tests: liveness (01), dependency probes (02, 04, 05), database hygiene and its
  not-measured advisory (06, 07), worker/cron probe grace and fleet aggregation
  (08, 09, 13), the advisory stale-run and slot sweeps (10), the dispatcher two-tier
  staleness and bounded-failure detail counters (11, 12), per-check timeouts (15),
  the readiness aggregate and 503 gate (16, 17), and per-check latency (18). Also
  cited `backend/tests/unit/api/routes/test_health.py`, which holds the reconciler and
  sweep cases. No product code changed; the remaining unbound behaviours (redis
  not-configured, break-glass, Fly health-check wiring) stay in the shrink-only
  baseline.

- 2026-11-08: **Improve Architecture product-map walk** – verified that the former
  external uptime workflow is absent from `.github/workflows/` and that its replacement
  in-app alerting and out-of-process Gatus coverage are documented and checked above.
  Marked the removal behavior covered; the separate total-outage alerting limitation
  remains explicitly tracked under Known Gaps.

- 2026-10-07: **Improve Architecture product-map walk** – reconciled this tracker
  with the FAR-1571 fix (PR #1381), which shipped after the uptime-monitor removal
  and was not yet reflected here. The advisory / dead-sweep degradation gap this
  entry recorded as `status: partial` ("reaches no operator until FAR-1571 lands")
  is now closed: `REAL_FAILURE_ADVISORY_CHECKS` (`core/health_alerts.py`)
  classifies the real-breakage advisory sweeps and
  `HealthObservation.observed_state` treats their sustained failure as unhealthy
  even while the readiness aggregate reads `ok`, so the `health_readiness_alert`
  cron pages the same incident/recovery email pair it already sent for a gating
  failure (hysteresis unchanged; benign `break_glass` / not-measured `db_hygiene`
  advisories stay quiet, while `event_loop_lag` stays quiet below 250 ms, is
  visible-but-non-paging from 250 ms to 1 s, and pages only at 1 s or above per
  FAR-1771). Added the behavior bullet,
  removed the now-stale Known Gap, and restored `status: covered` (the remaining
  total-outage residual and the no-PRD note are tracked separately and are not
  behaviors of this surface). No `code:`/`unit-tests:` citations changed –
  `core/health_alerts.py` and `test_health_alerts.py` already cover the module.
  `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-07: **uptime-monitor removal**: deleted the external
  `.github/workflows/uptime-monitor.yml` (FAR-400 / FAR-1156) and re-pointed this
  entry at the product's own in-app alerting as the production channel - the
  `health_readiness_alert` readiness-degradation email (FAR-1446) and the in-process
  worker-liveness watchdog (ADR 021). Dropped the workflow from the `code:` citations,
  retired its behavior bullet to an unchecked deferral, and moved the entry to
  `status: partial` because the advisory / dead-sweep class only that workflow scanned
  now has no in-app owner until FAR-1571 lands.
- 2026-10-06: **Improve Architecture product-map walk**: closed two untracked
  sub-surfaces on this tracker, both invisible to the feature graph and to
  Assistant's `search_documentation` indexer. (1) The in-process worker-liveness
  watchdog (ADR 021 worker-resilience) shipped with no product-map home at all –
  the module carries no `feat-*` reference and this entry cited neither it nor its
  `test_worker_liveness.py` suite; tracked with its sustained-edge alerting, boot
  grace, multi-machine atomic claim and multi-channel fan-out. (2) The FAR-1495 /
  FAR-1499 shared operator-alert context (`core/alert_context.py`) that makes every
  readiness-cron and watchdog alert name the environment and carry `ALERT_CONTEXT`
  across email, webhook and Teams; tracked and cited. Also corrected the stale
  claim in `docs/configuration-reference.md` ("readiness and worker-liveness
  watchdog emails ... do not carry an environment line" – they do since FAR-1495),
  documented the previously-undocumented `ALERT_CONTEXT` setting there and in
  `.env.prod.example`, and added the watchdog module + alert-context module to this
  entry's `code:`/`unit-tests:`. `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-10-05: **Improve Architecture product-map walk**: closed two untracked
  sub-surface gaps on this tracker, both shipped after the last walk and
  invisible to the feature graph / Assistant's `search_documentation` indexer.
  (1) FAR-1446 readiness-degradation email alert: the `health_readiness_alert`
  system cron (every 5 minutes, `unique=True`) emails `ALERT_EMAIL_TO` on a
  hysteresis-confirmed degraded/unavailable transition plus one recovery email,
  evaluating the SAME `evaluate_readiness` implementation the `/healthz/ready`
  route now delegates to, with Redis-backed edge state and quiet-when-
  unconfigured semantics (`core/health_alerts.py`, `core/saq_worker.py`,
  `api/routes/health.py`); cited here with its `test_health_alerts.py` unit
  suite. (2) The compose deployment's out-of-process Gatus sentinel
  (`deploy/watchdog/*`, `docker-compose.yml`), the full-outage leg the in-band
  cron deliberately does not cover; cited with `test_watchdog_config.py` /
  `test_watchdog_container.py`. `_ORPHANED_BDD_FEATURES` stays empty.
- 2026-08-26: **product-map review pass**: closed the "No BDD feature
  files" gap: added `backend/tests/bdd/features/infra/health.feature` + `test_health_steps.py`
  (7 scenarios, self-contained: real health router in a fresh app with only the per-check
  probes patched). Covers liveness advisory, ok/degraded/unavailable aggregation, the 503
  gate, and the FAR-199 dispatcher-reconcile two-tier (unavailable gates, degraded stays
  advisory). Status: covered.
- 2026-08-25: **product-map review pass**: restored this entry as part of
  rebuilding the `docs/product-map/` feature graph that was lost from the public tree.
  Registered the dangling `feat-infra-health` reference: `backend/tests/unit/api/test_health.py`
  documented the per-check-timeout feature with a `feat-infra-health` tag that resolved
  nowhere. Re-verified all 19 behaviors against `backend/src/farna/api/routes/health.py`
  and `fly.toml`; status: covered at the time (the `.github/workflows/uptime-monitor.yml`
  also cited then was removed on 2026-10-07, see above).

---
id: feat-core-run-context
prd: N/A
adr: []
code:
  - backend/src/farna/core/run_context/__init__.py
  - backend/src/farna/core/run_context/autonomy.py
  - backend/src/farna/core/run_context/autonomy_signals.py
  - backend/src/farna/core/run_context/autonomy_telemetry.py
  - backend/src/farna/core/pipeline_engine/executor.py
  - backend/src/farna/core/pipeline_engine/decorator.py
  - backend/src/farna/core/pipeline_engine/node_runner.py
unit-tests:
  - backend/tests/unit/core/run_context/test_run_context_bdd.py
  - backend/tests/unit/core/run_context/test_autonomy.py
  - backend/tests/unit/core/run_context/test_autonomy_telemetry.py
  - backend/tests/unit/core/run_context/test_autonomy_signals.py
  - backend/tests/unit/pipeline_engine/test_finalize_autonomy_shadow.py
  - backend/tests/unit/core/run_context/test_decorator_resilience.py
bdd:
  - backend/tests/bdd/features/pipelines/run_context.feature
  - backend/tests/bdd/steps/test_run_context.py
depends-on: []
status: covered
---

# Run Context

The per-run mutable context object seeded at run start from pipeline defaults and
extended at runtime, plus autonomy-level resolution that drives HITL-gate /
notification behavior. Only `context_setter` nodes write to it; autonomy
telemetry emits gate-outcome events for observability.

## Behaviors

- [x] Run context is seeded from pipeline defaults plus the trigger input payload;
      an absent payload seeds an empty `input`; the payload is nested under the
      `input` key and coexists with the defaults (a same-named default is **not**
      overridden by input)
      <!-- behaviour: run-context-01 | tests: backend/tests/unit/core/run_context/test_run_context_bdd.py::test_seeds_defaults_and_input, backend/tests/unit/core/run_context/test_run_context_bdd.py::test_seeded_context_has_empty_input_when_no_payload, backend/tests/unit/core/run_context/test_run_context_bdd.py::test_input_overrides_defaults -->
- [x] Seeded state always carries a resolvable `artifacts` key
      <!-- behaviour: run-context-02 | tests: backend/tests/unit/core/run_context/test_run_context_bdd.py::test_seeded_state_has_artifacts_key -->
- [x] `context_setter`-role nodes can write to the context and append a write log
      <!-- behaviour: run-context-03 | tests: backend/tests/unit/core/run_context/test_run_context_bdd.py::test_context_setter_can_write, backend/tests/unit/core/run_context/test_run_context_bdd.py::test_context_setter_creates_write_log -->
- [x] Non-setter node roles (`agent`, `runner`, untyped) are refused write access
      <!-- behaviour: run-context-04 | tests: backend/tests/unit/core/run_context/test_run_context_bdd.py::test_agent_cannot_write_run_context, backend/tests/unit/core/run_context/test_run_context_bdd.py::test_runner_cannot_write_run_context, backend/tests/unit/core/run_context/test_run_context_bdd.py::test_no_role_node_cannot_write_run_context -->
- [x] Reserved keys are stripped from context writes (with a warning) and a
      reserved-only write produces no write log; `cancellable_node` is resilient to
      DB check failures (fail-open with a logged warning)
      <!-- behaviour: run-context-05 | tests: backend/tests/unit/core/run_context/test_decorator_resilience.py::test_reserved_key_is_stripped, backend/tests/unit/core/run_context/test_decorator_resilience.py::test_only_reserved_keys_returns_no_write_log, backend/tests/unit/core/run_context/test_decorator_resilience.py::test_reserved_key_attempt_logs_warning, backend/tests/unit/core/run_context/test_decorator_resilience.py::test_db_check_exception_does_not_crash, backend/tests/unit/core/run_context/test_decorator_resilience.py::test_db_check_failure_logs_warning -->
- [x] Autonomy level resolution is clamped to the pipeline's ceiling: a
      run-context recommendation may always **lower** the effective level. With
      `autonomy_gating` on and a live earned level set, it cannot raise above the
      gate's base level; otherwise it is capped at the pinned
      `max_autonomy_level` (when unset, the effective ceiling is the pipeline
      default, so a recommendation can only lower autonomy - the FAR-1163 S0 fix
      for the context-setter escalation hole),
      with a safe manual-approval fallback when the default/recommendation is
      unset or invalid
      <!-- behaviour: run-context-06 | tests: backend/tests/unit/core/run_context/test_autonomy.py::test_run_context_recommendation_cannot_raise_without_ceiling, backend/tests/unit/core/run_context/test_autonomy.py::test_run_context_recommendation_lowers_freely, backend/tests/unit/core/run_context/test_autonomy.py::test_ceiling_allows_raise_up_to_ceiling, backend/tests/unit/core/run_context/test_autonomy.py::test_recommendation_cannot_raise_above_an_earned_level, backend/tests/unit/core/run_context/test_autonomy.py::test_safe_fallback_when_nothing_configured, backend/tests/unit/core/run_context/test_autonomy.py::test_pipeline_default_invalid_uses_safe_fallback, backend/tests/unit/core/run_context/test_autonomy.py::test_run_context_recommendation_invalid_falls_back_to_pipeline_default -->
- [x] Autonomy telemetry emits the expected gate-outcome event payload; failures are
      fail-open and a missing session factory is a no-op
      <!-- behaviour: run-context-07 | tests: backend/tests/unit/core/run_context/test_autonomy_telemetry.py::test_emits_event_with_expected_payload, backend/tests/unit/core/run_context/test_autonomy_telemetry.py::test_noop_when_session_factory_missing, backend/tests/unit/core/run_context/test_autonomy_telemetry.py::test_failure_is_fail_open -->
- [x] `should_skip_hitl_review` / `should_notify_on_complete` derive from the effective
      autonomy level
      <!-- behaviour: run-context-08 | tests: backend/tests/unit/core/run_context/test_autonomy.py::test_skip_hitl_review, backend/tests/unit/core/run_context/test_autonomy.py::test_notify -->
- [x] When the autonomy-gating flag or the live earned level cannot be read, the
      HITL gate and the publish-review step require a human instead of using the
      level pinned at run start, and the reason is logged and recorded
      <!-- behaviour: run-context-09 | tests: backend/tests/unit/pipeline_engine/test_node_runner_hitl.py::test_gate_interrupts_and_records_reason, backend/tests/unit/pipeline_engine/test_publish_review_node.py::test_run_refuses_to_post_when_autonomy_state_is_unreadable, backend/tests/unit/core/run_context/test_autonomy_earned_reads.py::test_registry_error_is_unreadable -->
- [x] Shadow-mode autonomy signal evaluation (FAR-1176, ADR 062 S2): behind
      the default-off `autonomy_gating` flag, each pipeline is evaluated over a
      rolling window for the four defined signals — persistent guardrail
      violations (the corrected-pass `budget_exhausted` trail), evasion drift
      (errored/unexpected-skip band against the baseline window), escapes on
      bypassed gates (a `run.autonomy_level_applied` gate outcome in
      `skipped`/`auto_approved` joined to a later failure FeedbackRecord, a
      correction run, or a downstream blocking error on the same run) and the
      human rejection rate on fired gates — never a raw pass rate. A signal
      below its sample minimum is an explicit `insufficient_evidence` no-op,
      and the policy thresholds/sample minimums come from the applied
      guardrail config-as-code pin (`autonomy_policy`). The evaluator emits
      `pipeline.autonomy_demotion_shadowed` / `pipeline.autonomy_promotion_shadowed`
      with an evidence snapshot and NEVER changes the pipeline's
      `earned_autonomy_level`; it runs after run terminalization (failure
      isolated) and via an hourly system sweep.
      <!-- behaviour: run-context-10 | tests: backend/tests/unit/core/run_context/test_autonomy_signals.py::test_shadow_evaluator_below_sample_minimum_and_no_raw_pass_rate, backend/tests/unit/pipeline_engine/test_finalize_autonomy_shadow.py::test_post_finalize_invokes_shadow_evaluator, backend/tests/unit/pipeline_engine/test_finalize_autonomy_shadow.py::test_shadow_evaluator_failure_is_isolated, backend/tests/integration/test_autonomy_signals_integration.py::test_escape_join_and_audit_api_visibility -->

## Known Gaps

- **Context writes are role-gated at the decorator layer** - enforcement is
  behavioral (node role), not a storage-level permission, so a mislabeled runtime
  is the boundary.

## QA History

- 2026-11-28: **Improve Architecture product-map walk** - bound all eight
  `feat-core-run-context` behaviours (`run-context-01` to `run-context-08`) to
  their proving unit tests, which had shipped but carried `tests: none` since
  bindings were introduced. Seeding/defaults/artifacts bind to
  `test_run_context_bdd.py` (`TestSeedContext`); the role-gated write guard and
  reserved-key protection bind to `test_run_context_bdd.py`
  (`TestContextSetterWrite`, `TestNonSetterWriteRejected`) and
  `test_decorator_resilience.py` (reserved-key stripping plus the fail-open
  `cancellable_node` DB-check path); ceiling-clamped autonomy resolution and the
  HITL/notify derivation bind to `test_autonomy.py`; telemetry payload/fail-open
  behaviour binds to `test_autonomy_telemetry.py`. The frontmatter `status` is now
  derived `covered` (was `partial`); the unbound-behaviours baseline shrank by
  eight. No behavior change - graph accuracy only.

- 2026-10-10: **qa-iterate product-map pass** - corrected claims drifted from
  the shipped code. The seeding and context-setter write guard are implemented
  in `core/pipeline_engine/executor.py` (`_seed_state`) and
  `core/pipeline_engine/decorator.py` - added to `code:`. Dropped the false
  "explicit input overrides defaults" claim (input is nested under the `input`
  key and coexists with defaults; `_seed_state` never merges it over the
  spread). Restated autonomy resolution as ceiling-clamped (a recommendation can
  only lower autonomy unless a `max_autonomy_level` ceiling is pinned) per the
  FAR-1163 S0 work. Cited the `.feature` file in `bdd:` (the prior `.py` steps
  citation bypassed the registered-coverage guard). Status: covered.

- 2026-08-25: **product-map review pass** - entry added to close the
  dangling `depends-on: feat-core-run-context` edge in `teams/org-entity.md`.
  Behaviors re-verified against `core/run_context/*` and its unit/BDD suites.
  Status: covered.

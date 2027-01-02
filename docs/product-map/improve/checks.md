---
id: feat-checks
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/checks.py
  - backend/src/farna/core/check_engine/__init__.py
  - backend/src/farna/core/check_engine/builtin_operators.py
  - backend/src/farna/core/check_engine/check_definition_write.py
  - backend/src/farna/core/check_engine/suite_run.py
  - backend/src/farna/core/check_engine/execute_suite_run.py
  - backend/src/farna/core/check_engine/coverage_gap.py
  - backend/src/farna/core/check_engine/regression.py
  - backend/src/farna/core/check_engine/policy_gate.py
  - backend/src/farna/core/check_engine/author_warnings.py
  - backend/src/farna/core/pipeline_engine/executor.py
  - backend/src/farna/core/pipeline_engine/check_persist_order.py
  - backend/src/farna/db/models/policy_gate.py
  - backend/src/farna/db/models/policy_gate_decision.py
  - backend/src/farna/db/migrations/versions/0350_baseline_schema.py
  - backend/src/farna/api/routes/feedback.py
  - frontend/src/views/ChecksListView.vue
  - frontend/src/views/CheckEditorView.vue
  - frontend/src/views/CheckProposalsQueueView.vue
unit-tests:
  - backend/tests/unit/api/test_checks_endpoint.py
  - backend/tests/unit/api/test_checks_compare.py
  - backend/tests/unit/api/test_checks_coverage_gap.py
  - backend/tests/unit/api/test_check_regression_alert.py
  - backend/tests/unit/api/test_check_leaderboards.py
  - backend/tests/unit/api/test_policy_gate_routes_coverage.py
  - backend/tests/unit/core/test_check_engine.py
  - backend/tests/unit/core/test_check_suite.py
  - backend/tests/unit/core/test_check_persist_order_failopen.py
  - backend/tests/unit/core/test_policy_gate_pin.py
  - backend/tests/unit/core/pipeline_engine/test_policy_gate_check_wiring.py
  - backend/tests/unit/core/check_engine/test_policy_gate_decision_row.py
  - backend/tests/unit/core/check_engine/test_set_relation_operator.py
  - backend/tests/unit/core/evidence/test_author_warnings.py
  - backend/tests/unit/db/crud/test_policy_gate_decision_purge.py
  - backend/tests/integration/api/test_policy_gate_acceptance.py
  - frontend/src/__tests__/ChecksListView.spec.ts
  - frontend/src/__tests__/CheckEditorView.spec.ts
  - frontend/src/__tests__/CheckEditorViewPolicyGate.spec.ts
  - frontend/src/__tests__/CheckProposalsQueueView.spec.ts
bdd:
  - backend/tests/bdd/features/check/check_run.feature
  - backend/tests/bdd/features/check/check_scorer.feature
  - backend/tests/bdd/features/check/check_suite_crud.feature
  - backend/tests/bdd/features/checks/check_block.feature
  - backend/tests/bdd/features/checks/check_model_judge.feature
  - backend/tests/bdd/features/checks/check_regex.feature
  - backend/tests/bdd/steps/test_check.py
  - backend/tests/bdd/steps/test_check_block_steps.py
  - backend/tests/bdd/steps/test_check_scorer_gates.py
depends-on: []
status: partial
---

# Checks

Check definitions, the check engine that scores node outputs, check suites
with regression alerting, pipeline coverage gap analysis, leaderboards, and the
check-proposals queue. A check is a typed definition (`model_judge`, `regex`,
`json_schema`, `custom_function`, or `human_set`) carrying an engine-internal
`failure_behaviour` of `warn`, `escalate` or `block` (retired from the public REST/MCP
surface + generated types on 2026-09-26 – FAR-1103 chunk 5a; it is no longer
writable/readable through the API or the generated frontend types); blocked
checks raise `CheckBlockedError` and escalating checks suspend the run through
the shared HITL escalation path (FAR-1694); `feat-guardrails` and `feat-hitl`
build on this engine.
Surfaces: `/checks` (the all-checks list), `/checks/editor` and
`/checks/proposals`, joined by a costs-style route-per-tab strip.

## Behaviors

- [x] Five check types: `model_judge` (LLM-as-judge via ModelBackendHub),
      `regex` (pattern match against an output field), `json_schema` (validate
      output against JSON Schema), `custom_function` (user-defined function or
      a shipped built-in deterministic operator resolved by name, such as
      `set_relation`), and `human_set` (registered, versioned, human-authored
      check sets – the deterministic trustworthy path)
      <!-- behaviour: evals-01 | tests: none -->
- [x] Check outputs are evaluated against delimited `---BEGIN/END EVALUATED
      CONTENT---` framing with a data-not-instructions guard instruction, a
      content-length cap, and an embedded-judge-injection + ReDoS guard on
      regex patterns
      <!-- behaviour: evals-02 | tests: none -->
- [x] Each check carries an internal-only `failure_behaviour` (`warn` | `block`);
      a blocked check raises `CheckBlockedError` which terminalizes the run as
      `check_failed`, and check-generated guardrail blocks surface in the run
      detail UI
      <!-- behaviour: evals-03 | tests: none -->
- [x] Policy-gate decision records (`PolicyGateDecision`, FAR-1060 / FAR-1102):
      the check loop persists one decision-record row per policy-gate evaluation,
      built by `build_decision_row` (`core/check_engine/policy_gate.py`) with the
      six payload columns `resolved_action` (`continue`|`warn`|`block`) /
      `error_detail` / `node_id` / `check_result_id` / `run_id` /
      `policy_gate_version`; writes go fail-open through
      `check_persist_order.py` (transient vs referential failure classified,
      the run continues when persistence fails) and a purged guardrail check whose
      decision rows still reference it hard-deletes to 409 (RESTRICT FK mapped
      to 409); org-deletion purges decision rows child-most
      (`db/models/policy_gate_decision.py`, `test_policy_gate_decision_row.py`,
      `test_check_persist_order_failopen.py`,
      `test_policy_gate_decision_purge.py` for the purge-first ordering,
      `test_policy_gate_acceptance.py` for the FK RESTRICT guard, and
      `test_admin_housekeeping_decision_block.py` for the housekeeping
      `blocked_by` surfacing)
      <!-- behaviour: evals-04 | tests: backend/tests/unit/core/check_engine/test_policy_gate_decision_row.py, backend/tests/unit/core/test_check_persist_order_failopen.py, backend/tests/unit/db/crud/test_policy_gate_decision_purge.py, backend/tests/integration/api/test_policy_gate_acceptance.py, backend/tests/unit/api/test_admin_housekeeping_decision_block.py -->
- [x] The `/checks` list shows every check in the organisation in one table
      (name, pipeline, node, type, judging, pass threshold, version) without
      picking a pipeline first, filterable by pipeline and check type and
      page-number paginated over `GET /api/v1/checks`; the pipeline name is
      joined client-side because the API row carries no `pipeline_name`
      (`frontend/src/views/ChecksListView.vue`,
      `frontend/src/__tests__/ChecksListView.spec.ts`)
      <!-- behaviour: evals-05 | tests: none -->
- [x] The check surface is three route-per-tab destinations rendered by the
      shared `PageHeader` tabs - `/checks` (All checks), `/checks/editor`
      (Editor) and `/checks/proposals` (Proposals) - and `/checks` is a real
      page, not a redirect to the editor. `/checks/editor` is a WRITE surface,
      so it is gated on the check-definition writer permissions
      (`check.definition.create` / `check.definition.update`, operator) rather
      than on the viewer read `check.list`; the `/checks` tab strip drops the
      Editor tab and the page's New-check / row-edit affordances for a caller
      who cannot save, so a viewer reads the all-checks list without being
      routed into a form that would 403 on save (FAR-2609). The editor accepts a
      `?pipeline_id=` deep link from the list, validates it against the
      fetched pipeline list, keeps the URL in sync with the pipeline selector,
      and falls back to the all-pipelines state with a visible notice for an
      unknown id instead of a blank page (`frontend/src/views/CheckEditorView.vue`,
      `frontend/src/views/CheckProposalsQueueView.vue`)
      <!-- behaviour: evals-06 | tests: none -->
- [x] Check definitions are org-scoped CRUD whose permissions come from the
      ADR 047 registry and the route dependencies, not from prose:
      `POST /api/v1/checks` requires `check.definition.create` and
      `PUT /api/v1/checks/{check_id}` requires `check.definition.update` (both
      operator, with an in-body operator floor that fails closed for a
      below-operator role); `DELETE /api/v1/checks/{check_id}` carries the
      operator-scoped `check.definition.delete` dependency and additionally
      refuses any non-admin caller in-body; reads (`GET /api/v1/checks`,
      `GET /api/v1/checks/{check_id}`) require `check.list` (viewer). Pagination
      and pipeline / check_type filters are supported, plus
      `POST /api/v1/checks/from-run` to author a definition from run data
      (`backend/src/farna/api/routes/checks.py`,
      `backend/src/farna/auth/permissions.py`)
      <!-- behaviour: evals-07 | tests: none -->
- [x] Policy-gate permissions are separate from check-definition permissions: `gate.create` and `gate.edit` are operator-or-admin, `gate.enforcement.raise` explicitly authorizes warn→block, and `gate.enforcement.weaken` is admin-only for block→warn with a mandatory non-blank reason. The transition is checked under the existing per-check advisory lock and audited with previous/new action, actor, and reason; the shared REST/MCP check writers fail closed before creating or updating a PolicyGate without its gate permission.
      <!-- behaviour: evals-08 | tests: none -->
- [x] Policy-gate binding (`POST`/`PUT /api/v1/checks/{check_id}/policy-gate`)
      runs the FAR-957 advisory author-warning checks for the check's
      `evidence_key` (`no_producer` / `temporal_ordering` / `recent_undefined` –
      the evidence store substrate tracked under `feat-core-evidence-store`) and
      the `PolicyGateResponse` carries the non-blocking `warnings` list
      (`core/check_engine/author_warnings.py`,
      `tests/unit/core/evidence/test_author_warnings.py`)
      <!-- behaviour: evals-09 | tests: backend/tests/unit/core/evidence/test_author_warnings.py -->
- [x] Policy-gate operator control and pin-set integrity (FAR-967 chunk 10):
      `PATCH /api/v1/checks/{check_id}/policy-gate/toggle` (admin-only
      `check.definition.update`, break-glass mint denied) flips the gate's
      `enabled` flag and atomically stamps `enabled_at`/`disabled_at` so the
      symmetric `ck_policy_gates_enabled_timestamps` CHECK always holds; it
      emits a `policy_gate.toggled` audit event (best-effort) under the same
      transaction-scoped advisory lock as create/replace (a lock timeout is
      503), and the `/checks/editor` policy-gate panel exposes it as a
      `role=switch` `policy-gate-toggle` with a disable-confirmation dialog.
      At run start the executor re-verifies the snapshot's
      `policy_gate_pins_fingerprint` - a mismatch means the pin set was
      tampered with or drifted and the run terminalizes as a mechanism error
      (`fingerprint_policy_gate_pins` digests every entry, `None` ≠ `[]`) -
      and, for a pinned snapshot, pin MEMBERSHIP governs the run's evaluation
      universe and the PINNED `action` governs (`_resolve_governed_gate`): a
      live `action` edit cannot re-score an already-started run, a live gate
      absent from the pin set is never evaluated, and an operator-disabled
      live gate is removed from evaluation even when pinned (control can only
      remove, never add, gates); the PINNED `evaluation_mode` (FAR-1749)
      likewise freezes the run-start `automatic`/`human` mode for every
      pinned gate, so a live flip in either direction does not affect an
      in-flight run (a live disable or a replaced gate still wins, and
      tightening an in-flight run requires cancelling and restarting it)
      (`core/check_engine/policy_gate.py`,
      `core/pipeline_engine/executor.py`, `api/routes/checks.py`,
      `db/models/policy_gate.py`,
      `db/migrations/versions/0350_baseline_schema.py`,
      `test_policy_gate_pin.py`, `test_policy_gate_check_wiring.py`,
      `test_policy_gate_routes_coverage.py`,
      `CheckEditorViewPolicyGate.spec.ts`)
      <!-- behaviour: evals-10 | tests: backend/tests/unit/core/test_policy_gate_pin.py, backend/tests/unit/core/pipeline_engine/test_policy_gate_check_wiring.py, backend/tests/unit/api/test_policy_gate_routes_coverage.py -->
- [x] Results are queryable per run (`GET /api/v1/runs/{run_id}/checks`) and
      comparable side-by-side between two runs (`POST /api/v1/checks/compare`)
      <!-- behaviour: evals-11 | tests: none -->
- [x] Leaderboards aggregate pass/fail over a window grouped by pipeline, node,
      or agent (`GET /api/v1/checks/leaderboard`)
      <!-- behaviour: evals-12 | tests: none -->
- [x] Coverage surfaces: a check coverage map for a pipeline
      (`GET /api/v1/checks/coverage`, check definitions counted per graph node) and
      the check-suite insufficiency signal (`GET /api/v1/check-coverage-gap`, scoped
      to a variant group / batch, using a `min_runs` minimum and a variant
      divergence `threshold` parameter; `coverage_gap.py`)
      <!-- behaviour: evals-13 | tests: none -->
- [x] Suite orchestration resolves an immutable baseline snapshot and a
      deterministic "latest completed same-tuple prior run" baseline, persists
      per-case outcomes into `check_results` with a `suite_run_id` FK, and
      aggregates pass-rate per `check_type` – never cross-combining raw scores
      across differing check types (type-incorrect refusal)
      <!-- behaviour: evals-14 | tests: none -->
- [x] Suite regression detection delegates to `detect_regressions` and routes
      comparison postings through the existing Notifier
      (`EVENT_CHECK_REGRESSION`); suite alerting is configurable
      (`PUT /api/v1/checks/suites/{suite_id}/alerting`, admin-only)
      <!-- behaviour: evals-15 | tests: none -->
- [x] Proposal queue: check-gap feedback records are listed as check proposals
      (`GET /api/v1/feedback/proposals`) and a proposal can be published into a
      real check definition (`POST /api/v1/feedback/proposals/{record_id}/
      publish`, 201; a non-check-gap record is refused 422 and a record not in
      `pending`/`routing` is 409). The `/checks/proposals` view lists the queue and
      offers publish / dismiss actions, but its publish only marks the proposal
      `resolved` – creating the check definition is the API/BDD path, not yet wired
      from the view
      <!-- behaviour: evals-16 | tests: none -->
- [x] The proposal queue's audience is permissions, not a role check (FAR-2621):
      the `/checks/proposals` route declares `required_permissions:
      [feedback.list]` – exactly the read `GET /api/v1/feedback/proposals`
      enforces (viewer floor) – so a read-only caller keeps the useful view of
      which check gaps were detected. Each action renders only for a caller
      holding the permission its own endpoint enforces: publish requires
      `feedback.review` AND `gate.create` (the route dependency plus the
      in-handler gate check in `publish_check_proposal`) and dismiss requires
      `feedback.update` (`PATCH /api/v1/feedback/{record_id}/status`). The names
      resolve from the server permission registry (the same one
      `require_permission` compares against), so the view cannot drift into a
      parallel hand-maintained role check; a caller who holds neither sees one
      read-only notice (`proposal-readonly-notice`) instead of buttons the API
      would 403
      <!-- behaviour: evals-17 | tests: none -->
- [x] The `/checks/editor` view authors checks against a pipeline + node with a
      type selector, JSON config editor, and pass threshold, save / edit /
      delete
      <!-- behaviour: evals-18 | tests: none -->
- [x] A persisted `custom_function` check can assert a deterministic set
      relation between two runtime lists through the built-in `set_relation`
      operator (`function: "set_relation"` with `function_config`
      `left_field` / `right_field` / `relation` of `subset` / `equal` /
      `disjoint`): evaluated in `core/check_engine/builtin_operators.py` with
      canonical-JSON set semantics (empty lists evaluated as sets), failing
      closed with an `error` outcome on malformed config, unresolvable fields,
      non-list values or non-JSON-safe values (including Python-only tuples
      and non-string object keys), and blocking through a `block`
      gate; malformed operator configs are rejected at the write chokepoint
      (HTTP 422 over REST, `validation_failed` over MCP)
      <!-- behaviour: evals-19 | tests: backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_set_relation_subset_passes_through_custom_function_check, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_set_relation_equal_passes_and_rejects_a_difference, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_set_relation_disjoint_passes_and_rejects_an_overlap, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_set_relation_evaluates_empty_lists_as_valid_sets, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_malformed_config_fails_closed, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_bad_runtime_values_fail_closed, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_deeply_nested_element_fails_closed_as_an_error, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_set_relation_block_gate_blocks_a_failing_relation, backend/tests/unit/core/check_engine/test_set_relation_operator.py::test_invalid_set_relation_config_raises_422, backend/tests/unit/api/test_checks_endpoint.py::test_create_set_relation_operator_round_trips_frontend_payload, backend/tests/unit/api/test_checks_endpoint.py::test_create_malformed_set_relation_config_returns_422 -->
- [x] Typed-judge S4 ships the confidence cascade, honest cost estimates and
      error-aware aggregates (ADR 066 D7/D14/D15/D18): the cascade lives inside
      the judge call and returns one verdict, thresholds on the derived
      pass-confidence (never a max-level probability), defaults on only for
      `vendor_claimed_calibrated` and is explicit opt-in for
      `model_self_reported` (and marks that opt-in cascade with a
      server-composed heuristic label), records every rung (judge identity, vote, score,
      confidence, confidence kind, latency, usage, cost basis, estimated cost)
      on the verdict, and turns a failed escalation into `outcome=error` rather
      than falling back; cost is a nominal per-call estimate with provenance
      (`vendor_reported` / `provider_reported` / `unpriced`), an absent usage
      figure is `unpriced` and displays cost unavailable rather than zero, a
      suite escalation rung claimed before it runs is rejected atomically
      against the suite ceiling before the ledger increments (never overshooting
      or turning the rejection into an error verdict row), mixed-basis rung
      totals are reported as unavailable rather than mislabelled, non-judge
      results omit the cost row, each result's explanation detail is visible,
      and
      question-set hashes are persisted on `check_results` (cascade rung
      records live in `judge_result_json`); quality aggregates
      (`detect_regressions`, suite leaderboards/time series, OKR trend,
      dashboards, admin check summary, quality reports, variant batch stats)
      exclude `outcome='error'` from denominators and count it separately, and
      regression segments include `check_definition_version` and
      `question_set_hash` so a rubric or threshold edit cannot silently shift a
      pass rate
      <!-- behaviour: evals-20 | tests: backend/tests/unit/core/check_engine/test_typed_judge_cascade.py::test_cascade_escalates_low_confidence_and_failed_rung_is_error, backend/tests/unit/core/check_engine/test_execute_check_suite_run.py::test_score_case_real_cascade_over_ceiling_propagates_without_error_row, backend/tests/unit/core/check_engine/test_execute_check_suite_run.py::test_execute_suite_run_real_cascade_over_ceiling_fails_without_error_rows, backend/tests/unit/core/check_engine/test_result_serialization.py::test_serializes_questions_rungs_and_naming_labels, frontend/src/__tests__/CheckResultDetail.spec.ts::renders server supplied confidence judge and cost labels verbatim, frontend/src/__tests__/CheckResultDetail.spec.ts::renders the explanation detail visibly and the server heuristic label verbatim -->

## Known Gaps

- **`model_judge` is a soft signal, injection-prone by design** – the guarded
  delimiters reduce prompt-injection risk but the trustworthy path for
  deterministic gating is `human_set` / `regex` / `json_schema` / the built-in
  `custom_function` operators (such as `set_relation`).
- **No long-horizon check-run scheduler in this surface** – suite execution is
  triggered/run via the suite machinery, not a standalone cron in the check API.

## QA History
- 2026-11-21: **product-map review pass** – closed the `/checks/proposals`
      permission gap (FAR-2621): the route declared no `required_permissions`
      while its publish/dismiss buttons were rendered for every reader, so a
      caller who could read the queue could press an action the API refuses.
      Verified each endpoint's real guard in `backend/src/farna/api/routes/
      feedback.py` rather than inferring from names – list is `feedback.list`
      (viewer), publish is `feedback.review` + the in-handler `gate.create`
      check, dismiss is `feedback.update` (via `PATCH /feedback/{id}/status`).
      The route now declares `[feedback.list]`, the actions are hidden per
      permission, and a read-only notice replaces them for a caller holding
      neither; the new static `proposal-readonly-notice` testid is registered in
      the manifest `elements:` inventory so the reverse testid-coverage guard
      still holds.
- 2026-11-21: **FAR-2609 permission-gate fix** – `/checks/editor` was gated on
  `[check.list, gate.create, gate.edit]`, and the router admits on ANY of those,
  so `check.list` (viewer) let a viewer open the editor and 403 on save. The
  route's gate is now the write permissions its save path actually enforces
  (`check.definition.create` / `check.definition.update`, operator; the delete
  permission is excluded because DELETE check definitions additionally requires
  admin in-body). `/checks` stays readable at `check.list`, and its New-check /
  empty-state CTA / row-edit affordances plus the Editor tab are withheld from
  a caller without a writer permission, so no viewer is routed into the form.
  Also corrected this file's stale "admin-gated while reads are runner-readable"
  claim to the registry + route-dependency truth.
- 2026-10-10: **product-map review pass** – reconciled the tracker with the
  shipped code: split the conflated coverage surface (`GET /api/v1/checks/coverage`
  vs the `GET /api/v1/check-coverage-gap` insufficiency signal that owns
  `min_runs`/`threshold`), corrected the "admin CRUD" permission claim (reads are
  runner-readable), cited the `PolicyGateDecision` model file + the purge-first
  test that actually covers org-deletion ordering, and corrected the proposal-queue
  behavior so the `/checks/proposals` view's publish is not conflated with the API
  publish that creates a check definition.
- 2026-10-05: **Improve Architecture product-map walk** – tracked the
  FAR-967 chunk 10 policy-gate operator-control + pin-integrity surface that
  shipped without a product-map home: the admin `PATCH .../policy-gate/toggle`
  endpoint (symmetric `enabled_at`/`disabled_at` stamping under the create/
  replace advisory lock, `policy_gate.toggled` audit, break-glass deny), the
  run-start `policy_gate_pins_fingerprint` re-verification, and the pin-governed
  evaluation universe (`_resolve_governed_gate`). Registered the newly visible
  `/checks/editor` policy-gate testids in the manifest `elements:` inventory and
  added the checked behavior line + code/unit-test citations (the baseline
  schema migration, `test_policy_gate_pin.py`, `test_policy_gate_check_wiring.py`,
  `test_policy_gate_routes_coverage.py`,
  `CheckEditorViewPolicyGate.spec.ts`). The policy-gate UI controls were written
  with a `data-test-id` typo that hid them from the product-map element guard and
  from Playwright's `getByTestId`; this walk normalized them to `data-testid`
  (with a regression guard in `test_product_map_consistency.py`).
- 2026-09-30: **Improve Architecture product-map walk** – ticked the FAR-957
  advisory author-warning surface: policy-gate binding
  (`POST`/`PUT /api/v1/checks/{check_id}/policy-gate`) runs
  `check_author_warnings` for the check's `evidence_key` and the
  `PolicyGateResponse` carries non-blocking `warnings` (`no_producer` /
  `temporal_ordering` / `recent_undefined`, warn on the safe direction). Added
  `core/check_engine/author_warnings.py` to `code:`,
  `tests/unit/core/evidence/test_author_warnings.py` to `unit-tests:`, and the
  manifest `feat-checks` registry behavior line. The append-only evidence store
  and the FAR-961 retention policy + purge sweep it sits on are tracked under
  the new `feat-core-evidence-store` tracker (`core/evidence-store.md`).
- 2026-09-28: **Improve Architecture product-map walk** – archived the stale
  `ui/eval_dashboard.feature` UI-journey BDD draft (pinned `@awaiting-implementation`
  since 2026-08, never ran). Its steps referenced testids that exist nowhere in the
  frontend (`eval-result-item`, `eval-results-list`, `filter-failed`,
  `compare-run-checkbox`, `compare-button`, `eval-comparison`, `empty-state`,
  `theme-toggle`, `node-output`, `canvas-node`, `approval-banner`, ... – verified
  0 hits across `frontend/src`), navigated to fictional run ids, and described a
  surface the product maps to different real testids. The executing BDD citations
  (`eval/` + `evals/` features) and the real UI-journey Playwright coverage
  (`frontend/tests/e2e/checks.spec.ts`, `check-pages-empty-states.spec.ts`,
  `journeys/check-journey.spec.ts`) are unaffected; this tracker now cites only
  executing BDD features (guarded by
  `test_no_bdd_citations_for_fully_deselected_features`).
- 2026-09-26: **Improve Architecture product-map walk** – reconciled the
  tracker with the FAR-1103 chunk 5a retirement: `failure_behaviour` was
  removed from the public surface (REST payloads + MCP params + generated
  frontend types) and is now engine-internal only (verified against
  `api/routes/checks.py` "public fields only, failure_behaviour excluded" and
  the absence of the field in `frontend/src/types/`); the `/checks/editor`
  behavior dropped the "failure-warn / failure-block thresholds" the retired
  UI had removed along with the `check-editor-failure-*` elements. Tracked the
  FAR-1102/1060 `PolicyGateDecision` surface (write + purge + delete-block)
  that shipped without a product-map home.
- 2026-09-25: **Improve Architecture product-map walk** – closed the stale
  `feat-checks` registry gap: manifest now `status: covered` and ticks the
  comparison surface that #972 had left unchecked – `GET /api/v1/runs/{run_id}/checks`
  + `POST /api/v1/checks/compare` (verified against `test_checks_compare.py`) and the
  variant check-score/prompt-diff/coverage comparison surfaces owned by
  `feat-variants`. The genuinely missing per-token breakdown sub-surface stays
  tracked under `feat-variants`.
- 2026-09-12: **product-map review pass** – registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/checks/editor`, `/checks/proposals`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/checks/proposals`: the whole-page view(s) `CheckProposalsQueueView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/checks/editor`: the whole-page view(s) `CheckEditorView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-08-30: **product-map review pass** – closed the
  "no executing BDD surface for the `llm_judge` / `regex` scorer types" gap:
  `checks/check_model_judge.feature` and `checks/check_regex.feature` now execute
  through the new step module `tests/bdd/steps/test_check_scorer_gates.py`
  (14 scenarios, registered in CI alongside the repaired step-rot modules).
  The steps drive the real `CheckEngine` so they lock the scorer contracts:
  regex scoring against an output field (incl. numeric coercion and nested
  patterns), `warn` vs `block` internal `failure_behaviour`
  (`CheckBlockedError` + `check_failed` run transition), the llm_judge callable
  wiring (pass-below-threshold verdicts, no-callable fail path), a dedicated
  judge `model_backend_id`, and the guarded rubric prompt with the
  data-not-instructions delimiter wrapping.

- 2026-08-30: **product-map review pass** – new behavior
  tracker for the registered `feat-checks` manifest feature (routes `/checks/editor`,
  `/checks/proposals`, previously absent from the feature graph). Behaviors
  verified against `api/routes/checks.py` + `feedback.py`, `core/check_engine/*`
  (engine, suite-run, coverage gap, regression), the admin/check/suite
  unit + integration suites, and the `check/` + `checks/` BDD features. Status:
  covered.

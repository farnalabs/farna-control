---
id: feat-guardrails
prd: N/A
adr: []
code:
  - backend/src/farna/core/guardrails/__init__.py
  - backend/src/farna/core/guardrails/output_intercept.py
  - backend/src/farna/core/guardrails/redaction_mode.py
  - backend/src/farna/core/guardrails/config.py
  - backend/src/farna/core/guardrails/action_descriptor.py
  - backend/src/farna/core/guardrails/runtime_adapters.py
  - backend/src/farna/core/guardrails/loop_intercept.py
  - backend/src/farna/core/guardrails/compensation.py
  - backend/src/farna/core/guardrails/correction.py
  - backend/src/farna/core/check_engine/policy_gate_escalation.py
  - backend/src/farna/core/pipeline_engine/policy_gate_escalation.py
  - backend/src/farna/core/pipeline_engine/sandbox_agent/entrypoint.py
  - backend/src/farna/api/routes/guardrail_config.py
  - frontend/src/views/SettingsGuardrailsView.vue
unit-tests:
  - backend/tests/unit/core/test_guardrails.py
  - backend/tests/unit/core/test_guardrails_output_intercept.py
  - backend/tests/unit/core/test_guardrails_contract.py
  - backend/tests/unit/test_guardrail_loop_intercept.py
  - backend/tests/unit/core/guardrails/test_loop_action_descriptor.py
  - backend/tests/unit/pipeline_engine/test_node_runner_residual.py
  - backend/tests/unit/test_guardrail_compensation.py
  - backend/tests/unit/test_guardrail_correction.py
  - backend/tests/unit/test_guardrail_config_autonomy_policy.py
  - backend/tests/unit/test_guardrails_kill_switch.py
  - backend/tests/unit/core/guardrails/test_loop_interception_escalation.py
  - backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py
  - backend/tests/unit/core/check_engine/test_policy_gate_escalation.py
  - backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py
  - backend/tests/unit/db/test_guardrail_override_e2e.py
  - backend/tests/integration/test_guardrail_loop_intercept.py
  - backend/tests/integration/test_guardrail_compensation.py
  - backend/tests/integration/test_guardrail_correction.py
  - backend/tests/integration/test_guardrail_config_api.py
  - frontend/src/__tests__/SettingsGuardrailsView.spec.ts
bdd:
  - backend/tests/bdd/features/checks/guardrails.feature
  - backend/tests/bdd/features/checks/guardrail_config.feature
  - backend/tests/bdd/steps/test_guardrails_steps.py
  - backend/tests/bdd/steps/test_guardrail_config_steps.py
depends-on: [feat-checks]
status: partial
---

# Guardrails

Structured-credential boundary data-safety at the run's ingestion edge. A
guardrail is a `Check` row with `check_type="guardrail"` whose
detection is deterministic and pure – only `regex` and `json_schema` check
types may be bound as guardrails – and which acts on a run with one of five
actions: **observe**, **warn**, **escalate**, **block**, or **redact**. In the
hosted `sandbox_agent` loop an **escalate** guardrail refuses the `before` tool
call and suspends the run for a human decision (`awaiting_human`); an
`after`-direction escalate is downgraded to `warn`, and at a synchronous seam
with no suspension primitive (ingestion / output capture) a direct `escalate`
fails closed like `block`. Guardrails wrap the
configuration surface under `/settings/guardrails`, the git-style config-as-code
workflow, the sandbox agent-loop interception bridge, run-termination
compensation, and single-node self-correction. Built on the check engine
(`depends-on: feat-checks`).

## Behaviors

- [x] A guardrail is bound as a `Check` with `check_type="guardrail"`;
      detection is DETERMINISTIC and PURE – only the `regex` and `json_schema`
      check types are usable, and the engine raises on a `model_judge` /
      `custom_function` guardrail misrouting
      <!-- behaviour: guardrails-01 | tests: none -->
- [x] Five actions with distinct semantics: `observe` computes + validates +
      discards + logs a would-block result (shadow mode); `warn` logs the
      violation and the run continues; `escalate` refuses a `before` tool call
      in the hosted `sandbox_agent` loop and suspends the node for a human
      decision (`awaiting_human`, FAR-1694), while at a synchronous seam with
      no suspension primitive (ingestion / output capture) a direct `escalate`
      action fails closed like `block`; `block` transitions the run to the
      TERMINAL `check_failed` state; `redact` masks-only field-scoped redaction
      at the ingestion edge – `failure_behaviour='retry'` was never expressible
      on a guardrail row (block semantics are guardrail-owned, not check-definition-owned)
      <!-- behaviour: guardrails-02 | tests: backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_direct_escalate_action_fails_closed_at_sync_seam -->
- [x] The interception pass runs at run-creation BEFORE `input_payload` is
      persisted, in two phases: evaluate ALL bound guardrails against an
      immutable pre-act copy of the payload, then apply redaction masks in
      deterministic order; a block outcome raises `GuardrailBlockedError` which
      the interception seam maps to a terminal `check_failed` run – persisted
      state is post-redaction
      <!-- behaviour: guardrails-03 | tests: none -->
- [x] Redaction is masks-only with a fixed mask token never derived from payload
      content; field paths are STATIC author config resolved with EXACT/ANCHOR
      key matching (substring matching is forbidden) and a built-in allowlist of
      never-touch system fields is always honored
      <!-- behaviour: guardrails-04 | tests: none -->
- [x] Config-as-code (`GuardrailConfigSet`, FAR-219 T3): a versioned YAML
      source-of-truth whose entries map 1:1 to the guardrail `Check`
      rows, validated against the engine's own rules, hashed over a canonical
      serialization (not raw YAML text, so equivalent layouts hash identically),
      and diffed; the propose → apply/reject workflow reconciles the live rows,
      and applied snapshots are pinned (`guardrail_pins_json`) for drift
      detection
      <!-- behaviour: guardrails-05 | tests: none -->
- [x] REST surface (`/api/v1/guardrails/config`): `GET` config export as YAML,
      `POST propose` (validate + hash + diff), `POST apply` (approve/merge),
      `POST reject` (discard), `GET drift` (recompute vs applied pin,
      read-only), `POST drift/check` (persist the clean<->drift transition +
      audit, admin-gated) – every state-changing step is admin-gated and emits
      an audit event with summary
      payloads only (never raw config content); GET /drift is side-effect
      free so viewer-scoped callers cannot mutate the pin or generate audit
      rows by polling
      <!-- behaviour: guardrails-06 | tests: none -->
- [x] Creation-time materialization (FAR-1593): a pipeline created AFTER an
      apply/import inherits the applied org config in the SAME transaction:
      `db/crud/pipeline.py::create_pipeline` (the ORM chokepoint user-facing
      creation paths funnel through: REST, MCP, templates, onboarding, library
      install, workflow import) and the clone path
      (`db/crud/pipeline.py::_clone_pipeline_config`) both invoke
      `core/guardrails/materialise.py::seed_org_guardrail_rows_for_pipeline`
      right after the new row flushes, so the by-pipeline enforcement seams
      (the run-creation ingestion-edge pass and the webhook pre-trigger pass)
      bind the org default from the first run. Before FAR-1593 the fan-out ran
      only at apply/import time over the pipelines existing at that moment, so
      a post-apply pipeline carried no org-level rows while
      `GET /api/v1/guardrails/config/drift` still read `clean` (the drift hash
      deduplicates org-level rows by name across pipelines, so one covered
      pipeline masks an uncovered one). Pipelines created before the fix need
      one config re-apply to backfill; the demo seeder (`db/seed_demo.py`)
      constructs a `Pipeline` directly and is not customer-reachable, and a
      raw SQL `INSERT INTO pipelines` bypasses the ORM seam by design (there
      is no `pipelines` DB trigger) and is likewise not a production creation
      path
      (`backend/tests/integration/test_guardrail_pipeline_creation_freshness.py`)
      <!-- behaviour: guardrails-07 | tests: backend/tests/integration/test_guardrail_pipeline_creation_freshness.py -->
- [x] Kill switch: an org-level guardrail kill switch disables enforcement and
      is surfaced as a banner in the `/settings/guardrails` view
      <!-- behaviour: guardrails-08 | tests: none -->
- [x] Agent-loop interior interception (FAR-211 T3): a Farna Control-hosted bridge
      inside `sandbox_agent` loops reports each tool invocation before execution
      and each tool result before it re-enters model context, REUSING the T1
      guardrail rows + engine – detection is never reimplemented
      <!-- behaviour: guardrails-09 | tests: none -->
- [x] The loop seam evaluates one canonical action descriptor produced at the
      loop edge (`seam: "loop"`, `runtime: "opencode@<version>"`, `tool`,
      `kind: "command" | "tool"`, `subject`, bounded `args`, `direction`) via a
      Farna Control-owned runtime-adapter table (`bash` carries a command in
      `args.command`; unknown runtime or tool degrades to `kind: "tool"` with
      the verbatim tool id, never a silent skip); commands are split on
      top-level unquoted/unescaped `&&`, `||`, `|`, `&`, `;` and newline and matched per
      segment so `cd x && git push` matches a `^git\s+push\b` rule on
      `field: subject`. Guardrail scope lives on the row:
      `interception_point: "loop"` plus an optional
      `selector: {kind, tool}`; the node's `loop_intercept` config carries no
      tool-pattern list. Each bound loop guardrail gets one of four per-event
      outcomes – `out_of_scope`, `evaluated_no_match`, `evaluated_match` or
      `errored` – and the guardrail summary carries an `out_of_scope` bucket
      with `evaluated + errored + skipped == bound`. Every evaluated loop
      event emits a summary-only `guardrail.loop_outcomes` audit record
      carrying the per-outcome counts (bound, evaluated, out_of_scope,
      evaluated_no_match, evaluated_match, errored, skipped) so `out_of_scope`
      is surfaced and counted separately in production; a malformed selector
      counts as `errored`, and out-of-scope rows stay `out_of_scope` on a
      timeout or bridge-error failure path. Rows authored against the removed
      shell globs must be re-expressed as anchored regexes (for example
      `^git\s+push\b` on `field: subject`)
      (`backend/tests/unit/core/guardrails/test_loop_action_descriptor.py`)
      <!-- behaviour: guardrails-19 | tests: backend/tests/unit/core/guardrails/test_loop_action_descriptor.py::test_bash_git_push_reaches_anchored_subject_rule_and_fires -->
- [x] The bridge handoff is newline-safe (FAR-664): the rendered agent command
      is written to a command FILE (`/home/user/.modulo_bridge_cmd.sh`) and the
      wrapped command invokes `bash <file>` after `--` – never the command
      inline, which the outer bash word-splits so only the first line would
      reach the bridge argv and post-heredoc statements would escape
      interception; uniform for single-line and multi-line commands, and a
      command-file write failure fails OPEN (bridge disabled for the node,
      `loop_intercept_setup_failed` logged, plain command still dispatches)
      (`backend/tests/unit/pipeline_engine/test_node_runner_residual.py`)
      <!-- behaviour: guardrails-10 | tests: backend/tests/unit/pipeline_engine/test_node_runner_residual.py -->
- [x] Run-termination compensation (FAR-213): on a guardrail-blocked
      terminalization, per-node connector compensating callbacks run
      best-effort with failure isolation (e.g. GitHub closes an opened PR), a
      `blocked_partial` run summary records executed nodes / publish status /
      output references (never duplicated raw payloads), audit events record
      the compensation – the hook never raises into terminalization
      <!-- behaviour: guardrails-11 | tests: none -->
- [x] Single-node self-correction (FAR-210 T2b): a bounded, single-node recovery
      rewrites a guardrail-violating node input through a RESTRICTED model
      backend (which never receives guardrail config or vault secrets, and sees
      PRE-REDACTED input) and re-validates the produced output with a
      DIFFERENT-FAMILY detector within a single retry budget – no pipeline
      re-execution, no connector/vault access
      <!-- behaviour: guardrails-12 | tests: none -->
- [x] Packs ship as versioned policy packs (e.g. SOC2 pack, policy pack) that
      bundle pre-authored guardrail definitions
      <!-- behaviour: guardrails-13 | tests: none -->
- [x] Cross-org inheritance ships via the config-as-code import surface:
      `POST /api/v1/guardrails/config/import` (admin-gated like apply/reject)
      applies a config YAML – e.g. the unmasked elevated export
      (`GET /elevated`) of ANOTHER organization – directly as the org's APPLIED
      state in one step, without a propose/review round-trip (the source org
      already reviewed the policy). The transport is YAML-only so RLS isolation
      is preserved (no cross-org row is ever read); invalid configs fail 422, a
      node-bound-id collision fails 409 as a clean no-op before any mutation,
      the pin is stored as a clean snapshot (drift reads clean), a
      `guardrail_config.imported` audit event records the hash/count/diff, and
      re-imports are idempotent
      (`backend/src/farna/api/routes/guardrail_config.py`,
      `backend/tests/integration/test_guardrail_config_api.py`,
      `backend/tests/bdd/features/checks/guardrail_config.feature`)
      <!-- behaviour: guardrails-14 | tests: backend/tests/integration/test_guardrail_config_api.py, backend/tests/bdd/features/checks/guardrail_config.feature -->
- [x] The in-page Import control ships on `/settings/guardrails`: an
      admin-gated "Import Config" control opens a dialog that pastes a config
      YAML (e.g. the elevated export of another org) and applies it directly as
      the org's applied state – `POST /api/v1/guardrails/config/import` with
      `{ config_yaml }`, surfaced through an in-dialog error channel for
      invalid (422) / colliding (409) / forbidden (403) responses and a success
      summary (change count + applied hash) followed by a guardrail-list
      refresh; non-admins never see the control
      (`frontend/src/views/SettingsGuardrailsView.vue`,
      `frontend/src/__tests__/SettingsGuardrailsView.spec.ts`)
      <!-- behaviour: guardrails-15 | tests: none -->

- [x] Output-side interception (FAR-209 Track B): a guardrail may declare
      `interception_point: "output"` in its config to intercept a completed
      node's output envelope at the executor's chain-end seam instead of the
      run-creation ingestion edge - the output-point defs are split out of the
      node-scoped check loop (`GuardrailMisroutedError` can never fire), a
      block/redact outcome is evaluated against the envelope, a block raises
      ``GuardrailBlockedError`` (terminal ``check_failed`` semantics unchanged),
      and the REDACTED envelope overwrites ``completed_node_outputs``; node
      markers (stall / agent-failure / session-lost evidence) are extracted
      from the RAW output before interception so redaction never blanks the
      failure-evidence path; input-point defs and unknown
      ``interception_point`` values are KEPT at the input pass (unknown values
      fail closed in strict validation)
      (`backend/src/farna/core/guardrails/output_intercept.py`,
      `backend/src/farna/core/pipeline_engine/executor.py`,
      `backend/src/farna/db/crud/run.py`)
      <!-- behaviour: guardrails-16 | tests: none -->
- [x] Destroy redaction mode (FAR-209 Track B): `mode: destroy` replaces each
      candidate - the detection regex's matches inside a string leaf (the
      untouched surroundings of a match stay readable), else the whole leaf -
      with a keyed HMAC token (`hmac-sha256:<digest>`) computed over the
      candidate plus a deployment-wide `guardrail_destroy_pepper` setting
      (keyed so tokens are deterministic and cross-referenceable but never
      reversible); a non-string leaf becomes one token over its compact JSON.
      Setting the pepper is mandatory: absent/empty yields a
      ``GuardrailRedactionMechanismError`` which the executor converts to a
      terminal block (fail closed) - never a masks-only fallback and never an
      unredacted persist
      (`backend/src/farna/core/guardrails/redaction_mode.py`)
      <!-- behaviour: guardrails-17 | tests: none -->
- [x] The applied guardrail config-as-code YAML carries an optional
      `autonomy_policy` block (ADR 062, FAR-1176): rolling/baseline window
      days, the four signal thresholds, the per-signal sample minimums, a
      cooldown and hysteresis gate count; it is validated/normalised, dumped
      in round-trip, excluded from the content hash while default (so
      pre-existing pins do not read as drift) and included once non-default,
      diffed as its own `autonomy_policy` change, pinned into the applied
      snapshot and restored by the drift-check hash so a pinned policy is not
      reported as drift
      <!-- behaviour: guardrails-18 | tests: backend/tests/unit/test_guardrail_config_autonomy_policy.py::test_autonomy_policy_is_part_of_the_pinned_snapshot_round_trip -->
- [x] In-loop guardrail escalation (FAR-1694 S3/S4): in the hosted
      `sandbox_agent` loop-intercept bridge a `before`-direction `escalate`
      verdict refuses the tool call, emits the typed
      `FARNA_CONTROL_BRIDGE_ESCALATED:` marker with dedicated exit code 4 and
      stops the loop; the host suspends ONLY on its own
      `LoopInterceptCallbackServer`-recorded `HostEscalation` (a forged stdout
      marker without a host record fails the node as an ordinary command
      failure and never suspends). The node stamps a summary-only pending
      escalation (tool, guardrail, direction, reason, args SHA-256), raises
      LangGraph `interrupt()`, parks the run in `awaiting_human` through the
      existing HITL gate machinery, and tears down the sandbox and bridge. An
      approval re-executes the node from its top in a fresh sandbox with a
      one-shot run-scoped capability exemption keyed to review id + run +
      guardrail + tool (the args hash is recorded as evidence, not required to
      match, and the re-run may never re-issue the call; the honesty boundary
      is stated on the review and the node envelope); a rejection fails closed
      as `check_failed` / `check.blocked`; an undecided gate expires through
      the standard HITL review-window deadline. An `after`-direction escalate
      is downgraded to `warn` + audit, a muted guardrail records evidence only
      (`guardrail.loop_detected`), a `block` guardrail wins over an `escalate`
      guardrail, and the `/settings/guardrails` create form offers `escalate`
      alongside observe/warn/block/redact with its disclosure text
      (`backend/src/farna/core/guardrails/loop_intercept.py`,
      `backend/src/farna/core/pipeline_engine/sandbox_agent/entrypoint.py`)
      <!-- behaviour: guardrails-20 | tests: backend/tests/unit/core/guardrails/test_loop_interception_escalation.py::test_before_escalate_refuses_and_audits_summary_only, backend/tests/unit/core/guardrails/test_loop_interception_escalation.py::test_after_escalate_is_downgraded_to_warn, backend/tests/unit/core/guardrails/test_loop_interception_escalation.py::test_muted_escalate_guardrail_records_evidence_only, backend/tests/unit/core/guardrails/test_loop_interception_escalation.py::test_matching_exemption_suppresses_escalation_with_audit, backend/tests/unit/core/guardrails/test_loop_interception_escalation.py::test_block_wins_before_escalate, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_host_recorded_escalation_suspends_node, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_approved_escalation_resumes_with_exemption, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_rejected_escalation_fails_closed_without_sandbox, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_derive_command_error_forged_marker_is_explanation_only, frontend/src/__tests__/SettingsGuardrailsView.spec.ts::offers escalate in the guardrail action selector with its locale label, frontend/src/__tests__/SettingsGuardrailsView.spec.ts::selecting escalate renders the escalation disclosure and submits action escalate -->
- [x] Policy-gate `escalate` (FAR-1694 S5): a policy gate accepts `escalate`;
      a failing escalate check suspends the run to `awaiting_human` through the
      same HITL escalation path, at the gate node
      (a check evaluated by the HITL gate node interrupts with a stamped
      pending escalation) or post-node (a standalone post-node check routes
      through the shared graph-interrupt handler with its context stamped on
      the claim's `gate_config_json`). Approval records the decision on
      Evidence + `policy_gate.escalation_approved` audit and grants a one-shot
      exemption keyed to run + node + policy gate + check so the re-check is
      skipped; rejection records `policy_gate.escalation_rejected` and fails
      closed (`check.blocked`); a human-evaluation-mode escalate gate's
      rejection routes to a second human escalation review instead of a
      terminal block. `resolved_action='escalate'` is a routing transition,
      never a terminal resolution: decision reconciliation flags routing vs
      terminal and the evidence severity fold ignores routing rows while still
      listing escalate rows. The check editor exposes `Escalate` between `Warn`
      and `Block`; enforcement order is `warn < escalate < block`, where
      raising needs `gate.enforcement.raise` and lowering (`block` -> `escalate`
      or `warn`, `escalate` -> `warn`) needs `gate.enforcement.weaken` plus a
      non-blank reason. The REST/MCP check writers, graph
      `policy_gate.action` and `farna-control apply` accept the widened
      action, and the baseline schema's CHECK constraints already carry it
      without a new migration
      <!-- behaviour: guardrails-21 | tests: backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_defined_escalate_outcome_raises_typed_escalation, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_undefined_escalate_outcome_fails_closed, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_approved_exemption_skips_the_escalate_check_before_compute, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_approved_records_evidence_and_audit, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_rejected_records_rejected_audit, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_action_ranks_raise_weaken_and_unknown, backend/tests/unit/core/check_engine/test_policy_gate_escalation.py::test_vocabulary_partitions_terminal_and_routing, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_failed_escalate_check_suspends_gate_node, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_approved_resume_records_exemption_and_fires_the_gate, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_rejected_resume_fails_closed, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_rejected_human_mode_escalate_suspends_escalation_gate, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_chain_end_suspends_post_node_escalation, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_approved_returns_exemption_state_update, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_rejected_terminalises_and_records, frontend/src/__tests__/CheckEditorViewPolicyGate.spec.ts::sends action escalate in the policy-gate payload when raising a warn gate, frontend/src/__tests__/CheckEditorViewPolicyGate.spec.ts::shows a required weaken-reason field for block to escalate and escalate to warn, frontend/src/__tests__/CheckListPolicyGateBadge.spec.ts::renders each policy-gate action with its own label and class -->

## Known Gaps

- **Correction is bounded single-node only** – the whole-pipeline feedback
  correction (`spawn_correction_run`) is a separate surface; this module never
  re-runs the pipeline.
- **Loop-interception covers Farna Control-hosted sandbox agent loops only** – the
  pre-execution/post-result bridge does not intercept tool calls issued inside
  external/unmediated runtimes.

## QA History
- 2026-10-01: **Improve Architecture product-map walk** – shipped the last
  tracked `feat-guardrails` deferral: the `/settings/guardrails` page now
  offers an admin-gated Import control wired to the existing
  `POST /api/v1/guardrails/config/import` surface (dialog + in-dialog error
  channel + success summary + list refresh), with vitest coverage in
  `SettingsGuardrailsView.spec.ts`. The manifest registry and this tracker
  both move to `status: covered`; the known-gap bullet about the missing
  in-page Import control is removed. The remaining known gaps (single-node
  correction, hosted-sandbox-only loop interception) stay acknowledged.
- 2026-09-29: **Improve Architecture product-map walk** – reconciled the
  tracker frontmatter `status:` with the manifest `feat-guardrails` registry:
  the entry now reads `status: partial` (matching the manifest's still-unchecked
  in-page Import-control deferral – cross-org inheritance itself now ships via
  the config-as-code import API, see 2026-09-28 below) instead of `covered`. The
  two layers previously disagreed on the same feature's coverage – a reader of
  the graph got the opposite answer from the machine layer Assistant reads from
  the manifest.
- 2026-09-28: **Improve Architecture product-map walk** – shipped the
  previously-deferred cross-org inheritance gap: added
  `POST /api/v1/guardrails/config/import` (admin-gated direct apply of an
  imported config YAML – e.g. another org's elevated export – stored as a
  clean applied snapshot), with integration tests (cross-org inheritance flow,
  idempotent re-import, replace-applied-directly, node-bound collision 409,
  permission gates) and four new BDD scenarios in `guardrail_config.feature`.
  The manifest `feat-guardrails` entry ticks the cross-org behavior; the
  remaining unchecked item / known gap is the missing in-page Import control
  on `/settings/guardrails`. Status stays `partial`.
- 2026-09-26: **Improve Architecture product-map walk** – sharpened the manifest
  `feat-guardrails` registry entry: the previously-vague "policy templates and
  cross-org inheritance are partially wired" gap is now split into what actually
  ships versus what is deferred. Policy templates ship as versioned policy packs
  (FAR-216): the `PolicyPack` / `PolicyControl` framework with fail-closed
  instantiation, the CI gate and warn-mode-first rollout (`core/guardrails/policy_pack.py`)
  plus the shipped SOC2 pack content (`core/guardrails/packs/soc2.py`), tested by
  `test_guardrail_policy_pack.py` / `test_guardrail_soc2_pack.py` – ticked. Cross-org
  guardrail inheritance remains unshipped – tracked as the unchecked deferral.
  Status stays `partial`.
- 2026-09-12: **product-map review pass** – registered the shared
  plan-entitlement gate surface (`components/FeatureGate.vue` + `LockIcon.vue` static
  testids `feature-gate*` / `lock-icon`) in the manifest `elements:` inventory for `/settings/guardrails`
  and wired the two components into the reverse testid-coverage guard
  (`test_mapped_route_elements_cover_owning_view_testids`), so the entitlement-card
  surface on those pages stays visible to Assistant's docs indexer / `/api/v1/manifest` and
  can no longer drift unguarded.

- 2026-09-11: **product-map review pass** – extended the reverse
  testid-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`) to
  `/settings/guardrails`: the whole-page view(s) `SettingsGuardrailsView.vue` render static `data-testid`s that the
  product map `elements:` inventory already documents, but the surface was not yet
  guarded against drift. The route now maps to its owning view so a newly shipped
  testid can no longer silently stay invisible to Assistant's docs indexer /
  `/api/v1/manifest`.

- 2026-09-08: **product-map review pass** – added the FAR-664
  newline-safe bridge handoff behavior + citation: the loop-intercept bridge
  receives the rendered agent command via a command file (`bash <file>` after
  `--`) instead of inline interpolation, so multi-line / post-heredoc
  statements can never escape guardrail interception; a command-file write
  failure fails open (bridge disabled for the node, plain command dispatches).
  Verified in `core/guardrails/loop_intercept.py` +
  `core/pipeline_engine/node_runner.py` and unit-covered in
  `tests/unit/pipeline_engine/test_node_runner_residual.py`.
- 2026-08-30: **product-map review pass** – new behavior
  tracker for the registered `feat-guardrails` manifest feature (route
  `/settings/guardrails`, previously absent from the feature graph and invisible
  to Assistant's docs indexer). Behaviors verified against
  `core/guardrails/*` (engine, config-as-code, loop-intercept, compensation,
  correction), `api/routes/guardrail_config.py`, the kill-switch + override +
  config unit/integration suites, and the `guardrails` / `guardrail_config` BDD
  features. Status: covered.

---
id: feat-hitl
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/hitl.py
  - backend/src/farna/api/routes/admin.py
  - backend/src/farna/core/hitl_manager/__init__.py
  - backend/src/farna/lifecycle.py
  - backend/src/farna/core/hitl_manager/deadline_warning.py
  - backend/src/farna/core/hitl_manager/expiry_job.py
  - backend/src/farna/core/hitl_manager/overdue_warning.py
  - backend/src/farna/core/hitl_manager/sweep_alarm.py
  - backend/src/farna/core/pipeline_engine/hitl_context.py
  - backend/src/farna/db/crud/hitl_review_config.py
  - backend/src/farna/core/run_context/autonomy.py
  - backend/src/farna/db/models/hitl_claim.py
  - backend/src/farna/core/guardrails/loop_intercept.py
  - backend/src/farna/core/check_engine/policy_gate_escalation.py
  - backend/src/farna/core/pipeline_engine/policy_gate_escalation.py
  - backend/src/farna/core/pipeline_engine/executor_parts/hitl.py
  - backend/src/farna/core/pipeline_engine/sandbox_agent/entrypoint.py
  - frontend/src/views/SettingsHitlReviewView.vue
  - frontend/src/components/HitlBriefing.vue
unit-tests:
  - backend/tests/unit/hitl_manager/test_hitl_manager.py
  - backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py
  - backend/tests/unit/pipeline_engine/test_executor.py
  - backend/tests/unit/core/guardrails/test_loop_interception_escalation.py
  - backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py
  - backend/tests/unit/core/check_engine/test_policy_gate_escalation.py
  - backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py
  - backend/tests/integration/test_hitl_resume_roundtrip.py
  - backend/tests/unit/hitl_manager/test_output_delivery_audit.py
  - backend/tests/unit/hitl_manager/test_overdue_warning.py
  - backend/tests/unit/hitl_manager/test_claim_expiry_job.py
  - backend/tests/unit/hitl_manager/test_sweep_alarm.py
  - backend/tests/unit/hitl_manager/test_deadline_warning.py
  - backend/tests/unit/hitl_manager/test_client_type_audit.py
  - backend/tests/unit/core/hitl_manager/test_hitl_jwt.py
  - backend/tests/unit/api/test_hitl_resilience.py
  - backend/tests/unit/api/test_rate_limit_hitl_review.py
  - backend/tests/unit/api/test_admin_hitl_review_window.py
  - backend/tests/unit/db/test_hitl_review_window_resolution.py
  - backend/tests/unit/pipeline_engine/test_node_runner_hitl.py
  - backend/tests/unit/pipeline_engine/test_hitl_context.py
  - backend/tests/unit/db/test_hitl_review_config.py
  - backend/tests/integration/test_hitl_review_window_terminalize.py
  - backend/tests/integration/test_hitl_deadline_warning.py
  - frontend/src/__tests__/SettingsHitlReviewView.spec.ts
  - frontend/src/__tests__/components/HitlBriefing.spec.ts
bdd:
  - backend/tests/bdd/features/hitl/claim.feature
  - backend/tests/bdd/features/hitl/approve.feature
  - backend/tests/bdd/features/hitl/reject.feature
  - backend/tests/integration/test_hitl_reject_bdd.py
  - backend/tests/bdd/features/hitl/deliver_manual.feature
  - backend/tests/bdd/features/hitl/manual_node.feature
  - backend/tests/bdd/features/hitl/gate_policies.feature
  - backend/tests/bdd/features/hitl/feedback_handler.feature
  - backend/tests/bdd/features/teams/team_hitl_review.feature
  - backend/tests/bdd/features/checks/conditional_hitl.feature
  - backend/tests/bdd/features/dashboard/hitl_trends.feature
  - backend/tests/bdd/steps/test_hitl.py
  - backend/tests/bdd/steps/test_conditional_hitl.py
  - backend/tests/bdd/steps/test_team_hitl_review.py
depends-on:
  - feat-audit
  - feat-teams
status: partial
---

# Human-in-the-loop (HITL) Gates & Review

A pipeline reaching a HITL review pauses and records a `HitlClaim`; a human
reviewer claims, approves, rejects, or delivers manual output at the gate, and
the run resumes through the decided path. Gates surface on per-run and
org-wide pending queues (`/settings/hitl-review`), claims carry short-lived
tokens so reviews are exclusive and safe, and every decision is audited.
`human_only` and team-scoped gates constrain who – or what (MCP/automation) –
may decide.

## Gate status projections

The run statuses a gate is actionable under, and the statuses a claim may acquire
from, are projections of the run-lifecycle transition table
(`backend/src/farna/lifecycle.py`), not hand-maintained sets:

- `HITL_CLAIMABLE_RUN_STATUSES` - exactly the `from_status` of a `claim_gate`
  transition (`awaiting_human`, `hitl_parked`); a parked run's gate stays open
  and claimable because park is not decide.
- `HITL_ACTIONABLE_RUN_STATUSES` - the claimable statuses plus where a claim
  leaves the run (`claimed`, `hitl_parked`), so every pending-gate surface lists
  the same population and an undecided gate on any other status is data rot.

`PIPELINE_CAPACITY_STATUSES` excludes both parked statuses: a run waiting on a
human does not execute. The claim route's fenced status flip also derives its
`allowed_from` guard from the same table (the sources of the `claim_gate` edges
into `claimed`), so an edge the table does not declare cannot be taken.

Because `claimed` IS capacity-holding (a reviewer holds the gate and the
committed decision resumes straight into execution), the REST claim route is
CAPACITY-ADMITTED: `evaluate_gate_claim_admission`
(`backend/src/farna/core/run_admission.py`) refuses a claim that would take the
pipeline past its `max_concurrent_runs` with a 409, rolls the whole claim
transaction back, and leaves the run `awaiting_human` with the gate still open
for a later claim once a slot frees. Claiming a `hitl_parked` run takes no slot
(the run stays parked) and is always admitted; a `claimed` run already holds its
slot. Without this check a reviewer claiming a gate could push a pipeline past
its cap (reproduced at cap 2 with three capacity-holding runs) - the same class
as the 2026-09-04 capacity incident.

`backend/tests/unit/core/test_run_lifecycle.py` and the stateful integration
test pin both projections, so a gate can never be listed as actionable while its
run is terminal, a decided gate always un-parks the run, and the pipeline's
capacity projection is never exceeded.

## Behaviors

- [x] A run reaching a HITL review edge creates a `HitlClaim` and pauses in
      `awaiting_human`
      <!-- behaviour: hitl-gates-01 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_create_gate_inserts_new_row, backend/tests/unit/pipeline_engine/test_executor.py::test_execute_sets_awaiting_human_on_node_interrupt -->
- [x] Pending-gate queues: `GET /api/v1/runs/{run_id}/hitl/pending` (per run)
      and `GET /api/v1/hitl/pending` (org-wide; viewer team-clamped, see below),
      gated by the `hitl.list`
      permission. The org-wide queue joins `runs` and lists only undecided
      gates whose run is in `awaiting_human`, `claimed`, or `hitl_parked` status
      – undecided
      gates on terminal runs are data rot, not pending work, and are excluded
      (FAR-612); the MCP `list_pending_hitl` tool applies the same
      actionable-status filter. The review UI renders a gate held by another
      session as read-only (claimed by \<user\> at \<time\>) and shows
      approve/reject only to the session holding that gate's claim token
      <!-- behaviour: hitl-gates-02 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_list_pending_returns_undecided_gates, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_list_pending_filters_to_actionable_run_statuses, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_list_pending_include_claimed_false_excludes_claimed_gates -->
- [x] HITL reads are viewer-level and team-membership bounded (PR #2552):
      `hitl.list` floors at `viewer`, but `hitl_claims` carries only the org-level
      RLS policy, so every REST list (per-run pending, org pending, org reviews) and
      the MCP `list_pending_hitl` / `list_hitl_reviews` / `get_hitl_review` (and the
      `modulo://runs/{run_id}/hitl/{review_id}` resource) apply
      `account_team_scope_clause(COALESCE(runs.owner_team_id,
      pipelines.owner_team_id), account_id)` for a viewer. Org-level rows stay
      visible; a team-private run's gates are visible only to a member of the owning
      team. `GET /runs/{run_id}/hitl/pending` answers 404, never a
      200-with-empty-gates cross-team existence oracle, for a run outside that
      boundary, and an MCP viewer read with no resolved account fails closed
      (`McpAuthContextError`) instead of degrading to an org-wide read
      (`backend/src/farna/api/routes/hitl.py`,
      `backend/src/farna/core/hitl_manager/__init__.py`,
      `backend/tests/unit/api/test_hitl_routes_coverage.py`,
      `backend/tests/unit/mcp/test_team_scope_enforcement.py`)
      <!-- behaviour: hitl-gates-03 | tests: backend/tests/unit/api/test_hitl_routes_coverage.py, backend/tests/unit/mcp/test_team_scope_enforcement.py -->
- [x] Claim is atomic – `claim()` issues a short-lived (15-minute) JWT
      `claim_token` scoped to run + gate + client; expired/invalid claim
      tokens are rejected. The three claim conflicts each return 409 with a
      distinct machine-readable problem type the frontend discriminates on by
      `type` rather than English prose (FAR-645): an already-claimed gate →
      `urn:problem:modulo:hitl_review_already_claimed`, an already-decided gate
      → `urn:problem:modulo:hitl_review_already_decided` (previously a generic
      500), and a run that is not claimable →
      `urn:problem:modulo:hitl_run_not_awaiting`. The run-status guard uses
      `HITL_CLAIMABLE_RUN_STATUSES` (`awaiting_human` or `hitl_parked` – a
      parked run's gate stays OPEN AND CLAIMABLE, park != decide, FAR-604 D2)
      and is enforced atomically with the claim UPDATE via a `runs` EXISTS
      predicate, so a run that goes terminal between the pre-check and the
      write is refused, a terminal run is never flipped to `claimed` by a
      stale gate (re-claim after expiry works: the expiry sweep resets the run
      back to `awaiting_human`) (FAR-612, FAR-645)
      (claim.feature, `test_hitl_manager`, `test_hitl_jwt`)
      <!-- behaviour: hitl-gates-04 | tests: backend/tests/bdd/features/hitl/claim.feature -->
- [x] Same-account re-claim (FAR-686 token recovery): a reviewer who reloaded
      the page may re-claim a gate they already hold, including during the
      claimed-but-undecided window when the run status itself is `claimed` –
      the EXISTS predicate carries a same-account `claimed` arm alongside the
      `HITL_CLAIMABLE_RUN_STATUSES` base, so the atomic guard and the
      pre-check cannot drift. Fresh and cross-account claims keep the strict
      data-rot guard (`test_hitl_manager` same-account re-claim cases)
      <!-- behaviour: hitl-gates-05 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_same_account_reclaim_issues_fresh_token, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_same_account_reclaim_team_scoped_gate, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_same_account_reclaim_on_claimed_run_succeeds -->
- [x] Approve resumes the run (`action: approved`, optional notes) – gated by
      `hitl.approve`; a claimed-by-other caller cannot approve
      <!-- behaviour: hitl-gates-06 | tests: backend/tests/bdd/features/hitl/approve.feature -->
- [x] Reject records the decision and resumes the graph with one of three
      dispositions (FAR-1487, single resolver `resolve_reject_disposition`):
      `route` when a reject route is wired (the gate's `reject_target` config
      or a reject-typed edge; the gate's router sends the rejected path to that
      target), `terminate` (the DEFAULT with no route) where a conditional edge
      whose router returns LangGraph `END` on a stamped rejection (the FAR-541
      gate-identity check) ends the run with the terminal `rejected` status and
      `error_code=hitl.rejected` (not `failed`, not `cancelled`), and `proceed`
      only when the gate explicitly sets `on_reject: proceed` (the pre-FAR-1487
      continue-along-the-normal-edge behavior). A reject route always wins; an
      automated `correction_target` wins over terminate
      <!-- behaviour: hitl-gates-07 | tests: backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_resolve_reject_disposition_precedence, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_terminate_router_ends_on_stamped_rejection, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_gate_with_explicit_proceed_keeps_plain_edge, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_gate_with_reject_route_still_routes, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_reject_valid_token_records_decision -->
- [x] The executor finalize downgrades a would-be `complete` to `rejected` only
      when BOTH the gate artifact (`result: rejected`, `reject_disposition:
      terminate`, this review_id) AND the committed `hitl_claims.decision =
      rejected` row agree - never on the agent's echo alone (END is a normal
      stream exit)
      <!-- behaviour: hitl-gates-08 | tests: backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_finalize_downgrades_complete_to_rejected_on_committed_human_rejection, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_finalize_keeps_complete_without_committed_rejected_claim -->
- [x] A coalesced-supersede system rejection (committed
      `decision_payload.reason` = the supersede marker with no deciding
      account) with no reject route and no `on_reject: proceed` ends `rejected`
      with `error_code=hitl.superseded`: silent (no failure alert), excluded
      from failure analytics, never advances a journey, and labelled
      "Superseded by a newer version" on the run list and run detail - never
      "Rejected by reviewer". A superseded run WITH a reject route still routes
      <!-- behaviour: hitl-gates-09 | tests: backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_finalize_labels_supersede_rejection_as_superseded_not_human_reject, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_rejected_runs_classify_excluded_with_their_own_reason, backend/tests/integration/test_hitl_resume_roundtrip.py::test_hitl_reject_supersede_ends_rejected_with_superseded_code -->
- [x] The reviewer briefing (`consequences.reject.disposition`) states the
      reject consequence in all three states (routes to X / ends the run /
      continues anyway); `on_reject` is validated at graph save (`terminate` |
      `proceed`) for edge-level and node-level gate configs
      <!-- behaviour: hitl-gates-10 | tests: backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_briefing_states_terminate_by_default, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_briefing_states_proceed_when_explicit, backend/tests/unit/pipeline_engine/test_hitl_reject_terminate.py::test_briefing_states_route_with_target_when_reject_target_set -->
- [x] Modify-then-approve applies the reviewer's modified output into state
      before resuming; missing/expired claim_token → 403/410, already-decided
      → 409 (`test_hitl_manager` approve-with-modification cases,
      `test_node_runner_hitl` modified-output resume cases)
      <!-- behaviour: hitl-gates-11 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_approve_with_modification_valid_token_and_audit, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_approve_with_modification_persists_modified_output_payload, backend/tests/unit/pipeline_engine/test_node_runner_hitl.py::test_hitl_review_resume_with_modified_output_writes_output_key -->
- [x] Modify-then-approve BDD surface: `POST
      /api/v1/runs/{run_id}/hitl/{review_id}/approve-with-modification` returns
      200 and resumes the graph with `action: approved` +
      `modified_output` when the reviewer holds a claim, 422 when the
      `claim_token` is missing (body validation), and 410 when it is expired
      (gate_policies.feature, `test_hitl_review_policies.py`)
      <!-- behaviour: hitl-gates-12 | tests: backend/tests/bdd/steps/test_hitl_review_policies.py, backend/tests/bdd/features/hitl/gate_policies.feature -->
- [x] `human_only` refusal BDD surface: a non-browser credential (API key)
      deciding a `human_only` gate receives a real 403 from the REST verdict
      (`human_only_denial` over a `{"human_only": true}` config resolved from
      the run), with the failure-isolated denial audit emission
      (gate_policies.feature, `test_hitl_review_policies.py`)
      <!-- behaviour: hitl-gates-13 | tests: backend/tests/bdd/steps/test_hitl_review_policies.py, backend/tests/bdd/features/hitl/gate_policies.feature -->
- [x] Overdue-warning BDD surface: `get_overdue_claims` reports held claims
      with `age_hours` and a `warning`/`escalated` status per the
      warning/escalation thresholds (gate_policies.feature,
      `test_hitl_review_policies.py`)
      <!-- behaviour: hitl-gates-14 | tests: backend/tests/bdd/steps/test_hitl_review_policies.py, backend/tests/bdd/features/hitl/gate_policies.feature -->
- [x] Deliver-manual / submit-manual validates reviewer-supplied output and
      passes it to the pipeline; manual output delivery is audited
      (deliver_manual.feature, `test_output_delivery_audit`)
      <!-- behaviour: hitl-gates-15 | tests: backend/tests/bdd/features/hitl/deliver_manual.feature -->
- [x] `human_only` gates refuse automation/MCP clients entirely – and every
      gate DEFAULTS to `human_only: true` (FAR-609): a gate config that omits
      the flag is human-only (fail-safe, not only the high-risk paths);
      opting out requires an explicit `human_only: false` write, which the
      gate-removal guard flags as a weakening change – for BOTH gate shapes:
      edge-level `hitl_review_config` AND FAR-402 node-level `hitl_config`
      (hitl nodes are matched by node id on graph save / snapshot rollback;
      a removed hitl node or an explicit `human_only: false` write on one is
      denied for non-privileged callers and audited for operator+). Legacy
      stored gates whose config lacks the flag become human-only under the
      default. Switching a gate TO `on_reject: proceed` (from `terminate` or
      unset) is likewise a weakening change on both gate shapes (FAR-1532) –
      it restores continue-on-reject – while changing away from `proceed` is
      not. Adding a truthy `correction_target` where none was set is the same
      weakening (FAR-1532): an automated correction wins over terminating, so
      it is the parallel vector for the exact continue-on-reject relaxation.
      Claim is human_only too – a non-browser credential can neither CLAIM
      nor decide a human_only gate (REST claim route + MCP `review_hitl`
      claim action both enforce it), and reject is NOT an agent escape
      hatch: reject requires a claim_token, so a non-browser principal
      cannot reach reject on a default-human_only gate either – only a
      principal already holding a claim (e.g. claimed before the policy
      change) can reject, and agent-only runs on default gates require
      browser-human intervention (intended policy) (team_hitl_review.feature,
      `test_mcp_security`, `test_mcp_runtime_tools`,
      `test_node_runner_hitl`). REST enforcement keys on the credential
      class: a principal is denied when it is an API key OR its JWT
      `client_kind` claim is not `browser` (FAR-634 – every access/refresh
      token carries `client_kind` stamped at mint time; legacy tokens without
      the claim decode as `browser`). MCP denies outright regardless of
      credential class. Every denial (REST + MCP) emits a warning log and the
      `hitl.human_only_denied` audit event, failure-isolated so an audit
      failure never changes the denial outcome. Honest limitation: agent
      sessions hold the admin password, so a password-minted JWT is
      indistinguishable from a browser login at issuance – the credential
      class is defense-in-depth, and the FAR-611 sweep alarm is the detective
      control (`test_hitl_resilience`, `test_mcp_runtime_tools`)
      <!-- behaviour: hitl-gates-16 | tests: backend/tests/bdd/features/teams/team_hitl_review.feature -->
- [x] The fired gate's config is stamped on the claim row at fire time – the
      executor's interrupt handler resolves the gate's `hitl_review_config` and
      writes it to `hitl_claims.gate_config_json` (migration 0195) inside the
      interrupt savepoint; a stamp failure is failure-isolated and the gate
      still fires with a NULL config (FAR-634). The human_only resolver reads
      the stamp FIRST – one claim-row lookup instead of walking snapshot
      edges → node configs → live edges – so gate policy is the graph state
      at fire time even if the pipeline is edited afterwards; the walk stays
      as the fallback for legacy rows (fired before the column existed) and
      never-fired gates, with the fail-closed unresolved semantics intact
      (`test_hitl_review_config`, `test_executor`)
      <!-- behaviour: hitl-gates-17 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_create_gate_stamps_gate_config_json, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_create_gate_without_stamp_leaves_gate_config_null -->
- [x] Team-scoped gates restrict claiming to members whose team role is
      `runner`/`operator` – otherwise `NotTeamMemberError` (`_TEAM_CLAIM_ROLES`)
      <!-- behaviour: hitl-gates-18 | tests: backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_team_member_can_claim, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_non_team_member_raises, backend/tests/unit/hitl_manager/test_hitl_manager.py::test_claim_team_viewer_role_denied -->
- [x] Stale gates warn their owners and expired claims are reset to unclaimed
      (`test_overdue_warning`, `test_claim_expiry_job`, `overdue_warning.py`,
      `expiry_job.py`)
      <!-- behaviour: hitl-gates-19 | tests: backend/tests/unit/hitl_manager/test_overdue_warning.py::test_returns_claims_older_than_warning_threshold, backend/tests/unit/hitl_manager/test_overdue_warning.py::test_escalates_claims_older_than_escalation_threshold, backend/tests/unit/hitl_manager/test_claim_expiry_job.py::test_expire_once_resets_stale_claims -->
- [x] Configurable HITL review window (FAR-1257, org tiering FAR-1269): the
      effective window resolves pipeline override
      (`pipelines.hitl_review_window_seconds`, CHECK 60..604800, also settable
      via `farna-control apply`) over the org default (`GET/PUT
      /api/v1/admin/org/hitl-review-window`, whole seconds 60..604800, an
      explicit null clears back to inheritance) over the instance default
      (`HITL_REVIEW_CANCEL_GRACE_SECONDS`). It is resolved ONCE at gate fire
      and stamped as the absolute `hitl_claims.terminalize_at`, so a later
      config change never moves a live gate's deadline; the
      dispatcher-reconcile terminalizer cancels the run at that deadline with
      raw cancel reason `hitl_review_expired` (classified into the
      `hitl_timeout` bucket by `core/pipeline_engine/classify.py`) instead of a
      generic cancel. The org control is deliberately NOT plan-gated: the
      `org-hitl-review-window` card on `/admin/org` renders outside the
      team_rbac FeatureGate and the route stays community-tier with an explicit
      `admin` role (`test_admin_hitl_review_window`,
      `test_hitl_review_window_resolution`, `test_hitl_review_window_terminalize`)
      <!-- behaviour: hitl-gates-20 | tests: none -->
- [x] Approaching-deadline warning (FAR-1270): while an undecided, unclaimed
      gate still has time left, the `hitl_deadline_warning` SAQ cron (every
      60s, unique) emails the same recipients the gate-fire alert uses
      (`hitl_email_alerts` subscribers holding `hitl.claim` whose per-user
      preference resolves TRUE for the pipeline) at a lead of
      `min(max(window / 2, 60s), window, 3600s)` before the deadline, so a
      human can act before the terminalizer cancels the run
      (`core/hitl_manager/deadline_warning.py`, `test_deadline_warning`,
      `test_hitl_deadline_warning`)
      <!-- behaviour: hitl-gates-21 | tests: none -->
- [x] Conditional HITL: a check condition decides whether a gate activates at
      run time (conditional_hitl BDD + `test_conditional_hitl`)
      <!-- behaviour: hitl-gates-22 | tests: none -->
- [x] Fire-time decision briefing: a fired gate captures a bounded, redacted
      context bundle on the claim row (`context_json`): the gate description,
      the JMESPath condition, the MATCHED condition value as PRIMARY evidence
      (FAR-688 – threaded from the gate node's interrupt payload; the
      regex-extracted artifact excerpts stay supplementary), the trigger kind
      (`condition` / `node` / `unknown` – never guessed when the snapshot
      cannot resolve the config), source node + label, bounded artifact
      summaries (marked when truncated), and the pipeline name. The review
      UI renders the bundle (`HitlBriefing.vue`), and every briefing surface
      resolves the description with ONE precedence rule: the fire-time
      captured description wins, the snapshot config is the fallback
      (FAR-613/FAR-688; `test_hitl_context`, `test_node_runner_hitl`,
      `test_executor`, `test_hitl_review_config`, `HitlBriefing.spec.ts`)
      <!-- behaviour: hitl-gates-23 | tests: none -->
- [x] The pipeline editor surfaces legacy gates whose descriptions predate
      the minimum in a dismissible banner (graph reads never hard-fail on
      them; the editor scans the loaded graph client-side and lists the
      offending edges/nodes) – and the MCP graph-write path keeps its narrow
      HITL-description check while deferring full validation (FAR-688;
      PipelineEditorView.spec.ts)
      <!-- behaviour: hitl-gates-24 | tests: none -->
- [x] Decisions and deliveries are audited (`hitl.output_delivered`,
      `hitl.claim_expired`) and feed the HITL effort-trends panel
      (`/api/v1/dashboard/trends`: hitl_volume, rejection_trend,
      decision/rejection/approval-time aggregates)
      <!-- behaviour: hitl-gates-25 | tests: none -->
- [x] Decision endpoints enforce per-action permissions
      (`hitl.claim`/`hitl.approve`/`hitl.reject`/`hitl.deliver_manual`/
      `hitl.list`) – a caller without the grant gets 403
      (`test_rate_limit_hitl_review`, `test_hitl_resilience`)
      <!-- behaviour: hitl-gates-26 | tests: none -->
- [x] Audit events carry the caller's client type when known (FAR-611):
      `hitl_claimed` / `hitl.output_delivered` / `hitl.output_modified` /
      `hitl.output_rejected` / `hitl.manual_delivery` gain `client_type`
      (`"browser"` for JWT logins via the principal's `via_api_key` marker,
      `"api_key"` for mk_ keys, `"mcp"` for the MCP surface); internal
      callers that cannot know the client omit the key
      (`test_client_type_audit`)
      <!-- behaviour: hitl-gates-27 | tests: none -->
- [x] Approve-sweep anomaly alarm (FAR-611): when one actor's committed
      decisions exceed 5 within 60 seconds AND span more than one pipeline,
      the decision path emits `hitl_approve_sweep_suspected` – an audit
      event and a fire-and-forget webhook dispatch whose `dispatch_event`
      also creates the in-app admin notification (hitl_overdue sibling
      pattern – the alarm writes the notification once, never twice)
      (`sweep_alarm.py`, `test_sweep_alarm`). Detection counts BOTH decision
      surfaces – `hitl.output_delivered` (approve) AND `hitl.manual_delivery`
      (a manual delivery resumes the run past the gate with caller-supplied
      output, the same sweep signal as an approve) – and keys off the audit
      chain (the only per-actor decision record – `hitl_claims.account_id` is
      NULLed at decision time), is failure-isolated (a broken alarm never
      fails the human's decision – the detection SELECT and the emission
      write each run inside a savepoint), and self-suppresses to at most one
      alarm per (org, actor) per hour via a bounded in-process marker (a
      deployment with more than one replica may therefore emit up to one alarm per replica
      per hour – bounded duplicates, the correct envelope for an anomaly page)
      <!-- behaviour: hitl-gates-28 | tests: none -->
- [x] HITL review actions are rate limited at 20/min per identity,
      AGGREGATE across runs, gates, actions, and both surfaces – the
      `/hitl/` review routes AND the approve-capable
      `/runs/{run_id}/manual/{review_id}/submit` route share one budget
      (FAR-611) – the bucket key normalizes the whole variable path tail,
      so the 2026-09-05 bulk sweep's per-gate bucket rotation cannot recur
      (`test_rate_limit_hitl_review` aggregate/throttle cases,
      `test_middleware_internals`)
      <!-- behaviour: hitl-gates-29 | tests: none -->
- [x] Escalation reviews (FAR-1694) use the existing HITL pause rather than a
      new run status: an in-loop guardrail escalation (a `sandbox_agent`
      `before`-direction `escalate` verdict) and a policy-gate escalation
      (gate-node or post-node `escalate` check) each record a `HitlClaim` and
      park the run in `awaiting_human` with a summary-only interrupt payload
      (tool / guardrail / direction / reason / args hash, or policy gate /
      check / node), holding no pipeline capacity slot (`awaiting_human` is
      outside `PIPELINE_CAPACITY_STATUSES`). Approving the escalation records
      the decision and resumes with a one-shot capability exemption for the
      guardrail + tool or policy gate + check (the gate-node re-check skips
      and the in-loop node restarts in a fresh sandbox); rejecting fails
      closed as `check_failed` / `check.blocked`; an undecided gate expires
      through the standard review-window deadline and the run is cancelled at
      it with raw cancel reason `hitl_review_expired` (classified into the
      `hitl_timeout` bucket). A snapshot-pinned policy-gate `escalate` stays
      governing: the pin resolver accepts `escalate` in the policy-gate action
      vocabulary (`warn` / `escalate` / `block`) instead of degrading it to the
      ungoverned warn fallback. The escalation review id is not topology-derived
      (`guardrail_escalation_*`, `policy_gate_escalation_node_*`,
      `policy_gate_escalation_post_*`), so no edge/node `hitl_review_config`
      resolves for it, but escalation reviews are gate-like
      (`is_escalation_review_id` / `is_gate_like_review_id`) and obey the
      default `human_only` rule: the executor stamps `human_only: true` on the
      escalation claim's `gate_config_json` at fire time (defaulted only when
      no explicit value is supplied), an unresolvable fired escalation review
      fails closed for non-browser credentials, and a non-browser credential
      cannot claim or approve an escalation review (REST and MCP share the
      resolver; MCP denies reject outright and REST reject requires a claim
      token a non-browser credential cannot obtain), while a browser JWT stays
      allowed. `required_team_id` still does not apply (no edge/node gate
      config and no team binding - escalation reviews are org-scoped) and
      `on_reject` does not apply (a rejection always fails closed). Claim-token,
      pending-queue, review-window and `hitl_awaiting` notification rules apply
      through the normal gate row
      (`backend/src/farna/core/pipeline_engine/executor_parts/hitl.py`,
      `backend/src/farna/db/crud/hitl_review_config.py`)
      <!-- behaviour: hitl-gates-30 | tests: backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_host_recorded_escalation_suspends_node, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_approved_escalation_resumes_with_exemption, backend/tests/unit/core/pipeline_engine/test_loop_escalation_suspension.py::test_rejected_escalation_fails_closed_without_sandbox, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_failed_escalate_check_suspends_gate_node, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_approved_resume_records_exemption_and_fires_the_gate, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_rejected_resume_fails_closed, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_chain_end_suspends_post_node_escalation, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_approved_returns_exemption_state_update, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_rejected_terminalises_and_records, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_guardrail_escalation_stamps_human_only_without_policy_context, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_guardrail_escalation_review_id_stamps_human_only_without_payload, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_escalation_stamp_fills_missing_human_only_and_preserves_explicit, backend/tests/unit/core/pipeline_engine/test_policy_gate_escalation_suspension.py::test_escalation_interrupt_creates_claim_row_with_human_only_stamp, backend/tests/unit/core/pipeline_engine/test_policy_gate_check_wiring.py::test_snapshot_pin_resolver_preserves_escalate, backend/tests/unit/core/pipeline_engine/test_policy_gate_check_wiring.py::test_pinned_escalate_reaches_escalation_suspend_and_writes_decision_row, backend/tests/unit/api/test_hitl_resilience.py::test_claim_stamped_escalation_api_key_denied, backend/tests/unit/api/test_hitl_resilience.py::test_claim_escalation_stamp_without_human_only_defaults_true_denied, backend/tests/unit/api/test_hitl_resilience.py::test_claim_unresolved_fired_escalation_api_key_denied, backend/tests/unit/api/test_hitl_resilience.py::test_approve_stamped_escalation_api_key_denied, backend/tests/unit/api/test_hitl_resilience.py::test_approve_unresolved_fired_escalation_api_key_denied, backend/tests/unit/api/test_hitl_resilience.py::test_claim_stamped_escalation_browser_jwt_allowed, backend/tests/unit/api/test_hitl_resilience.py::test_approve_stamped_escalation_browser_jwt_allowed, backend/tests/unit/db/test_hitl_review_config.py::test_recognizes_guardrail_escalation_ids, backend/tests/unit/db/test_hitl_review_config.py::test_recognizes_policy_gate_escalation_ids, backend/tests/unit/db/test_hitl_review_config.py::test_stamped_escalation_config_is_returned_for_both_families, backend/tests/unit/db/test_hitl_review_config.py::test_unstamped_escalation_config_resolves_none, backend/tests/unit/db/test_hitl_review_config.py::test_true_when_escalation_claim_row_exists, backend/tests/unit/db/test_hitl_review_config.py::test_false_when_escalation_claim_row_absent -->

## Known Gaps

- **`human_only` is enforced at the API/ViewModel layer, not in the HITL
  manager** – `HITLManager` records decisions without re-checking the flag, so
  a mislabelled caller outside the API boundary is the trust boundary.
- **Claim expiry runs on the SAQ worker cadence** – a held claim that expires
  between ticks stays claimed until the next `claim_expiry` sweep
  (`expiry_job.py`).

## QA History

- 2026-11-26: **Improve Architecture product-map walk** – bound twelve ticked
  but previously unbound behaviours to their existing, running tests:
  `hitl-gates-01` (gate creation + `awaiting_human` pause), `02` (pending-gate
  queues and the actionable-run-status filter), `05` (same-account re-claim),
  `06` (approve resumes, via `approve.feature`), `07`/`08`/`09`/`10` (reject
  dispositions, the finalize downgrade and supersede label, and the reviewer
  briefing), `11` (modify-then-approve into state), `17` (gate config stamped
  on the claim row), `18` (team-scoped claim roles) and `19` (overdue warnings
  and expired-claim reset). The `behaviour_bindings_baseline.json` ratchet
  shrinks by twelve entries (490 -> 502 bound) and no product code changed.

- 2026-09-29: **product-map review pass** – reconciled this tracker with the
  manifest `feat-hitl` behaviors: the configurable review window (FAR-1257 /
  FAR-1269: three-level resolution stamped once as `hitl_claims.terminalize_at`,
  `hitl_review_expired` cancel reason classified as `hitl_timeout`, org
  control on every tier) and the
  approaching-deadline warning cron (FAR-1270) both shipped without behavior
  lines here. Added them, cited `deadline_warning.py`, the org window route in
  `admin.py`, and the review-window/deadline unit and integration suites, and
  dropped a duplicate `hitl_review_config.py` frontmatter entry. Status:
  covered.

- 2026-09-17: **product-map review pass** – closed the "No
  executing BDD surface for modify-then-approve, `human_only` refusal, or
  overdue warnings" Known Gap: registered the new `gate_policies.feature`
  (scenarios in `test_hitl_review_policies.py`) into the executing BDD suite,
  driving the real `/approve-with-modification` route (200 with modified
  output in the resume payload, 422 without a claim token, 410 with an
  expired token), the real REST `human_only` denial verdict (an API-key
  principal deciding a human_only gate → 403), and the real
  `get_overdue_claims` aggregation (warning vs escalated status + age).
  `_ORPHANED_BDD_FEATURES` stays empty; the three behaviors are now
  BDD-covered as well as unit-covered. Status: covered.

- 2026-09-11: **product-map review pass** – registered the shared
  search-bar surface (`components/shared/FilterBar.vue` static testids
  `filter-bar-search` / `filter-bar-search-wrapper`) in the `/settings/hitl-review`
  manifest `elements:` inventory and wired the component into the reverse
  testid-coverage guard, so the HITL review search control the page ships stays
  visible to Assistant's docs indexer and `/api/v1/manifest`.

- 2026-09-11: **product-map review pass** – closed the
  `/settings/hitl-review` element-inventory drift for the shared gate-card
  surface: the page renders `hitl/HitlReviewCard.vue` (whose `hitl-gate-foreign-claim`
  state was never registered here) and the `HitlBriefing.vue` briefing embedded in
  the card. The shipped static testids (`hitl-gate-foreign-claim`, `hitl-briefing*`)
  are now registered on `/settings/hitl-review`, and
  `test_mapped_route_elements_cover_owning_view_testids` maps the route to the view
  plus `HitlReviewCard.vue` / `HitlBriefing.vue`, so a newly shipped gate/briefing
  testid can no longer drift invisible to Assistant's docs indexer / `/api/v1/manifest`.
- 2026-08-29: **product-map review pass** – new behavior
  tracker for the registered `feat-hitl` manifest feature (route
  `/settings/hitl-review`, previously absent from the feature graph).
  Behaviors verified against `api/routes/hitl.py`, `core/hitl_manager/*`,
  `core/run_context/autonomy.py`, and the HITL unit/BDD suites. Status:
  covered.
- 2026-08-30: **duplicate-entry reconciliation** – a parallel product-map walk
  had added a second `feat-hitl` tracker at `configure/hitl.md`, breaking the
  one-entry-per-feature invariant. This entry is the superset and is retained.
  The duplicate's only unique citation (`hitl/approval_gate.feature`) was *not*
  folded into `bdd:` here: that feature file ships but no step module registers
  it via `scenarios(...)`, so citing it would claim BDD coverage for scenarios
  that never execute. Status: covered.
- 2026-09-08: **product-map review pass** – registered the
  FAR-727 HITL review queue testids (`hitl-review-column-headers`,
  `hitl-review-node-name`, `hitl-review-pipeline-name`) in the manifest
  `/settings/hitl-review` `elements` list. They shipped in the view
  (`SettingsHitlReviewView.vue`) without a manifest entry, failing the reverse
  element-coverage guard (`test_mapped_route_elements_cover_owning_view_testids`);
  the elements list now covers the owning view's testids exactly. Status:
  covered.
- 2026-09-07: **product-map review pass** – closed the stale-BDD
  drift: removed the never-executed, superseded feature files
  (`hitl/approval_gate.feature` marked `@deprecated`, `hitl/human_only_gate.feature`,
  `hitl/modify_then_approve.feature`, `hitl/overdue_warning.feature`) and the
  byte-identical duplicate `check/conditional_hitl.feature` (the registered copy
  lives at `checks/conditional_hitl.feature`). The covered behaviors are
  unchanged; the architecture suite now guards against new orphaned `.feature`
  files (see `backend/tests/architecture/test_product_map_feature_gaps.py`).
  Status: covered.
- 2026-09-09: **FAR-688 (briefing follow-ups)** – the gate node now stamps the
  matched condition value into the interrupt payload and the briefing stores
  it as PRIMARY evidence (`condition_result`: expression, serialized redacted
  value, evaluated-at node); trigger inference never guesses `condition` for
  an unresolvable snapshot (`unknown` instead); description precedence unified
  context-first across REST + MCP via `hitl_review_config.resolve_gate_description`;
  artifact/condition-value truncation is marked; name fields bounded at 255;
  the editor renders the matched value, lists legacy description violations in
  a dismissible banner, and counts description length in code points
  (matching the backend); the MCP `update_pipeline_graph` narrow description
  check is kept with full-validation deferral documented. Status: covered.

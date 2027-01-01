---
id: feat-onboarding
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/onboarding.py
  - backend/src/farna/core/onboarding_jobs/preflight.py
  - backend/src/farna/binding_snapshot/onboarding_snapshot.py
  - frontend/src/components/onboarding/OnboardingModelStep.vue
  - frontend/src/components/onboarding/RunnerSelectionStep.vue
  - frontend/src/components/onboarding/OnboardingOutcomeResult.vue
  - frontend/src/components/onboarding/OnboardingNextSteps.vue
  - frontend/src/components/onboarding/OnboardingChangeFacts.vue
  - frontend/src/components/onboarding/onboardingOutcome.ts
  - frontend/src/components/onboarding/FirstRunWizardResultScreen.vue
unit-tests:
  - backend/tests/unit/api/test_onboarding.py
  - backend/tests/unit/api/test_onboarding_first_run.py
  - backend/tests/unit/api/test_onboarding_run_dispatch.py
  - backend/tests/unit/core/onboarding_jobs/test_runner_preflight.py
  - backend/tests/unit/core/binding_snapshot/test_onboarding_run_snapshot.py
  - backend/tests/unit/api/test_model_backend_health_check_classification.py
  - backend/tests/unit/api/test_library_onboarding_pipeline.py
  - backend/tests/unit/api/test_library_endpoint.py
  - frontend/src/__tests__/components/OnboardingModelStep.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardActionScreen.modelStep.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardModal.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts
  - frontend/src/__tests__/components/OnboardingOutcomeResult.spec.ts
  - frontend/src/__tests__/components/OnboardingNextSteps.spec.ts
  - frontend/src/__tests__/components/onboardingOutcome.spec.ts
  - frontend/src/__tests__/useFirstRun.spec.ts
  - frontend/src/__tests__/components/RunnerSelectionStep.spec.ts
bdd:
  - backend/tests/bdd/features/onboarding/sdlc_onboarding.feature
depends-on:
  - feat-model-backends
  - feat-schemas
status: covered
---

# Onboarding

First-run onboarding is a per-step readiness read plus a per-account wizard
dismissal. `GET /api/v1/onboarding/first-run` reports whether an active model
backend, a runnable pipeline and a successful terminal run exist, whether a
bundled runner is ready, which steps the caller can complete, and whether that
caller has dismissed the wizard. `POST /api/v1/onboarding/dismiss` records the
caller's own dismissal. The first-run wizard modal is the canonical first-run
surface, hosted by the authenticated shell on `/`, and it materialises its
pipeline through the library onboarding install
(`POST /api/v1/libraries/{primitive_id}/onboarding-pipeline`, FAR-2838). The
legacy six-action checklist routes and their frontend surfaces
(`/onboarding`, `OnboardingWizard`, `FirstRunFastPath`, `OnboardingBanner` and
`useOnboarding`) are retired; `/onboarding` redirects to `/`, and the
`OnboardingProgress` model and its migrations remain in the schema history
only. Two legacy rapid-start helpers remain live outside the first-run wizard
contract: `POST /api/v1/onboarding/seed-examples` and
`POST /api/v1/onboarding/starter-pipeline` (used by the e2e seeder).

## Behaviors

- [x] `GET /api/v1/onboarding/first-run` returns the per-step readiness contract
      (`model_backend_configured`, `pipeline_exists`,
      `successful_terminal_run_exists`, `runner_readiness`, `actionable_steps`,
      `dismissed`, `should_show`); it accepts a browser JWT or an `mk_` org API
      key under `pipeline.list` and refuses an unauthenticated caller
      <!-- behaviour: onboarding-01 | tests: backend/tests/unit/api/test_onboarding_first_run.py::test_first_run_readiness_returns_the_per_step_contract, backend/tests/unit/api/test_onboarding_first_run.py::test_first_run_readiness_requires_a_credential, backend/tests/unit/api/test_onboarding_first_run.py::test_first_run_readiness_accepts_an_api_key_credential -->
- [x] Readiness is derived from real organisation state: a failed first run never
      counts, a successful terminal run completes the step, an org without a
      model backend or pipeline reports those steps actionable, a deactivated
      model backend does not count, and another organisation's facts never count
      <!-- behaviour: onboarding-02 | tests: backend/tests/integration/test_first_run_readiness.py::test_a_failed_first_run_does_not_count_and_a_successful_run_completes_the_wizard, backend/tests/integration/test_first_run_readiness.py::test_another_orgs_facts_do_not_count -->
- [x] Runner readiness is an honest `ready` / `not_ready` / `unknown` answer built
      from the committed probe cache (never an invented green) and never gates
      the in-process first run, so a pristine install is still shown the wizard
      without a ready runner
      <!-- behaviour: onboarding-03 | tests: backend/tests/unit/api/test_onboarding_first_run.py::test_first_run_readiness_returns_the_per_step_contract, backend/tests/integration/test_first_run_readiness.py::test_pristine_install_is_shown_the_wizard_without_a_ready_runner, backend/tests/integration/test_first_run_readiness.py::test_runner_readiness_tracks_the_committed_probe_cache -->
- [x] `POST /api/v1/onboarding/dismiss` records the caller's own per-account
      dismissal, idempotent under concurrent requests via savepoint recovery; a
      viewer's dismissal never suppresses another member's wizard and each caller
      reads only their own dismissal through the readiness read
      <!-- behaviour: onboarding-04 | tests: backend/tests/unit/api/test_onboarding.py::test_dismiss_onboarding, backend/tests/unit/api/test_onboarding.py::test_record_dismissal_recovers_from_a_concurrent_unique_violation, backend/tests/unit/api/test_onboarding.py::test_record_dismissal_reraises_a_non_duplicate_integrity_error, backend/tests/integration/test_onboarding_dismissal.py::test_a_viewers_dismissal_does_not_suppress_the_owners_wizard, backend/tests/integration/test_onboarding_dismissal.py::test_each_caller_reads_only_their_own_dismissal_in_first_run, backend/tests/integration/test_onboarding_dismissal.py::test_the_owner_can_dismiss_their_own_wizard -->
- [x] `should_show` is true only when the caller can complete at least one
      outstanding step and has not dismissed the wizard; a caller who cannot
      complete any step is not shown the wizard
      <!-- behaviour: onboarding-05 | tests: backend/tests/unit/api/test_onboarding_first_run.py::test_first_run_readiness_preserves_a_hidden_wizard, backend/tests/integration/test_first_run_readiness.py::test_a_caller_who_cannot_complete_a_step_is_not_shown_the_wizard, backend/tests/bdd/features/onboarding/sdlc_onboarding.feature -->
- [x] The onboarding modal materialises the first pipeline through the library
      onboarding install (`POST /api/v1/libraries/{primitive_id}/onboarding-pipeline`),
      which creates the pipeline and returns the materialised facts plus the
      install readiness with each unmet requirement
      <!-- behaviour: onboarding-06 | tests: backend/tests/unit/api/test_library_onboarding_pipeline.py::test_creates_a_pipeline_and_returns_the_materialised_facts, backend/tests/unit/api/test_library_onboarding_pipeline.py::test_readiness_unmet_requirements_are_reported -->
- [x] The surviving onboarding routes run under org and user RLS
      (`set_rls_org` / `set_rls_user_context`): the first-run read is org-pinned
      and the dismissal read/write is isolated per (organisation, account),
      proven by the database RLS probe
      <!-- behaviour: onboarding-07 | tests: backend/tests/integration/test_onboarding_dismissal.py::test_onboarding_dismissal_rls_fails_closed_across_accounts, backend/tests/integration/test_first_run_readiness.py::test_another_orgs_facts_do_not_count -->
- [x] The demo account is seeded with its own dismissal so the demo viewer never
      sees the wizard, while a real organisation's member still reads dismissed
      false and sees the wizard
      <!-- behaviour: onboarding-08 | tests: backend/tests/unit/db/test_seed_demo.py::test_seed_demo_org_onboarding_is_dismissed_and_not_first_run, backend/tests/unit/db/test_seed_demo.py::test_demo_seed_does_not_dismiss_a_real_orgs_onboarding -->
- [x] `POST /api/v1/onboarding/seed-examples` (legacy rapid-start helper kept
      outside the wizard contract) creates the Truth Classifier schema + v1.0
      published definition, a Statement Input schema + version, an executable
      agent bound to the org's first model backend and an example pipeline
      interlinked with that agent; when the org has no model backend it refuses
      with 409 before any write
      <!-- behaviour: onboarding-09 | tests: backend/tests/unit/api/test_onboarding.py::test_seed_examples, backend/tests/unit/api/test_onboarding.py::test_seed_examples_no_model_backend, backend/tests/unit/api/test_coverage_batch5_routes.py::test_seed_requires_model_backend -->
- [x] `POST /api/v1/onboarding/starter-pipeline` (legacy rapid-start helper kept
      outside the wizard contract) creates a starter pipeline for the org and
      returns its id and name
      <!-- behaviour: onboarding-10 | tests: backend/tests/unit/api/test_onboarding.py::test_create_starter_pipeline -->

## Onboarding runner step, preflight and immutable run snapshot (FAR-3568)

`RunnerSelectionStep.vue` is the live runner step in `FirstRunWizardActionScreen`.
It reads the organisation's active org-visible environment profiles
(`GET /api/v1/environment-profiles`), reuses the first active profile or lets the
operator select another, and calls `POST /api/v1/onboarding/runner-preflight`
with the selected profile, the step's job, optional required capabilities, the
selected model backend id and optional source ref/SHA. The job's required runner
capability tokens and credential scopes are derived server-side from its
`JobKind` contract, so the selected job is enforced even when the caller sends no
required capabilities or credential scopes.

The preflight is implemented in `backend/src/farna/core/onboarding_jobs/preflight.py`
and reuses the existing workspace/runner contracts (`workspace_selection`,
`workspace_allowlist`, `configured_runner_providers`, `docker_engine_configured`,
`local_runner_status`, `execution_environment_capabilities`). It never falls back
to another profile or path and returns typed, path-free refusals (including the
dispatch-time Docker host-mapping and runner-user access checks):
`runner_profile_unavailable`, `unsupported_provider`, `runner_unavailable`,
`capability_not_approved`, `workspace_selection_unsupported`,
`workspace_path_not_allowed`, `workspace_folder_id_invalid`,
`workspace_host_mapping_invalid`, `workspace_host_mapping_mismatch`,
`workspace_host_mapping_unavailable`, `workspace_folder_not_allowlisted`,
`workspace_folder_unavailable`, `workspace_read_only_unsupported`,
`workspace_folder_not_accessible_to_runner`, `workspace_allowlist_unavailable`,
`model_unavailable`. Refusals are audited as
`onboarding_runner_preflight_refused` carrying only the job and error code (no
secrets, no host paths). Refusals that carry missing required capabilities or
credential scopes populate `missing_capabilities`. A ready answer renders the
"Ready to run" summary with the caller-supplied source ref/SHA rendered as
unverified (shape-checked, marked `supplied_unverified` rather than observed,
or "Not selected yet"), model identity/status, runner and workspace name/mode,
and the side-effect warning: a run creates a branch and can open a pull
request, and never merges. The step does not block the existing in-process
first run.

`POST /api/v1/runs` accepts an optional `Idempotency-Key` header and optional
`source` contract (`provider`, `repository`, `ref`, `commit_sha`). The key is
stored on the run's frozen pipeline snapshot `config_json` together with a
request fingerprint over the pipeline id, canonical `input_payload`, source
contract and work-item refs (never in `input_payload` or the agent input
context). A retry or double submit with the same key and the same fingerprint
converges to the same run and the same pipeline snapshot: the route takes a
transaction-scoped advisory lock scoped to the organisation and calling account
and returns the existing run. Reusing the key for a different pipeline,
`input_payload`, source contract or work-item refs is refused with 409
`idempotency_key_conflict`, audited as `onboarding_run_dispatch_refused` with
only the error code and bound to the run-triggered audit reason. The source
contract travels engine-side on the request session and is never read from
caller-controlled `input_payload`. Keyed creation and replay emit
`onboarding_run_dispatched` with only run id, pipeline id and the replayed flag;
a replay does not dispatch the run again.
The frontend `useFirstRun` keeps one key per attempt and clears it after a
terminal run so a deliberate re-run is a new run.

At run mint the immutable run contract snapshot is captured inside the existing
run binding snapshot's `execution_environment` slot
(`binding_config.onboarding_run_snapshot`) by
`backend/src/farna/binding_snapshot/onboarding_snapshot.py`: caller-supplied
source ref/SHA (shape-checked, marked `state: "supplied"` with `verified: false`
and never verified against the repository; unresolved when absent or malformed),
environment profile and runtime adapter digests, model backend identities with
identity digests, workflow snapshot version/pipeline/snapshot ids and connector
references. Unresolvable values are marked `state: "unresolved"` with a reason;
a `snapshot_digest` seals the content and the row inherits the run binding
snapshot's update-blocking immutability.

## Find a bug starter bundle (FAR-3562)

The versioned **Find and Fix a Bug** library collection (`onboarding-find-fix`
in `backend/src/farna/core/library_service/onboarding_find_fix.py`) is the
starter workflow for the "Find a bug" goal; wiring the onboarding "Find a bug"
card to it is tracked separately (FAR-3588). It carries a result schema, an
inline agent proposal output schema, a sandbox-agent pipeline template carrying
the `find-and-fix` onboarding policy and the collection entry with connector,
model-backend and sandbox-runner prerequisites. The job
(`backend/src/farna/core/onboarding_jobs/find_and_fix.py`) inspects the
selected forge repository or local host workspace, optionally focused by a bug
description, writes a failing test before the fix, implements the fix and
re-runs the test and checks. It leaves a reviewable change on a dedicated
branch, opens a pull request only when the selected forge capability and write
credentials permit, and otherwise reports the local branch and worktree path.
It never writes the default branch, merges, force-pushes or deletes user work.
A bounded time and cost budget applies; a no-confident-bug outcome is valid
with evidence; observed facts stay separate from agent claims; repository and
focus text is untrusted data; retries are idempotent for recorded run,
branch/push and PR operations. A run of the installed pipeline whose snapshot
carries the `find-and-fix` onboarding policy is dispatched by
`PipelineExecutor` into `execute_find_and_fix_job` through
`backend/src/farna/core/onboarding_jobs/find_and_fix_runtime.py`, with the
runtime refusing a workspace outside the organisation allowlist. A local
workspace checkout is required for every provider (the job runs tests and
commits there), test/check commands are validated against an executable and
argument allowlist and run under the OS sandbox with an explicit child
environment allowlist, the cost budget is enforced from the model backend's
reported token usage, and operation records are persisted in the run's node
output so a retry reuses them instead of duplicating a branch or pull request.
Pinned by
`backend/tests/unit/library_service/test_onboarding_find_fix_bundle.py`,
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix.py` and
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix_dispatch.py`.

## Review a PR starter bundle (FAR-3563)

The **Review a Pull Request** library collection (`onboarding-review-pr` in
`backend/src/farna/core/library_service/onboarding_review_pr.py`) is the
onboarding starter job for reviewing an existing pull request. It carries a
decision schema, a pipeline template with a manual placeholder node executed by
the `review-a-pr` onboarding policy, and the collection entry with connector and
model-backend prerequisites for GitHub, GitLab, Gitea and Bitbucket (Azure Repos
has no review-posting capability and is excluded). The job
(`backend/src/farna/core/onboarding_jobs/review_pr.py`) reads the selected pull
request's diff, relevant files and available checks through the shared
code-source contract, requires only the `pr.review` credential scope, produces
findings with file and line evidence and posts an approve, request-changes or
comment review once. A checks or per-file content read failure degrades to an
empty checks list or a skipped file with a log (hard per-file read failures are
recorded in evidence) so the review still proceeds, the changed-files prompt
section is bounded, and generated review text is masked so credential-shaped
values are not echoed. A review that
cannot be posted is preserved as `generated_not_posted` evidence and a retry
never posts a duplicate review. The executor dispatches a run whose snapshot carries the
`review-a-pr` onboarding policy into
`backend/src/farna/core/onboarding_jobs/review_pr_runtime.py` and validates the
placeholder node against the input schema bound to the selected job kind.
Pinned by
`backend/tests/unit/library_service/test_onboarding_review_pr_bundle.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr_runtime.py` and
`backend/tests/unit/core/onboarding_jobs/test_review_pr_dispatch.py`.

## Onboarding model step

The reusable model step (`frontend/src/components/onboarding/OnboardingModelStep.vue`)
reuses an active model backend silently with a compact summary and Change control,
shows the shared model-backend form only when no suitable backend exists (or after
Change), lists configured models with provider and model identity, and runs the
bounded `POST /api/v1/model-backends/{id}/health-check` before reporting the step
ready. Unhealthy results carry a `reason_code` (`invalid_credentials`, `rate_limited`,
`model_not_found`, `unreachable`, `timeout`, `unknown`; classified in
`backend/src/farna/model_backends/health.py`) and show specific recovery copy with
Retry and Choose another actions; `not_applicable` is shown truthfully as unverified.
The step is the live model UI in `FirstRunWizardActionScreen` (always rendered,
threaded from `FirstRunWizardModal`). The selected active backend id is carried through
the action screen and modal into `useFirstRun`, sent as `model_backend_id` on
`POST /api/v1/libraries/{id}/onboarding-pipeline`, validated server-side (same-org,
active, usable, typed `model_backend_not_found` / `model_backend_inactive` /
`model_backend_unusable` refusals, plus the existing
`model_backend_team_mismatch` 409 rule against the eventual pipeline/install owner)
and bound to the materialised agents.
`POST /api/v1/libraries/{id}/create-pipeline` accepts the same optional selection so
an organisation with several model backends can complete the companion-agent create
on the chosen backend instead of hitting `model_backend_choice_required`, and enforces
the same team-visibility rule before any write. Credentials stay out of emitted
events, URLs, logs and persisted onboarding state.

## Outcome-first result and next steps (FAR-3569)

`FirstRunWizardResultScreen.vue` composes reusable components on the live `/`
first-run surface: `OnboardingOutcomeResult.vue` (outcome headline, failure
recovery and the compact evidence row plus receipt expander),
`OnboardingChangeFacts.vue` (observed versus agent-reported change facts) and
`OnboardingNextSteps.vue` (the capability-aware "What shall we do next?"
panel). The pure derivation helpers live in `onboardingOutcome.ts`.

- Outcome state is derived from the existing `useFirstRun` phase and the
  observed run status (`deriveResultState`): a live `creating`/`running` phase
  never resolves to success, an actionable HITL status (`awaiting_human`,
  `claimed`, `hitl_parked`) renders the awaiting-human state, and terminal
  statuses map to `success`, `failed`, `cancelled` or `other`. `handed_off`
  keeps its own notice and live status.
- Success shows only present facts: an observed change outcome supplied by a
  future starter-job flow (`changeEvidence` prop; no current caller populates
  it) gives the change headline, a posted review alone gives "The review is
  ready", and everything else uses the generic run headline. The compact row
  shows status, usage, gates, check results summary and attested audit event
  count, and the agent output is labelled as reported by the agent.
  Agent-reported PR URLs from `run_classification.delivered_pr_urls` render in
  their own "Reported by the agent" block with a provenance qualifier, never
  mixed into observed facts and never switching the headline to a change claim;
  non-http(s) URLs are dropped. Observed change facts come only from
  `changeEvidence` and render only the present fields (changed files, branch,
  commit, worktree path, observed PR/MR URLs, posted review status/ID/URL).
  Every `:href` sink is filtered through the shared `safeExternalUrl` guard
  (`frontend/src/lib/safeUrl.ts`): only trimmed http(s) URLs render as links.
- Failure shows the observed reason, the last successful step derived from the
  run's recorded node outputs in snapshot graph order (`node_labels` +
  `outputs_json`), a logs link to `/runs/:id#run-detail-logs` (the execution
  trace card in `RunDetailView.vue` carries that anchor and the page scrolls to
  it after the async run load), Retry, Change setup (returns to the action
  screen) and View run details. Retry reuses the existing idempotent
  `useFirstRun.startFirstRun` path. A failed outcome that carries preserved
  change evidence keeps the observed change facts (branch, worktree path,
  changed files, PR/review links) visible beside the failure recovery actions.
- Evidence compact row plus a default-open `DataCard`/`Disclosure` receipt
  expander (run/pipeline receipt fields, per-field provenance, binding snapshot,
  attested audit line, check results and evidence-pack export) keeps the
  observed-versus-reported separation and never renders raw secrets.
- "What shall we do next?" offers the primary concrete outcome first (open PR/MR,
  open posted review, inspect local change, or open the run), then only options
  that actually exist: turn a posted review's findings into a fix (only when a
  posted review is present), onboarding job options only for `availableJobs`
  whose flow exists (none today; omitted rather than dead links or "coming
  soon"), run the same task again (non-failure terminal runs), view this run's
  evidence (opens and focuses the receipt expander), browse template pipelines
  (`/library`), System Maps only when the published-read feature
  (`system_maps_read`) is enabled, the plan is loaded, the caller holds
  `system_maps.read` and the shared release gate permits the route
  (`resolveSystemMapsReleased` in `stores/systemMaps.ts`, derived from the
  manifest `/system-maps` route visibility and shared with the sidebar/router),
  and Leave me to explore (the existing per-account
  `POST /api/v1/onboarding/dismiss`). A failed dismissal surfaces its error on
  the result surface and disables the action while in flight. The runner
  prerequisite gate stays inside the panel. No MCP-token, persona or
  knowledge-surface items are rendered.
- Every terminal failure status (`failed`, `check_failed`, `stalled`,
  `budget_exceeded`, `cost_ceiling_exceeded`, `router_no_match`,
  `compensation_failed`) derives the `failed` outcome and shares one failure
  reason (`resolveFailureReason`) between the rendered failure notice and the
  modal's assertive error live region.
- `FirstRunWizardModal.vue` passes `availableJobs` (normalized runnable goals
  from its existing prop, empty until the full flow lands in FAR-3588),
  `systemMapsAvailable` (from the plan store's `system_maps_read` flag, caller
  visibility and the shared release gate) and the dismissal state, and handles
  the result component's `change-setup`, `dismiss`, `start-job` and `fix-review`
  events. The review-fix next step keeps its intent distinct at the boundary:
  it emits a dedicated `fix-review` event carrying
  `{ intent: 'fix_review', goal: 'deliver_ticket', review }` (and does not emit
  `goal-continue`), so a consumer can distinguish it from a fresh deliver-ticket
  goal choice. The existing operator/admin eligibility and per-user dismissal
  semantics are unchanged.
- Wired by `frontend/src/__tests__/components/OnboardingOutcomeResult.spec.ts`,
  `frontend/src/__tests__/components/OnboardingNextSteps.spec.ts`,
  `frontend/src/__tests__/components/onboardingOutcome.spec.ts`,
  `frontend/src/__tests__/components/FirstRunWizardResultScreen.spec.ts`,
  `frontend/src/__tests__/components/FirstRunWizardModal.spec.ts` and the
  `run-detail-logs` anchor assertion in `frontend/src/__tests__/RunDetailView.spec.ts`.

## Reusable run directory selector

The environment-profile form and the onboarding Source step (FAR-3566) are the
production call sites of the reusable host run directory selection contract:

- `frontend/src/composables/workspaceFolderSelection.ts` exposes
  `useWorkspaceCapability()` (loads and retries
  `GET /api/v1/runners/workspaces/capability`; path-free folder summaries plus
  runner capability flags, never a host path), `supportsWorkspaceSelection()`
  (`local` and `runner_docker` only), `providerSupportsReadOnly()` and
  `workspaceSelectionIssue()` (the save-time guard that mirrors backend
  validation: unsupported provider with a selection, stale allowlist entry,
  missing on disk, read-only unsupported, unloaded/unverified capability).
- `frontend/src/components/runners/WorkspaceFolderSelector.vue` is the
  presentational control: it renders loading, error-with-retry, empty, stale,
  missing-on-disk, read-only-unsupported and selected-folder states and emits
  `update:modelValue` (folder id or `null`) and `retry`. Optional `label`, `help`,
  `emptyDescription` and `allowNone` props let a non-profile surface supply its
  own copy and require a folder choice; the profile form's defaults are unchanged.
- `EnvironmentProfileForm.vue` uses it for providers that support host run directory
  selection and persists/clears `config_json.workspace_folder_id` while
  preserving the rest of the stored config. Save-time create/update validation
  lives in `backend/src/farna/api/routes/environment_profiles.py` backed by
  `validate_profile_workspace_selection` in
  `backend/src/farna/core/workspace_selection.py`, returning typed path-free
  refusals.
- `SourceLocalWorkspace.vue` (FAR-3566) is the onboarding call site: it renders
  this selector with `providerType="local"`, `allowNone=false` and onboarding
  copy, and emits the local source selection (folder id, read-only flag, folder
  name) only when `workspaceSelectionIssue()` is clear.

## Onboarding source step (FAR-3566)

The reusable Source step answers "Where should the change happen?" and emits a
credential-free captured source selection for the goal flow (FAR-3588):

- `frontend/src/components/onboarding/OnboardingSourceStep.vue` is the reusable
  step. Props: `goal` (default `find_bug`) and `initialSelection` (a restored
  flow-state selection). Emits: `update:selection` with an
  `OnboardingSourceSelection` or `null`, and `update:ready` (true only when the
  selection is complete for the goal). The selection contract lives in
  `frontend/src/composables/onboardingSourceSelection.ts`: either a forge
  selection (`kind: 'forge'`, connector id, provider/connector type,
  repository/project, owner/workspace/project, branch/ref, optional pull/merge
  request number) or a local selection (`kind: 'local'`, allowlisted run directory
  folder id, read-only flag, folder name). No credential ever enters the
  selection.
- `frontend/src/components/onboarding/SourceForgeConnection.vue` guides a forge
  connection for the validated providers only (`github`, `gitlab`, `gitea`,
  `bitbucket`, `azure_repos`). Its logic lives in
  `frontend/src/composables/useSourceForgeConnection.ts`; the scope guidance,
  connect form and connection feedback are the child components
  `SourceForgeScopeSummary.vue`, `SourceForgeConnectForm.vue` and
  `SourceForgeConnectionFeedback.vue`. It shows the selected goal's logical
  pipeline job capability names (mirroring `allowed_scopes_for` in
  `backend/src/farna/core/onboarding_jobs/contracts.py`) clearly separated from
  a second list of the forge's own token scopes each connector needs (GitHub
  classic `repo`/`read:org` or fine-grained
  `contents:read`/`contents:write`/`pull_requests:write`; GitLab
  `read_api`/`write_repository`/`api`, where the connection check requires all
  three and `api` implies the other two, so `read_api` + `write_repository`
  alone is rejected; Gitea `read:user`/`read:repository`/`write:repository`,
  the scopes the connector operations need while the connection check verifies
  the account and repository read; Bitbucket repository and pull request
  read/write; Azure Repos PAT profile and code scopes), so the UI never presents
  logical capability names as grantable forge scopes. It reuses an existing
  active org-visible connector with
  credentials only after an explicit choice (never auto-binding one), discloses
  that a new connector is saved with `visibility: 'org'`, creates it through
  `POST /api/v1/connectors`, and runs the credential connection test through
  `GET /api/v1/connectors/{id}/health` followed by the FAR-3565 code-source
  descriptor (`GET /api/v1/connectors/{id}/code-source`). The descriptor's
  declared `capabilities` and native `terminology` drive the UI (no hardcoded
  provider branches for nouns or owner rules): the target picker receives them
  as props, scope labels use the descriptor nouns, and a goal/provider
  combination whose declared capabilities omit a required capability (for
  example Azure Repos for Review a PR, which excludes
  `post_pull_request_review`) renders an unsupported-capability notice naming
  the forge and goal instead of the job scopes/form and never emits a complete
  selection. A failed
  post-create health/descriptor check discards the just-created connector
  through `DELETE /api/v1/connectors/{id}` (best-effort with a console warning
  on failure) and returns to the connect form with the failure shown, so the
  corrected retry POSTs the fixed `Onboarding <provider>` name again without a
  409 name collision; when that cleanup delete fails, the connector stays the
  pending rotation target and the corrected retry updates its credentials with
  `PATCH /api/v1/connectors/{id}` instead. A 409 name collision is classified
  as `already_exists` with its own message. Connection testing, success and error
  feedback (with Retry and Change) render outside the connector-list loading or
  error gate, so a failed initial list load cannot hide connection feedback. A
  403 role refusal on connect shows a secret-free ask-admin state and clears the
  token input; tokens are never emitted, stored in the selection or placed in
  URLs/logs.
- `frontend/src/components/onboarding/SourceForgeTargetPicker.vue` (logic in
  `frontend/src/composables/useSourceForgeTargetPicker.ts`, manual fields in
  `SourceForgeTargetManualForm.vue`) lists repositories/projects, branches and
  open pull/merge requests through the FAR-3565 bounded code-source endpoints.
  It offers a manual owner/repository/ref fallback for every provider and a
  manual owner/repository/PR-number fallback for Review a PR, maps upstream
  failures to typed localized errors (`missing_access`, `missing_scope`,
  `rate_limited`, `not_found`, `unsupported`, `invalid_credentials`,
  `unreachable`, `invalid_input`, `already_exists`, `provider_error`; a connect
  403 is `role_refused`), and renders the provider's native terminology from the
  descriptor (or the declarative provider profile before connection). Owner
  fields and repository parsing are driven by the profile's `owner.kind`
  (owner/workspace/project/none) rather than per-provider branches.
- Restored selections: `OnboardingSourceStep.vue` captures `initialSelection` at
  setup and holds the `update:selection` null emit while a restored selection is
  pending (until the connector/folder restore settles or the selection resolves
  to non-null), so a binding parent that writes emitted values back — and the
  Change setup remount path — cannot wipe the restored owner/repository/ref/PR.
- `frontend/src/components/onboarding/SourceLocalWorkspace.vue` is the
  first-class local run directory option: it states the host-machine meaning
  honestly, renders the shared FAR-3557 selector and capability endpoint
  (`GET /api/v1/runners/workspaces/capability`), shows the selected folder name,
  default/read-only flags without host paths, and never uses a coming-soon
  teaser.
- Wiring: `FirstRunWizardActionScreen.vue` renders `OnboardingSourceStep` as a
  live non-gating step alongside `OnboardingModelStep` (the existing Simplest
  Workflow fast path remains runnable until FAR-3588 wires the full step order
  and dispatch). `FirstRunWizardModal.vue` passes `store.selectedGoal` and
  `store.selectedSource` and handles `source-change` by calling
  `store.setSelectedSource`; the store clears `selectedSource` on close and
  dismissal (`frontend/src/stores/onboardingFirstRun.ts`).
- Covered by `frontend/src/__tests__/components/OnboardingSourceStep.spec.ts`,
  `SourceForgeTargetPicker.spec.ts`, `SourceLocalWorkspace.spec.ts`,
  `frontend/src/__tests__/composables/onboardingSourceSelection.spec.ts` and
  `frontend/src/__tests__/runners/WorkspaceFolderSelector.spec.ts`.

## Known Gaps

- **No PRD section reference**: onboarding has no single PRD section mapped in code
  or ADRs.

## QA History

- 2026-12-28: **FAR-3566 onboarding source step**: added the reusable
  `OnboardingSourceStep` with the guided forge connection (validated forges,
  pipeline job capability names separated from the forge token scopes each
  connector needs, explicit reuse/org-visible disclosure, connection
  test, secret-free ask-admin state), the repository/branch/PR picker with
  manual fallbacks and typed localized errors, the first-class local run directory
  option using the FAR-3557 selector/capability contract, the captured-selection
  contract and `selectedSource` store state, and the live non-gating wiring in
  `FirstRunWizardActionScreen`/`FirstRunWizardModal`. Pre-PR review fixes:
  connection feedback renders outside the connector-list error/loading gate;
  a failed post-create health/descriptor check discards the unverified connector
  (falling back to `PATCH /api/v1/connectors/{id}` credential rotation when the
  cleanup delete fails) and 409 is classified as `already_exists`; restored
  selections are captured at setup and never wiped by
  the immediate null emit while restore is pending (including remount); the
  FAR-3565 descriptor's declared capabilities and terminology drive the picker,
  scope labels and goal/provider gating (Azure Repos cannot run Review a PR and
  emits no selection); and the large connection/picker components were split
  into child components and composables under the 400-line guideline. Second
  pre-PR review fixes: GitLab scope guidance states that `api` is required and
  `read_api` + `write_repository` alone is rejected; the Gitea note says those
  are the scopes connector operations need while the check verifies account and
  repository read; a superseded POST still cleans up (or records for PATCH
  rotation) the created connector instead of leaving an orphan; retry and change
  controls are suppressed while an unverified-connector cleanup delete is in
  flight; the token stays available so Retry after a post-create health failure
  is not a silent no-op; a late branch-list load preserves an explicitly
  selected PR target branch; entering manual ref mode copies the selected ref
  and manual prefill prefers the active manual ref; a transient connector-list
  or capability-load error no longer settles a pending restore to null; and the
  unsupported-capability notice names the forge and goal instead of raw
  capability ids. No backend route was added; the existing connector, FAR-3565
  code-source and FAR-3557 capability routes are reused.
- 2026-12-25: **FAR-3569 outcome-first result and next steps**: added the reusable
  `OnboardingOutcomeResult` and `OnboardingNextSteps` components on the live
  first-run result surface, the pure `onboardingOutcome.ts` derivations, the
  failure recovery actions (reason, last successful step, logs link, Retry,
  Change setup, View run details), the awaiting-human state and the
  capability-gated "What shall we do next?" panel (jobs only when available,
  System Maps only when enabled/available, posted-review fix action only when a
  review exists). The run detail execution-trace card gained the
  `run-detail-logs` anchor for the failure logs link. Existing tests were
  migrated in place and the new components are covered by unit specs.
- 2026-12-18: **FAR-3288 onboarding frontend retirement**: the legacy
  `/onboarding` wizard view, `FirstRunFastPath`, `OnboardingBanner` checklist
  and `useOnboarding` store were deleted with their specs, `/onboarding` now
  redirects to `/`, and the first-run wizard modal is the one canonical
  first-run surface. No surviving behaviour changed; the frontend tests in the
  tracker are unchanged.
- 2026-12-18: **FAR-3288 onboarding retirement**: the legacy six-action checklist
  routes were retired; the first-run wizard modal is the canonical first-run
  surface. The surviving wizard contract is the first-run readiness read and the
  per-account dismissal, re-bound to their unit, integration and BDD tests; the
  two rapid-start helpers stay for surviving legacy callers until the frontend
  retirement lands.
- 2026-12-02: **Improve Architecture product-map walk**: bound the seven ticked
  onboarding behaviours that carried `tests: none` to the proving tests that
  already exercise them. No product behaviour changed; the shrink-only baseline
  and generated unbound report were regenerated.
- 2026-09-25: **Improve Architecture product-map walk**: closed the last
  `feat-onboarding` partial: the "telemetry/opt-in preferences not wired into the
  wizard" gap was stale. The wizard shipped a Telemetry Opt-In step driving
  `GET`/`PUT /api/v1/admin/telemetry` with load/save/forbidden, error-envelope +
  retry, and skip coverage in `OnboardingWizard.spec.ts`. The manifest
  `feat-onboarding` status is now `covered`.
- 2026-08-28: **product-map review pass**: added this behavior-tracker
  for the registered manifest feature `feat-onboarding`, which previously had no
  `docs/product-map/` entry. Behaviors verified against `api/routes/onboarding.py` and
  `test_onboarding.py`. Status: covered.

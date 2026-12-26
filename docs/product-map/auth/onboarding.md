---
id: feat-onboarding
prd: N/A
adr: []
code:
  - backend/src/farna/api/routes/onboarding.py
  - frontend/src/components/onboarding/OnboardingModelStep.vue
unit-tests:
  - backend/tests/unit/api/test_onboarding.py
  - backend/tests/unit/api/test_onboarding_first_run.py
  - backend/tests/unit/api/test_model_backend_health_check_classification.py
  - backend/tests/unit/api/test_library_onboarding_pipeline.py
  - backend/tests/unit/api/test_library_endpoint.py
  - frontend/src/__tests__/components/OnboardingModelStep.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardActionScreen.modelStep.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts
  - frontend/src/__tests__/components/FirstRunWizardModal.spec.ts
  - frontend/src/__tests__/useFirstRun.spec.ts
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

## Known Gaps

- **No PRD section reference**: onboarding has no single PRD section mapped in code
  or ADRs.

## QA History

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

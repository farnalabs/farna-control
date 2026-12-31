---
id: feat-core-first-run-wizard
prd: N/A
adr: []
code:
  - backend/src/farna/core/first_run/reference_stack_wizard.py
  - backend/src/farna/api/routes/onboarding_reference.py
  - backend/src/farna/api/main.py
  - frontend/src/composables/useReferenceStackWizard.ts
  - frontend/src/components/onboarding/ReferenceStackWizard.vue
  - frontend/src/components/onboarding/FirstRunWizardActionScreen.vue
  - frontend/src/locales/en-US.js
  - frontend/src/lib/api/schema.ts
  - frontend/src/manifest.yaml
unit-tests:
  - backend/tests/unit/api/test_onboarding_reference.py
  - backend/tests/unit/api/test_onboarding_reference_stop_states.py
  - backend/tests/integration/test_onboarding_reference_e2e.py
  - backend/tests/architecture/test_first_run_wizard_copy.py
  - frontend/src/__tests__/useReferenceStackWizard.spec.ts
  - frontend/src/__tests__/components/ReferenceStackWizard.spec.ts
bdd: []
depends-on:
  - feat-onboarding
  - feat-core-workspace-rules
  - feat-core-run-binding-snapshot
status: covered
---

# First-run wizard over the Beta reference stack

The first-run wizard guides a new organisation through five buyer-facing setup
steps to one governed ticket-to-PR run:

1. Connections
2. Model routing
3. Workspace rules
4. Execution environment
5. Components

`GET /api/v1/onboarding/reference-stack` reports the five steps from the
organisation's real connected state together with each step's honest state
(`ready`, `needs_setup`, `unavailable`), a remedy when setup is needed, and
per-field provenance whose observed, derived, reported and unavailable classes
stay distinct. Connections require an organisation-visible tracker and source
host whose capability probe satisfies the required capabilities; a
team-private row never reads as ready, and the step summary and remedy name a
team-private or capability-missing connection instead of reporting that nothing
is connected. Model routing counts only organisation-visible active model
backends, matching the organisation-owned wizard pipeline. Execution
environment readiness agrees with `ready_to_run`: the step state and profile
name come from the same preferred organisation-visible profile the governed run
uses, falling through to a ready profile when a preferred one is unusable, and a
not-ready or unverified profile never reads ready and never sets
`ready_to_run`. A `local_docker` profile is not dispatch-capable, so it is
reported not ready with a remedy to switch to a dispatch-capable runner profile
rather than counted as ready. The Beta reference stack tuple is
`python-uv-pytest`; the manifest marks it `not_yet_supported`, so the preflight
reports that status and its packaging shape (`Linux amd64, Docker Engine,
Compose v2, one host, one runner`) rather than claiming support.

When any dispatch requirement is unmet, the preflight response carries one
`stop_state` with a single failure code, its one-sentence explanation and a
named remedy, computed from the same requirement vocabulary the run refusal
uses. The wizard stops at that requirement, shows the code, sentence and remedy,
and offers a re-check action, so the unmet requirement leaves no dead-end state;
every requirement condition (a missing, team-private or capability-missing
tracker or source host, missing model routing, a missing or team-private runner
profile, and a not-ready runner environment) maps to exactly one code, one
sentence and one named remedy.

`POST /api/v1/onboarding/reference-stack/run` requires a `repository_path` and
probes it against the reference stack tuple with the repository probe before any
requirement resolution or run creation. A declined probe refuses with HTTP 409
carrying `first_run.reference_stack.repository_probe_declined`, the named
decline reason as its one-sentence explanation and a remedy naming the stack,
and creates no pipeline, snapshot, delivery or run. The wizard runs the
repository probe first and stops with the decline reason without requesting a
run when it declines, so an unsupported repository never claims support.

`POST /api/v1/onboarding/reference-stack/run` validates and trims the ticket
reference, repository, base branch and repository path before any write, canonicalises the
ticket reference (so `far-3388` or `FAR 3388` replay the same canonical
`FAR-3388` delivery), and refuses blank, unusable or non-canonicalisable input
with HTTP 422 and no pipeline, snapshot or run created. It starts one governed
ticket-to-PR run against the real tracker and source-host connections. A missing
connection or environment profile, a team-private connector or environment
profile (the wizard pipeline is organisation-owned), an inactive or
team-private model backend, a not-ready runner environment or a wizard pipeline
that collides with a non-organisation pipeline, is archived or is paused is
refused with HTTP 409 carrying a typed error code and remedy. Identical
requests serialise on a Postgres advisory lock keyed on the canonical ticket
reference and repository so concurrent duplicates create one run, while pipeline
and snapshot allocation serialise per organisation so concurrent
different-ticket requests share one pipeline with distinct snapshot versions.
The connector hub stays open for the duration of the governed run. After the
loop completes the wizard run is terminalized (`complete` on success, `failed`
with the error code on failure) so the run record agrees with the receipt and
never matches the pending-run sweeps. A pending delivery left by an earlier
failed attempt is resumed and reconciled on retry instead of refused. The
reference stack tuple is frozen into the run record at mint and the receipt
carries the run's snapshot identity, its policy decisions and the per-field
provenance of the recorded facts (including `repository` and the frozen
`stack_tuple`), labelling the outcome with the method that actually produced
it.

## Behaviors

- [x] WIZ-01: The first-run wizard shows five guided setup steps in buyer-facing language (Connections, Model routing, Workspace rules, Execution environment, Components), each carrying an honest state (ready, needs_setup or unavailable), a remedy when setup is needed and its per-field provenance, computed from the organisation's real connected state over the Beta reference stack tuple python-uv-pytest which is reported as not yet supported with its packaging shape rather than claimed supported
      <!-- behaviour: first-run-wizard-01 | tests: backend/tests/unit/api/test_onboarding_reference.py::test_preflight_ready_facts_produce_five_ready_steps_and_allow_the_run, backend/tests/unit/api/test_onboarding_reference.py::test_needs_setup_facts_name_a_remedy_for_every_incomplete_step, backend/tests/unit/api/test_onboarding_reference.py::test_route_preflight_returns_the_five_step_contract, backend/tests/architecture/test_first_run_wizard_copy.py::test_first_run_wizard_copy_carries_no_excluded_buyer_term, frontend/src/__tests__/components/ReferenceStackWizard.spec.ts::renders the five buyer-facing setup steps with their state and provenance -->
- [x] WIZ-02: The first-run wizard starts one governed ticket-to-PR run from a ticket reference, repository and base branch against the real Linear tracker and GitHub source-host connections, refuses with a typed remedy when a required connection or environment setup is missing, is idempotent on repeat submission, records the run's snapshot identity and policy decisions, and renders the receipt with observed, derived, reported and unavailable provenance classes labelled rather than collapsed
      <!-- behaviour: first-run-wizard-02 | tests: backend/tests/integration/test_onboarding_reference_e2e.py::test_wizard_preflight_and_governed_run_produce_one_receipt_with_provenance, backend/tests/integration/test_onboarding_reference_e2e.py::test_wizard_run_refuses_a_missing_connection_without_creating_a_run, backend/tests/unit/api/test_onboarding_reference.py::test_route_run_round_trips_the_receipt_contract, backend/tests/unit/api/test_onboarding_reference.py::test_route_run_refuses_a_missing_connection_with_a_named_error_and_remedy, frontend/src/__tests__/components/ReferenceStackWizard.spec.ts::submits trimmed run inputs and renders the provenance-labelled receipt -->
- [x] WIZ-03: Each unmet dispatch requirement stops the first-run wizard with one clear failure code, its one-sentence explanation and a named remedy, and the stop state offers a re-check action so no dead-end state exists
      <!-- behaviour: first-run-wizard-03 | tests: backend/tests/unit/api/test_onboarding_reference_stop_states.py::test_each_unmet_dispatch_requirement_yields_one_code_sentence_and_named_remedy, backend/tests/unit/api/test_onboarding_reference_stop_states.py::test_met_requirements_leave_no_stop_state_and_allow_the_run, frontend/src/__tests__/components/ReferenceStackWizard.spec.ts::stops with the failure code and one sentence and named remedy for every unmet requirement and offers a re-check action -->
- [x] WIZ-04: A declined repository probe shows its named decline reason and stops setup without creating a run or claiming support, and the run endpoint refuses a declined repository before resolving any requirement or creating a run
      <!-- behaviour: first-run-wizard-04 | tests: backend/tests/unit/api/test_onboarding_reference_stop_states.py::test_repository_probe_declines_loudly_for_an_unsupported_repository, backend/tests/unit/api/test_onboarding_reference.py::test_route_run_refuses_a_declined_repository_probe_before_resolving_or_creating_a_run, backend/tests/integration/test_onboarding_reference_e2e.py::test_wizard_run_refuses_a_declined_repository_probe_without_creating_a_run, frontend/src/__tests__/components/ReferenceStackWizard.spec.ts::stops and shows the decline reason without creating a run when the repository probe declines -->

## Known Gaps

- The Beta reference stack tuple `python-uv-pytest` is recorded in the version
  manifest as not yet supported; the wizard reports that status honestly.
- The Playwright end-to-end spec for this surface is validated in CI, not in a
  workstation run without a browser.

## QA History

- 2026-12-28: Added the first-run wizard preflight and governed run endpoints,
  the buyer-facing setup surface with provenance-labelled receipt, the copy
  architecture check and the product-map entry.
- 2026-12-28: Enforced the shared team-visibility predicates on connector and
  environment-profile selection, aligned preflight readiness with run
  enforcement (including model routing and a ready execution environment),
  validated and trimmed run inputs before any write, serialised duplicate runs
  on a Postgres advisory lock and widened the copy check to every backend,
  component, composable and refusal surface.
- 2026-12-28: Terminalized the wizard run after the governed loop, resumed
  pending deliveries on retry, derived execution-environment readiness from the
  same preferred profile the run uses, applied model-backend team visibility,
  kept the connector hub open through execution, serialised per-organisation
  pipeline and snapshot allocation, hardened the buyer-copy check for
  separator-variant terms and generated schema descriptions, and added the
  ReferenceStackWizard view to the product-map consistency guard.
- 2026-12-28: Canonicalised the ticket reference before the advisory lock,
  delivery lookup and run creation; reported `local_docker` profiles as not
  dispatch-ready with a remedy; froze the reference stack tuple into the run
  record and added `repository` and `stack_tuple` receipt provenance; surfaced
  team-private and capability-missing connections in the preflight summary;
  refused colliding, archived and paused wizard pipelines with typed errors;
  and widened the buyer-copy check to the action screen, field provenance view
  and shared locale blocks.
- 2026-12-31: Added the single requirement stop state for every unmet dispatch
  requirement with one failure code, one sentence and a named remedy plus a
  re-check action, separated the refusal sentence from its named remedy without
  changing the problem-detail extension shape, required and enforced the
  repository probe on the governed run endpoint so a declined probe creates no
  run, and bound the new interface and negative tests to the product map.

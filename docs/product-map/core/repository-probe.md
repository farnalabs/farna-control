---
id: feat-core-repository-probe
prd: 7.2
adr: []
delivery-tasks: []
code:
  - backend/src/farna/core/repository_probe/
  - backend/src/farna/api/routes/onboarding.py
  - backend/src/farna/version_manifest/manifest.yaml
  - frontend/src/components/onboarding/FirstRunWizardActionScreen.vue
  - frontend/src/locales/en-US.js
unit-tests:
  - backend/tests/unit/core/repository_probe/test_repository_probe.py
  - backend/tests/unit/api/test_onboarding_repository_probe.py
  - backend/tests/architecture/test_repository_probe_copy.py
  - backend/tests/architecture/test_typescript_supported_stack.py
  - frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts
bdd: []
depends-on:
  - feat-core-capability-manifest
  - feat-core-ci-cell-matrix
status: covered
---

# Repository Probe for Named Stack Tuples

The repository probe answers one question for a named supported stack tuple:
does this repository match the tuple, and if so which toolchain, lint and test
commands can be discovered from its own configuration files? It never guesses
and never claims support for a repository outside the named tuples. The probe is
implemented for the Beta proof tuple `python-uv-pytest` (which the version
manifest lists as not yet supported until its passing end-to-end proof cell is
recorded, with its exact versions and support window recorded from the
repository pins) and for the supported v1 tuple `typescript-pnpm-vitest`, which
inspects `package.json`, `pnpm-lock.yaml`, `tsconfig.json`, the eslint config
files and the vitest config files, requires TypeScript linkage (a `typescript`
package dependency or `tsconfig.json`) and discovers the pnpm toolchain, vitest
test and eslint lint commands. Infra-only core surface with a first-run wizard
step on `/`. `POST /api/v1/onboarding/repository-probe` remains the probe
surface for the first-run wizard; the reference stack wizard's governed run
endpoint requires the repository path and re-runs the probe before any
requirement resolution or run creation, refusing a declined repository with
`first_run.reference_stack.repository_probe_declined`.

## Behaviors

- [x] The probe passes for the named `python-uv-pytest` tuple only when the repository declares uv, pytest and ruff, discovering the toolchain, test and lint commands from repository files with each command recorded as derived provenance and observed evidence, never as observed or estimated
      <!-- behaviour: repository-probe-01 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_passes_and_records_discovered_commands_with_provenance, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_discovers_commands_from_tool_uv_pytest_ini_and_ruff_toml, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_discovers_dot_ruff_and_optional_and_dev_dependency_groups, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_handles_a_non_table_tool_section -->
- [x] The probe declines loudly with a named reason when a recognised repository is missing the uv toolchain, pytest test tooling or ruff lint tooling, and records no commands instead of guessing
      <!-- behaviour: repository-probe-02 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_declines_with_named_reason_when_uv_toolchain_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_declines_with_named_reason_when_pytest_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_declines_with_named_reason_when_ruff_is_missing -->
- [x] An unrecognised repository, an invalid `pyproject.toml`, an unreadable or oversized `pyproject.toml` and a probe file resolving outside the repository decline with named reasons instead of claiming support
      <!-- behaviour: repository-probe-03 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_unrecognised_repository_declines_with_named_reason, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_invalid_pyproject_declines_with_named_reason, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_unreadable_pyproject, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_oversized_pyproject, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_ignores_a_probe_file_whose_resolve_fails, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_ignores_a_probe_file_resolving_outside_the_repository -->
- [x] Only declared stack tuples are accepted: an unknown stack id declines with `unknown_stack` and a declared tuple without a probe implementation declines with `stack_not_supported`, with no generic fallback probe
      <!-- behaviour: repository-probe-04 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_unknown_stack_declines_with_named_reason, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_declared_stack_without_a_probe_declines_with_named_reason, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_unknown_stack_before_reading_files -->
- [x] The path helper probes a real repository directory, declines a missing directory or empty path, and enforces the configured probe root containment
      <!-- behaviour: repository-probe-05 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_probes_a_real_directory, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_missing_directory, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_empty_path, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_enforces_configured_base_root -->
- [x] The probe result models reject inconsistent provenance and outcome fields, including observed or mismatched command provenance, missing evidence, a pass carrying a decline reason and a decline carrying commands
      <!-- behaviour: repository-probe-06 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_discovered_command_rejects_inconsistent_provenance, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_pass_result_rejects_inconsistent_fields, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_decline_result_rejects_inconsistent_fields -->
- [x] `POST /api/v1/onboarding/repository-probe` requires the operator-level `pipeline.create` permission, returns the pass or named decline result for the wizard, validates the request body and enforces the configured probe root
      <!-- behaviour: repository-probe-07 | tests: backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_returns_pass_for_a_matching_repository, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_returns_named_decline_for_an_unrecognised_repository, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_enforces_the_configured_probe_root, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_requires_a_credential, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_refuses_a_viewer, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_validates_the_request_body -->
- [x] The first-run wizard shows the named decline reason and stops without creating a run when the repository probe declines, shows discovered commands with provenance labels when it passes, and surfaces a probe failure without claiming a pass
      <!-- behaviour: repository-probe-08 | tests: frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::stops the wizard and shows the decline reason when the repository probe declines, frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::shows discovered commands with provenance when the repository probe passes, frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::shows the repository probe error and does not claim a pass when the probe request fails, frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::shows the generic repository probe error when the probe returns no data, frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::shows the repository probe error when the probe request throws, frontend/src/__tests__/components/FirstRunWizardActionScreen.spec.ts::clears a previous decline when the repository path changes -->
- [x] An architecture copy check rejects arbitrary repository support wording in buyer-facing copy and templates, with a negative control proving the detector fails on the forbidden wording
      <!-- behaviour: repository-probe-09 | tests: backend/tests/architecture/test_repository_probe_copy.py::test_buyer_facing_copy_makes_no_arbitrary_repository_support_claim, backend/tests/architecture/test_repository_probe_copy.py::test_detector_flags_arbitrary_repository_support_phrases -->
- [x] The probe passes for the named `typescript-pnpm-vitest` tuple when the repository declares TypeScript linkage (a `typescript` package dependency or `tsconfig.json`), pnpm (a `packageManager` pnpm entry or `pnpm-lock.yaml`), vitest and eslint, discovering the pnpm toolchain, vitest test and eslint lint commands with each command recorded as derived provenance and observed evidence, and probes the committed TypeScript fixture and the real frontend repository end to end
      <!-- behaviour: repository-probe-10 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_passes_and_records_discovered_commands_with_provenance, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_discovers_commands_from_config_files_without_lockfile, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_discovers_dependency_evidence_from_package_dependency_sections, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_accepts_a_tsconfig_without_a_typescript_dependency, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_probes_a_real_typescript_directory, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_returns_pass_for_a_typescript_repository, backend/tests/architecture/test_typescript_supported_stack.py::test_typescript_pnpm_vitest_supported_stack_end_to_end -->
- [x] The probe declines the named `typescript-pnpm-vitest` tuple with a named reason and no discovered commands when `package.json` is missing or invalid, TypeScript linkage is absent (declined as `repository_unrecognised` naming the missing `typescript` dependency and `tsconfig.json`), pnpm is not declared, vitest is not declared or eslint is not declared, and records the unreadable and oversized `package.json` declines
      <!-- behaviour: repository-probe-11 | tests: backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_unrecognised_package_json, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_with_named_reason_when_typescript_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_with_named_reason_when_pnpm_toolchain_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_with_named_reason_when_vitest_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_when_only_a_plain_vite_config_is_present, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_declines_with_named_reason_when_eslint_is_missing, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_typescript_probe_ignores_non_object_dependency_shapes, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_unreadable_typescript_package_json, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_oversized_typescript_package_json, backend/tests/unit/core/repository_probe/test_repository_probe.py::test_probe_repository_path_declines_a_javascript_directory_without_typescript, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_returns_named_decline_for_a_typescript_repository_without_package_json, backend/tests/unit/api/test_onboarding_repository_probe.py::test_repository_probe_returns_named_decline_for_a_javascript_repository_without_typescript -->

## Known Gaps

- The probe is implemented for the Beta proof tuple `python-uv-pytest`, while the version manifest still lists that tuple as not yet supported until its passing end-to-end proof cell is recorded.

## QA History

- 2026-12-21: Added the named-stack repository probe, the wizard probe endpoint and the first-run wizard decline/pass surface, with unit, route, architecture copy and frontend tests. Updated the version manifest's recorded probe and declined outcomes for `python-uv-pytest` without claiming the tuple as supported.
- 2026-12-25: Added the `typescript-pnpm-vitest` probe passes and named declines (STACK-05): `package.json` packageManager/lockfile pnpm detection, TypeScript linkage detection from a `typescript` dependency or `tsconfig.json` with the named `repository_unrecognised` decline explaining the missing linkage when absent, vitest and eslint dependency or config detection, pnpm/vitest/eslint command discovery with derived provenance and observed evidence, and unreadable or oversized `package.json` declines.

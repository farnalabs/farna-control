# Mocked E2E screenshot captures (FAR-3544)

The manual workflow `.github/workflows/e2e-screenshot-captures.yml` produces
deterministic screenshots of a small set of core Farna Control UI workflows so
the first-run experience can be inspected without running a Farna Control
instance. It runs only against the local mocked Playwright target and never
touches a deployed instance.

## Dispatch the workflow

The workflow is `workflow_dispatch`-only. Trigger it from the GitHub Actions UI
or with GitHub CLI:

```
gh workflow run e2e-screenshot-captures.yml --ref main
```

Find the latest run:

```
gh run list --workflow e2e-screenshot-captures.yml --limit 1
```

## What it produces

Each run uploads two separate Actions artifacts, retained for 14 days:

- `e2e-screenshot-captures` contains the PNG captures and `manifest.json`.
- `e2e-screenshot-report` contains the Playwright HTML report.

The captures use stable, human-readable names:

- `onboarding-initial.png` - the initial first-run wizard before a model backend is configured.
- `onboarding-success.png` - the successful first-run result receipt.
- `pipeline-list.png` - the populated pipelines list from the mocked first-run golden path.

The capture artifact contains the three PNGs and `manifest.json` at its root
(written locally under the gitignored `test-results/e2e-captures/` directory,
never committed). `manifest.json` carries safe metadata only:
`schema_version`, the capture suite name, `git_sha` from the public `GITHUB_SHA`
environment variable, the real capture generation time (`generated_at`), the
fixed viewport (`1440x900`), `color_scheme` (`dark`), the `data_source`
indicator (`local mocked fixtures`), `scrollbars` (`visible` when the capture
launch keeps native scrollbars) and the sorted capture filenames. Everything
except `generated_at` and `git_sha` is fixed per suite.

## Download the artifacts

From the GitHub UI, open the workflow run from the Actions tab and download the
artifact from the run summary. With GitHub CLI:

```
gh run download <run-id> -n e2e-screenshot-captures --dir ./e2e-screenshot-captures
gh run download <run-id> -n e2e-screenshot-report --dir ./e2e-screenshot-report
```

## Determinism and isolation

The captured subset is selected by the `@capture` Playwright tag and runs in the
`full` project, so each capture test runs exactly once. Playwright's local
webServer starts the Vite dev server for the run. The shared API mocks live in
`frontend/tests/e2e/setup/fixtures.ts` (`setupLocalMockApi`), and each capture
spec adds its own `page.route` stubs where it needs workflow-specific responses
(see `frontend/tests/e2e/setup/capture.ts` for the capture helper and
`frontend/tests/e2e/setup/capture.spec.ts` for its tests). The page uses a fixed
`1440x900` desktop viewport, the app's dark default theme, reduced-motion
emulation, animation-disabled screenshots and a frozen page clock, with mocked
data, so repeat runs show the same content. The manifest's `generated_at` is
the actual generation time, not a claimed deterministic timestamp.

The capture tests launch their own Chromium without Playwright's default
`--hide-scrollbars` flag (through `CAPTURE_LAUNCH_OPTIONS`), so the captures
render native scrollbars as Windows and Linux users see them, and only where
content actually overflows. macOS users with overlay scrollbars set to "show
when scrolling" will not see them at rest. The regression and smoke suites keep
the default launch. Because capture tests use a dedicated browser, Playwright's
automatic failure trace and screenshot do not attach to them; the PNG captures
are their artefacts.

## Security and publication boundaries

- The workflow is manual only, has `contents: read` permission and uses no
  repository secrets or credentials.
- It never targets staging or production, never uses `E2E_TARGET=staging` or
  `E2E_TARGET=app`, never reads a Playwright storage state and never runs the
  global target seeder.
- Screenshots contain only mocked local fixture data. They are not published
  anywhere and are not committed to the repository; they exist only as
  temporary GitHub Actions artifacts.
- A failing capture test fails the run. Artifact upload steps run with
  `if: always()` so they still collect evidence, but they do not hide a test
  failure; the capture artifact fails loudly when no files were produced, and
  the HTML report warns if it is unavailable.

import fs from 'node:fs'
import { test, expect, loginAsAdmin } from './setup/fixtures'
import { capturePageFixture, captureScreen, prepareCapturePage } from './setup/capture'
import type { Page, Route } from '@playwright/test'

const FIRST_RUN_URL = '**/api/v1/onboarding/first-run'
const REFERENCE_STACK_URL = /\/api\/v1\/onboarding\/reference-stack(?:\?.*)?$/
const PRESETS_URL = '**/api/v1/model-backends/presets'
const MODEL_BACKENDS_URL = /\/api\/v1\/model-backends(?:\?.*)?$/
const MODEL_BACKEND_HEALTH_URL = /\/api\/v1\/model-backends\/[^/]+\/health-check(?:\?.*)?$/
const LIBRARIES_LIST_URL = /\/api\/v1\/libraries(\?.*)?$/
const ONBOARDING_PIPELINE_URL = '**/api/v1/libraries/lib-simplest/onboarding-pipeline'
const RUNS_CREATE_URL = /\/api\/v1\/runs(?:\?.*)?$/
const RUN_RECORD_URL = /\/api\/v1\/runs\/run-1(?:\?.*)?$/
const RUN_IO_URL = /\/api\/v1\/runs\/run-1\/io(?:\?.*)?$/
const RUN_LOGS_URL = /\/api\/v1\/runs\/run-1\/logs(?:\?.*)?$/
const RUN_CHECKS_URL = /\/api\/v1\/runs\/run-1\/checks(?:\?.*)?$/

function firstRunReadiness(overrides: Record<string, unknown> = {}) {
  return {
    model_backend_configured: false,
    pipeline_exists: false,
    successful_terminal_run_exists: false,
    runner_readiness: {
      state: 'ready',
      runner: 'bundled-runner',
      reason: null,
      fix: null,
      required_for_first_run: false,
    },
    actionable_steps: ['model_backend'],
    dismissed: false,
    should_show: true,
    ...overrides,
  }
}

const simplestWorkflow = {
  id: 'lib-simplest',
  primitive_type: 'workflow',
  name: 'Simplest Workflow',
  slug: 'simplest-workflow',
  description: 'One agent, no connectors',
  tags: ['simplest-workflow'],
  visibility: 'org',
}

const materialised = {
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  primitive_id: 'lib-simplest',
  bundle_version: '1.0',
  already_installed: false,
  installed_entities: [{ entity_type: 'pipeline', entity_id: 'pipe-1' }],
  readiness: { runnable: true, unmet: [] },
  connector_checklist: [],
  warnings: [],
}

const configuredModelBackend = {
  id: 'backend-1',
  organisation_id: 'org-1',
  name: 'primary',
  display_name: 'Onboarding Model',
  provider: 'openai',
  model_id: 'gpt-4o',
  has_credentials: true,
  status: 'active',
  base_url: null,
  default_params: {},
  visibility: 'org',
  owner_team_id: null,
  tier: 'native',
  fallback_backend_ids: null,
  created_by: 'user-1',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

const healthyHealthCheck = {
  status: 'healthy',
  detail: null,
  reason_code: null,
  checked_at: '2026-01-01T00:00:00Z',
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: false,
  guardrail_summary: null,
  execution_origin: null,
  dispatcher: null,
}

function fulfilJson(route: Route, body: unknown) {
  return route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(body),
  })
}

async function stubFirstRunChrome(page: Page, readiness: Record<string, unknown>): Promise<void> {
  await page.route(FIRST_RUN_URL, (route) => fulfilJson(route, readiness))
  await page.route(REFERENCE_STACK_URL, (route) =>
    fulfilJson(route, {
      stack_tuple: 'python-uv-pytest',
      stack_status: 'not_yet_supported',
      packaging_shape: 'Linux amd64, Docker Engine, Compose v2, one host, one runner',
      ready_to_run: false,
      steps: [],
    }),
  )
  await page.route(PRESETS_URL, (route) =>
    fulfilJson(route, { items: [], base_url_providers: [] }),
  )
  const configured = readiness.model_backend_configured === true
  await page.route(MODEL_BACKENDS_URL, (route) =>
    fulfilJson(route, {
      items: configured ? [configuredModelBackend] : [],
      total: configured ? 1 : 0,
      page: 1,
      page_size: 100,
    }),
  )
  await page.route(MODEL_BACKEND_HEALTH_URL, (route) => fulfilJson(route, healthyHealthCheck))
}

async function expectInitialFirstRunWizard(page: Page): Promise<void> {
  await expect(page.getByTestId('first-run-wizard-dialog')).toBeVisible({ timeout: 30_000 })
  await expect(page.getByTestId('first-run-wizard-heading')).toContainText('Run your first agent')
  await expect(page.getByTestId('first-run-wizard-action-screen')).toBeVisible()
  await expect(page.getByTestId('first-run-wizard-model-step')).toBeVisible()
  await expect(page.getByTestId('first-run-wizard-model-state')).toHaveText('Not configured')
  await expect(page.getByTestId('first-run-wizard-model-name')).toBeVisible()
  await expect(page.getByTestId('first-run-wizard-runner-fact')).toContainText('bundled-runner')
  await expect(page.getByTestId('first-run-wizard-spec-input')).not.toHaveValue('')
  await expect(page.getByTestId('first-run-wizard-run')).toBeDisabled()
  await expect(page.getByTestId('first-run-wizard-skip')).toBeVisible()
}

async function stubSuccessfulFirstRun(page: Page): Promise<void> {
  await stubFirstRunChrome(
    page,
    firstRunReadiness({ model_backend_configured: true, actionable_steps: ['pipeline'] }),
  )
  await page.route(LIBRARIES_LIST_URL, (route) =>
    fulfilJson(route, { items: [simplestWorkflow], total: 1 }),
  )
  await page.route(ONBOARDING_PIPELINE_URL, (route) => fulfilJson(route, materialised))
  await page.route(RUNS_CREATE_URL, (route) =>
    fulfilJson(route, { run_id: 'run-1', id: 'run-1', status: 'pending' }),
  )
  await page.route(RUN_RECORD_URL, (route) => fulfilJson(route, completedRun))
  await page.route(RUN_IO_URL, (route) =>
    fulfilJson(route, {
      run_id: 'run-1',
      status: 'complete',
      outputs_json: { 'spec-implementer': { output: 'Done: implemented greet()' } },
      stdout_total_length: 0,
      stderr_total_length: 0,
    }),
  )
  await page.route(RUN_LOGS_URL, (route) =>
    fulfilJson(route, {
      run_id: 'run-1',
      entries: [
        {
          run_id: 'run-1',
          source: 'structured_event',
          provenance: 'attested',
          excerpt: 'run_started',
          recorded_at: '2026-01-01T00:00:00Z',
        },
      ],
    }),
  )
  await page.route(RUN_CHECKS_URL, (route) =>
    fulfilJson(route, {
      items: [
        {
          id: 'check-result-1',
          run_id: 'run-1',
          node_id: null,
          check_id: 'check-def-1',
          outcome: 'pass',
          passed: true,
          score: 0.9,
          detail: null,
          error_code: null,
          judge_confidence_kind: null,
          evaluated_at: '2026-01-01T00:00:00Z',
          resolution: 'auto',
          resolution_reason: null,
          resolved_at: null,
          resolved_by: null,
        },
      ],
      total: 1,
      page: 1,
      page_size: 20,
    }),
  )
}

async function expectSuccessfulFirstRunResult(page: Page): Promise<void> {
  await expect(page.getByTestId('first-run-wizard-result-screen')).toBeVisible({ timeout: 30_000 })
  await expect(page.getByTestId('first-run-wizard-status')).toContainText('complete')
  await expect(page.getByTestId('first-run-wizard-usage')).toContainText('150 tokens')
  await expect(page.getByTestId('first-run-wizard-receipt-run-id')).toContainText('run-1')
  await expect(page.getByTestId('first-run-wizard-audit')).toContainText('run_started')
  await expect(page.getByTestId('first-run-wizard-check')).toContainText('Passed')
  await expect(page.getByTestId('first-run-wizard-output')).toContainText('Done: implemented greet()')
}

test.describe('First-run onboarding modal', { tag: '@regression' }, () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('auto-opens the first-run wizard modal on a cold start', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await stubFirstRunChrome(page, firstRunReadiness())

    await page.goto('/')

    await expectInitialFirstRunWizard(page)
  })

  test('/onboarding redirects to the dashboard with no second first-run surface', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await stubFirstRunChrome(page, firstRunReadiness({ should_show: false, dismissed: true }))

    await page.goto('/onboarding')

    await expect(page).toHaveURL((url) => url.pathname === '/')
    await expect(page.getByTestId('dashboard-title')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-dialog')).toHaveCount(0)
  })

  test('collapses the model form when a backend already exists', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await stubFirstRunChrome(
      page,
      firstRunReadiness({ model_backend_configured: true, actionable_steps: ['pipeline'] }),
    )

    await page.goto('/')

    await expect(page.getByTestId('first-run-wizard-dialog')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-model-step')).toBeVisible()
    await expect(page.getByTestId('first-run-wizard-model-state')).toHaveText('Configured')
    await expect(page.getByTestId('first-run-wizard-model-health-pass')).toBeVisible()
    await expect(page.getByTestId('first-run-wizard-model-change')).toBeVisible()
    await expect(page.getByTestId('first-run-wizard-model-name')).toHaveCount(0)
    await expect(page.getByTestId('first-run-wizard-run')).toBeEnabled()
  })

  test('runs the first agent to a terminal result and shows its evidence', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await stubSuccessfulFirstRun(page)

    await page.goto('/')
    await expect(page.getByTestId('first-run-wizard-dialog')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-model-health-pass')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-run')).toBeEnabled()

    await page.getByTestId('first-run-wizard-run').click()

    await expectSuccessfulFirstRunResult(page)

    await page.getByTestId('first-run-wizard-close').click()
    await expect(page.getByTestId('first-run-wizard-dialog')).toBeHidden()
  })
})

const captureTest = test.extend<{ page: Page }>({
  page: capturePageFixture,
})

captureTest.describe('First-run onboarding screenshot captures', { tag: '@capture' }, () => {
  captureTest.skip(({ env }) => env.name !== 'local', 'Screenshot captures run only against the local mocked target')

  captureTest('captures the initial first-run wizard before model configuration', { tag: '@capture' }, async ({ page, env }) => {
    await prepareCapturePage(page)
    await loginAsAdmin(page, env)
    await stubFirstRunChrome(page, firstRunReadiness())

    await page.goto('/')

    await expectInitialFirstRunWizard(page)

    const capture = await captureScreen(page, 'onboarding-initial.png')
    expect(fs.existsSync(capture.path)).toBe(true)
    expect(capture.manifest.captures).toContain('onboarding-initial.png')
  })

  captureTest('captures a successful first-run result receipt', { tag: '@capture' }, async ({ page, env }) => {
    await prepareCapturePage(page)
    await loginAsAdmin(page, env)
    await stubSuccessfulFirstRun(page)

    await page.goto('/')
    await expect(page.getByTestId('first-run-wizard-dialog')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-model-health-pass')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('first-run-wizard-run')).toBeEnabled()

    await page.getByTestId('first-run-wizard-run').click()

    await expectSuccessfulFirstRunResult(page)

    const capture = await captureScreen(page, 'onboarding-success.png')
    expect(fs.existsSync(capture.path)).toBe(true)
    expect(capture.manifest.captures).toContain('onboarding-success.png')
  })
})

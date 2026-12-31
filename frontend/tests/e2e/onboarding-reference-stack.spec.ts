import { test, expect, loginAsAdmin } from './setup/fixtures'
import type { Page, Route } from '@playwright/test'

const FIRST_RUN_URL = '**/api/v1/onboarding/first-run'
const PRESETS_URL = '**/api/v1/model-backends/presets'
const MODEL_BACKENDS_URL = /\/api\/v1\/model-backends(?:\?.*)?$/
const REFERENCE_STACK_URL = /\/api\/v1\/onboarding\/reference-stack(?:\?.*)?$/
const REFERENCE_STACK_RUN_URL = /\/api\/v1\/onboarding\/reference-stack\/run$/
const REFERENCE_STACK_PROBE_URL = /\/api\/v1\/onboarding\/repository-probe$/

function fulfilJson(route: Route, body: unknown, status = 200) {
  return route.fulfill({
    status,
    contentType: 'application/json',
    body: JSON.stringify(body),
  })
}

const preflight = {
  stack_tuple: 'python-uv-pytest',
  stack_status: 'not_yet_supported',
  packaging_shape: 'Linux amd64, Docker Engine, Compose v2, one host, one runner',
  ready_to_run: true,
  stop_state: null,
  steps: [
    {
      key: 'connections',
      label: 'Connections',
      state: 'ready',
      summary: 'A ticket tracker (Linear) and a source host (GitHub) are connected.',
      remedy: null,
      provenance: [
        { field: 'connections.tracker_configured', provenance_class: 'observed', value: 'Linear', method: null, author: null, reason: null },
        { field: 'connections.source_host_configured', provenance_class: 'observed', value: 'GitHub', method: null, author: null, reason: null },
        { field: 'connections.state', provenance_class: 'derived', value: 'ready', method: 'first_run.reference_stack.connections_state', author: null, reason: null },
      ],
    },
    {
      key: 'model_routing',
      label: 'Model routing',
      state: 'ready',
      summary: 'Active model backends: Primary.',
      remedy: null,
      provenance: [
        { field: 'model_routing.active_backend_count', provenance_class: 'observed', value: '1', method: null, author: null, reason: null },
        { field: 'model_routing.active_backend_names', provenance_class: 'observed', value: 'Primary', method: null, author: null, reason: null },
        { field: 'model_routing.state', provenance_class: 'derived', value: 'ready', method: 'first_run.reference_stack.model_routing_state', author: null, reason: null },
      ],
    },
    {
      key: 'workspace_rules',
      label: 'Workspace rules',
      state: 'ready',
      summary: 'The compiled rule artefact is in sync with the repository source.',
      remedy: null,
      provenance: [
        { field: 'workspace_rules.repository_source_files', provenance_class: 'observed', value: '2', method: null, author: null, reason: null },
        { field: 'workspace_rules.compiled_artefact_digest', provenance_class: 'reported', value: 'sha256:' + 'b'.repeat(64), method: null, author: 'python-workspace-rules', reason: null },
        { field: 'workspace_rules.drift_state', provenance_class: 'derived', value: 'in_sync', method: 'rules_projection.detect_drift', author: null, reason: null },
      ],
    },
    {
      key: 'execution_environment',
      label: 'Execution environment',
      state: 'ready',
      summary: 'Runner environment profile Bundled Runner (Docker) is ready.',
      remedy: null,
      provenance: [
        { field: 'execution_environment.profile', provenance_class: 'observed', value: 'Bundled Runner (Docker)', method: null, author: null, reason: null },
        { field: 'execution_environment.runner', provenance_class: 'observed', value: 'Bundled Runner (Docker)', method: null, author: null, reason: null },
        { field: 'execution_environment.readiness_state', provenance_class: 'derived', value: 'ready', method: 'first_run.resolve_runner_readiness', author: null, reason: null },
      ],
    },
    {
      key: 'components',
      label: 'Components',
      state: 'needs_setup',
      summary: '4 components are present, 4 are pending, and the Python with uv and pytest stack tuple is recorded as not yet supported.',
      remedy: 'Review the pending components on the Components page.',
      provenance: [
        { field: 'components.present_count', provenance_class: 'observed', value: '4', method: null, author: null, reason: null },
        { field: 'components.stack_tuple_status', provenance_class: 'reported', value: 'not_yet_supported', method: null, author: 'version-manifest', reason: null },
        {
          field: 'components.farna_router_digest',
          provenance_class: 'unavailable',
          value: null,
          method: null,
          author: null,
          reason: 'The bundled router component is not yet pinned by digest in the pinned version manifest.',
        },
        { field: 'components.state', provenance_class: 'derived', value: 'needs_setup', method: 'first_run.reference_stack.components_state', author: null, reason: null },
      ],
    },
  ],
}


const probePass = {
  outcome: 'pass',
  stack_id: 'python-uv-pytest',
  stack_name: 'Python with uv and pytest',
  reason_code: null,
  reason: null,
  commands: [
    {
      role: 'toolchain',
      command: 'uv sync --frozen',
      provenance: { field: 'toolchain_command', provenance_class: 'derived', value: 'uv sync --frozen', method: 'repository_probe.python-uv-pytest.v1', author: null, reason: null },
      evidence: [{ field: 'toolchain.uv.lock', provenance_class: 'observed', value: 'uv.lock present', method: null, author: null, reason: null }],
    },
  ],
  evidence: [],
}

const receipt = {
  outcome: 'created',
  ticket_ref: 'FAR-123',
  repository: 'acme/repo',
  stack_tuple: 'python-uv-pytest',
  snapshot_identity: {
    run_id: 'run-1',
    minted_at: '2026-12-28T10:00:00Z',
    snapshot_digest: 'sha256:' + 'c'.repeat(64),
  },
  policy_decisions: [
    {
      decision_id: 'decision-1',
      action: 'tool.invoke',
      outcome: 'allow',
      reason: 'allowed by workspace policy',
      policy_bundle_id: 'bundle-1',
      policy_bundle_version: '3',
      policy_bundle_digest: 'sha256:' + 'e'.repeat(64),
    },
  ],
  per_field_provenance: [
    { field: 'run_id', provenance_class: 'observed', value: '11111111-1111-1111-1111-111111111111', method: null, author: null, reason: null },
    { field: 'ticket_ref', provenance_class: 'observed', value: 'FAR-123', method: null, author: null, reason: null },
    { field: 'repository', provenance_class: 'observed', value: 'acme/repo', method: null, author: null, reason: null },
    { field: 'stack_tuple', provenance_class: 'reported', value: 'python-uv-pytest', method: null, author: 'version-manifest', reason: null },
    { field: 'branch_name', provenance_class: 'derived', value: 'farna/ticket/far-123', method: 'ticket_to_pr.branch_name', author: null, reason: null },
    {
      field: 'model_served_identity',
      provenance_class: 'unavailable',
      value: null,
      method: null,
      author: null,
      reason: 'This governed ticket-to-PR run makes no model call, so no served model identity is observed.',
    },
  ],
}

async function stubOnboarding(page: Page): Promise<void> {
  await page.route(FIRST_RUN_URL, (route) =>
    fulfilJson(route, {
      model_backend_configured: true,
      pipeline_exists: false,
      successful_terminal_run_exists: false,
      runner_readiness: { state: 'ready', runner: 'bundled-runner', reason: null, fix: null, required_for_first_run: false },
      actionable_steps: [],
      dismissed: false,
      should_show: true,
    }),
  )
  await page.route(PRESETS_URL, (route) => fulfilJson(route, { items: [], base_url_providers: [] }))
  await page.route(MODEL_BACKENDS_URL, (route) =>
    fulfilJson(route, { items: [], total: 0, page: 1, page_size: 100 }),
  )
  await page.route(REFERENCE_STACK_URL, (route) => fulfilJson(route, preflight))
  await page.route(REFERENCE_STACK_PROBE_URL, (route) => fulfilJson(route, probePass))
}

test.describe('First-run reference stack wizard', { tag: '@regression' }, () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('shows the five setup steps and renders the governed run receipt', { tag: '@regression' }, async ({ page, env }) => {
    let runCalls = 0
    await loginAsAdmin(page, env)
    await stubOnboarding(page)
    await page.route(REFERENCE_STACK_RUN_URL, (route) => {
      runCalls += 1
      return fulfilJson(route, receipt)
    })

    await page.goto('/')

    await expect(page.getByTestId('reference-stack-wizard')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('reference-stack-wizard-stack')).toContainText('python-uv-pytest')
    await expect(page.getByTestId('reference-stack-wizard-stack')).toContainText('not yet supported')
    await expect(page.getByTestId('reference-stack-step')).toHaveCount(5)
    await expect(page.getByTestId('reference-stack-step').nth(1)).toContainText('Model routing')

    await page.getByTestId('reference-stack-ticket-ref').fill('FAR-123')
    await page.getByTestId('reference-stack-repository').fill('acme/repo')
    await page.getByTestId('reference-stack-repository-path').fill('/srv/demo')
    await page.getByTestId('reference-stack-run').click()

    await expect(page.getByTestId('reference-stack-receipt')).toBeVisible()
    await expect(page.getByTestId('reference-stack-receipt-outcome')).toHaveAttribute('data-outcome', 'created')
    await expect(page.getByTestId('reference-stack-receipt-snapshot-run-id')).toContainText('run-1')
    await expect(page.getByTestId('reference-stack-receipt-snapshot-digest')).toContainText('sha256:' + 'c'.repeat(64))
    await expect(page.getByTestId('reference-stack-receipt-policy-decision')).toHaveCount(1)
    const provenance = page.getByTestId('reference-stack-receipt-provenance')
    await expect(provenance.getByTestId('run-field-provenance-row')).toHaveCount(6)
    await expect(provenance.locator('[data-provenance-class="observed"]')).toHaveCount(3)
    await expect(provenance.locator('[data-provenance-class="reported"]')).toHaveCount(1)
    await expect(provenance.locator('[data-provenance-class="derived"]')).toHaveCount(1)
    await expect(provenance.locator('[data-provenance-class="unavailable"]')).toHaveCount(1)
    expect(runCalls).toBe(1)
  })

  test('shows a refusal with its remedy when a connection is missing', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await stubOnboarding(page)
    await page.route(REFERENCE_STACK_RUN_URL, (route) =>
      fulfilJson(
        route,
        {
          type: 'urn:problem:modulo:conflict',
          title: 'Conflict',
          status: 409,
          detail: 'No active ticket tracker connection is configured.',
          code: 'first_run.reference_stack.tracker_connection_missing',
          remedy: 'Open Connections and add a ticket tracker connection, then run the wizard again.',
        },
        409,
      ),
    )

    await page.goto('/')
    await expect(page.getByTestId('reference-stack-wizard')).toBeVisible({ timeout: 30_000 })
    await page.getByTestId('reference-stack-ticket-ref').fill('FAR-123')
    await page.getByTestId('reference-stack-repository').fill('acme/repo')
    await page.getByTestId('reference-stack-repository-path').fill('/srv/demo')
    await page.getByTestId('reference-stack-run').click()

    await expect(page.getByTestId('reference-stack-stop-code')).toContainText('first_run.reference_stack.tracker_connection_missing')
    await expect(page.getByTestId('reference-stack-stop-sentence')).toContainText('No active ticket tracker connection is configured.')
    await expect(page.getByTestId('reference-stack-stop-remedy')).toContainText('add a ticket tracker connection')
    await expect(page.getByTestId('reference-stack-receipt')).toHaveCount(0)
  })

  test('stops and shows the decline reason without requesting a run when the repository probe declines', { tag: '@regression' }, async ({ page, env }) => {
    let runCalls = 0
    await loginAsAdmin(page, env)
    await stubOnboarding(page)
    await page.route(REFERENCE_STACK_PROBE_URL, (route) =>
      fulfilJson(route, {
        outcome: 'decline',
        stack_id: 'python-uv-pytest',
        stack_name: 'Python with uv and pytest',
        reason_code: 'repository_unrecognised',
        reason: 'The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.',
        commands: [],
        evidence: [],
      }),
    )
    await page.route(REFERENCE_STACK_RUN_URL, (route) => {
      runCalls += 1
      return fulfilJson(route, receipt)
    })

    await page.goto('/')
    await expect(page.getByTestId('reference-stack-wizard')).toBeVisible({ timeout: 30_000 })
    await page.getByTestId('reference-stack-ticket-ref').fill('FAR-123')
    await page.getByTestId('reference-stack-repository').fill('acme/repo')
    await page.getByTestId('reference-stack-repository-path').fill('/srv/unknown')
    await page.getByTestId('reference-stack-run').click()

    await expect(page.getByTestId('reference-stack-stop-code')).toContainText('first_run.reference_stack.repository_probe_declined')
    await expect(page.getByTestId('reference-stack-stop-sentence')).toContainText('no pyproject.toml')
    await expect(page.getByTestId('reference-stack-stop-remedy')).toContainText('Python with uv and pytest stack')
    await expect(page.getByTestId('reference-stack-receipt')).toHaveCount(0)
    expect(runCalls).toBe(0)
  })
})

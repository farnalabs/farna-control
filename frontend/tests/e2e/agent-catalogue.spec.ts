import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin } from './setup/fixtures'
import { getTestEnv } from './setup/env'

const PIPELINE_ID = 'pipe-1'
const DIGEST = 'sha256:' + '1'.repeat(64)

const COMPATIBILITY = {
  compatible_stack_tuples: ['python-uv-pytest'],
  compatible_stack_names: ['Python with uv and pytest'],
}

const BUNDLE = {
  identifier: 'persona-pull-request-reviewer',
  name: 'Pull Request Reviewer',
  kind: 'persona',
  version: '1.0.0',
  digest: DIGEST,
  provenance_class: 'observed',
  description: 'Reviews a pull request and returns a decision.',
  prompt_template: 'You review a pull request diff.',
  agent_commands: null,
  required_environment_capabilities: [],
  connector_type_refs: [],
  ...COMPATIBILITY,
  required_capabilities: ['workspace.exec', 'workspace.file.read', 'pull_request.read'],
  deprecated: false,
  deprecation_notice: null,
  replaced_by_version: null,
  available_versions: [
    {
      version: '1.0.0',
      digest: DIGEST,
      description: 'Reviews a pull request and returns a decision.',
      required_environment_capabilities: [],
      ...COMPATIBILITY,
      deprecated: false,
      deprecation_notice: null,
      replaced_by_version: null,
    },
  ],
}

const SOURCE = {
  identifier: BUNDLE.identifier,
  version: BUNDLE.version,
  digest: BUNDLE.digest,
  provenance_class: 'observed',
}

const ADDED_AGENT = {
  id: 'agent-1',
  organisation_id: '1',
  name: 'Pull Request Reviewer',
  description: 'Reviews a pull request and returns a decision.',
  is_executable: true,
  input_schema_id: null,
  input_schema_version: null,
  output_schema_id: null,
  output_schema_version: null,
  prompt_template: BUNDLE.prompt_template,
  prompt_version_history: [],
  model_backend_id: null,
  connector_type_refs: [],
  checks: null,
  retry_policy: {},
  token_budget: null,
  max_input_length: null,
  library_id: null,
  prompt_always_visible: false,
  required_environment_capabilities: [],
  template_id: null,
  agent_commands: null,
  catalogue_source: SOURCE,
  diverged_from_source: false,
  created_by: '2',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}

const PIPELINE = {
  id: PIPELINE_ID,
  name: 'Delivery Pipeline',
  organisation_id: '1',
  description: 'Pipeline used by the Agents catalogue e2e spec',
  visibility: 'org',
  status: 'idle',
  archived_at: null,
  created_at: '2026-01-01T10:00:00Z',
  updated_at: '2026-01-01T10:00:00Z',
}

type ApiHandler = (method: string, pathname: string, body: unknown) => { status: number; body: unknown } | null

async function mockApi(page: Page, handler: ApiHandler): Promise<void> {
  await page.route('**/api/v1/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    let body: unknown = null
    try {
      body = request.postDataJSON()
    } catch {
      body = null
    }
    const result = handler(method, url.pathname, body)
    if (result === null) {
      await route.fallback()
      return
    }
    await route.fulfill({
      status: result.status,
      contentType: 'application/json',
      body: JSON.stringify(result.body),
    })
  })
}

function baseHandler(overrides: Partial<Record<string, () => { status: number; body: unknown }>> = {}) {
  return (method: string, pathname: string): { status: number; body: unknown } | null => {
    const key = `${method} ${pathname}`
    const override = overrides[key]
    if (override) return override()
    if (method === 'GET' && pathname === '/api/v1/agents/catalogue') {
      return { status: 200, body: { items: [BUNDLE], total: 1 } }
    }
    if (method === 'GET' && pathname === '/api/v1/agents') {
      return { status: 200, body: { items: [], total: 0, page: 1, page_size: 100 } }
    }
    if (method === 'GET' && pathname === '/api/v1/pipelines') {
      return { status: 200, body: { items: [PIPELINE], total: 1, page: 1, page_size: 100 } }
    }
    if (method === 'GET' && pathname === `/api/v1/pipelines/${PIPELINE_ID}`) {
      return { status: 200, body: PIPELINE }
    }
    if (method === 'GET' && /^\/api\/v1\/(schemas|model-backends|connectors|parameter-schemas)/.test(pathname)) {
      return { status: 200, body: { items: [], total: 0 } }
    }
    return null
  }
}

test.describe('Agents catalogue', () => {
  test.setTimeout(90_000)

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('adds a catalogue bundle to a pipeline and shows the existing Agent node', { tag: '@regression' }, async ({ page }) => {
    const handler = baseHandler({
      [`GET /api/v1/pipelines/${PIPELINE_ID}/graph`]: () => ({
        status: 200,
        body: {
          nodes: [
            {
              id: 'node-1',
              node_type: 'agent',
              agent_id: 'agent-1',
              label: 'Pull Request Reviewer',
              position: { x: 100, y: 100 },
            },
          ],
          edges: [],
        },
      }),
      [`POST /api/v1/pipelines/${PIPELINE_ID}/catalogue-agents/${BUNDLE.identifier}`]: () => ({
        status: 201,
        body: {
          pipeline_id: PIPELINE_ID,
          node_id: 'node-1',
          node_type: 'agent',
          agent: ADDED_AGENT,
        },
      }),
      [`GET /api/v1/agents/${ADDED_AGENT.id}`]: () => ({ status: 200, body: ADDED_AGENT }),
    })
    await loginAsAdmin(page, getTestEnv())
    await mockApi(page, handler)
    await page.goto('/agents/catalogue')

    await expect(page.getByTestId('agent-catalogue')).toBeVisible({ timeout: 30_000 })
    const bundleCard = page.getByTestId(`agent-catalogue-bundle-${BUNDLE.identifier}`)
    await expect(bundleCard).toContainText('Pull Request Reviewer')
    await expect(bundleCard).toContainText(DIGEST)

    await bundleCard.getByTestId('agent-catalogue-add-button').click()
    const picker = page.getByTestId('agent-catalogue-pipeline-picker')
    await expect(picker).toBeVisible()
    await picker.locator('input[type="radio"]').first().check()
    await page.getByTestId('agent-catalogue-add-confirm').click()

    await expect(page).toHaveURL(new RegExp(`/pipelines/${PIPELINE_ID}/editor`))
    await expect(page.getByTestId('pipeline-node-agent').first()).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('pipeline-node-agent').first()).toContainText('Pull Request Reviewer')
  })

  test('copies a bundle to edit and shows the based-on source provenance', { tag: '@regression' }, async ({ page }) => {
    const handler = baseHandler({
      [`POST /api/v1/agents/catalogue/${BUNDLE.identifier}/copy`]: () => ({ status: 201, body: ADDED_AGENT }),
      [`GET /api/v1/agents/${ADDED_AGENT.id}`]: () => ({ status: 200, body: ADDED_AGENT }),
    })
    await loginAsAdmin(page, getTestEnv())
    await mockApi(page, handler)
    await page.goto('/agents/catalogue')
    await expect(page.getByTestId('agent-catalogue')).toBeVisible({ timeout: 30_000 })
    const bundleCard = page.getByTestId(`agent-catalogue-bundle-${BUNDLE.identifier}`)
    await bundleCard.getByTestId('agent-catalogue-copy-button').click()

    await expect(page).toHaveURL(/\/agents\/agent-1\/edit/)
    const provenance = page.getByTestId('agent-editor-catalogue-source-provenance')
    await expect(provenance).toContainText(`Based on ${BUNDLE.identifier}, version ${BUNDLE.version}, digest ${DIGEST}`)
    await expect(page.getByTestId('agent-editor-catalogue-source-status')).toHaveText('Matches source')
  })
})

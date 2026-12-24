import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin } from './setup/fixtures'

const PIPELINE_ID = 'e2e-agent-picker-pipeline'
const AGENT_ID = 'agent-reviewer'

const PIPELINE = {
  id: PIPELINE_ID,
  name: 'E2E Agent Picker Pipeline',
  organisation_id: '1',
  description: 'Pipeline used by the agent picker e2e spec',
  visibility: 'org',
  status: 'idle',
  environment_profile_id: 'prof-e2b',
  created_at: '2026-01-01T10:00:00Z',
  updated_at: '2026-01-01T10:00:00Z',
  archived_at: null,
}

const GRAPH = {
  nodes: [
    {
      id: 'sandbox-1',
      node_type: 'sandbox_agent',
      position: { x: 120, y: 120 },
      label: 'Reviewer Sandbox',
      description: '',
      template_id: 'opencode',
      agent_commands: ['echo hi'],
      commands_concatenation_string: ' && ',
    },
  ],
  edges: [],
}

const AGENTS = [
  {
    id: AGENT_ID,
    name: 'PR Reviewer',
    kind: 'harness',
    slug: 'pr-reviewer',
    current_version_id: 'version-3',
    current_version_no: 3,
    current_version_status: 'published',
  },
]

const VERSIONS = [
  {
    id: 'version-3',
    organisation_id: '1',
    agent_id: AGENT_ID,
    version_no: 3,
    status: 'published',
    kind: 'harness',
    source: 'authored',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  },
  {
    id: 'version-draft',
    organisation_id: '1',
    agent_id: AGENT_ID,
    version_no: 4,
    status: 'draft',
    kind: 'harness',
    source: 'authored',
    created_at: '2026-01-02T00:00:00Z',
    updated_at: '2026-01-02T00:00:00Z',
  },
]

async function mockAgentPicker(page: Page): Promise<{ puts: Array<Record<string, unknown>> }> {
  const puts: Array<Record<string, unknown>> = []
  await page.route('**/api/v1/plan', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        license: { tier: 'enterprise', org_id: '1', expires_at: null },
        dev_mode: true,
        flags: [
          { name: 'environment_profiles', currently_active: true },
          { name: 'node_environment_profile_binding', currently_active: true },
        ],
        entitlements: [],
      }),
    }),
  )
  await page.route(`**/api/v1/pipelines/${PIPELINE_ID}`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(PIPELINE) }),
  )
  await page.route(`**/api/v1/pipelines/${PIPELINE_ID}/graph`, (route) => {
    if (route.request().method() === 'PUT') {
      puts.push(route.request().postDataJSON() as Record<string, unknown>)
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ...GRAPH, validation_issues: [] }),
    })
  })
  await page.route('**/api/v1/agents', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: AGENTS, total: 1, page: 1, page_size: 100 }),
    }),
  )
  await page.route(`**/api/v1/agents/${AGENT_ID}/versions*`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: VERSIONS, total: 2, has_more: false }),
    }),
  )
  await page.route('**/api/v1/environment-profiles**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [{ id: 'prof-e2b', name: 'Cloud Sandbox', provider_type: 'e2b' }],
        total: 1,
        page: 1,
        page_size: 100,
      }),
    }),
  )
  return { puts }
}

test.describe('Pipeline editor agent version picker', { tag: '@regression' }, () => {
  test.setTimeout(90_000)

  test.beforeEach(async ({ page, env }) => {
    test.skip(env.name !== 'local', 'local mock only')
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
    await loginAsAdmin(page, env)
  })

  test('pins an exact version and saves it on the pipeline graph', { tag: '@regression' }, async ({ page }) => {
    const { puts } = await mockAgentPicker(page)
    await page.goto(`/pipelines/${PIPELINE_ID}/editor`)
    await expect(page.getByTestId('pipeline-editor-toolbar')).toBeVisible({ timeout: 30_000 })

    await page.locator('.vue-flow__node').first().click()
    await expect(page.getByTestId('pipeline-editor-node-agent-section')).toBeVisible()

    await page.getByRole('combobox', { name: 'Agent' }).click()
    await page.locator('.p-select-overlay .p-select-option').filter({ hasText: 'PR Reviewer' }).click()
    await expect(page.getByTestId('pipeline-editor-node-agent-error')).toContainText(
      'Select an exact agent version',
    )

    await page.getByRole('combobox', { name: 'Exact version' }).click()
    await page.locator('.p-select-overlay .p-select-option').filter({ hasText: 'v3 — Published' }).click()
    await expect(page.getByTestId('pipeline-editor-node-agent-error')).toHaveCount(0)
    await expect(page.getByTestId('pipeline-editor-node-agent-summary')).toContainText(
      'Runs PR Reviewer v3 on',
    )

    await page.getByTestId('pipeline-editor-save').click()
    await expect.poll(() => puts.length, {
      message: 'Save must PUT the pipeline graph with the pinned version',
    }).toBeGreaterThan(0)
    const savedNodes = (puts[0].nodes ?? []) as Array<Record<string, unknown>>
    const saved = savedNodes.find((node) => node.id === 'sandbox-1')
    expect(saved?.agent_id).toBe(AGENT_ID)
    expect(saved?.agent_version_id).toBe('version-3')
  })
})

import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin } from './setup/fixtures'

/**
 * FAR-3530: run detail "Dispatched with" provenance for Farna Agent pins.
 * Route-mocked so it is deterministic against any target; pins the derived /
 * observed / reported separation, the typed bootstrap failure and the masking
 * boundary (no secret reference value ever reaches the DOM).
 */

const RUN_ID = 'run-agent-provenance'
const NODE_ID = '11111111-1111-4111-8111-111111111111'
const AGENT_ID = '22222222-2222-4222-8222-222222222222'
const VERSION_ID = '33333333-3333-4333-8333-333333333333'

function agentProvenance() {
  return {
    schema_version: 1,
    pins: [
      {
        node_id: NODE_ID,
        agent_id: AGENT_ID,
        agent_name: 'PR Reviewer',
        agent_version_id: VERSION_ID,
        agent_version_no: 3,
        kind: 'harness',
        harness: 'opencodev1',
        model_class: 'builder',
        model_id: 'router/builder',
        bootstrap_version_requirement: 'farna-bootstrapper>=0.5.1',
        bootstrap_target: 'opencodev1',
        resolved_digest: 'a'.repeat(64),
        bundle_digest: 'b'.repeat(64),
        capabilities: ['harness:opencodev1'],
        snippets: [{ target_key: 'role.review', snippet_version_id: 'sv-1', slug: 'reviewer', body_sha256: 'd'.repeat(64) }],
        files: [{ path: 'skills/review/SKILL.md', sha256: 'e'.repeat(64) }],
        mcp_servers: [{ mcp_server_id: 'mcp-1', tools_hash: 'f'.repeat(64), allowed_tools: ['read'] }],
        environment_profile_id: '55555555-5555-4555-8555-555555555555',
        environment_profile_scope_source: 'node',
        environment_profile_runtime_digest: 'c'.repeat(64),
        provenance_class: 'derived',
        secret_refs: [{ env_var: 'API_KEY', reference: 'secretref://leaked-vault-key' }],
      },
    ],
    observed: {
      provenance_class: 'observed',
      run_status: 'failed',
      error_code: 'bootstrap.digest_mismatch',
      bootstrap_outcome: 'failed',
      bootstrap_failure: { code: 'bootstrap.digest_mismatch', stage: 'bootstrap' },
      exit_codes: [{ node_id: NODE_ID, exit_code: 78 }],
    },
    reported: {
      provenance_class: 'reported',
      author: 'agent',
      outputs: [
        {
          node_id: NODE_ID,
          status: 'complete',
          summary: 'Opened pull request',
          pr_url: 'https://github.com/farnalabs/farna-control/pull/11',
        },
      ],
    },
  }
}

function runDetail(provenance: Record<string, unknown> | null = agentProvenance()): Record<string, unknown> {
  return {
    run_id: RUN_ID,
    run_number: 9,
    pipeline_id: 'p-1',
    pipeline_name: 'Agent Provenance Test',
    status: 'failed',
    queue_priority: 5,
    trigger_type: 'manual',
    created_at: '2026-08-01T10:00:00Z',
    started_at: '2026-08-01T10:00:05Z',
    completed_at: '2026-08-01T10:05:00Z',
    error_code: 'bootstrap.digest_mismatch',
    total_cost_usd: 0.01,
    agent_provenance: provenance,
  }
}

async function openRunDetail(page: Page, provenance: Record<string, unknown> | null): Promise<void> {
  await page.route(`**/api/v1/agents/${AGENT_ID}/versions/${VERSION_ID}`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: VERSION_ID,
        agent_id: AGENT_ID,
        agent_name: 'PR Reviewer',
        version_no: 3,
        status: 'published',
        kind: 'harness',
        harness: 'opencodev1',
        model_class: 'builder',
        resolved_digest: 'a'.repeat(64),
        bundle_digest: 'b'.repeat(64),
        source: 'authored',
        required_environment_capabilities: ['harness:opencodev1'],
      }),
    }),
  )
  await page.route(`**/api/v1/runs/${RUN_ID}`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runDetail(provenance)) })
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' })
  })
  await page.route(`**/api/v1/runs/${RUN_ID}/io`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ outputs_json: null, input_payload: null, node_labels: { [NODE_ID]: 'Review node' } }),
    }),
  )
  await page.route(`**/api/v1/runs/${RUN_ID}/hitl/pending`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ reviews: [] }) }),
  )
  await page.route(`**/api/v1/runs/${RUN_ID}/events*`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ events: [] }) }),
  )
  await page.goto(`/runs/${RUN_ID}`)
  await expect(page.getByTestId('run-detail-agent-provenance')).toBeVisible({ timeout: 30_000 })
}

test.describe('Run detail Farna Agent provenance (FAR-3530)', { tag: '@regression' }, () => {
  test.setTimeout(90_000)

  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
  })

  test('shows derived observed and reported provenance with the typed bootstrap failure', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await openRunDetail(page, agentProvenance())

    const card = page.getByTestId('run-detail-agent-provenance')
    await expect(card).toContainText('Dispatched with')
    await expect(card.getByTestId('run-agent-provenance-pin')).toContainText('PR Reviewer')
    await expect(card.getByTestId('run-agent-provenance-pin')).toContainText('v3')
    await expect(card.getByTestId('run-agent-provenance-pin')).toContainText('Review node')
    await expect(card.getByTestId('run-agent-provenance-agent-link')).toHaveAttribute(
      'href',
      `/agents/${AGENT_ID}/version?version=${VERSION_ID}`,
    )
    await expect(card.getByTestId('run-agent-provenance-agent-version-id')).toContainText(VERSION_ID)
    await expect(card.getByTestId('run-agent-provenance-observed')).toHaveAttribute('data-provenance-class', 'observed')
    await expect(card.getByTestId('run-agent-provenance-reported')).toHaveAttribute('data-provenance-class', 'reported')
    await expect(card.getByTestId('run-agent-provenance-bootstrap-code')).toHaveText('bootstrap.digest_mismatch')
    await expect(card.getByTestId('run-agent-provenance-bootstrap-stage')).toContainText('Bootstrapper')
    await expect(card.getByTestId('run-agent-provenance-exit-code')).toContainText('78')
    await expect(card.getByTestId('run-agent-provenance-reported-output')).toContainText('Opened pull request')
    await expect(card.getByTestId('run-agent-provenance-pr-link')).toHaveAttribute(
      'href',
      'https://github.com/farnalabs/farna-control/pull/11',
    )
    await expect(page.locator('body')).not.toContainText('secretref')
    await expect(page.locator('body')).not.toContainText('leaked-vault-key')

    await card.getByTestId('run-agent-provenance-agent-link').click()
    await expect(page.getByTestId('agent-version-view')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('agent-version-view-version-id')).toContainText(VERSION_ID)
    await expect(page.getByTestId('agent-version-view-version')).toContainText('v3')
  })

  test('omits the provenance card when the run has no agent pins', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.route(`**/api/v1/runs/${RUN_ID}`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runDetail(null)) }),
    )
    await page.route(`**/api/v1/runs/${RUN_ID}/io`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ outputs_json: null }) }),
    )
    await page.route(`**/api/v1/runs/${RUN_ID}/hitl/pending`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ reviews: [] }) }),
    )
    await page.route(`**/api/v1/runs/${RUN_ID}/events*`, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ events: [] }) }),
    )
    await page.goto(`/runs/${RUN_ID}`)
    await expect(page.getByTestId('run-detail-copy-run-id')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('run-detail-agent-provenance')).toHaveCount(0)
  })
})

import fs from 'node:fs'
import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin } from './setup/fixtures'
import { captureScreen, prepareCapturePage, useCapturePage } from './setup/capture'

async function stubPopulatedPipelines(page: Page): Promise<void> {
  await page.route('**/api/v1/pipelines*', (route) => {
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: [
          {
            id: '1',
            name: 'Demo Pipeline',
            organisation_id: '1',
            description: 'A demo pipeline to test the golden path',
            visibility: 'org',
            status: 'idle',
            created_at: '2025-01-01T00:00:00Z',
            updated_at: '2025-01-01T00:00:00Z',
            archived_at: null,
          },
        ],
        total: 1,
      }),
    })
  })
}

async function openPopulatedPipelineList(page: Page): Promise<void> {
  await stubPopulatedPipelines(page)
  await page.goto('/pipelines')
  await expect(page.locator('h1')).toContainText('Pipelines')
  await expect(page.getByTestId('filter-bar-search')).toBeVisible()
  const pipelineRow = page.getByTestId('pipeline-tree-row-1').first()
  await expect(pipelineRow).toBeVisible({ timeout: 5000 })
  await expect(pipelineRow).toContainText('Demo Pipeline')
}

test.describe('First-Run Golden Path', { tag: "@regression" }, () => {
  test.skip(({ env }) => env.name !== 'local', 'Requires local mock with specific pipeline data')

  test('golden path: login -> browse pipelines', { tag: "@regression" }, async ({ page, env }) => {
    // Step 1: Navigate to app and log in
    await loginAsAdmin(page, env)

    await openPopulatedPipelineList(page)
  })

  test('dashboard shows pipeline summary for first-run user', { tag: "@regression" }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.goto('/')

    // Dashboard should be visible with pipeline count or recent activity
    await expect(page.getByTestId('dashboard-title')).toBeVisible({ timeout: 5000 })
  })

  test('demo pipeline exists in library', { tag: "@regression" }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.goto('/pipelines')

    // At least one pipeline should be visible (from the mock) — wait for the
    // list to render before counting (locator.count() does not auto-wait).
    const pipelineRows = page.locator('[data-testid^="pipeline-list-card"], [data-testid^="pipeline-tree-row-"]')
    await expect(pipelineRows.first()).toBeVisible()
    const count = await pipelineRows.count()
    expect(count).toBeGreaterThanOrEqual(1)
  })
})

const captureTest = test.extend<{ page: Page }>({
  page: async ({ baseURL }, use) => {
    await useCapturePage({ baseURL }, use)
  },
})

captureTest.describe('First-Run Golden Path screenshot captures', { tag: '@capture' }, () => {
  captureTest.skip(({ env }) => env.name !== 'local', 'Requires local mock with specific pipeline data')

  captureTest('captures the populated pipeline list', { tag: '@capture' }, async ({ page, env }) => {
    await prepareCapturePage(page)
    await loginAsAdmin(page, env)
    await openPopulatedPipelineList(page)

    const capture = await captureScreen(page, 'pipeline-list.png')
    expect(fs.existsSync(capture.path)).toBe(true)
    expect(capture.manifest.captures).toContain('pipeline-list.png')
  })
})

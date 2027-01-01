import type { Page } from '@playwright/test'
import { test, expect, loginAsAdmin } from './setup/fixtures'

/**
 * FAR-3683: the runs list must stay scannable at 20+ concurrent runs without
 * Workspaces — pipeline grouping with per-group counts, a compact summary
 * header, status grouping, URL/localStorage filter persistence and mobile
 * layout. The list API is mocked with 24 seeded runs across three pipelines so
 * both the desktop and mobile cases are deterministic on every target.
 */

interface SeedRun {
  run_id: string
  pipeline_id: string
  pipeline_name: string
  status: string
  trigger_type: string
  queue_priority: number
  run_number: number
  created_at: string
  started_at: string | null
  completed_at: string | null
  error_code: string | null
  error_detail: string | null
  total_cost_usd: number | null
  account_id: string | null
  execution_origin: string | null
  capacity?: { active_runs: number; concurrency_limit: number | null; waiting: boolean }
}

const PIPELINES = [
  { id: 'p1', name: 'Deploy Service' },
  { id: 'p2', name: 'Nightly QA' },
  { id: 'p3', name: 'Docs Build' },
]

const STATUSES_BY_PIPELINE: Record<string, string[]> = {
  p1: ['running', 'running', 'pending', 'complete', 'complete', 'failed', 'check_failed', 'complete'],
  p2: ['awaiting_human', 'complete', 'complete', 'complete', 'complete', 'complete', 'failed', 'stalled'],
  // The last four p3 runs land on page 2: an active run and a capacity-blocked
  // queued run live on the later page so page-scoped summary figures are tested
  // against later-page active work.
  p3: ['complete', 'complete', 'complete', 'complete', 'running', 'pending', 'complete', 'complete'],
}

const NOW = new Date().toISOString()

function buildRuns(): SeedRun[] {
  const runs: SeedRun[] = []
  for (const pipeline of PIPELINES) {
    STATUSES_BY_PIPELINE[pipeline.id].forEach((status, index) => {
      const terminal = !['running', 'pending', 'awaiting_human'].includes(status)
      const run: SeedRun = {
        run_id: `${pipeline.id}-run-${index}`,
        pipeline_id: pipeline.id,
        pipeline_name: pipeline.name,
        status,
        trigger_type: index % 3 === 0 ? 'cron' : 'manual',
        queue_priority: 5,
        run_number: index + 1,
        created_at: NOW,
        started_at: status === 'pending' ? null : NOW,
        completed_at: terminal ? NOW : null,
        error_code: status === 'failed' ? 'harness.worker_failed' : null,
        error_detail: null,
        total_cost_usd: 0.12,
        account_id: null,
        execution_origin: null,
      }
      if (status === 'pending') {
        run.capacity = { active_runs: 2, concurrency_limit: 2, waiting: true }
      }
      runs.push(run)
    })
  }
  return runs
}

const SEED_RUNS = buildRuns()

async function mockRunsApi(page: Page): Promise<void> {
  await page.route('**/api/v1/runs**', (route) => {
    const url = new URL(route.request().url())
    if (url.pathname !== '/api/v1/runs' || route.request().method() !== 'GET') {
      return route.fallback()
    }
    const status = url.searchParams.get('status')
    const triggerType = url.searchParams.get('trigger_type')
    const pipelineId = url.searchParams.get('pipeline_id')
    const search = url.searchParams.get('search')?.toLowerCase()
    const createdAfter = url.searchParams.get('created_after')
    const matched = SEED_RUNS.filter((run) => {
      if (status && run.status !== status) return false
      if (triggerType && run.trigger_type !== triggerType) return false
      if (pipelineId && run.pipeline_id !== pipelineId) return false
      if (search && !run.pipeline_name.toLowerCase().includes(search)) return false
      if (createdAfter && Date.parse(run.created_at) < Date.parse(createdAfter)) return false
      return true
    })
    // Mirror the backend's 20-row keyset page so 24 seeded runs really span two pages.
    const cursor = url.searchParams.get('cursor')
    const offset = cursor?.startsWith('cursor-') ? Number.parseInt(cursor.slice('cursor-'.length), 10) : 0
    const pageSize = 20
    const items = matched.slice(offset, offset + pageSize)
    const nextOffset = offset + pageSize
    const hasMore = nextOffset < matched.length
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items,
        total: matched.length,
        page: 1,
        page_size: pageSize,
        next_cursor: hasMore ? `cursor-${nextOffset}` : null,
        has_more: hasMore,
      }),
    })
  })
  await page.route('**/api/v1/pipelines**', (route) => {
    const url = new URL(route.request().url())
    if (url.pathname !== '/api/v1/pipelines' || route.request().method() !== 'GET') {
      return route.fallback()
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: PIPELINES, total: PIPELINES.length }),
    })
  })
}

async function openRuns(page: Page, path = '/runs'): Promise<void> {
  await page.goto(path)
  await expect(page.getByTestId('runs-list-summary')).toBeVisible({ timeout: 30_000 })
}

test.describe('Runs list legibility (FAR-3683)', { tag: '@regression' }, () => {
  test.beforeEach(async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
    await mockRunsApi(page)
  })

  test('groups 20+ runs by pipeline with summary and collapsible groups', { tag: '@regression' }, async ({ page }) => {
    await openRuns(page)

    // Compact summary scoped to the loaded page: 4 active on page 1, 20 loaded
    // of the 24-run filtered total, and one capacity-blocked run on this page.
    await expect(page.getByTestId('runs-list-summary')).toContainText('On this page:')
    await expect(page.getByTestId('runs-list-summary-active')).toHaveText('4')
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
    await expect(page.getByTestId('runs-list-summary-queue')).toContainText('1 waiting for capacity')

    // Pipeline grouping is the default with per-group active/completed/failed counts.
    const p1Toggle = page.getByTestId('runs-list-group-toggle-pipeline:p1')
    await expect(p1Toggle).toBeVisible()
    await expect(p1Toggle).toContainText('Deploy Service')
    await expect(p1Toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(page.getByTestId('runs-list-group-active-pipeline:p1')).toContainText('3')
    await expect(page.getByTestId('runs-list-group-completed-pipeline:p1')).toContainText('3')
    await expect(page.getByTestId('runs-list-group-failed-pipeline:p1')).toContainText('2')
    await expect(page.getByTestId('runs-list-group-toggle-pipeline:p2')).toBeVisible()
    await expect(page.getByTestId('runs-list-group-toggle-pipeline:p3')).toBeVisible()

    // The API's 20-row keyset page renders while the summary shows loaded of total.
    await expect(page.locator('[data-testid^="runs-list-view-"]')).toHaveCount(20)
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')

    // Collapse hides only that group's rows; the toggle stays keyboard operable.
    await p1Toggle.click()
    await expect(p1Toggle).toHaveAttribute('aria-expanded', 'false')
    await expect(page.getByTestId('runs-list-view-p1-run-0')).toBeHidden()
    await expect(page.getByTestId('runs-list-view-p2-run-0')).toBeVisible()
    await p1Toggle.focus()
    await page.keyboard.press('Enter')
    await expect(p1Toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(page.getByTestId('runs-list-view-p1-run-0')).toBeVisible()
  })

  test('filters persist in the URL across reload and clear back to 24 runs with status grouping', { tag: '@regression' }, async ({ page }) => {
    await openRuns(page)

    // Status filter narrows the list, updates the URL and re-summarises.
    await page.getByTestId('filter-bar-status').click()
    await page.locator('[data-value="failed"]').click()
    await expect(page).toHaveURL(/status=failed/)
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('2')
    await expect(page.getByTestId('runs-list-view-p1-run-5')).toBeVisible()
    await expect(page.getByTestId('runs-list-view-p2-run-6')).toBeVisible()
    await expect(page.getByTestId('runs-list-view-p3-run-0')).toHaveCount(0)

    // Pipeline filter narrows further; the URL carries both filters.
    await page.getByTestId('filter-bar-pipeline_id').click()
    await page.locator('[data-value="p2"]').click()
    await expect(page).toHaveURL(/pipeline_id=p2/)
    await expect(page).toHaveURL(/status=failed/)
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('1')
    await expect(page.getByTestId('runs-list-group-toggle-pipeline:p2')).toBeVisible()

    // Time filter is shareable in the URL too.
    await page.getByTestId('filter-bar-time').click()
    await page.locator('[data-value="24h"]').click()
    await expect(page).toHaveURL(/time=24h/)

    // Reload restores the same filter set from the URL (shareable/back-safe).
    await page.reload()
    await expect(page.getByTestId('runs-list-summary')).toBeVisible({ timeout: 30_000 })
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('1')
    await expect(page.getByTestId('filter-bar-status')).toContainText('Failed')

    // Clear filters restores the full list and the clean URL.
    await page.getByTestId('runs-list-clear-filters').click()
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
    await expect(page).not.toHaveURL(/status=|pipeline_id=|time=/)

    // Status grouping replaces pipeline grouping and keeps the URL in sync.
    await page.getByTestId('runs-list-group-by').click()
    await page.getByRole('option', { name: 'Status', exact: true }).click()
    await expect(page).toHaveURL(/group_by=status/)
    await expect(page.getByTestId('runs-list-group-toggle-status:active')).toBeVisible()
    await expect(page.getByTestId('runs-list-group-toggle-status:completed')).toBeVisible()
    await expect(page.getByTestId('runs-list-group-toggle-status:failed')).toBeVisible()
    await expect(page.getByTestId('runs-list-group-toggle-pipeline:p1')).toHaveCount(0)
  })

  test('scopes summary figures to the loaded page with later-page active runs and keeps the total honest', { tag: '@regression' }, async ({ page }) => {
    await openRuns(page)

    // Page 1: 20 loaded of 24, 4 active on this page, one capacity-blocked run.
    await expect(page.getByTestId('runs-list-summary-active')).toHaveText('4')
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
    await expect(page.getByTestId('runs-list-summary-queue')).toContainText('1 waiting for capacity')

    // Page 2 carries the later-page active + capacity-blocked runs; the total
    // still names the full filtered list.
    await page.getByTestId('runs-list-next-page').click()
    await expect(page).toHaveURL(/cursor=cursor-20/)
    await expect(page.locator('[data-testid^="runs-list-view-"]')).toHaveCount(4)
    await expect(page.getByTestId('runs-list-summary-active')).toHaveText('2')
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('4')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
    await expect(page.getByTestId('runs-list-summary-queue')).toContainText('1 waiting for capacity')
  })
})

test.describe('Runs list legibility — mobile', { tag: '@regression' }, () => {
  test.use({ viewport: { width: 390, height: 844 } })

  test.beforeEach(async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.addInitScript(() => {
      localStorage.setItem('assistant-panel-state', 'closed')
    })
    await mockRunsApi(page)
  })

  test('stays legible without horizontal overflow and exposes the no-matches empty state', { tag: '@regression' }, async ({ page }) => {
    await openRuns(page)

    await expect(page.getByTestId('runs-list-summary-active')).toHaveText('4')
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
    const p1Toggle = page.getByTestId('runs-list-group-toggle-pipeline:p1')
    await expect(p1Toggle).toBeVisible()
    await expect(page.getByTestId('runs-list-group-failed-pipeline:p1')).toBeVisible()

    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
    expect(overflow).toBeLessThanOrEqual(1)

    // A filter with no matches shows the no-matches empty state (not the no-runs one),
    // and its clear action restores the seeded list on a phone viewport.
    await page.getByTestId('filter-bar-status').click()
    await page.locator('[data-value="rejected"]').click()
    await expect(page).toHaveURL(/status=rejected/)
    await expect(page.getByTestId('runs-list-no-matches')).toBeVisible()
    await expect(page.getByTestId('runs-list-empty')).toHaveCount(0)
    await page.getByTestId('runs-list-no-matches-clear').click()
    await expect(page.getByTestId('runs-list-summary-total')).toHaveText('20')
    await expect(page.getByTestId('runs-list-summary')).toContainText('of 24 total')
  })
})

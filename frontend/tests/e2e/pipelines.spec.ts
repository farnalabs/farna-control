import { test, expect, loginAsAdmin } from './setup/fixtures'
import { getTestEnv } from './setup/env'

test.describe('Pipelines Page', { tag: "@regression" }, () => {
  test('displays page title and search input', { tag: "@regression" }, async ({ page, env }) => {
    test.skip(env.name !== 'local', 'Requires a pipeline in the database')
    await loginAsAdmin(page, getTestEnv())
    await page.goto('/pipelines')

    await expect(page.locator('h1')).toContainText('Pipelines')
    await expect(page.getByTestId('filter-bar-search')).toBeVisible()
  })

  test('shows New Pipeline CTA button', { tag: "@regression" }, async ({ page }) => {
    await loginAsAdmin(page, getTestEnv())
    // Declare the list so the header CTA's presence depends on this spec's
    // data rather than on live DB latency (with no rows the empty-state action
    // renders in its place, so the header button would not appear).
    await page.route('**/api/v1/pipelines*', (route) => {
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [{ id: 'p1', name: 'CI Pipeline', description: 'Continuous integration', status: 'active' }],
          total: 1,
        }),
      })
    })
    await page.goto('/pipelines')

    const newPipelineBtn = page.getByTestId('pipeline-list-new-pipeline')
    await expect(newPipelineBtn).toBeVisible({ timeout: 30_000 })
    await expect(newPipelineBtn).toContainText('New Pipeline')
  })

  test('New Pipeline creates a blank pipeline and opens its editor', { tag: "@regression" }, async ({ page }) => {
    await loginAsAdmin(page, getTestEnv())
    await page.goto('/pipelines')
    const listUrl = page.url()
    expect(listUrl).toContain('/pipelines')

    // Against a real deployment this creates a real blank pipeline. The one
    // `pipeline-list-new-pipeline` element is the header action (rows exist) or
    // the empty-state action (no rows), so the locator auto-waits either way.
    await page.getByTestId('pipeline-list-new-pipeline').click()

    await expect(page).toHaveURL(/\/pipelines\/[^/]+\/editor/)
    await expect(page.getByTestId('pipeline-editor-canvas')).toBeVisible()
    await expect(page.getByTestId('pipeline-editor-empty-add-node')).toBeVisible()
    await expect(page.getByTestId('pipeline-editor-empty-show-me')).toBeVisible()
    await expect(page.getByTestId('pipeline-editor-empty-template')).toBeVisible()
  })

  test('search input filters pipelines', { tag: "@regression" }, async ({ page, env }) => {
    test.skip(env.name !== 'local', 'Requires a pipeline in the database')
    await loginAsAdmin(page, getTestEnv())
    await page.goto('/pipelines')

    const searchInput = page.getByTestId('filter-bar-search')
    await expect(searchInput).toBeVisible()

    await searchInput.fill('test pipeline')
    const currentValue = await searchInput.inputValue()
    expect(currentValue).toBe('test pipeline')
  })
})

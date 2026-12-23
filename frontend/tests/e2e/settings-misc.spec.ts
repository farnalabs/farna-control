import { test, expect, loginAsAdmin, loginForSystemRoute, isDevModeTarget } from './setup/fixtures'

test.describe('Settings HITL Review', { tag: "@regression" }, () => {
  test('renders the HITL Review page', { tag: "@regression" }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.goto('/settings/hitl-review')
    await expect(page.locator('h1')).toContainText('HITL Review')
    if (env.name === 'local') {
      await expect(page.getByTestId('filter-bar-status')).toBeVisible()
    }
  })
})

test.describe('Settings Browser Monitoring', { tag: "@regression" }, () => {
  test('renders the Browser Monitoring page', { tag: "@regression" }, async ({ page, env }) => {
    const systemAdmin = await loginForSystemRoute(page, env)
    await page.goto('/settings/monitoring')
    if (!systemAdmin) {
      // FAR-938: the SYSTEM sidebar group is system-admin-only. The staging/prod
      // e2e identity is a regular org admin, so FAR-2664 refuses the navigation
      // onto the locked page (naming the instance-admin restriction) instead of
      // silently bouncing back to the dashboard.
      await expect(page).toHaveURL(/\/locked\?.*reason=system_admin/)
      await expect(page.getByTestId('locked-route')).toBeVisible()
      await expect(page.locator('h1')).toContainText('restricted to instance administrators')
      return
    }
    await expect(page.locator('h1')).toContainText('Browser Monitoring')
  })
})

test.describe('Settings Rate Limits', { tag: "@regression" }, () => {
  test('renders the Rate Limits page', { tag: "@regression" }, async ({ page, env }) => {
    test.skip(!isDevModeTarget(env), 'Route is dev-mode-gated (unreleased); only runs on a dev-mode target')
    await loginForSystemRoute(page, env)
    await page.goto('/settings/rate-limits')
    await expect(page.locator('h1')).toContainText('Rate Limits')
    if (env.name === 'local') {
      await expect(page.getByTestId('rate-limits-title')).toBeVisible()
    }
  })
})

test.describe('Settings Assistant Skills', { tag: "@regression" }, () => {
  test('renders the Assistant Skills page', { tag: "@regression" }, async ({ page, env }) => {
    test.skip(!isDevModeTarget(env), 'Route is dev-mode-gated (unreleased); only runs on a dev-mode target')
    await loginAsAdmin(page, env)
    await page.goto('/settings/assistant')
    await expect(page.locator('h1')).toContainText('My Assistant Skills')
    if (env.name === 'local') {
      await expect(page.getByTestId('assistant-user-skills-add')).toBeVisible()
    }
  })
})

test.describe('Settings Runtime Config', { tag: "@regression" }, () => {
  test('renders the Runtime Config page', { tag: "@regression" }, async ({ page, env }) => {
    const systemAdmin = await loginForSystemRoute(page, env)
    await page.goto('/settings/runtime-config')
    if (!systemAdmin) {
      await expect(page).toHaveURL(/\/locked\?.*reason=system_admin/)
      await expect(page.getByTestId('locked-route')).toBeVisible()
      await expect(page.locator('h1')).toContainText('restricted to instance administrators')
      return
    }
    await expect(page.locator('h1')).toContainText('Runtime Configuration')
    if (env.name === 'local') {
      await expect(page.getByTestId('settings-runtime-config-reload')).toBeVisible()
    }
  })
})

import { test, expect, loginForSystemRoute } from './setup/fixtures'

test.describe('Features', { tag: "@regression" }, () => {
  test('features page loads', { tag: "@regression" }, async ({ page, env }) => {
    await loginForSystemRoute(page, env)
    await page.goto('/admin/features')

    await expect(page.locator('h1')).toContainText(/^Features$/i)
  })
})

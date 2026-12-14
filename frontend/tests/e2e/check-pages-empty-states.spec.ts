import { test, expect, loginAsAdmin } from './setup/fixtures'

test.describe('Check Pages Empty States', () => {
  test('check proposal and variant compare pages show content (not blank) when empty', { tag: "@regression" }, async ({ page, env }) => {
    await loginAsAdmin(page, env)

    await page.goto('/checks/proposals')
    await expect(page.locator('#app')).not.toBeEmpty()

    await page.goto('/variants/compare')
    await expect(page.locator('#app')).not.toBeEmpty()
  })
})

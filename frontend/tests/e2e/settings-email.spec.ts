import { test, expect, loginAsAdmin, loginForSystemRoute } from './setup/fixtures'

test.describe('Settings Email', { tag: "@regression" }, () => {
  test('renders the Email Settings page', { tag: "@regression" }, async ({ page, env }) => {
    // Email delivery is organisation-scoped (the API lives under
    // /api/v1/admin/org/{org_id}), so /settings/email lives in the ADMIN
    // sidebar group behind required_roles: [admin] (#2455 moved it out of the
    // system-admin-only SYSTEM group). The staging/prod e2e identity is a
    // regular org admin and therefore reaches the page;
    // loginForSystemRoute's extra is_system_admin claim is no longer needed
    // here.
    await loginAsAdmin(page, env)
    if (env.name === 'local') {
      // Registered after login so it is not shadowed by setupLocalMockApi's
      // catch-all (Playwright matches the last registered route first).
      await page.route('**/api/v1/email/config*', (route) => {
        route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ smtp_host: 'smtp.example.com', smtp_port: 587, from_address: 'noreply@example.com', encryption: 'tls', enabled: true }) })
      })
    }
    await page.goto('/settings/email')
    await expect(page).toHaveURL(/\/settings\/email$/)
    await expect(page.locator('h1')).toContainText('Email Settings')
  })
})

test.describe('Settings Error Forwarders', { tag: "@regression" }, () => {
  test('renders the Error Forwarders page', { tag: "@regression" }, async ({ page, env }) => {
    const systemAdmin = await loginForSystemRoute(page, env)
    await page.goto('/settings/error-forwarders')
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
    await expect(page.locator('h1')).toContainText('Error Forwarders')
  })
})

test.describe('Settings Observability', { tag: "@regression" }, () => {
  test('renders the Observability page', { tag: "@regression" }, async ({ page, env }) => {
    const systemAdmin = await loginForSystemRoute(page, env)
    await page.goto('/settings/observability')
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
    await expect(page.locator('h1')).toContainText('Observability')
    if (env.name === 'local') {
      await expect(page.getByTestId('settings-observability-otlp-endpoint')).toBeVisible()
    }
  })
})

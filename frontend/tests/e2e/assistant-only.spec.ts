import { test, expect, authenticateSmoke, isDevModeTarget } from './setup/fixtures'

// Craft a real JWT (header.payload.signature) whose payload carries
// org_role: 'admin' so the admin-role sidebar filter shows /admin/assistant.
function b64url(input: unknown): string {
  return Buffer.from(JSON.stringify(input)).toString('base64url')
}

function adminJwt(): string {
  const header = b64url({ alg: 'HS256', typ: 'JWT' })
  const now = Math.floor(Date.now() / 1000)
  const payload = b64url({
    sub: '1',
    email: 'admin@example.com',
    name: 'Admin',
    org_role: 'admin',
    is_system_admin: true,
    iat: now,
    exp: now + 3600,
  })
  return `${header}.${payload}.mocked-signature`
}

test.describe('Assistant-only mode at /assistant', { tag: '@smoke' }, () => {
  test('sidebar omits the /admin/assistant row; /admin/assistant and /assistant render behind auth', { tag: '@smoke' }, async ({ page, env }) => {
    test.setTimeout(120_000)
    test.skip(!isDevModeTarget(env), 'Assistant is dev-mode-gated (unreleased); only runs on a dev-mode target')

    await authenticateSmoke(page, env)

    // Register the dev_mode plan stub AFTER loginAsAdmin: setupLocalMockApi
    // installs a catch-all **/api/v1/** route, and Playwright matches the
    // LAST-registered route first, so a plan stub registered before it would
    // be shadowed. FAR-1809 repointed the plan bootstrap at the caller-scoped
    // GET /api/v1/plan, which now also carries the flags / dev mode.
    await page.route('**/api/v1/plan', (route) => {
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          flags: [{ name: 'assistant', currently_active: true }],
          license: { tier: 'team' },
          dev_mode: true,
        }),
      })
    })

    // The /assistant page gates on the capability endpoint before it fetches
    // sessions; chat_only permits the single-conversation page.
    await page.route('**/api/v1/me/assistant/capabilities', (route) => {
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ tier: 'chat_only', enabled: true, capabilities: ['chat'], ui_read: false, edits: false }),
      })
    })

    // The mock login token is not a JWT — swap in one with org_role 'admin'
    // so the admin-role router/route gates accept the /admin/assistant page.
    await page.evaluate((token) => {
      localStorage.setItem('farna_access_token', token)
    }, adminJwt())

    await page.goto('/')
    await expect(page.locator('button[aria-controls="sidebar-group-configuration"]').first()).toBeVisible({ timeout: 30000 })

    // FAR-3300 removed /admin/assistant from the CONFIGURATION group while
    // keeping the route reachable directly and via the command palette. Expand
    // CONFIGURATION; a member that still belongs to the group (/admin/connectors)
    // proves the section opened, and the assistant row must be absent even with
    // the `assistant` flag enabled and dev mode on.
    await page.click('button[aria-controls="sidebar-group-configuration"] >> nth=0')
    await expect(page.locator('a[href="/admin/connectors"]').first()).toBeVisible()
    await expect(page.locator('a[href="/admin/assistant"]')).toHaveCount(0)

    // /assistant is a bare route, never listed in the sidebar.
    await expect(page.locator('a[href="/assistant"]')).toHaveCount(0)

    // Direct navigation to /admin/assistant still renders the config view
    // behind the auth + feature-flag guards.
    await page.route('**/api/v1/admin/assistant/config', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ access_list: { user_ids: [], team_ids: [], org_roles: [] }, default_provider: 'anthropic', default_model: 'claude-sonnet-4-20250514', default_context_window: 200000, allowed_providers: ['anthropic', 'openai'], allowed_models: [], system_prompt: '', additional_guidance: '', permission_mode: 'safe', tool_permissions: {}, rate_limit_max_actions: 30, rate_limit_window_seconds: 60, auto_execute_threshold: 0.8, nogo_page_patterns: [], nogo_selector_patterns: [], allowed_selectors: [], allowed_page_patterns: [] }) })
    })
    await page.route('**/api/v1/admin/assistant/available-providers', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ native: [{ id: 'anthropic', label: 'Anthropic' }, { id: 'openai', label: 'OpenAI' }], custom_types: [] }) })
    })
    await page.route('**/api/v1/admin/assistant/skills', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: '[]' })
    })
    await page.route('**/api/v1/admin/assistant/context-sources', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({}) })
    })
    await page.route('**/api/v1/admin/users**', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], total: 0 }) })
    })
    await page.route('**/api/v1/admin/teams**', (route) => {
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], total: 0 }) })
    })
    await page.goto('/admin/assistant')
    await expect(page).toHaveURL(/\/admin\/assistant$/)
    await expect(page.locator('h1')).toContainText('Assistant Configuration')

    // Direct navigation to /assistant renders the simplified single-conversation
    // page behind the auth guard (dev mode is on, so the unreleased guard passes).
    await page.goto('/assistant')
    await expect(page.locator('[data-testid="assistant-only-view"]')).toBeVisible()
    await expect(page.locator('[data-testid="assistant-only-unavailable"]')).toHaveCount(0)
    await expect(page.locator('[data-testid="assistant-only-new-conversation"]')).toBeVisible()
    await expect(page.locator('[data-testid="assistant-only-banner"]')).toHaveCount(0)
  })
})

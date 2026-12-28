import { test, expect, loginAsAdmin } from './setup/fixtures'

const PERMISSIONS = ['agent.list', 'agent.create', 'agent.update', 'agent.publish', 'snippet.list']
const AGENTS_LIST_URL = /\/api\/v1\/agents(?:\?.*)?$/
const MODEL_BACKENDS_URL = /\/api\/v1\/model-backends(?:\?.*)?$/
const SCHEMAS_URL = /\/api\/v1\/schemas(?:\?.*)?$/
const LIBRARIES_URL = /\/api\/v1\/libraries(?:\?.*)?$/
const PUBLISH_URL = /\/api\/v1\/agents\/agent-new\/versions\/draft-1\/publish$/
const AGENT_VERSIONS_URL = /\/api\/v1\/agents\/agent-new\/versions(?:\?.*)?$/

test.describe('Agent management UI', { tag: '@regression' }, () => {
  test('lists agents, opens the detail summary and shows the current version preview', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.route('**/api/v1/auth/permissions', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ permissions: PERMISSIONS }) }),
    )
    await page.route(AGENTS_LIST_URL, (route) => {
      if (route.request().method() !== 'GET') return route.continue()
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'agent-1',
              name: 'Review bot',
              description: 'Reviews diffs',
              kind: 'harness',
              slug: 'review-bot',
              current_version_id: 'version-1',
              current_version_no: 2,
              current_version_status: 'published',
              current_version_parent_no: 1,
              current_version_digest: 'sha256:agent-digest',
              current_version_harness: 'opencodev1',
              used_by_count: 3,
            },
          ],
          total: 1,
          page: 1,
          page_size: 100,
        }),
      })
    })
    await page.route('**/api/v1/agents/agent-1/versions/version-1', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'version-1',
          version_no: 2,
          status: 'published',
          kind: 'harness',
          harness: 'opencodev1',
          parent_version_id: 'version-0',
          parent_version_no: 1,
          bundle_digest: 'sha256:version-digest',
          prompt_template: 'Version prompt preview',
        }),
      }),
    )
    await page.route('**/api/v1/agents/agent-1', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          slug: 'review-bot',
          current_version_id: 'version-1',
          current_version_no: 2,
          current_version_status: 'published',
          current_version_parent_no: 1,
          current_version_digest: 'sha256:agent-digest',
          current_version_harness: 'opencodev1',
          used_by_count: 3,
          prompt_template: 'Agent prompt',
        }),
      }),
    )

    await page.goto('/agents')
    const row = page.getByTestId('agents-list-row-agent-1')
    await expect(row).toBeVisible()
    await expect(row).toContainText('Review bot')
    await expect(row).toContainText('v2')
    await expect(row).toContainText('3 in use')

    await row.click()
    await expect(page).toHaveURL(/\/agents\/agent-1$/)
    await expect(page.getByTestId('agent-detail-summary')).toContainText('sha256:version-digest')
    await expect(page.getByTestId('agent-detail-preview')).toContainText('Version prompt preview')
    await expect(page.getByTestId('agent-detail-edit')).toBeVisible()
  })

  test('shows inheritance provenance and the resolved preview on the agent detail page', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.route('**/api/v1/auth/permissions', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ permissions: [...PERMISSIONS, 'snippet.list', 'secret.use'] }) }),
    )
    await page.route('**/api/v1/agents/agent-1/versions/version-1/preview', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          resolved_digest: 'resolved-e2e-digest',
          bundle_digest: 'bundle-e2e-digest',
          resolved_json: {
            harness: 'opencodev1',
            model: { modelClass: 'builder', modelId: 'gpt-test' },
            roleSnippets: [{ targetKey: 'role-base', slug: 'base-role', name: 'Base Role', body: 'Base role body', origin: 'parent' }],
            guidanceSnippets: [{ targetKey: 'guide-new', slug: 'guide-new', name: 'Guide', body: 'Local guide', origin: 'version' }],
            files: [],
            mcpServers: [],
            secretRefs: [],
            permissions: { read: 'ask' },
            requiredEnvironmentCapabilities: ['harness:opencodev1'],
          },
          provenance: {
            version: { versionId: 'version-1', versionNo: 2 },
            parent: { versionId: 'parent-1', chain: ['parent-1'], depth: 1 },
            snippet: [
              { field: 'role', targetKey: 'role-base', origin: 'parent' },
              { field: 'guidance', targetKey: 'guide-new', origin: 'version' },
            ],
            permission: [{ targetKey: 'read', value: 'ask', origin: 'parent' }],
            capability: [{ targetKey: 'harness:opencodev1', origin: 'parent' }],
            override: [],
            removed: [],
          },
        }),
      }),
    )
    await page.route('**/api/v1/agents/agent-1/versions/version-1', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'version-1',
          version_no: 2,
          status: 'published',
          kind: 'harness',
          harness: 'opencodev1',
          parent_version_id: 'parent-1',
          parent_version_no: 1,
          bundle_digest: 'sha256:version-digest',
          prompt_template: 'Version prompt preview',
        }),
      }),
    )
    await page.route('**/api/v1/agents/agent-1', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          slug: 'review-bot',
          current_version_id: 'version-1',
          current_version_no: 2,
          current_version_status: 'published',
          current_version_parent_no: 1,
          current_version_digest: 'sha256:version-digest',
          current_version_harness: 'opencodev1',
          used_by_count: 2,
          prompt_template: 'Agent prompt',
        }),
      }),
    )
    await page.goto('/agents/agent-1')
    await expect(page.getByTestId('agent-inheritance-summary')).toContainText('Based on version 1')
    await expect(page.getByTestId('agent-inheritance-inherited-list')).toContainText('role-base')
    await expect(page.getByTestId('agent-inheritance-changed-list')).toContainText('guide-new')
    await expect(page.getByTestId('agent-resolved-preview-resolved-digest')).toContainText('resolved-e2e-digest')
    await expect(page.getByTestId('agent-resolved-preview-bundle-digest')).toContainText('bundle-e2e-digest')
  })

  test('starts from a seeded example and publishes a draft version', { tag: '@regression' }, async ({ page, env }) => {
    await loginAsAdmin(page, env)
    await page.route('**/api/v1/auth/permissions', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ permissions: PERMISSIONS }) }),
    )
    await page.route(MODEL_BACKENDS_URL, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }], total: 1, page: 1, page_size: 100 }),
      }),
    )
    await page.route(SCHEMAS_URL, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [{ id: 'schema-1', name: 'Input' }], total: 1, page: 1, page_size: 100 }),
      }),
    )
    await page.route(LIBRARIES_URL, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          items: [
            {
              id: 'lib-h',
              name: 'Seeded Harness',
              slug: 'seeded-harness',
              description: 'Seeded harness example',
              content_json: {
                kind: 'harness',
                harness: 'opencodev1',
                model_class: 'builder',
                prompt_template: 'Seeded prompt',
                required_environment_capabilities: ['docker'],
              },
            },
          ],
          total: 1,
          page: 1,
          page_size: 100,
        }),
      }),
    )
    await page.route(PUBLISH_URL, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'draft-1', version_no: 1, status: 'published', kind: 'harness', bundle_digest: 'sha256:published' }),
      }),
    )
    await page.route(AGENT_VERSIONS_URL, (route) => {
      if (route.request().method() === 'GET') {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            items: [{ id: 'draft-1', version_no: 1, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'sha256:published', parent_version_no: null }],
            total: 1,
          }),
        })
      }
      return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ id: 'draft-1', version_no: 1, status: 'draft' }) })
    })
    await page.route(AGENTS_LIST_URL, (route) => {
      if (route.request().method() === 'GET') {
        return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], total: 0, page: 1, page_size: 100 }) })
      }
      return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ id: 'agent-new', name: 'Seeded Harness', kind: 'harness', slug: 'seeded-harness' }) })
    })

    await page.goto('/agents/new?start_from=seeded')
    await expect(page.getByTestId('agent-editor-start-example')).toBeVisible()
    await page.getByTestId('agent-editor-start-example').getByRole('combobox').click()
    await page.getByRole('option', { name: 'Seeded Harness' }).click()
    await expect(page.getByTestId('agent-editor-prompt')).toHaveValue('Seeded prompt')
    await expect(page.getByTestId('agent-editor-model-class')).toHaveValue('builder')

    for (const testid of ['agent-editor-model-backend', 'agent-editor-input-schema', 'agent-editor-output-schema']) {
      await page.getByTestId(testid).getByRole('combobox').click()
      await page.locator('[data-value="' + (testid === 'agent-editor-model-backend' ? 'mb-1' : 'schema-1') + '"]').last().click()
    }

    await page.getByTestId('agent-editor-publish').click()
    await expect(page.getByTestId('agent-editor-published')).toContainText('sha256:published')
  })
})

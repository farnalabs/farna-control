import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import yaml from 'js-yaml'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'

vi.mock('vue-router', async () => {
  const actual = await vi.importActual<typeof import('vue-router')>('vue-router')
  return actual
})

const { apiGet } = vi.hoisted(() => ({ apiGet: vi.fn() }))
vi.mock('../lib/api/client', () => ({
  api: { GET: apiGet, POST: vi.fn() },
  getAccessToken: vi.fn(),
}))

import appRouter, { hydrateManifestMeta } from '../router'
import { getNavGroups, isNavItemVisible, type NavVisibilityContext } from '../config/navigation'
import AgentsListView from '../views/agents/AgentsListView.vue'
import AgentSnippetsView from '../views/agents/AgentSnippetsView.vue'
import AgentDetailView from '../views/agents/AgentDetailView.vue'
import AgentVersionsView from '../views/agents/AgentVersionsView.vue'

interface ManifestRouteEntry {
  name?: string
  breadcrumb?: string
  parent?: string | null
  sidebar_group?: string | null
  sidebar_order?: number | null
  required_roles?: string[] | null
  required_permissions?: string[] | null
  product_map?: string[] | null
  visibility?: string
}

interface Manifest {
  routes: Record<string, ManifestRouteEntry>
  features: Record<string, { status?: string; behaviours?: string[]; deferrals?: string[] }>
}

const manifest = yaml.load(
  readFileSync(resolvePath(__dirname, '../manifest.yaml'), 'utf-8'),
) as Manifest

function visibilityContext(overrides: Partial<NavVisibilityContext> = {}): NavVisibilityContext {
  return {
    isSystemAdmin: false,
    userRole: 'viewer',
    userPermissions: ['agent.list', 'snippet.list'],
    devMode: false,
    tierInfoLoaded: true,
    planLoaded: true,
    isEntitlementGranted: () => false,
    isDemoSession: false,
    isFeatureEnabled: () => false,
    ...overrides,
  }
}

async function mountAt(path: string, component: object) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/agents', name: 'agent-list', component: AgentsListView },
      { path: '/agents/snippets', name: 'agent-snippets', component: AgentSnippetsView },
      { path: '/agents/:id', name: 'agent-detail', component: AgentDetailView },
      { path: '/agents/:id/versions', name: 'agent-versions', component: AgentVersionsView },
    ],
  })
  await router.push(path)
  await router.isReady()
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(component, { global: { plugins: [router, pinia] } })
}

describe('Agents navigation and route scaffolding', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [] } })
      if (url === '/api/v1/agents/{agent_id}') {
        return Promise.resolve({
          data: {
            id: 'agent-1',
            name: 'Review bot',
            description: 'Reviews diffs',
            kind: 'inline_llm',
            prompt_template: 'Prompt',
            current_version_id: null,
          },
        })
      }
      if (url.includes('/versions')) return Promise.resolve({ data: { items: [] } })
      return Promise.resolve({ data: undefined })
    })
  })

  it('declares the agents route family with manifest names, parents and gates', () => {
    const expected: Record<string, ManifestRouteEntry> = {
      '/agents': {
        name: 'agent-list',
        parent: '/',
        sidebar_group: 'configuration',
        sidebar_order: 35,
        required_roles: ['viewer', 'operator', 'admin'],
        required_permissions: ['agent.list'],
        product_map: ['feat-agents'],
        visibility: 'unreleased',
      },
      '/agents/snippets': {
        name: 'agent-snippets',
        parent: '/agents',
        required_roles: ['viewer', 'operator', 'admin'],
        required_permissions: ['snippet.list'],
        product_map: ['feat-agents'],
        visibility: 'unreleased',
      },
      '/agents/new': {
        name: 'agent-create',
        parent: '/pipelines',
        required_permissions: ['agent.create'],
        product_map: ['feat-agents'],
      },
      '/agents/:id': {
        name: 'agent-detail',
        parent: '/agents',
        required_roles: ['viewer', 'operator', 'admin'],
        required_permissions: ['agent.list'],
        product_map: ['feat-agents'],
        visibility: 'unreleased',
      },
      '/agents/:id/edit': {
        name: 'agent-edit',
        parent: '/pipelines',
        required_permissions: ['agent.update'],
        product_map: ['feat-agents'],
      },
      '/agents/:id/versions': {
        name: 'agent-versions',
        parent: '/agents',
        required_roles: ['viewer', 'operator', 'admin'],
        required_permissions: ['agent.list'],
        product_map: ['feat-agents'],
        visibility: 'unreleased',
      },
    }

    for (const [path, fields] of Object.entries(expected)) {
      const route = manifest.routes[path]
      expect(route, `${path} must be a manifest route`).toBeDefined()
      for (const [key, value] of Object.entries(fields)) {
        expect(route[key as keyof ManifestRouteEntry], `${path} ${key}`).toEqual(value)
      }
    }
  })

  it('registers feat-agents as a covered feature with named deferrals', () => {
    const feature = manifest.features['feat-agents']
    expect(feature).toBeDefined()
    expect(feature.status).toBe('covered')
    expect(feature.behaviours?.some(item => item.startsWith('[ ]'))).toBe(false)
    expect(feature.behaviours?.every(item => item.startsWith('[x]'))).toBe(true)
    expect(feature.deferrals?.length).toBeGreaterThan(0)
  })

  it('places Agents in CONFIGURATION between Runners and MCP, gated to dev mode and permissions', () => {
    const configuration = getNavGroups().find(group => group.id === 'configuration')
    expect(configuration).toBeDefined()
    const paths = configuration!.items.map(item => item.to)
    expect(paths.indexOf('/admin/runners/profiles')).toBeGreaterThanOrEqual(0)
    expect(paths.indexOf('/agents')).toBe(paths.indexOf('/admin/runners/profiles') + 1)
    expect(paths.indexOf('/settings/mcp')).toBe(paths.indexOf('/agents') + 1)

    const agentsItem = configuration!.items.find(item => item.to === '/agents')
    expect(agentsItem).toBeDefined()
    expect(agentsItem!.systemAdminOnly).toBeUndefined()
    expect(agentsItem!.requiredRoles).toEqual(['viewer', 'operator', 'admin'])
    expect(isNavItemVisible(agentsItem!, visibilityContext())).toBe(false)
    expect(isNavItemVisible(agentsItem!, visibilityContext({ devMode: true }))).toBe(true)
    expect(isNavItemVisible(agentsItem!, visibilityContext({ devMode: true, userRole: 'operator' }))).toBe(true)
    expect(isNavItemVisible(agentsItem!, visibilityContext({ devMode: true, userPermissions: [] }))).toBe(false)
  })

  it('resolves every agents route to its manifest name and hydrates breadcrumbs', () => {
    const cases: Array<[string, string]> = [
      ['/agents', 'agent-list'],
      ['/agents/snippets', 'agent-snippets'],
      ['/agents/new', 'agent-create'],
      ['/agents/agent-1', 'agent-detail'],
      ['/agents/agent-1/edit', 'agent-edit'],
      ['/agents/agent-1/versions', 'agent-versions'],
    ]
    for (const [path, name] of cases) {
      const resolved = appRouter.resolve(path)
      expect(resolved.name, path).toBe(name)
    }

    const detail = appRouter.resolve('/agents/agent-1')
    const detailMeta = {
      name: detail.name,
      matched: detail.matched,
      path: detail.path,
      meta: {} as { breadcrumb?: string; parent?: string },
    }
    hydrateManifestMeta(detailMeta as never)
    expect(detailMeta.meta.breadcrumb).toBe('Agent')
    expect(detailMeta.meta.parent).toBe('agent-list')

    const snippets = appRouter.resolve('/agents/snippets')
    const snippetsMeta = {
      name: snippets.name,
      matched: snippets.matched,
      path: snippets.path,
      meta: {} as { breadcrumb?: string; parent?: string },
    }
    hydrateManifestMeta(snippetsMeta as never)
    expect(snippetsMeta.meta.breadcrumb).toBe('Snippets')
    expect(snippetsMeta.meta.parent).toBe('agent-list')

    const versions = appRouter.resolve('/agents/agent-1/versions')
    const versionsMeta = {
      name: versions.name,
      matched: versions.matched,
      path: versions.path,
      meta: {} as { breadcrumb?: string; parent?: string },
    }
    hydrateManifestMeta(versionsMeta as never)
    expect(versionsMeta.meta.breadcrumb).toBe('Agent Versions')
    expect(versionsMeta.meta.parent).toBe('agent-list')
  })

  it('renders the Agent definitions page with Agent definitions and Snippets tabs and the agents tab active', async () => {
    const wrapper = await mountAt('/agents', AgentsListView)
    await flushPromises()
    expect(wrapper.text()).toContain('Agent definitions')
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    const agentsTab = wrapper.get('[data-testid="agents-tab-agents"]')
    expect(agentsTab.attributes('aria-current')).toBe('page')
    expect(agentsTab.attributes('aria-selected')).toBe('true')
    expect(agentsTab.text()).toContain('Agent definitions')
    const snippetsTab = wrapper.get('[data-testid="agents-tab-snippets"]')
    expect(snippetsTab.attributes('href')).toBe('/agents/snippets')
    expect(snippetsTab.attributes('aria-selected')).toBe('false')
    wrapper.unmount()
  })

  it('renders the Snippets page with the snippets tab active', async () => {
    const wrapper = await mountAt('/agents/snippets', AgentSnippetsView)
    expect(wrapper.find('[data-testid="snippet-library"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Snippet library')
    expect(wrapper.get('[data-testid="agents-tab-snippets"]').attributes('aria-current')).toBe('page')
    expect(wrapper.get('[data-testid="agents-tab-snippets"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[data-testid="agents-tab-agents"]').attributes('href')).toBe('/agents')
    wrapper.unmount()
  })

  it('renders the agent detail page with its summary and back link', async () => {
    const wrapper = await mountAt('/agents/agent-1', AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-detail-summary"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Review bot')
    const back = wrapper.get('[data-testid="agent-detail-back-link"]')
    expect(back.attributes('href')).toBe('/agents')
    expect(back.text()).toContain('Back to agents')
    wrapper.unmount()
  })

  it('renders the agent versions page with its heading and back link', async () => {
    const wrapper = await mountAt('/agents/agent-1/versions', AgentVersionsView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Agent Versions')
    const back = wrapper.get('[data-testid="agent-versions-back-link"]')
    expect(back.attributes('href')).toBe('/agents')
    expect(back.text()).toContain('Back to agents')
    wrapper.unmount()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'

const mockManifest = vi.hoisted(() => ({
  routes: {
    '/a': { breadcrumb: 'Alpha Page', feature_flag: 'flag_upper', sidebar_group: 'g_upper', type: 'list_page' },
    '/b': { breadcrumb: 'Beta Page', feature_flag: 'flag_mixed', sidebar_group: 'g_mixed', type: 'list_page' },
    '/c': { feature_flag: 'flag_blank', sidebar_group: 'g_blank', type: 'list_page' },
    '/d': { breadcrumb: 'Detail Page', feature_flag: 'flag_detail_only', sidebar_group: 'g_upper', type: 'detail_page' },
    '/e': { breadcrumb: 'Fallback Group', feature_flag: 'flag_name_only', sidebar_group: 'g_missing', type: 'list_page' },
    '/f': { name: 'Name Only', feature_flag: 'flag_name_fallback', type: 'list_page' },
    '/g': { breadcrumb: 'No Flag' },
    '/h': null,
    '/i': { breadcrumb: 'MCP Settings', feature_flag: 'flag_acronym', sidebar_group: 'g_acronym', type: 'list_page' },
  },
  sidebar_groups: {
    g_upper: { labelKey: 'components.SidebarNav.group_runs' },
    g_mixed: { label: 'Mixed Case' },
    g_blank: { label: '   ' },
    g_acronym: { label: 'MCP' },
  },
}))

vi.mock('@/manifest.yaml', () => ({ default: mockManifest }))

import AdminFeaturesView from '../views/AdminFeaturesView.vue'

const flagNames = [
  'flag_upper',
  'flag_mixed',
  'flag_blank',
  'flag_detail_only',
  'flag_name_only',
  'flag_name_fallback',
  'flag_acronym',
]

const planPayload = {
  license: { tier: 'community', expires_at: null, org_id: null },
  dev_mode: false,
  entitlements: [],
  flags: flagNames.map((name) => ({
    name,
    display_name: `Display ${name}`,
    description: `Description for ${name}`,
    tier: 'community',
    currently_active: true,
    category: 'optional',
    non_configurable_reason: null,
    source: 'default',
    organisation_position: null,
  })),
}

describe('AdminFeaturesView manifest reveals', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('formats grouped reveal labels for every manifest shape', async () => {
    api.GET = vi.fn((path: string) => {
      if (path === '/api/v1/plan') return Promise.resolve({ data: planPayload, error: undefined })
      if (path === '/api/v1/admin/org/feature-flags') return Promise.resolve({ data: { flags: [] }, error: undefined })
      return Promise.resolve({ data: null, error: 'Unknown route' })
    }) as unknown as typeof api.GET
    api.PUT = vi.fn().mockResolvedValue({ data: undefined, error: undefined }) as unknown as typeof api.PUT
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    const metas = wrapper.findAll('[data-testid="feature-meta"]').map((node) => node.text())
    expect(metas[0]).toContain('Reveals Runs > Alpha Page')
    expect(metas[1]).toContain('Reveals Mixed Case > Beta Page')
    expect(metas[2]).toContain('Reveals /c')
    expect(metas[3]).toContain('Reveals Runs > Detail Page')
    expect(metas[4]).toContain('Reveals g_missing > Fallback Group')
    expect(metas[5]).toContain('Reveals Name Only')
    expect(metas[6]).toContain('Reveals MCP > MCP Settings')
    expect(metas[0]).toContain('Everyone is using the default')
  })
})

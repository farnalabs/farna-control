import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'

vi.mock('../manifest.yaml', () => ({
  default: {
    routes: {
      '/crumb': { breadcrumb: 'Crumb', name: 'crumb', feature_flag: 'flag_crumb', sidebar_group: 'upper', type: 'list_page' },
      '/keyed': { breadcrumb: 'Keyed', feature_flag: 'flag_keyed', sidebar_group: 'keyed', type: 'list_page' },
      '/mixed': { breadcrumb: 'Mixed', feature_flag: 'flag_mixed', sidebar_group: 'mixed', type: 'list_page' },
      '/missing-group': { breadcrumb: 'Ghost', feature_flag: 'flag_ghost', sidebar_group: 'ghost', type: 'list_page' },
      '/name-only': { name: 'NameOnly', feature_flag: 'flag_name', sidebar_group: null, type: 'list_page' },
      '/path-only': { feature_flag: 'flag_path', sidebar_group: 'blank', type: 'detail_page' },
      '/detail': { breadcrumb: 'Detail', feature_flag: 'flag_detail', sidebar_group: 'upper', type: 'detail_page' },
      '/nolabel': { breadcrumb: 'NoLabel', feature_flag: 'flag_nolabel', sidebar_group: 'nolabel', type: 'list_page' },
      '/null-route': null,
    },
    sidebar_groups: {
      upper: { label: 'UPPER' },
      keyed: { label: 'Fallback Label', labelKey: 'views.AdminFeaturesView.title' },
      mixed: { label: 'Mixed Case' },
      blank: { label: '   ' },
      nolabel: {},
    },
  },
}))

import AdminFeaturesView from '../views/AdminFeaturesView.vue'

const flagNames = [
  'flag_crumb',
  'flag_keyed',
  'flag_mixed',
  'flag_ghost',
  'flag_name',
  'flag_path',
  'flag_detail',
  'flag_nolabel',
]

const expectedReveals: Record<string, string> = {
  flag_crumb: 'Reveals Upper > Crumb',
  flag_keyed: 'Reveals Features > Keyed',
  flag_mixed: 'Reveals Mixed Case > Mixed',
  flag_ghost: 'Reveals ghost > Ghost',
  flag_name: 'Reveals NameOnly',
  flag_path: 'Reveals /path-only',
  flag_detail: 'Reveals Upper > Detail',
  flag_nolabel: 'Reveals nolabel > NoLabel',
}

describe('AdminFeaturesView manifest variants (FAR-3346)', () => {
  it('resolves reveal labels across sidebar groups, detail routes and missing manifest labels', async () => {
    api.GET = vi.fn((path: string) => {
      if (path === '/api/v1/plan') {
        return Promise.resolve({
          data: {
            flags: flagNames.map((name) => ({
              name,
              description: `Description for ${name}`,
              tier: 'community',
              currently_active: false,
              source: 'default',
              organisation_position: 'off',
            })),
            entitlements: [],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { flags: [] }, error: undefined })
    }) as unknown as typeof api.GET

    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    const rows = wrapper.findAll('[data-testid="feature-row"]')
    expect(rows).toHaveLength(flagNames.length)
    flagNames.forEach((name, index) => {
      expect(rows[index].text()).toContain(name)
      expect(rows[index].find('[data-testid="feature-meta"]').text()).toContain(expectedReveals[name])
    })
  })
})

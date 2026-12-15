import { describe, it, expect, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'

vi.mock('../manifest.yaml', () => ({ default: {} }))

import AdminFeaturesView from '../views/AdminFeaturesView.vue'

describe('AdminFeaturesView manifest fallbacks (FAR-3346)', () => {
  it('renders the empty state when the manifest has no routes or sidebar groups', async () => {
    api.GET = vi.fn((path: string) => {
      if (path === '/api/v1/plan') {
        return Promise.resolve({ data: { flags: [], entitlements: [] }, error: undefined })
      }
      return Promise.resolve({ data: { flags: [] }, error: undefined })
    }) as unknown as typeof api.GET

    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    expect(wrapper.find('[data-testid="features-empty"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(0)
  })
})

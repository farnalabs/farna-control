import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { VueQueryPlugin, QueryClient } from '@tanstack/vue-query'

const { mockGet, mockPost } = vi.hoisted(() => ({ mockGet: vi.fn(), mockPost: vi.fn() }))

vi.mock('../composables/useApi', () => ({
  useApi: () => ({ get: mockGet, post: mockPost }),
}))

import ScimRejectedWritesPanel from '../components/ScimRejectedWritesPanel.vue'

const BASE_URL = '/api/v1/admin/scim/rejected-writes'

function item(overrides: Record<string, unknown> = {}) {
  return {
    id: 'w-1',
    resource_type: 'Group',
    resource_id: 'g-1',
    resource_name: 'Platform',
    user_name: null,
    external_id: null,
    display_name: null,
    method: 'PATCH',
    status_code: 400,
    scim_type: 'invalidValue',
    detail: 'Invalid member value',
    failure_count: 2,
    revision: 2,
    first_failed_at: '2026-12-27T10:00:00Z',
    last_failed_at: '2026-12-27T11:00:00Z',
    acknowledged_at: null,
    ...overrides,
  }
}

function list(items: unknown[], openCount = items.length) {
  return { items, total: openCount, open_count: openCount }
}

async function mountPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = mount(ScimRejectedWritesPanel, {
    global: { plugins: [[VueQueryPlugin, { queryClient }]] },
  })
  await flushPromises()
  return wrapper
}

describe('ScimRejectedWritesPanel', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockPost.mockReset()
  })

  it('renders nothing when there are no rejected writes', async () => {
    mockGet.mockResolvedValue(list([]))

    const wrapper = await mountPanel()

    expect(mockGet).toHaveBeenCalledWith(BASE_URL)
    expect(wrapper.find('[data-testid="scim-sync-panel"]').exists()).toBe(false)
  })

  it('names each affected user or group with what failed and how to check', async () => {
    mockGet.mockResolvedValue(
      list(
        [
          item(),
          item({ id: 'w-2', resource_type: 'User', resource_name: null, user_name: 'sam@example.com', method: 'DELETE', status_code: 409 }),
          item({ id: 'w-3', resource_name: null, display_name: 'Ops' }),
          item({ id: 'w-4', resource_name: null, external_id: 'ext-4' }),
          item({ id: 'w-5', resource_name: null }),
          item({ id: 'w-6', resource_name: null, resource_id: null }),
        ],
        9,
      ),
    )

    const wrapper = await mountPanel()

    const rows = wrapper.findAll('[data-testid="scim-sync-item"]')
    expect(rows.map(row => row.find('p').text())).toEqual([
      'Group: Platform',
      'User: sam@example.com',
      'Group: Ops',
      'Group: ext-4',
      'Group: g-1',
      'Group: —',
    ])
    expect(rows[1].text()).toContain('DELETE failed with status 409')
    expect(wrapper.text()).toContain('identity provider')
    expect(wrapper.text()).toContain('3 more not shown')
  })

  it('acknowledges the revision that was shown and reloads', async () => {
    mockGet.mockResolvedValueOnce(list([item()])).mockResolvedValue(list([]))
    mockPost.mockResolvedValue({})
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="scim-sync-acknowledge"]').trigger('click')
    await flushPromises()

    expect(mockPost).toHaveBeenCalledWith(`${BASE_URL}/w-1/acknowledge`, { revision: 2 })
    expect(wrapper.find('[data-testid="scim-sync-panel"]').exists()).toBe(false)
  })

  it('keeps the warning and shows why when it changed since it was read', async () => {
    mockGet.mockResolvedValue(list([item()]))
    mockPost.mockRejectedValue(new Error('This warning changed'))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="scim-sync-acknowledge"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('This warning changed')
    expect(wrapper.findAll('[data-testid="scim-sync-item"]')).toHaveLength(1)
  })

  it('surfaces a failure to load instead of looking clean', async () => {
    mockGet.mockRejectedValue(new Error('Database error'))

    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="scim-sync-panel"]').text()).toContain('Database error')
  })
})

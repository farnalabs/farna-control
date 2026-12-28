import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { VueQueryPlugin, QueryClient } from '@tanstack/vue-query'

const { mockGet, mockPost } = vi.hoisted(() => ({ mockGet: vi.fn(), mockPost: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet, POST: mockPost },
}))

import ScimRejectedWritesPanel from '../components/ScimRejectedWritesPanel.vue'
import FormDialog from '../components/shared/FormDialog.vue'

const BASE_URL = '/api/v1/admin/scim/rejected-writes'

function ok<T>(data: T) {
  return { data, error: undefined }
}

function item(overrides: Record<string, unknown> = {}) {
  return {
    id: 'w-1',
    kind: 'resource',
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

function list(items: unknown[], openCount = items.length, acknowledgedCount = 0) {
  return { items, total: openCount, open_count: openCount, acknowledged_count: acknowledgedCount }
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
    mockGet.mockResolvedValue(ok(list([])))

    const wrapper = await mountPanel()

    expect(mockGet).toHaveBeenCalledWith(BASE_URL, { params: { query: {} } })
    expect(wrapper.find('[data-testid="scim-sync-panel"]').exists()).toBe(false)
  })

  it('names each affected user or group with what failed and how to check', async () => {
    mockGet.mockResolvedValue(
      ok(list(
        [
          item(),
          item({ id: 'w-2', resource_type: 'User', resource_name: null, user_name: 'sam@example.com', method: 'DELETE', status_code: 409 }),
          item({ id: 'w-3', resource_name: null, display_name: 'Ops' }),
          item({ id: 'w-4', resource_name: null, external_id: 'ext-4' }),
          item({ id: 'w-5', resource_name: null }),
          item({ id: 'w-6', resource_name: null, resource_id: null }),
        ],
        9,
      )),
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
    expect(wrapper.text()).toContain('3 more not shown.')
  })

  it('acknowledges the revision that was shown and reloads', async () => {
    mockGet.mockResolvedValueOnce(ok(list([item()]))).mockResolvedValue(ok(list([])))
    mockPost.mockResolvedValue(ok({}))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="scim-sync-acknowledge"]').trigger('click')
    await flushPromises()

    expect(mockPost).toHaveBeenCalledWith(`${BASE_URL}/{write_id}/acknowledge`, {
      params: { path: { write_id: 'w-1' } },
      body: { revision: 2 },
    })
    expect(wrapper.find('[data-testid="scim-sync-panel"]').exists()).toBe(false)
  })

  it('labels grouped rejections instead of showing an empty name', async () => {
    mockGet.mockResolvedValue(
      ok(list([
        item({ id: 'o', kind: 'overflow', resource_name: null, resource_id: null }),
        item({ id: 't', kind: 'throttled', resource_type: 'Directory', method: 'ANY', status_code: 429, resource_name: null }),
        item({ id: 'r', kind: 'refused', resource_type: 'Directory', method: 'ANY', status_code: 402, resource_name: null }),
        item({ id: 'u', kind: 'unidentified', resource_type: 'User', resource_name: null, resource_id: null }),
      ])),
    )

    const wrapper = await mountPanel()

    const rows = wrapper.findAll('[data-testid="scim-sync-item"]')
    expect(rows.map(row => row.find('p').text())).toEqual([
      'Many other users or groups, not listed one by one',
      'Throttled requests (whole organisation)',
      'Changes refused because SCIM is not included in your plan (whole organisation)',
      'New user or group the request did not name',
    ])
    expect(rows[1].text()).toContain('Refused with status 429')
    expect(rows[1].text()).not.toContain('time(s)')
  })

  it('names the user or group in each button and acknowledges all that are shown', async () => {
    mockGet.mockResolvedValueOnce(ok(list([item(), item({ id: 'w-2', resource_name: 'Ops', revision: 5 })]))).mockResolvedValue(ok(list([])))
    mockPost.mockResolvedValue(ok({ acknowledged: 2, skipped: 0 }))
    const wrapper = await mountPanel()

    const labels = wrapper.findAll('[data-testid="scim-sync-acknowledge"]').map(button => button.attributes('aria-label'))
    expect(labels).toEqual(['Mark membership checked for Group: Platform', 'Mark membership checked for Group: Ops'])
    await wrapper.find('[data-testid="scim-sync-acknowledge-all"]').trigger('click')
    await flushPromises()

    const dialog = wrapper.findComponent(FormDialog)
    expect(dialog.props('title')).toBe('Mark 2 warnings as checked?')
    expect(mockPost).not.toHaveBeenCalled()
    dialog.vm.$emit('confirm')
    await flushPromises()

    expect(mockPost).toHaveBeenCalledWith(`${BASE_URL}/acknowledge`, {
      body: {
        items: [
          { id: 'w-1', revision: 2 },
          { id: 'w-2', revision: 5 },
        ],
      },
    })
  })

  it('marks nothing when the confirmation is cancelled', async () => {
    mockGet.mockResolvedValue(ok(list([item(), item({ id: 'w-2' })])))
    const wrapper = await mountPanel()
    const dialog = () => wrapper.findComponent(FormDialog)

    await wrapper.find('[data-testid="scim-sync-acknowledge-all"]').trigger('click')
    expect(dialog().props('open')).toBe(true)
    dialog().vm.$emit('update:open', false)
    await flushPromises()

    expect(dialog().props('open')).toBe(false)
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('says how many warnings were skipped because they changed', async () => {
    mockGet.mockResolvedValue(ok(list([item(), item({ id: 'w-2' })])))
    mockPost.mockResolvedValue(ok({ acknowledged: 1, skipped: 1 }))
    const wrapper = await mountPanel()

    wrapper.findComponent(FormDialog).vm.$emit('confirm')
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-sync-skipped"]').text()).toContain('1 warning(s) changed')
  })

  it('shows and hides checked warnings, even when none are open', async () => {
    const checked = item({ acknowledged_at: '2026-12-27T12:00:00Z' })
    mockGet.mockImplementation((_url: string, init?: { params?: { query?: { include_acknowledged?: boolean } } }) =>
      Promise.resolve(ok(init?.params?.query?.include_acknowledged ? { ...list([checked], 0, 1), total: 1 } : list([], 0, 1))))
    const wrapper = await mountPanel()
    const toggle = () => wrapper.find('[data-testid="scim-sync-history"]')

    await toggle().trigger('click')
    await flushPromises()

    expect(mockGet).toHaveBeenLastCalledWith(BASE_URL, { params: { query: { include_acknowledged: true } } })
    expect(wrapper.find('[data-testid="scim-sync-item"]').text()).toContain('Marked as checked on')
    expect(wrapper.find('[data-testid="scim-sync-acknowledge"]').exists()).toBe(false)

    await toggle().trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="scim-sync-item"]').exists()).toBe(false)
  })

  it('keeps the warning and shows why when it changed since it was read', async () => {
    mockGet.mockResolvedValue(ok(list([item()])))
    mockPost.mockRejectedValue(new Error('This warning changed'))
    const wrapper = await mountPanel()

    await wrapper.find('[data-testid="scim-sync-acknowledge"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('This warning changed')
    expect(wrapper.findAll('[data-testid="scim-sync-item"]')).toHaveLength(1)
  })

  it('keeps the warnings and shows why when the bulk acknowledgement is refused', async () => {
    mockGet.mockResolvedValue(ok(list([item(), item({ id: 'w-2' })])))
    mockPost.mockRejectedValue(new Error('Bulk acknowledgment refused'))
    const wrapper = await mountPanel()

    wrapper.findComponent(FormDialog).vm.$emit('confirm')
    await flushPromises()

    expect(wrapper.text()).toContain('Bulk acknowledgment refused')
    expect(wrapper.findAll('[data-testid="scim-sync-item"]')).toHaveLength(2)
  })

  it('surfaces a failure to load instead of looking clean', async () => {
    mockGet.mockRejectedValue(new Error('Database error'))

    const wrapper = await mountPanel()

    expect(wrapper.find('[data-testid="scim-sync-panel"]').text()).toContain('Database error')
  })
})

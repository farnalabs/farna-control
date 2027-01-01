import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'

const TEAM_ID = '33333333-3333-3333-3333-333333333333'

const apiMocks = vi.hoisted(() => ({
  GET: vi.fn(),
  POST: vi.fn(),
  PUT: vi.fn(),
  PATCH: vi.fn(),
  DELETE: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: apiMocks,
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
}))

import SettingsTeamsView from '../views/SettingsTeamsView.vue'
import { usePlanStore } from '../stores/planStore'
import { useAssistantPageContextStore } from '../composables/usePageContextCollector'

function res(data: unknown) {
  return { data, error: undefined }
}

beforeEach(() => {
  setActivePinia(createPinia())
  usePlanStore().currentTier = 'team'
  apiMocks.GET.mockReset()
  apiMocks.GET.mockImplementation((url: string) => {
    if (url === '/api/v1/admin/teams') {
      return Promise.resolve(res({
        items: [{
          id: TEAM_ID,
          name: 'Engineering',
          description: 'Platform team',
          account_id: 'a1',
          member_count: 0,
          owned_resource_count: 0,
          created_at: '2025-01-01T00:00:00Z',
          updated_at: '2025-01-01T00:00:00Z',
        }],
      }))
    }
    if (url === '/api/v1/admin/users') return Promise.resolve(res({ items: [] }))
    if (url === '/api/v1/notifications') return Promise.resolve(res([]))
    if (url.startsWith('/api/v1/teams/') && url.endsWith('/members')) return Promise.resolve(res({ items: [] }))
    return Promise.resolve(res({ items: [] }))
  })
  apiMocks.POST.mockReset()
  apiMocks.PUT.mockReset()
  apiMocks.PATCH.mockReset()
  apiMocks.DELETE.mockReset()
})

describe('assistant page context from a real production page', () => {
  it('collects visible headings and the typed dirty team rename value from SettingsTeamsView', async () => {
    const wrapper = mount(SettingsTeamsView)
    await flushPromises()
    await nextTick()

    await wrapper.find(`[data-testid="settings-teams-toggle-${TEAM_ID}"]`).trigger('click')
    await flushPromises()
    await nextTick()

    const renameButton = wrapper.findAll('button').find(button => button.text().trim() === 'Rename')
    expect(renameButton).toBeTruthy()
    await renameButton!.trigger('click')
    await nextTick()

    const input = wrapper.find('[data-testid="settings-teams-rename-name"]')
    expect(input.exists()).toBe(true)
    await input.setValue('Platform Engineering')
    await nextTick()

    const collector = useAssistantPageContextStore()
    const payload = collector.collect({
      schema_version: 1,
      route: 'settings-teams',
      params: {},
      entities: [],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }, wrapper.element)

    expect(payload.entities).toContain(`team:${TEAM_ID}`)
    expect(payload.visible.some(entry => entry.value === 'Teams')).toBe(true)
    expect(payload.typed).toContainEqual({
      entity: `team:${TEAM_ID}`,
      field: 'name',
      value: 'Platform Engineering',
      provenance: 'user_typed',
    })
    expect(payload.dirty).toContainEqual({
      entity: `team:${TEAM_ID}`,
      field: 'name',
      value: 'Platform Engineering',
    })
    wrapper.unmount()
  })
})

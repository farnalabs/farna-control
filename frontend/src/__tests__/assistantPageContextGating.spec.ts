import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import AssistantOnlyView from '../views/AssistantOnlyView.vue'
import { useAssistantStore } from '../composables/useAssistantStore'

const apiMocks = vi.hoisted(() => ({
  GET: vi.fn(),
  POST: vi.fn(),
  PATCH: vi.fn(),
  DELETE: vi.fn(),
}))
const planStoreMock = vi.hoisted(() => vi.fn())

vi.mock('../lib/jwt', () => ({
  decodeJwtPayload: () => ({ org_role: 'runner' }),
  principalSubject: () => null,
}))

vi.mock('@/lib/api/client', () => ({
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
  api: apiMocks,
}))

vi.mock('@/stores/planStore', () => ({
  usePlanStore: planStoreMock,
}))

function capabilityResponse(uiRead: boolean) {
  return {
    data: {
      tier: uiRead ? 'ui_read' : 'chat_only',
      enabled: true,
      capabilities: uiRead ? ['chat', 'ui_read'] : ['chat'],
      ui_read: uiRead,
      edits: false,
    },
    error: null,
  }
}

function mockApiGet(uiRead: boolean) {
  apiMocks.GET.mockImplementation((url: string) => {
    if (url === '/api/v1/me/assistant/capabilities') {
      return Promise.resolve(capabilityResponse(uiRead))
    }
    return Promise.resolve({ data: { items: [] }, error: null })
  })
}

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.restoreAllMocks()
  apiMocks.GET.mockReset()
  apiMocks.POST.mockReset()
  apiMocks.PATCH.mockReset()
  apiMocks.DELETE.mockReset()
  apiMocks.POST.mockResolvedValue({ data: {}, error: null })
  planStoreMock.mockReset()
  planStoreMock.mockImplementation(() => ({
    devMode: true,
    loaded: true,
    features: { assistant: true },
    fetchPlan: vi.fn(() => Promise.resolve()),
    featureEnabled: vi.fn((name: string) => name === 'assistant'),
  }))
})

describe('assistant-only page UI-read gating', () => {
  it('enables page-context collection when the capability response grants ui_read', async () => {
    mockApiGet(true)
    mount(AssistantOnlyView)
    await flushPromises()
    const store = useAssistantStore()
    expect(store.uiReadEnabled).toBe(true)
  })

  it('fails closed to no page-context collection when the capability response is chat only', async () => {
    mockApiGet(false)
    mount(AssistantOnlyView)
    await flushPromises()
    const store = useAssistantStore()
    expect(store.uiReadEnabled).toBe(false)
  })
})

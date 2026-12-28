import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import AssistantOnlyView from '../views/AssistantOnlyView.vue'
import { useAssistantStore } from '../composables/useAssistantStore'

const apiMocks = vi.hoisted(() => ({
  GET: vi.fn(),
  POST: vi.fn(),
  PATCH: vi.fn(() => Promise.resolve({ error: null, data: {} })),
  DELETE: vi.fn(() => Promise.resolve({ error: null, data: {} })),
}))

const planStoreMock = vi.hoisted(() => vi.fn())

// These tests cover a signed-in user who may use the assistant.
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

const CHAT_CAPABLE = {
  tier: 'chat_only',
  enabled: true,
  capabilities: ['chat'],
  ui_read: false,
  edits: false,
}

const CAPABILITY_DISABLED = {
  tier: 'disabled',
  enabled: false,
  capabilities: [],
  ui_read: false,
  edits: false,
}

function makeSession(id: string, name: string) {
  return {
    id,
    user_id: 'user-1',
    name,
    session_number: 1,
    provider: 'anthropic',
    model: 'claude-sonnet-4-20250514',
    context_window_tokens: 200000,
    system_prompt_hash: null,
    message_count: 0,
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
  }
}

function makePlanStore(overrides: Record<string, unknown> = {}) {
  return {
    devMode: true,
    loaded: true,
    features: { assistant: true },
    fetchPlan: vi.fn(() => Promise.resolve()),
    featureEnabled: vi.fn((name: string) => name === 'assistant'),
    ...overrides,
  }
}

let capabilitiesResponse: { data?: unknown; error?: unknown }
let sessionsResponse: { data?: unknown; error?: unknown }

function mockApiGet() {
  apiMocks.GET.mockImplementation((url: string) => {
    if (url === '/api/v1/me/assistant/capabilities') {
      return Promise.resolve(capabilitiesResponse)
    }
    return Promise.resolve(sessionsResponse)
  })
}

function capabilityRequests() {
  return apiMocks.GET.mock.calls.filter((call) => call[0] === '/api/v1/me/assistant/capabilities')
}

function sessionRequests() {
  return apiMocks.GET.mock.calls.filter((call) => call[0] === '/api/v1/assistant/sessions')
}

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.restoreAllMocks()
  apiMocks.GET.mockReset()
  apiMocks.POST.mockReset()
  planStoreMock.mockReset()
  capabilitiesResponse = { error: null, data: CHAT_CAPABLE }
  sessionsResponse = { error: null, data: { items: [] } }
  mockApiGet()
  apiMocks.POST.mockResolvedValue({ error: null, data: makeSession('session-new', 'New') })
  planStoreMock.mockImplementation(() => makePlanStore())
})

describe('AssistantOnlyView access gating', () => {
  it('shows the loading state until the capability check settles', async () => {
    let resolveCapabilities: (value: { data: unknown; error: null }) => void = () => {}
    const pending = new Promise<{ data: unknown; error: null }>((resolve) => {
      resolveCapabilities = resolve
    })
    apiMocks.GET.mockImplementation((url: string) =>
      url === '/api/v1/me/assistant/capabilities' ? pending : Promise.resolve(sessionsResponse),
    )

    const wrapper = mount(AssistantOnlyView)

    expect(wrapper.find('[data-testid="assistant-only-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(false)

    resolveCapabilities({ error: null, data: CHAT_CAPABLE })
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
  })

  it('blocks the page when the assistant feature flag is off', async () => {
    const featureEnabled = vi.fn(() => false)
    planStoreMock.mockImplementationOnce(() => makePlanStore({ featureEnabled }))

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(featureEnabled).toHaveBeenCalledWith('assistant')
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('turned off')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-chat-input"]').exists()).toBe(false)
    expect(apiMocks.GET).not.toHaveBeenCalled()
  })

  it('blocks the page when the capability tier is disabled', async () => {
    capabilitiesResponse = { error: null, data: CAPABILITY_DISABLED }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(capabilityRequests()).toHaveLength(1)
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('turned off')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-chat-input"]').exists()).toBe(false)
  })

  it('fails closed when the capability read errors and recovers through Try again', async () => {
    capabilitiesResponse = { error: { detail: 'capabilities unavailable' }, data: undefined }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(false)

    capabilitiesResponse = { error: null, data: CHAT_CAPABLE }
    await wrapper.find('[data-testid="assistant-only-retry"]').trigger('click')
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
    expect(capabilityRequests()).toHaveLength(2)
  })

  it('fails closed on a malformed capability payload', async () => {
    capabilitiesResponse = {
      error: null,
      data: { tier: 'chat_only', enabled: true, capabilities: 'not-an-array', ui_read: false, edits: false },
    }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(true)
  })

  it('shows the check-failed state with Try again when the capability payload is empty and recovers on retry', async () => {
    capabilitiesResponse = { error: null, data: null }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(false)

    capabilitiesResponse = { error: null, data: CHAT_CAPABLE }
    await wrapper.find('[data-testid="assistant-only-retry"]').trigger('click')
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
    expect(capabilityRequests()).toHaveLength(2)
  })

  it('shows the check-failed state with Try again when the capability tier is missing', async () => {
    capabilitiesResponse = {
      error: null,
      data: { enabled: true, capabilities: ['chat'], ui_read: false, edits: false },
    }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(true)
  })

  it('shows the check-failed state with Try again when the capability tier is not a string', async () => {
    capabilitiesResponse = {
      error: null,
      data: { tier: 42, enabled: true, capabilities: ['chat'], ui_read: false, edits: false },
    }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(sessionRequests()).toHaveLength(0)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(true)
  })

  it('shows the unavailable state when dev mode is off', async () => {
    planStoreMock.mockImplementationOnce(() => makePlanStore({ devMode: false }))

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-only-view"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('unreleased')
    expect(apiMocks.GET).not.toHaveBeenCalled()
  })

  it('stays unavailable when the plan fails to load even if the cached values look permissive', async () => {
    const fetchPlan = vi.fn(() => Promise.reject(new Error('offline')))
    planStoreMock.mockImplementationOnce(() => makePlanStore({ loaded: false, devMode: true, fetchPlan }))

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    })
    expect(fetchPlan).toHaveBeenCalled()
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').text()).toContain('could not be checked')
    expect(wrapper.find('[data-testid="assistant-only-retry"]').exists()).toBe(true)
    expect(apiMocks.GET).not.toHaveBeenCalled()
  })

  it('fetches the plan when it is not loaded and opens the page when the plan permits it', async () => {
    const plan = makePlanStore({ loaded: false, devMode: false })
    const fetchPlan = vi.fn(async () => {
      plan.loaded = true
      plan.devMode = true
    })
    plan.fetchPlan = fetchPlan
    planStoreMock.mockImplementationOnce(() => plan)

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    expect(fetchPlan).toHaveBeenCalled()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
  })

  it('returns home from the unavailable state', async () => {
    planStoreMock.mockImplementationOnce(() => makePlanStore({ featureEnabled: vi.fn(() => false) }))
    const router = await import('vue-router')
    const push = router.useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-return-home"]').exists()).toBe(true)
    })
    await wrapper.find('[data-testid="assistant-only-return-home"]').trigger('click')
    expect(push).toHaveBeenCalledWith('/')
  })
})

describe('AssistantOnlyView single conversation page', () => {
  it('shows the empty state with a New conversation action and does not auto-create on mount', async () => {
    const store = useAssistantStore()
    const createSpy = vi.spyOn(store, 'createSession').mockResolvedValue(null)
    const loadSpy = vi.spyOn(store, 'loadSession').mockResolvedValue(undefined)

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    expect(createSpy).not.toHaveBeenCalled()
    expect(loadSpy).not.toHaveBeenCalled()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(true)
    expect(sessionRequests()).toHaveLength(1)
  })

  it('renders the chat body with the input and a New conversation action only', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    sessionsResponse = { error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-chat-input"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-chat-send"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(true)
    // No chrome or quality-of-life surfaces on the simplified page.
    expect(wrapper.find('header').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-banner"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-return-home"]').exists()).toBe(false)
    expect(wrapper.find('[role="tablist"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-tab-bar"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-subtab-bar"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantSkillManager' }).exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantContextSources' }).exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantSessionDrawer' }).exists()).toBe(false)
  })

  it('restored activeSessionId present in sessions loads that conversation on mount', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    const store = useAssistantStore()
    const loadSpy = vi.spyOn(store, 'loadSession').mockResolvedValue(undefined)
    sessionsResponse = { error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(loadSpy).toHaveBeenCalledWith('session-1')
      expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-chat-input"]').exists()).toBe(true)
  })

  it('clears a restored activeSessionId that no longer exists', async () => {
    localStorage.setItem('assistant-active-session', 'session-gone')
    const store = useAssistantStore()
    sessionsResponse = { error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } }

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(store.activeSessionId).toBeNull()
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
  })

  it('starts a new conversation from the New conversation button in the chat', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    sessionsResponse = { error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } }
    const store = useAssistantStore()
    const createSpy = vi.spyOn(store, 'createSession').mockResolvedValue(makeSession('session-new', 'New'))

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    })

    await wrapper.find('[data-testid="assistant-only-new-conversation"]').trigger('click')
    expect(createSpy).toHaveBeenCalledOnce()
  })

  it('starts a new conversation from the empty state by creating a session', async () => {
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })

    await wrapper.find('[data-testid="assistant-only-new-conversation"]').trigger('click')
    await flushPromises()

    expect(apiMocks.POST).toHaveBeenCalledWith('/api/v1/assistant/sessions', expect.anything())
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-chat-input"]').exists()).toBe(true)
  })
})

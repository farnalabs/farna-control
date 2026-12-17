import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import AssistantOnlyView from '../views/AssistantOnlyView.vue'
import { useAssistantStore } from '../composables/useAssistantStore'
import { api } from '@/lib/api/client'
import { usePlanStore } from '@/stores/planStore'

// These tests cover a signed-in user who may use the assistant.
vi.mock('../lib/jwt', () => ({
  decodeJwtPayload: () => ({ org_role: 'runner' }),
  principalSubject: () => null,
}))

vi.mock('@/lib/api/client', () => ({
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
  api: {
    POST: vi.fn(() => Promise.resolve({ error: null, data: { id: 'session-9', session_number: 1 } })),
    GET: vi.fn(() => Promise.resolve({ error: null, data: { items: [] } })),
    PATCH: vi.fn(() => Promise.resolve({ error: null, data: {} })),
    DELETE: vi.fn(() => Promise.resolve({ error: null, data: {} })),
  },
}))

vi.mock('@/stores/planStore', () => ({
  usePlanStore: vi.fn(() => ({
    devMode: true,
    loaded: true,
    features: {},
    fetchPlan: vi.fn(() => Promise.resolve()),
    featureEnabled: vi.fn(() => true),
  })),
}))

vi.mock('@/components/assistant/AssistantChat.vue', () => ({
  default: {
    name: 'AssistantChat',
    methods: { disconnect: vi.fn() },
    template: '<div data-testid="assistant-chat-stub" />',
  },
}))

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

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.restoreAllMocks()
  ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [] } })
  ;(api.POST as any).mockResolvedValue({ error: null, data: makeSession('session-new', 'New') })
})

describe('AssistantOnlyView', () => {
  it('shows the unavailable state when dev mode is off', async () => {
    ;(usePlanStore as any).mockReturnValueOnce({
      devMode: false,
      loaded: true,
      features: {},
      fetchPlan: vi.fn(() => Promise.resolve()),
      featureEnabled: vi.fn(() => true),
    })
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()
    expect(wrapper.find('[data-testid="assistant-only-unavailable"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-view"]').exists()).toBe(true)
  })

  it('empty sessions and no active session does NOT auto-create on mount', async () => {
    const store = useAssistantStore()
    const createSpy = vi.fn().mockResolvedValue(null)
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    store.createSession = createSpy as any
    store.loadSession = loadSpy as any

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    expect(createSpy).not.toHaveBeenCalled()
    expect(loadSpy).not.toHaveBeenCalled()
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(true)
  })

  it('restored activeSessionId present in sessions loads that conversation on mount', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    const store = useAssistantStore()
    const loadSpy = vi.fn().mockResolvedValue(undefined)
    store.loadSession = loadSpy as any
    ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } })

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(loadSpy).toHaveBeenCalledWith('session-1')
      expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    })
    expect(wrapper.find('[data-testid="assistant-chat-stub"]').exists()).toBe(true)
  })

  it('clears a restored activeSessionId that no longer exists', async () => {
    localStorage.setItem('assistant-active-session', 'session-gone')
    const store = useAssistantStore()
    ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } })

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(store.activeSessionId).toBeNull()
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
  })

  it('renders resolved i18n keys for the assistant-only chrome (banner is not a raw key)', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } })

    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    const banner = wrapper.find('[data-testid="assistant-only-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).not.toContain('components.assistant.AssistantOnlyView.banner')
    expect(banner.text()).toContain('chat-only view')
  })

  it('returns home from the header button', async () => {
    const router = await import('vue-router')
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await wrapper.find('[data-testid="assistant-only-return-home"]').trigger('click')
    expect(router.useRouter().push).toHaveBeenCalledWith('/')
  })

  it('renders one conversation with a New conversation action and no tab, history, skills or sources UI', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } })
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    expect(wrapper.find('[data-testid="assistant-only-chat"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="assistant-only-new-conversation"]').exists()).toBe(true)
    expect(wrapper.find('[role="tablist"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-tab-bar"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-subtab-bar"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantSkillManager' }).exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantContextSources' }).exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'AssistantSessionDrawer' }).exists()).toBe(false)
  })

  it('starts a new conversation from the New conversation button', async () => {
    localStorage.setItem('assistant-active-session', 'session-1')
    ;(api.GET as any).mockResolvedValue({ error: null, data: { items: [makeSession('session-1', 'Alpha')], total: 1 } })
    const store = useAssistantStore()
    const createSpy = vi.spyOn(store, 'createSession').mockResolvedValue(makeSession('session-new', 'New') as any)
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await wrapper.find('[data-testid="assistant-only-new-conversation"]').trigger('click')
    expect(createSpy).toHaveBeenCalledOnce()
    expect(wrapper.findComponent({ name: 'AssistantChat' }).exists()).toBe(true)
  })

  it('starts a new conversation from the empty state when no conversation exists', async () => {
    const store = useAssistantStore()
    const createSpy = vi.spyOn(store, 'createSession').mockResolvedValue(makeSession('session-new', 'New') as any)
    const wrapper = mount(AssistantOnlyView)
    await flushPromises()

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="assistant-only-empty"]').exists()).toBe(true)
    })
    await wrapper.find('[data-testid="assistant-only-new-conversation"]').trigger('click')
    expect(createSpy).toHaveBeenCalledOnce()
  })

  it('fetches plan when planStore is not loaded yet', async () => {
    const fetchPlanMock = vi.fn().mockResolvedValue(undefined)
    ;(usePlanStore as any).mockReturnValueOnce({
      devMode: true,
      loaded: false,
      features: {},
      fetchPlan: fetchPlanMock,
      featureEnabled: vi.fn(() => true),
    })
    mount(AssistantOnlyView)
    await flushPromises()

    expect(fetchPlanMock).toHaveBeenCalled()
  })

  it('fetches sessions on mount for a runner', async () => {
    const store = useAssistantStore()
    const fetchSpy = vi.spyOn(store, 'fetchSessions')
    mount(AssistantOnlyView)
    await flushPromises()
    expect(fetchSpy).toHaveBeenCalled()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import type { components } from '@/lib/api/schema'
import type { ChatMessage, ChatSession } from '../types/assistant'
import { useAssistantStore } from '../composables/useAssistantStore'
import { useAssistantTabsStore } from '../composables/useAssistantTabsStore'

type AssistantSessionResponse = components['schemas']['AssistantSessionResponse']
type ProblemDetail = components['schemas']['ProblemDetail']

interface ApiMockEnvelope {
  data?: unknown
  error?: ProblemDetail | null
  response?: { status?: number }
}

interface ApiMockInit {
  params?: { path?: Record<string, string> }
  body?: unknown
}

type ApiMockCall = (url: string, init?: ApiMockInit) => Promise<ApiMockEnvelope>

const { postMock, getMock, patchMock, deleteMock } = vi.hoisted(() => ({
  postMock: vi.fn<ApiMockCall>(),
  getMock: vi.fn<ApiMockCall>(),
  patchMock: vi.fn<ApiMockCall>(),
  deleteMock: vi.fn<ApiMockCall>(),
}))

vi.mock('@/lib/api/client', () => ({
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
  api: {
    POST: postMock,
    GET: getMock,
    PATCH: patchMock,
    DELETE: deleteMock,
  },
}))

const NEW_SESSION: AssistantSessionResponse = {
  id: 'session-new',
  account_id: 'user-1',
  name: null,
  session_number: 1,
  provider: 'anthropic',
  model: 'claude-sonnet-4-20250514',
  context_window_tokens: 200000,
  system_prompt_hash: null,
  message_count: 0,
  created_at: '2026-01-01T00:00:00.000Z',
  updated_at: '2026-01-01T00:00:00.000Z',
}

const EXISTING_SESSION: AssistantSessionResponse = {
  ...NEW_SESSION,
  id: 'session-1',
  name: 'Alpha',
}

const CREATE_SESSION_PROBLEM: ProblemDetail = {
  type: 'urn:problem:modulo:internal_error',
  title: 'Internal Error',
  status: 500,
  detail: 'boom',
}

function makeSession(id: string, name: string): ChatSession {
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

function makeUserMessage(sessionId: string, content: string): ChatMessage {
  return {
    id: 'm1',
    session_id: sessionId,
    role: 'user',
    content,
    tool_calls_json: null,
    tool_results_json: null,
    token_count: null,
    parent_id: null,
    created_at: new Date().toISOString(),
  }
}

function seedStoredTabs(entries: Array<[string, string]>) {
  localStorage.setItem(
    'assistant-only-tabs',
    JSON.stringify(entries.map(([tabId, sessionId]) => ({ tabId, sessionId }))),
  )
}

function readStoredTabs(): unknown[] {
  const parsed: unknown = JSON.parse(localStorage.getItem('assistant-only-tabs') ?? '[]')
  if (!Array.isArray(parsed)) {
    throw new Error('assistant-only-tabs in localStorage is not a JSON array')
  }
  return parsed
}

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.restoreAllMocks()
  postMock.mockResolvedValue({ error: null, data: NEW_SESSION })
  getMock.mockResolvedValue({ error: null, data: { items: [] } })
  patchMock.mockResolvedValue({ error: null, data: {} })
  deleteMock.mockResolvedValue({ error: null, data: {} })
})

describe('useAssistantTabsStore', () => {
  it('first-mount SEED: live restored activeSessionId with no tabs seeds a tab and does not null it', () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-9', 'Restored')]
    store.activeSessionId = 'session-9'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-9')
    expect(store.activeSessionId).toBe('session-9')
  })

  it('persists seeded tabs to localStorage and restores them on a fresh store instance', async () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    const seeded = tabs.tabs
    expect(seeded).toHaveLength(1)
    expect(seeded[0].sessionId).toBe('session-1')

    await new Promise(resolve => setTimeout(resolve, 0))
    const stored = readStoredTabs()
    expect(stored).toHaveLength(1)
    expect(stored[0]).toMatchObject({ sessionId: 'session-1' })

    setActivePinia(createPinia())
    const store2 = useAssistantStore()
    store2.sessions = [makeSession('session-1', 'Alpha')]
    const tabs2 = useAssistantTabsStore()
    expect(tabs2.tabs).toEqual(seeded)
    expect(store2.activeSessionId).toBe('session-1')
  })

  it('addTab creates a session and appends a tab for it', async () => {
    const store = useAssistantStore()
    const tabs = useAssistantTabsStore()
    const session = await tabs.addTab()
    expect(session?.id).toBe('session-new')
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-new')
    expect(store.activeSessionId).toBe('session-new')
  })

  it('addTab replaces an existing tab for the same session instead of duplicating', async () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(1)
    const originalTabId = tabs.tabs[0].tabId

    postMock.mockResolvedValueOnce({ error: null, data: EXISTING_SESSION })
    await tabs.addTab()
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-1')
    expect(tabs.tabs[0].tabId).not.toBe(originalTabId)
  })

  it('resumeTab does not duplicate an existing tab for the session', async () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(1)
    await tabs.resumeTab('session-1')
    expect(tabs.tabs).toHaveLength(1)
  })

  it('resumeTab appends a tab when the session has none', async () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-2', 'Beta')]
    const tabs = useAssistantTabsStore()
    expect(tabs.tabs).toHaveLength(0)
    await tabs.resumeTab('session-2')
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-2')
    expect(tabs.tabs[0].tabId).toMatch(/^tab-/)
  })

  it('closeTab removes a non-active tab and keeps the active session intact', () => {
    seedStoredTabs([['t1', 'session-1'], ['t2', 'session-2']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha'), makeSession('session-2', 'Beta')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(2)
    const closing = tabs.tabs.find(t => t.tabId === 't2')!
    tabs.closeTab(closing.tabId)
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-1')
    expect(store.activeSessionId).toBe('session-1')
  })

  it('closing the ACTIVE tab reassigns to the next tab', () => {
    seedStoredTabs([['t1', 'session-1'], ['t2', 'session-2']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha'), makeSession('session-2', 'Beta')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    const loadSessionSpy = vi.spyOn(store, 'loadSession').mockResolvedValue(undefined)
    tabs.closeTab('t1')
    expect(tabs.tabs).toHaveLength(1)
    expect(tabs.tabs[0].sessionId).toBe('session-2')
    expect(loadSessionSpy).toHaveBeenCalledWith('session-2')
  })

  it('closing the LAST tab clears activeSessionId and messages', () => {
    seedStoredTabs([['t1', 'session-1']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    store.messages = [makeUserMessage('session-1', 'hi')]
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    tabs.closeTab('t1')
    expect(tabs.tabs).toHaveLength(0)
    expect(store.activeSessionId).toBeNull()
    expect(store.messages).toEqual([])
  })

  it('corrupt JSON in localStorage resets tabs to an empty list', () => {
    localStorage.setItem('assistant-only-tabs', 'not-json{{{')
    const tabs = useAssistantTabsStore()
    expect(tabs.tabs).toEqual([])
  })

  it('active-with-no-tab but tabs exist reassigns active to the first live tab', () => {
    seedStoredTabs([['t1', 'session-1'], ['t2', 'session-2']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha'), makeSession('session-2', 'Beta')]
    store.activeSessionId = 'ghost-session'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(2)
    expect(store.activeSessionId).toBe('session-1')
  })

  it('tabs only persist tabId+sessionId — titles are derived, not stored', async () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    const tab = tabs.tabs[0]
    expect(Object.keys(tab).sort()).toEqual(['sessionId', 'tabId'])
    await new Promise(resolve => setTimeout(resolve, 0))
    const stored = readStoredTabs()
    expect(stored[0]).not.toHaveProperty('title')
  })

  it('parseStoredTabs resets to empty when stored JSON is not an array', () => {
    localStorage.setItem(
      'assistant-only-tabs',
      JSON.stringify({ tabId: 't1', sessionId: 'session-1' }),
    )
    const tabs = useAssistantTabsStore()
    expect(tabs.tabs).toEqual([])
  })

  it('parseStoredTabs keeps only valid entries and drops malformed ones', () => {
    localStorage.setItem(
      'assistant-only-tabs',
      JSON.stringify([
        null,
        'not-an-object',
        42,
        { tabId: 7, sessionId: 'session-1' },
        { tabId: 't-missing-session' },
        { sessionId: 'session-missing-tab' },
        { tabId: 't1', sessionId: 'session-1' },
      ]),
    )
    const tabs = useAssistantTabsStore()
    expect(tabs.tabs).toEqual([{ tabId: 't1', sessionId: 'session-1' }])
  })

  it('activeTab returns the tab matching activeSessionId and null when none matches', () => {
    seedStoredTabs([['t1', 'session-1'], ['t2', 'session-2']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha'), makeSession('session-2', 'Beta')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.activeTab?.tabId).toBe('t1')
    expect(tabs.activeTab?.sessionId).toBe('session-1')

    store.activeSessionId = 'session-not-in-tabs'
    expect(tabs.activeTab).toBeNull()
  })

  it('addTab returns null and adds no tab when session creation fails', async () => {
    const tabs = useAssistantTabsStore()
    postMock.mockResolvedValueOnce({ error: CREATE_SESSION_PROBLEM, data: null })
    const session = await tabs.addTab()
    expect(session).toBeNull()
    expect(tabs.tabs).toHaveLength(0)
  })

  it('closeTab ignores an unknown tabId without mutating tabs or active session', () => {
    seedStoredTabs([['t1', 'session-1']])
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    store.activeSessionId = 'session-1'
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    const before = tabs.tabs.map(t => ({ ...t }))
    tabs.closeTab('missing-tab')
    expect(tabs.tabs).toEqual(before)
    expect(tabs.tabs).toHaveLength(1)
    expect(store.activeSessionId).toBe('session-1')
  })

  it('reconcile treats a non-array sessions value as no live sessions and clears an unmatched active session', () => {
    seedStoredTabs([['t1', 'session-1']])
    const store = useAssistantStore()
    Reflect.set(store, 'sessions', null)
    store.activeSessionId = 'session-1'
    store.messages = [makeUserMessage('session-1', 'hi')]
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(0)
    expect(store.activeSessionId).toBeNull()
    expect(store.messages).toEqual([])
  })

  it('reconcile skips first-mount seeding on subsequent calls', () => {
    const store = useAssistantStore()
    store.sessions = [makeSession('session-1', 'Alpha')]
    const tabs = useAssistantTabsStore()
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(0)

    store.activeSessionId = 'session-1'
    tabs.reconcile()
    expect(tabs.tabs).toHaveLength(0)
    expect(store.activeSessionId).toBeNull()
  })
})

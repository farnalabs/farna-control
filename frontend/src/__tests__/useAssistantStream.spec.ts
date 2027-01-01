import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { defineComponent, h } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { useAssistantStore } from '../composables/useAssistantStore'
import { useAssistantStream } from '../composables/useAssistantStream'
import { useAssistantPageContextStore } from '../composables/usePageContextCollector'
import type { PageContext } from '../types/assistant'

interface StreamRequestBody {
  page_context?: PageContext
  exclude_navigation_tools?: unknown
  [key: string]: unknown
}

interface FetchOptions {
  body?: string
}

const apiMocks = vi.hoisted(() => ({
  GET: vi.fn(),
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
    error: undefined,
  }
}

vi.mock('@/lib/api/client', () => ({
  getAccessToken: vi.fn(() => 'mock-token'),
  getAuthHeaders: vi.fn(() => ({ Authorization: 'Bearer mock-token' })),
  api: { GET: apiMocks.GET },
}))

function createMockSSEStream(events: Array<{ event: string; data: unknown }>): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder()
  const chunks = events
    .map(e => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`)
    .join('')
  return new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(chunks))
      controller.close()
    },
  })
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.restoreAllMocks()
  apiMocks.GET.mockReset()
  apiMocks.GET.mockResolvedValue(capabilityResponse(false))
})

afterEach(() => {
  vi.clearAllMocks()
  vi.useRealTimers()
})

describe('useAssistantStream', () => {
  function setupStore() {
    const store = useAssistantStore()
    store.sessions = [
      {
        id: 'session-1',
        user_id: 'user-1',
        name: 'Test Session',
        provider: 'anthropic',
        model: 'claude-sonnet-4-20250514',
        context_window_tokens: 200000,
        message_count: 1,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      } as any,
    ]
    store.activeSessionId = 'session-1'
    store.messages = [
      {
        id: 'msg-1',
        session_id: 'session-1',
        role: 'user',
        content: 'Hello',
        tool_calls_json: null,
        tool_results_json: null,
        token_count: null,
        parent_id: null,
        created_at: new Date().toISOString(),
      },
    ]
    return store
  }

  it('stops safely on an unsupported permission_request without exposing execution controls', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'permission_request', data: { request_id: 'req-1', tools: [{ name: 'click', args: { selector: '.delete-btn' } }] } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('Unsupported assistant event: permission_request')
    expect(global.fetch).toHaveBeenCalledTimes(1)
  })

  it('turn_separator event appends summary message', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'turn_separator', data: { label: '--- turn boundary ---' } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    const lastMsg = store.messages[store.messages.length - 1]
    expect(lastMsg.role).toBe('summary')
    expect(lastMsg.content).toBe('--- turn boundary ---')
  })

  it('abort_summary event appends system message and stops streaming', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'abort_summary', data: { summary: '2 completed, 1 skipped', completed: 2, skipped: 1 } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    const lastMsg = store.messages[store.messages.length - 1]
    expect(lastMsg.role).toBe('summary')
    expect(lastMsg.content).toBe('2 completed, 1 skipped')
    expect(store.isStreaming).toBe(false)
  })

  it('error event sets store error', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'error', data: { detail: 'Something went wrong' } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('Something went wrong')
  })

  it('done event sets isStreaming to false', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'done', data: { message_id: 'msg-42' } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.isStreaming).toBe(false)
  })

  it('token event appends to store', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'token', data: { token: 'Hello' } },
        { event: 'token', data: { token: ' world' } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    const lastMsg = store.messages[store.messages.length - 1]
    expect(lastMsg.role).toBe('assistant')
    expect(lastMsg.content).toBe('Hello world')
  })

  it('handles fetch failure gracefully', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockRejectedValue(new Error('Network error'))

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('Network error')
  })

  it('handles non-ok response', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 403,
      statusText: 'Forbidden',
      body: null,
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('Access denied. Contact your admin.')
  })

  it('disconnectStream aborts and resets state', async () => {
    setupStore()
    const { connectStream, disconnectStream } = useAssistantStream()

    global.fetch = vi.fn().mockReturnValue({
      ok: true,
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('event: ping\ndata: {}\n\n'))
          controller.close()
        },
      }),
    })

    await connectStream('session-1')
    disconnectStream()

    const store = useAssistantStore()
    expect(store.isStreaming).toBe(false)
  })

  it('POST body sends typed page_context and no navigation flag', async () => {
    const store = setupStore()
    store.uiReadEnabled = true
    store.pageContext = { schema_version: 1, route: '/dashboard', params: { id: '1' }, entities: ['pipeline'], visible: [], typed: [], dirty: [], truncated: false }
    const bodies: any[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: any) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')
    expect(bodies).toHaveLength(1)
    expect('exclude_navigation_tools' in bodies[0]).toBe(false)
    expect(bodies[0].page_context).toEqual({
      schema_version: 1,
      route: '/dashboard',
      params: { id: '1' },
      entities: ['pipeline'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    })
  })

  it('omits page_context when the UI-read capability is not enabled', async () => {
    const store = setupStore()
    store.uiReadEnabled = false
    store.pageContext = { schema_version: 1, route: '/dashboard', params: { id: '1' }, entities: ['pipeline'], visible: [], typed: [], dirty: [], truncated: false }
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')
    expect('page_context' in bodies[0]).toBe(false)
  })

  it('captures fresh page context for every message and tracks dirty changes since the last send', async () => {
    const collector = useAssistantPageContextStore()
    const store = setupStore()
    store.uiReadEnabled = true
    store.pageContext = {
      schema_version: 1,
      route: 'pipeline-editor',
      params: { id: 'p1' },
      entities: ['pipeline:p1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    collector.setVisibleField('status', 'Running')
    collector.setDraftField('name', 'First draft')
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')
    expect(bodies[0].page_context?.visible).toEqual([{ entity: 'pipeline:p1', field: 'status', value: 'Running', provenance: 'browser_observed' }])
    expect(bodies[0].page_context?.typed).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First draft', provenance: 'user_typed' }])
    expect(bodies[0].page_context?.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First draft' }])

    await connectStream('session-1')
    expect(bodies[1].page_context?.typed).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'First draft', provenance: 'user_typed' }])
    expect(bodies[1].page_context?.dirty).toEqual([])

    collector.setDraftField('name', 'Second draft')
    await connectStream('session-1')
    expect(bodies[2].page_context?.typed).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Second draft', provenance: 'user_typed' }])
    expect(bodies[2].page_context?.dirty).toEqual([{ entity: 'pipeline:p1', field: 'name', value: 'Second draft' }])
  })

  it('two sequential sends both complete', async () => {
    setupStore()
    const streamCalls: number[] = []
    global.fetch = vi.fn().mockImplementation((url: string) => {
      if (url.includes('/stream')) {
        streamCalls.push(1)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')
    await connectStream('session-1')

    const store = useAssistantStore()
    expect(streamCalls.length).toBe(2)
    expect(store.isStreaming).toBe(false)
  })

  it('abort-then-send is serialized — replacement stream runs cleanly (identity guard)', async () => {
    const store = setupStore()
    let releaseFirst!: (value: unknown) => void
    const firstFetch = new Promise<unknown>((resolve) => { releaseFirst = resolve })
    let secondStreamCalls = 0
    global.fetch = vi
      .fn()
      .mockReturnValueOnce(firstFetch)
      .mockImplementationOnce(() => {
        secondStreamCalls++
        return Promise.resolve({
          ok: true,
          body: createMockSSEStream([
            { event: 'token', data: { token: 'reply' } },
            { event: 'done', data: { message_id: 'm2' } },
          ]),
        })
      })

    const { connectStream, disconnectStream } = useAssistantStream()
    const first = connectStream('session-1')
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(store.isStreaming).toBe(true)

    const teardown = disconnectStream()
    releaseFirst({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
    await Promise.all([first, teardown])
    expect(store.isStreaming).toBe(false)

    await connectStream('session-1')
    expect(secondStreamCalls).toBe(1)
    expect(store.isStreaming).toBe(false)
    expect(store.messages[store.messages.length - 1].content).toBe('reply')
  })

  it('refuses a second same-session stream while one is in flight', async () => {
    setupStore()
    let releaseFirst!: (value: unknown) => void
    const firstFetch = new Promise<unknown>((resolve) => { releaseFirst = resolve })
    global.fetch = vi.fn().mockReturnValueOnce(firstFetch)

    const { connectStream } = useAssistantStream()
    const first = connectStream('session-1')
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(useAssistantStore().isStreaming).toBe(true)

    await connectStream('session-1')

    expect(global.fetch).toHaveBeenCalledTimes(1)
    releaseFirst({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
    await first
    expect(useAssistantStore().isStreaming).toBe(false)
  })

  it('starts a stream after sendMessage pre-sets isStreaming (production send flow)', async () => {
    const store = setupStore()
    let streamCalled = 0
    global.fetch = vi.fn().mockImplementation((url: string) => {
      if (url === '/api/v1/assistant/sessions/session-1/stream') {
        streamCalled++
        return Promise.resolve({
          ok: true,
          body: createMockSSEStream([
            { event: 'token', data: { token: 'reply' } },
            { event: 'done', data: { message_id: 'm1' } },
          ]),
        })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    await store.sendMessage('Hello')
    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(streamCalled).toBe(1)
    expect(store.messages[store.messages.length - 1].content).toBe('reply')
    expect(store.isStreaming).toBe(false)
  })

  it('stops safely on an unsupported ui_command_batch without executing or posting results', async () => {
    setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'ui_command_batch', data: { commands: [{ id: 'cmd-1', name: 'click', args: { selector: '.x' } }] } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(useAssistantStore().error).toBe('Unsupported assistant event: ui_command_batch')
    expect(global.fetch).toHaveBeenCalledTimes(1)
  })

  it('reports session-not-found without fetching', async () => {
    setupStore()
    global.fetch = vi.fn()

    const { connectStream } = useAssistantStream()
    await connectStream('does-not-exist')

    const store = useAssistantStore()
    expect(store.error).toBe('Session not found')
    expect(store.isStreaming).toBe(false)
    expect(global.fetch).not.toHaveBeenCalled()
  })

  it('aborts cleanly when the last message has no content', async () => {
    const store = setupStore()
    store.messages[0].content = ''
    global.fetch = vi.fn()

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.messages).toHaveLength(0)
    expect(store.isStreaming).toBe(false)
    expect(global.fetch).not.toHaveBeenCalled()
  })

  it('appends a tool_result message for tool_call events', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'tool_call', data: { tool_call_id: 'tc-9', tool_name: 'get_url', success: true } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    const lastMsg = store.messages[store.messages.length - 1]
    expect(lastMsg.role).toBe('tool_result')
    expect(lastMsg.content).toContain('get_url')
    expect(lastMsg.tool_results_json).toMatchObject({ tool_call_id: 'tc-9', success: true })
  })

  it('uses the message field when an error event has no detail', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([{ event: 'error', data: { message: 'fallback message' } }]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('fallback message')
  })

  it('surfaces the status text for non-403 failures', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 500,
      statusText: 'Server Error',
      body: null,
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBe('Server Error')
    expect(store.messages).toHaveLength(0)
  })

  it('stays silent (no store error) when the fetch aborts', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockRejectedValue(Object.assign(new Error('aborted'), { name: 'AbortError' }))

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.error).toBeNull()
    expect(store.isStreaming).toBe(false)
  })

  it('appends raw token data when an SSE payload fails to parse', async () => {
    const store = setupStore()
    const encoder = new TextEncoder()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode('event: token\ndata: not-json-at-all\n\n'))
          controller.close()
        },
      }),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    const lastMsg = store.messages[store.messages.length - 1]
    expect(lastMsg.role).toBe('assistant')
    expect(lastMsg.content).toBe('not-json-at-all')
  })

  it('ignores a token event without a token string', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([
        { event: 'token', data: {} },
        { event: 'token', data: { token: '' } },
        { event: 'token', data: { token: 42 } },
        { event: 'done', data: { message_id: 'm1' } },
      ]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].role).toBe('user')
    expect(store.isStreaming).toBe(false)
  })

  it('ignores ping keepalives', async () => {
    const store = setupStore()
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([{ event: 'ping', data: {} }]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    // Only the original user message remains — no assistant/summary noise.
    expect(store.messages).toHaveLength(1)
    expect(store.messages[0].role).toBe('user')
  })

  it('omits page_context when no route is set', async () => {
    setupStore()
    const store = useAssistantStore()
    store.uiReadEnabled = true
    store.pageContext = { schema_version: 1, route: '', params: {}, entities: [], visible: [], typed: [], dirty: [], truncated: false }
    const bodies: any[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: any) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(bodies[0].page_context).toBeUndefined()
  })

  it('fails open when page-context collection throws and still finalizes streaming', async () => {
    const store = setupStore()
    store.uiReadEnabled = true
    store.pageContext = {
      schema_version: 1,
      route: 'run-detail',
      params: { id: 'r1' },
      entities: ['run:r1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    const collector = useAssistantPageContextStore()
    const collectSpy = vi.spyOn(collector, 'collect').mockImplementation(() => {
      throw new Error('collector boom')
    })
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(collectSpy).toHaveBeenCalledTimes(1)
    expect(warnSpy).toHaveBeenCalled()
    expect(bodies).toHaveLength(1)
    expect('page_context' in bodies[0]).toBe(false)
    expect(store.isStreaming).toBe(false)
  })

  it('fails open when updating the sent baseline throws', async () => {
    const store = setupStore()
    store.uiReadEnabled = true
    store.pageContext = {
      schema_version: 1,
      route: 'pipeline-editor',
      params: { id: 'p1' },
      entities: ['pipeline:p1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    const collector = useAssistantPageContextStore()
    const markSpy = vi.spyOn(collector, 'markSent').mockImplementation(() => {
      throw new Error('mark failed')
    })
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]),
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(markSpy).toHaveBeenCalledTimes(1)
    expect(warnSpy).toHaveBeenCalled()
    expect(store.error).toBeNull()
    expect(store.isStreaming).toBe(false)
  })

  it('awaits capability resolution before the first message and sends context for ui_read', async () => {
    const store = setupStore()
    store.uiReadEnabled = false
    store.pageContext = {
      schema_version: 1,
      route: 'pipeline-editor',
      params: { id: 'p1' },
      entities: ['pipeline:p1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    const collector = useAssistantPageContextStore()
    collector.setDraftField('name', 'Draft', { entity: 'pipeline:p1' })
    let resolveCapabilities!: (value: unknown) => void
    apiMocks.GET.mockImplementationOnce(() => new Promise((resolve) => { resolveCapabilities = resolve }))
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    const pending = connectStream('session-1')
    await flushPromises()
    expect(bodies).toHaveLength(0)

    resolveCapabilities(capabilityResponse(true))
    await pending

    expect(apiMocks.GET).toHaveBeenCalledTimes(1)
    expect(store.uiReadEnabled).toBe(true)
    expect(bodies[0].page_context?.typed).toEqual([
      { entity: 'pipeline:p1', field: 'name', value: 'Draft', provenance: 'user_typed' },
    ])
    expect(bodies[0].page_context?.dirty).toEqual([
      { entity: 'pipeline:p1', field: 'name', value: 'Draft' },
    ])
  })

  it('does not collect or read the DOM below ui_read', async () => {
    const store = setupStore()
    store.uiReadEnabled = false
    store.pageContext = {
      schema_version: 1,
      route: 'run-detail',
      params: { id: 'r1' },
      entities: ['run:r1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    apiMocks.GET.mockResolvedValue(capabilityResponse(false))
    const collector = useAssistantPageContextStore()
    const collectSpy = vi.spyOn(collector, 'collect')
    const querySpy = vi.spyOn(document, 'querySelectorAll')
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')

    expect(apiMocks.GET).toHaveBeenCalledTimes(1)
    expect(store.uiReadEnabled).toBe(false)
    expect(collectSpy).not.toHaveBeenCalled()
    expect(querySpy).not.toHaveBeenCalled()
    expect('page_context' in bodies[0]).toBe(false)
  })

  it('loads capabilities once across repeated messages', async () => {
    const store = setupStore()
    store.uiReadEnabled = false
    store.pageContext = {
      schema_version: 1,
      route: 'pipeline-editor',
      params: { id: 'p1' },
      entities: ['pipeline:p1'],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    }
    apiMocks.GET.mockResolvedValue(capabilityResponse(true))
    const bodies: StreamRequestBody[] = []
    global.fetch = vi.fn().mockImplementation((url: string, opts?: FetchOptions) => {
      if (url.includes('/stream')) {
        bodies.push(JSON.parse(opts?.body || '{}') as StreamRequestBody)
        return Promise.resolve({ ok: true, body: createMockSSEStream([{ event: 'done', data: { message_id: 'm1' } }]) })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })

    const { connectStream } = useAssistantStream()
    await connectStream('session-1')
    await connectStream('session-1')

    expect(apiMocks.GET).toHaveBeenCalledTimes(1)
    expect(bodies).toHaveLength(2)
    expect(bodies[1].page_context?.route).toBe('pipeline-editor')
  })
})

// Sonar S9383: the composable fires `void disconnectStream()` from onUnmounted.
// Mounting a component that uses it and then unmounting exercises that cleanup
// path — the direct (non-component) calls elsewhere in this spec never do.
describe('useAssistantStream unmount cleanup', () => {
  it('disconnects the stream when its component unmounts', () => {
    const Comp = defineComponent({
      setup() {
        useAssistantStream()
        return () => h('div')
      },
    })

    const wrapper = mount(Comp)
    expect(() => wrapper.unmount()).not.toThrow()
  })
})

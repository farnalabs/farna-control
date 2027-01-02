import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { defineComponent, h as renderH } from 'vue'
import { flushPromises, mount, enableAutoUnmount } from '@vue/test-utils'
import {
  useRunEventStream,
  type RunEventStreamDeps,
  type RunStreamEvent,
  type RunWebSocket,
} from '../composables/useRunEventStream'
import { ApiError } from '../lib/api/apiError'

/** A controllable WebSocket double: the test drives open / message / close. */
class FakeSocket implements RunWebSocket {
  onopen: ((ev: unknown) => void) | null = null
  onmessage: ((ev: { data: unknown }) => void) | null = null
  onerror: ((ev: unknown) => void) | null = null
  onclose: ((ev: { code?: number; reason?: string }) => void) | null = null
  closed = false
  closeCode: number | undefined

  constructor(public readonly url: string) {}

  close(code?: number): void {
    this.closed = true
    this.closeCode = code
  }

  // ── test drivers ────────────────────────────────────────────────
  open(): void {
    this.onopen?.({})
  }

  deliver(frame: Record<string, unknown>): void {
    this.onmessage?.({ data: JSON.stringify(frame) })
  }

  /** Deliver raw (already-encoded or non-string) data straight to the handler. */
  sendRaw(data: unknown): void {
    this.onmessage?.({ data })
  }

  drop(code = 1006): void {
    this.onclose?.({ code })
  }

  sinceSeq(): number {
    const match = /[?&]since_event_seq=(\d+)/.exec(this.url)
    return match ? Number(match[1]) : -1
  }
}

interface Harness {
  sockets: FakeSocket[]
  events: RunStreamEvent[]
  refetchRun: ReturnType<typeof vi.fn>
  onTerminal: ReturnType<typeof vi.fn>
  onFallback: ReturnType<typeof vi.fn>
  fetchEvents: ReturnType<typeof vi.fn>
  deps: Partial<RunEventStreamDeps>
}

function harness(overrides: Partial<RunEventStreamDeps> = {}): Harness {
  const sockets: FakeSocket[] = []
  const events: RunStreamEvent[] = []
  const refetchRun = vi.fn().mockResolvedValue(undefined)
  const onTerminal = vi.fn()
  const onFallback = vi.fn()
  const fetchEvents = vi.fn().mockResolvedValue([])
  const deps: Partial<RunEventStreamDeps> = {
    mintToken: vi.fn().mockResolvedValue('ws-token-value'),
    createWebSocket: (url: string) => {
      const socket = new FakeSocket(url)
      sockets.push(socket)
      return socket
    },
    fetchEvents,
    // 0 => half-jitter delay (ceiling / 2) so backoff steps are deterministic.
    random: () => 0,
    ...overrides,
  }
  return { sockets, events, refetchRun, onTerminal, onFallback, fetchEvents, deps }
}

function streamFor(h: Harness, isTerminal: () => boolean = () => false) {
  return useRunEventStream({
    getRunId: () => 'run-1',
    onEvent: (evt) => h.events.push(evt),
    refetchRun: h.refetchRun as unknown as () => Promise<void>,
    isTerminal,
    onTerminal: h.onTerminal as unknown as (runStatus: string | null) => void,
    onFallback: h.onFallback as unknown as () => void,
    deps: h.deps,
  })
}

// The lifecycle test mounts a host component; auto-unmount any wrapper left
// behind by an assertion failure so pending sockets or timers cannot bleed
// into a later spec in the same worker.
enableAutoUnmount(afterEach)

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'],
  })
})

afterEach(() => {
  vi.clearAllTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('useRunEventStream — WebSocket transport', () => {
  it('applies frames and reconnects with backoff, resuming from the last applied seq', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    expect(h.sockets).toHaveLength(1)
    expect(stream.connectionState.value).toBe('connecting')

    h.sockets[0].open()
    expect(stream.connectionState.value).toBe('connected')
    h.sockets[0].deliver({
      seq: 1,
      type: 'node.stdout_chunk',
      payload: { node_id: 'n1', chunk: 'a' },
    })
    h.sockets[0].deliver({
      seq: 2,
      type: 'node.stdout_chunk',
      payload: { node_id: 'n1', chunk: 'b' },
    })
    expect(h.events).toHaveLength(2)
    expect(stream.lastSeq.value).toBe(2)

    // Unexpected close — reconnects after half-jitter backoff (1000/2 = 500ms).
    h.sockets[0].drop(1006)
    expect(stream.connectionState.value).toBe('reconnecting')
    await vi.advanceTimersByTimeAsync(499)
    expect(h.sockets).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(h.sockets).toHaveLength(2)
    expect(h.sockets[1].sinceSeq()).toBe(2)
    expect(h.sockets[1].url).not.toBe(h.sockets[0].url)
    stream.stop()
  })

  it('deduplicates on seq — a duplicate frame is applied once', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ seq: 5, type: 'node_started', payload: { node_id: 'n1' } })
    h.sockets[0].deliver({ seq: 5, type: 'node_started', payload: { node_id: 'n1' } })
    // A regression (lower seq) is also rejected.
    expect(stream.applyEvent({ seq: 4, event_type: 'node_started', payload: {} })).toBe(false)

    expect(h.events).toHaveLength(1)
    expect(stream.lastSeq.value).toBe(5)
    stream.stop()
  })

  it('ignores a second start() while reconnecting — no second socket or timer', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].drop(1006)
    expect(stream.connectionState.value).toBe('reconnecting')

    // A second start() while the reconnect timer is pending must be a no-op:
    // it must not reset state and open a competing socket alongside the timer.
    stream.start()
    expect(stream.connectionState.value).toBe('reconnecting')
    await flushPromises()
    expect(h.sockets).toHaveLength(1)

    // The single pending reconnect fires once — no duplicate transport.
    await vi.advanceTimersByTimeAsync(500)
    expect(h.sockets).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(5000)
    expect(h.sockets).toHaveLength(2)
    stream.stop()
  })

  it('refetches run state exactly once on cursor_expired and resumes so the oldest event is included', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'cursor_expired', requested_seq: 0, oldest_seq: 5, run_id: 'run-1' })
    // A second expiry frame on the same connection must not refetch again.
    h.sockets[0].deliver({ status: 'cursor_expired', requested_seq: 0, oldest_seq: 5, run_id: 'run-1' })
    await flushPromises()
    expect(h.refetchRun).toHaveBeenCalledTimes(1)

    // Reconnect before any replayed event: the resume cursor is oldest_seq - 1,
    // so read_since (seq > since_seq) returns oldest_seq and no longer expires.
    h.sockets[0].drop(1006)
    await vi.advanceTimersByTimeAsync(500)
    expect(h.sockets).toHaveLength(2)
    expect(h.sockets[1].sinceSeq()).toBe(4)
    stream.stop()
  })

  it('stops and never reconnects after a terminal frame', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'terminal', run_status: 'complete', run_id: 'run-1' })
    expect(stream.connectionState.value).toBe('stopped')
    expect(h.onTerminal).toHaveBeenCalledWith('complete')
    expect(h.sockets[0].closed).toBe(true)

    await vi.advanceTimersByTimeAsync(120000)
    expect(h.sockets).toHaveLength(1)
  })

  it.each([4001, 4004])('stops without a hot loop on terminal close code %i', async (code) => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].drop(code)
    expect(stream.connectionState.value).toBe('failed')
    expect(stream.lastError.value).toBeTruthy()

    await vi.advanceTimersByTimeAsync(120000)
    expect(h.sockets).toHaveLength(1)
  })

  it('stops on a run_not_found error frame', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ error: 'run_not_found', detail: 'Run run-1 not found' })
    expect(stream.connectionState.value).toBe('failed')
    await vi.advanceTimersByTimeAsync(120000)
    expect(h.sockets).toHaveLength(1)
  })

  it('never leaks the socket URL or token into the last-error message', async () => {
    const h = harness({
      createWebSocket: (url: string) => {
        throw new Error(`could not open ${url}`)
      },
    })
    const stream = streamFor(h)
    stream.start()
    await flushPromises()

    expect(stream.lastError.value).toBeTruthy()
    expect(stream.lastError.value).not.toContain('ws-token-value')
    expect(stream.lastError.value).not.toContain('token=ws-token-value')
    expect(stream.lastError.value).not.toContain('ws://')
    stream.stop()
  })
})

describe('useRunEventStream — REST fallback', () => {
  it('falls back to the REST poll when the socket never opens, still applying live output', async () => {
    const liveEvent = {
      seq: 1,
      event_type: 'node.stdout_chunk',
      payload: { node_id: 'n1', chunk: 'hello' },
    }
    const h = harness()
    h.fetchEvents.mockResolvedValue([liveEvent])
    const stream = streamFor(h)

    stream.start()
    await flushPromises()
    expect(h.sockets).toHaveLength(1)
    // The socket is closed before it ever opens — the transport is unusable.
    h.sockets[0].drop(1006)
    await flushPromises()

    expect(stream.connectionState.value).toBe('fallback')
    expect(h.onFallback).toHaveBeenCalledTimes(1)
    expect(h.fetchEvents).toHaveBeenCalledWith('run-1', 0)
    expect(h.events).toHaveLength(1)
    expect(h.events[0].payload).toEqual({ node_id: 'n1', chunk: 'hello' })

    // The next fallback tick resumes from the applied seq (deduped upstream).
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents).toHaveBeenLastCalledWith('run-1', 1)
    stream.stop()
  })

  it('refetches the run and resets the cursor on a REST 410 cursor_expired', async () => {
    const expired = new ApiError(
      'Cursor 0 is older than the retained run-event window (oldest retained seq 12). Refetch the run state.',
      410,
      'cursor_expired',
    )
    const h = harness()
    h.fetchEvents.mockRejectedValueOnce(expired).mockResolvedValue([])
    const stream = streamFor(h)

    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006)
    await flushPromises()

    expect(h.refetchRun).toHaveBeenCalledTimes(1)
    // The cursor now resumes from the retained window (oldest 12 -> ask 11).
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents).toHaveBeenLastCalledWith('run-1', 11)
    stream.stop()
  })

  it('ignores a second start() while on the REST fallback — no second transport', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // never opened -> the REST fallback takes over
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')

    // start() while a fallback poll is live must not reset state or open a
    // socket over the top of the running poll (two transports would race).
    stream.start()
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')
    expect(h.sockets).toHaveLength(1)

    // Exactly one poll cadence — the running interval is not duplicated.
    const pollsBefore = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents.mock.calls.length).toBe(pollsBefore + 1)
    stream.stop()
  })

  it('surfaces a non-cursor GET failure through lastError and a console warning, and keeps polling', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const h = harness()
    h.fetchEvents.mockRejectedValueOnce(new Error('network down')).mockResolvedValue([])
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // never opened -> fallback, immediate poll fails once
    await flushPromises()

    expect(stream.connectionState.value).toBe('fallback')
    expect(stream.lastError.value).toContain('run event fetch failed')
    expect(warn).toHaveBeenCalledWith(
      '[RunEventStream] run event fetch failed',
      expect.stringContaining('run event fetch failed'),
    )

    // A transient failure is best-effort: the poll keeps running.
    const polls = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents.mock.calls.length).toBe(polls + 1)
    warn.mockRestore()
    stream.stop()
  })

  it('stops the fallback poller when the run becomes terminal', async () => {
    const h = harness()
    let terminal = false
    const stream = streamFor(h, () => terminal)
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006)
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')

    terminal = true
    await vi.advanceTimersByTimeAsync(3000)
    expect(stream.connectionState.value).toBe('stopped')
    const callsAfterStop = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(9000)
    expect(h.fetchEvents.mock.calls.length).toBe(callsAfterStop)
  })
})

describe('useRunEventStream — lifecycle', () => {
  it('unmount leaves no timer or socket open', async () => {
    const h = harness({
      // Keep the socket open so the test proves the teardown closes it.
      createWebSocket: (url: string) => {
        const socket = new FakeSocket(url)
        h.sockets.push(socket)
        return socket
      },
    })
    let stream!: ReturnType<typeof useRunEventStream>
    const Host = defineComponent({
      setup() {
        stream = useRunEventStream({
          getRunId: () => 'run-1',
          onEvent: (evt) => h.events.push(evt),
          refetchRun: h.refetchRun as unknown as () => Promise<void>,
          deps: h.deps,
        })
        return () => renderH('div')
      },
    })
    const wrapper = mount(Host)
    stream.start()
    await flushPromises()
    expect(h.sockets).toHaveLength(1)
    h.sockets[0].open()

    wrapper.unmount()

    expect(h.sockets[0].closed).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
    await vi.advanceTimersByTimeAsync(120000)
    expect(h.sockets).toHaveLength(1)
  })
})

// ─────────────────────────────────────────────────────────────────────
// Defensive frame handling. Each of these paths only runs on a payload the
// happy path never sends; the assertion fails if the guard is removed (the
// raw value would reach applyEvent / onEvent instead of being dropped).
// ─────────────────────────────────────────────────────────────────────
describe('useRunEventStream — malformed and edge frames', () => {
  it('rejects malformed events and defaults a non-object payload', () => {
    const h = harness()
    const stream = streamFor(h)

    // No frame / wrong cursor type / non-finite cursor: all normalise to null.
    expect(stream.applyEvent(null as unknown as { seq?: number })).toBe(false)
    expect(stream.applyEvent({} as { seq?: number })).toBe(false)
    expect(stream.applyEvent({ seq: '1' } as unknown as { seq?: number })).toBe(false)
    expect(stream.applyEvent({ seq: Number.POSITIVE_INFINITY })).toBe(false)
    // A cursor with no type at all is dropped (neither `type` nor `event_type`).
    expect(stream.applyEvent({ seq: 1 })).toBe(false)
    expect(h.events).toHaveLength(0)

    // The REST arm (`event_type`) with a non-object payload still applies, and
    // the payload defaults to an empty object rather than reaching the caller.
    expect(stream.applyEvent({ seq: 2, event_type: 'node_started', payload: 'nope' as unknown as Record<string, unknown> })).toBe(true)
    expect(h.events).toHaveLength(1)
    expect(h.events[0].event_type).toBe('node_started')
    expect(h.events[0].payload).toEqual({})
    stream.stop()
  })

  it('accepts an object frame and drops malformed / non-object data', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    const socket = h.sockets[0]
    socket.open()

    socket.sendRaw('{not json') // JSON.parse throws -> dropped
    socket.sendRaw(42) // non-string, non-object -> dropped
    socket.sendRaw('null') // parses to null -> dropped
    socket.sendRaw({ seq: 1, type: 'node_started', payload: { node_id: 'n1' } }) // object frame applied

    expect(h.events).toHaveLength(1)
    expect(stream.lastSeq.value).toBe(1)
    stream.stop()
  })

  it('ignores a control frame with an unrecognised status', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'something_new' })
    expect(stream.connectionState.value).toBe('connected')
    expect(stream.lastError.value).toBeNull()
    stream.stop()
  })

  it('refetches but keeps the cursor when cursor_expired carries no oldest_seq', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'cursor_expired' })
    await flushPromises()
    expect(h.refetchRun).toHaveBeenCalledTimes(1)

    h.sockets[0].drop(1006)
    await vi.advanceTimersByTimeAsync(500)
    expect(h.sockets[1].sinceSeq()).toBe(0)
    stream.stop()
  })

  it('keeps reconnecting after a transient (non-run_not_found) error frame', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ error: 'database_unavailable' })
    expect(stream.lastError.value).toContain('database_unavailable')
    expect(stream.connectionState.value).toBe('connected')

    h.sockets[0].drop(1011)
    await vi.advanceTimersByTimeAsync(500)
    expect(h.sockets).toHaveLength(2)
    stream.stop()
  })

  it('handles a terminal frame when no onTerminal callback is supplied', async () => {
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: h.deps,
    })
    stream.start()
    await flushPromises()
    h.sockets[0].open()
    h.sockets[0].deliver({ status: 'terminal', run_status: 'complete' })
    expect(stream.connectionState.value).toBe('stopped')
  })

  it('logs and continues when the onEvent handler throws', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {
        throw new Error('consumer blew up')
      },
      refetchRun: async () => {},
      deps: h.deps,
    })
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ seq: 1, type: 'node_started', payload: { node_id: 'n1' } })
    expect(stream.lastSeq.value).toBe(1)
    expect(errorSpy).toHaveBeenCalledWith('[RunEventStream] onEvent handler failed', expect.any(Error))
    stream.stop()
  })

  it('surfaces a refetch failure whose thrown value is not an Error', async () => {
    const h = harness()
    h.refetchRun.mockImplementation(() => {
      throw 'boom-string'
    })
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'cursor_expired', oldest_seq: 5 })
    await flushPromises()
    expect(stream.lastError.value).toContain('boom-string')
    stream.stop()
  })

  it('logs a socket close failure instead of throwing', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const bad = new FakeSocket('ws://bad')
    bad.close = () => {
      throw new Error('already closed')
    }
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        mintToken: async () => 'tok',
        createWebSocket: () => bad,
        fetchEvents: async () => [],
        random: () => 0,
      },
    })
    stream.start()
    await flushPromises()
    stream.stop()
    expect(warn).toHaveBeenCalledWith('[RunEventStream] socket close failed', expect.any(Error))
  })
})

// ─────────────────────────────────────────────────────────────────────
// Default dependency implementations (no injected seam). These are the
// production paths: the global WebSocket, the authenticated token mint, and
// the WebCrypto jitter source.
// ─────────────────────────────────────────────────────────────────────
describe('useRunEventStream — default dependencies', () => {
  it('uses the global WebSocket constructor when no factory is injected', async () => {
    const instances: FakeSocket[] = []
    class GlobalSocket extends FakeSocket {
      constructor(url: string) {
        super(url)
        instances.push(this)
      }
    }
    vi.stubGlobal('WebSocket', GlobalSocket)
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: { mintToken: async () => 'abc', fetchEvents: async () => [], random: () => 0 },
    })
    stream.start()
    await flushPromises()
    expect(instances).toHaveLength(1)
    expect(instances[0].url).toContain('/api/v1/runs/run-1/ws?since_event_seq=0&token=abc')
    stream.stop()
  })

  it('falls back to REST when the environment has no WebSocket', async () => {
    vi.stubGlobal('WebSocket', undefined)
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: (evt) => h.events.push(evt),
      refetchRun: h.refetchRun as unknown as () => Promise<void>,
      onFallback: h.onFallback as unknown as () => void,
      deps: { mintToken: async () => 'abc', fetchEvents: h.fetchEvents as unknown as RunEventStreamDeps['fetchEvents'], random: () => 0 },
    })
    stream.start()
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')
    expect(h.onFallback).toHaveBeenCalledTimes(1)
    stream.stop()
  })

  it('mints the socket token through the authenticated app request path', async () => {
    const urls: string[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ ws_token: 'abc' }) }),
    )
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        createWebSocket: (url) => {
          urls.push(url)
          return new FakeSocket(url)
        },
        fetchEvents: async () => [],
        random: () => 0,
      },
    })
    stream.start()
    await flushPromises()
    expect(urls).toHaveLength(1)
    expect(urls[0]).toContain('token=abc')
    stream.stop()
  })

  it.each([
    ['empty', { ws_token: '' }],
    ['non-string', { ws_token: 123 }],
    ['missing', {}],
  ])('falls back when the minted token is %s', async (_label, body) => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => body }),
    )
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: (evt) => h.events.push(evt),
      refetchRun: h.refetchRun as unknown as () => Promise<void>,
      onFallback: h.onFallback as unknown as () => void,
      deps: {
        createWebSocket: (url) => {
          const socket = new FakeSocket(url)
          h.sockets.push(socket)
          return socket
        },
        fetchEvents: h.fetchEvents as unknown as RunEventStreamDeps['fetchEvents'],
        random: () => 0,
      },
    })
    stream.start()
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')
    expect(h.onFallback).toHaveBeenCalledTimes(1)
    stream.stop()
  })

  it('uses WebCrypto jitter by default, and 0.5 when WebCrypto is unavailable', async () => {
    // Crypto present (jsdom): the reconnect delay comes from getRandomValues.
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        mintToken: h.deps.mintToken,
        createWebSocket: h.deps.createWebSocket,
        fetchEvents: h.fetchEvents as unknown as RunEventStreamDeps['fetchEvents'],
      },
    })
    stream.start()
    await flushPromises()
    h.sockets[0].open()
    h.sockets[0].drop(1006)
    await vi.advanceTimersByTimeAsync(1000)
    expect(h.sockets).toHaveLength(2)
    stream.stop()

    // Crypto absent: the deterministic 0.5 fallback still reconnects (750ms).
    vi.stubGlobal('crypto', undefined)
    const h2 = harness()
    const stream2 = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        mintToken: h2.deps.mintToken,
        createWebSocket: h2.deps.createWebSocket,
        fetchEvents: h2.fetchEvents as unknown as RunEventStreamDeps['fetchEvents'],
      },
    })
    stream2.start()
    await flushPromises()
    h2.sockets[0].open()
    h2.sockets[0].drop(1006)
    await vi.advanceTimersByTimeAsync(1000)
    expect(h2.sockets).toHaveLength(2)
    stream2.stop()
  })

  it('builds an https socket on wss:// and falls back to localhost for an empty host', async () => {
    const secureUrls: string[] = []
    vi.stubGlobal('window', { location: { protocol: 'https:', host: 'control.example' } })
    const secure = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        mintToken: async () => 't',
        createWebSocket: (url) => {
          secureUrls.push(url)
          return new FakeSocket(url)
        },
        fetchEvents: async () => [],
        random: () => 0,
      },
    })
    secure.start()
    await flushPromises()
    expect(secureUrls[0].startsWith('wss://control.example/')).toBe(true)
    secure.stop()

    const localUrls: string[] = []
    vi.stubGlobal('window', { location: { protocol: 'http:', host: '' } })
    const local = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: {
        mintToken: async () => 't',
        createWebSocket: (url) => {
          localUrls.push(url)
          return new FakeSocket(url)
        },
        fetchEvents: async () => [],
        random: () => 0,
      },
    })
    local.start()
    await flushPromises()
    expect(localUrls[0].startsWith('ws://localhost/')).toBe(true)
    local.stop()
  })
})

// ─────────────────────────────────────────────────────────────────────
// Cursor-expired REST variants (410 problem detail shapes) and terminal
// transition guards.
// ─────────────────────────────────────────────────────────────────────
describe('useRunEventStream — REST 410 variants', () => {
  const POLL_MS = 3000

  async function runFallback410(err: unknown): Promise<{ refetches: number; lastSince: number | undefined; lastError: string | null }> {
    const h = harness()
    h.fetchEvents.mockRejectedValueOnce(err).mockResolvedValue([])
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    // Never opened -> REST fallback; the immediate poll hits the 410.
    h.sockets[0].drop(1006)
    await flushPromises()
    const refetches = h.refetchRun.mock.calls.length
    await vi.advanceTimersByTimeAsync(POLL_MS)
    const lastSince = h.fetchEvents.mock.calls.at(-1)?.[1] as number | undefined
    const lastError = stream.lastError.value
    stream.stop()
    return { refetches, lastSince, lastError }
  }

  it.each([
    ['an empty detail', new ApiError('', 410, 'cursor_expired')],
    ['a detail without an oldest token', new ApiError('the window moved on', 410, 'cursor_expired')],
    ['a non-finite oldest seq', new ApiError(`oldest retained seq ${'9'.repeat(400)}`, 410, 'cursor_expired')],
    ['an oldest seq of zero', new ApiError('oldest retained seq 0', 410, 'cursor_expired')],
  ])('refetches and resets the cursor to 0 for %s', async (_label, err) => {
    const result = await runFallback410(err)
    expect(result.refetches).toBe(1)
    expect(result.lastSince).toBe(0)
  })

  it('treats a status-only 410 (no code) as cursor_expired', async () => {
    const result = await runFallback410(new ApiError('gone', 410))
    expect(result.refetches).toBe(1)
    expect(result.lastSince).toBe(0)
  })

  it('does not treat a non-410 error as cursor_expired', async () => {
    const result = await runFallback410(new Error('network down'))
    expect(result.refetches).toBe(0)
    expect(result.lastError).toContain('run event fetch failed')
  })
})

describe('useRunEventStream — terminal transition guards', () => {
  it('does not poll again when the run id disappears between ticks', async () => {
    let runId: string | null = 'run-1'
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => runId,
      onEvent: (evt) => h.events.push(evt),
      refetchRun: h.refetchRun as unknown as () => Promise<void>,
      deps: h.deps,
    })
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // never opened -> fallback
    await flushPromises()

    runId = null
    const calls = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents.mock.calls.length).toBe(calls)
    stream.stop()
  })

  it('discards a fetched batch that resolves after stop', async () => {
    let release!: (value: unknown[]) => void
    const h = harness()
    h.fetchEvents.mockImplementationOnce(
      () =>
        new Promise<unknown[]>((resolve) => {
          release = resolve
        }),
    )
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // fallback immediate poll awaits the pending GET
    await flushPromises()

    stream.stop()
    release([{ seq: 1, event_type: 'node_started', payload: { node_id: 'n1' } }])
    await flushPromises()
    expect(h.events).toHaveLength(0)
  })

  it('stops applying a batch when onEvent stops the stream mid-loop', async () => {
    const h = harness()
    h.fetchEvents.mockResolvedValueOnce([
      { seq: 1, event_type: 'node_started', payload: { node_id: 'n1' } },
      { seq: 2, event_type: 'node_started', payload: { node_id: 'n2' } },
    ])
    const holder: { stream?: ReturnType<typeof useRunEventStream> } = {}
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: (evt) => {
        h.events.push(evt)
        if (evt.seq === 1) holder.stream?.stop()
      },
      refetchRun: h.refetchRun as unknown as () => Promise<void>,
      deps: h.deps,
    })
    holder.stream = stream
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // fallback -> immediate poll -> batch
    await flushPromises()

    expect(h.events).toHaveLength(1)
    expect(stream.connectionState.value).toBe('stopped')
  })

  it('aborts the cursor reset when the stream is stopped during the refetch', async () => {
    const holder: { stream?: ReturnType<typeof useRunEventStream> } = {}
    const h = harness()
    h.refetchRun.mockImplementation(() => {
      holder.stream?.stop()
    })
    h.fetchEvents.mockRejectedValueOnce(new ApiError('oldest retained seq 9', 410, 'cursor_expired'))
    const stream = streamFor(h)
    holder.stream = stream
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006)
    await flushPromises()

    expect(stream.connectionState.value).toBe('stopped')
    const calls = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(9000)
    expect(h.fetchEvents.mock.calls.length).toBe(calls)
  })
})

// ─────────────────────────────────────────────────────────────────────
// Timer / close races: a callback that fires after the stream stopped must
// not resurrect a transport. Each test captures the real callback and invokes
// it post-stop, so deleting the guard would open a socket / poll again.
// ─────────────────────────────────────────────────────────────────────
describe('useRunEventStream — callbacks that fire after stop', () => {
  it('clears a pending reconnect so stop leaves no second socket', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].drop(1006) // schedules the reconnect timer
    stream.stop() // clears it
    await vi.advanceTimersByTimeAsync(60000)
    expect(h.sockets).toHaveLength(1)
  })

  it('ignores a reconnect callback invoked after stop (does not mint or reconnect)', async () => {
    const h = harness()
    const callbacks: Array<() => void> = []
    const realSetTimeout = globalThis.setTimeout
    vi.spyOn(globalThis, 'setTimeout').mockImplementation(((cb: TimerHandler, ms?: number) => {
      callbacks.push(cb as () => void)
      return realSetTimeout(cb as () => void, ms)
    }) as unknown as typeof setTimeout)

    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()
    const mints = (h.deps.mintToken as unknown as ReturnType<typeof vi.fn>).mock.calls.length

    h.sockets[0].drop(1006) // scheduleReconnect registers the retry timer
    const retry = callbacks[callbacks.length - 1]
    stream.stop()
    retry()
    await flushPromises()

    expect((h.deps.mintToken as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBe(mints)
    expect(h.sockets).toHaveLength(1)
  })

  it('ignores a reconnect callback that fires after the REST fallback took over', async () => {
    const h = harness()
    const callbacks: Array<() => void> = []
    const realSetTimeout = globalThis.setTimeout
    vi.spyOn(globalThis, 'setTimeout').mockImplementation(((cb: TimerHandler, ms?: number) => {
      callbacks.push(cb as () => void)
      return realSetTimeout(cb as () => void, ms)
    }) as unknown as typeof setTimeout)

    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()
    h.sockets[0].drop(1006) // schedules reconnect; `retry` is the pending connect
    const retry = callbacks[callbacks.length - 1]

    retry() // connect -> second socket (never opened)
    await flushPromises()
    expect(h.sockets).toHaveLength(2)
    h.sockets[1].drop(1006) // never opened -> fallbackActive = true
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')

    const mints = (h.deps.mintToken as unknown as ReturnType<typeof vi.fn>).mock.calls.length
    retry() // fires again -> connect sees fallbackActive and returns
    await flushPromises()
    expect((h.deps.mintToken as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBe(mints)
    stream.stop()
  })

  it('ignores a message delivered after stop', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    const socket = h.sockets[0]
    socket.open()
    const onMessage = socket.onmessage
    stream.stop()

    onMessage?.({ data: JSON.stringify({ seq: 1, type: 'node_started', payload: { node_id: 'n1' } }) })
    expect(h.events).toHaveLength(0)
  })

  it('ignores a close delivered after stop', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    const socket = h.sockets[0]
    socket.open()
    const onClose = socket.onclose
    stream.stop()

    onClose?.({ code: 1006 })
    expect(stream.connectionState.value).toBe('stopped')
    await vi.advanceTimersByTimeAsync(60000)
    expect(h.sockets).toHaveLength(1)
  })

  it('does not restart the fallback when the unusable socket reports close twice', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    const onClose = h.sockets[0].onclose

    h.sockets[0].drop(1006) // first close -> enterFallback
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')

    onClose?.({ code: 1006 }) // second close -> enterFallback guard returns
    await flushPromises()
    expect(h.onFallback).toHaveBeenCalledTimes(1)

    const polls = h.fetchEvents.mock.calls.length
    await vi.advanceTimersByTimeAsync(3000)
    expect(h.fetchEvents.mock.calls.length).toBe(polls + 1) // one cadence, not two
    stream.stop()
  })

  it('ignores a fallback poll tick that fires after stop', async () => {
    const h = harness()
    const callbacks: Array<() => void> = []
    const realSetInterval = globalThis.setInterval
    vi.spyOn(globalThis, 'setInterval').mockImplementation(((cb: TimerHandler, ms?: number) => {
      callbacks.push(cb as () => void)
      return realSetInterval(cb as () => void, ms)
    }) as unknown as typeof setInterval)

    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // never opened -> fallback schedules the poll interval
    await flushPromises()
    const poll = callbacks[callbacks.length - 1]

    stream.stop()
    const calls = h.fetchEvents.mock.calls.length
    poll() // the timer fires after stop -> pollOnce is a no-op
    await flushPromises()
    expect(h.fetchEvents.mock.calls.length).toBe(calls)
  })

  it('does not open a socket when stopped during the token mint', async () => {
    let resolveMint!: (token: string) => void
    const mintToken = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolveMint = resolve
        }),
    )
    const createWebSocket = vi.fn((url: string) => new FakeSocket(url))
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: () => {},
      refetchRun: async () => {},
      deps: { mintToken, createWebSocket, fetchEvents: async () => [], random: () => 0 },
    })
    stream.start()
    await flushPromises() // connect is now awaiting the token
    stream.stop()
    resolveMint('tok')
    await flushPromises()

    expect(createWebSocket).not.toHaveBeenCalled()
    expect(stream.connectionState.value).toBe('stopped')
  })

  it('fails without minting when there is no run id', async () => {
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => null,
      onEvent: () => {},
      refetchRun: async () => {},
      deps: h.deps,
    })
    stream.start()
    await flushPromises()
    expect(stream.connectionState.value).toBe('failed')
    expect(h.deps.mintToken as unknown as ReturnType<typeof vi.fn>).not.toHaveBeenCalled()
    expect(h.sockets).toHaveLength(0)
  })
})

// ─────────────────────────────────────────────────────────────────────
// Remaining branch arms: the default events fetcher, the retained-window
// resume guard, and the terminal frame with no run_status.
// ─────────────────────────────────────────────────────────────────────
describe('useRunEventStream — remaining edge arms', () => {
  function okResponse(body: unknown) {
    return { ok: true, status: 200, json: async () => body }
  }

  it('uses the default events fetcher and tolerates a missing events array', async () => {
    const eventResponses: Array<unknown> = [
      {}, // no `events` array -> the fetcher returns []
      { events: [{ seq: 1, event_type: 'node_started', payload: { node_id: 'n1' } }] },
    ]
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) => {
        if (url === '/api/v1/auth/ws-token') return Promise.resolve(okResponse({ ws_token: 'tok' }))
        return Promise.resolve(okResponse(eventResponses.shift() ?? {}))
      }),
    )
    const h = harness()
    const stream = useRunEventStream({
      getRunId: () => 'run-1',
      onEvent: (evt) => h.events.push(evt),
      refetchRun: h.refetchRun as unknown as () => Promise<void>,
      onFallback: h.onFallback as unknown as () => void,
      // No `fetchEvents` injected -> the default authenticated fetcher runs.
      deps: {
        createWebSocket: (url) => {
          const socket = new FakeSocket(url)
          h.sockets.push(socket)
          return socket
        },
        random: () => 0,
      },
    })
    stream.start()
    await flushPromises()
    h.sockets[0].drop(1006) // never opened -> fallback; immediate poll sees no events array
    await flushPromises()
    expect(stream.connectionState.value).toBe('fallback')
    expect(h.events).toHaveLength(0)

    await vi.advanceTimersByTimeAsync(3000) // next poll returns the array
    expect(h.events.map((evt) => evt.seq)).toEqual([1])
    stream.stop()
  })

  it('keeps the retained-window resume cursor when an older event is applied after expiry', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    // oldest 10 -> resume cursor 9; an out-of-window seq 5 applies but must not
    // pull the resume cursor back below the retained window.
    h.sockets[0].deliver({ status: 'cursor_expired', oldest_seq: 10 })
    h.sockets[0].deliver({ seq: 5, type: 'node_started', payload: { node_id: 'n1' } })
    expect(stream.lastSeq.value).toBe(5)

    h.sockets[0].drop(1006)
    await vi.advanceTimersByTimeAsync(500)
    expect(h.sockets[1].sinceSeq()).toBe(9)
    stream.stop()
  })

  it('passes null to onTerminal when the terminal frame omits run_status', async () => {
    const h = harness()
    const stream = streamFor(h)
    stream.start()
    await flushPromises()
    h.sockets[0].open()

    h.sockets[0].deliver({ status: 'terminal' })
    expect(h.onTerminal).toHaveBeenCalledWith(null)
    stream.stop()
  })
})

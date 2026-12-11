import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { defineComponent, h as renderH } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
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

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'],
  })
})

afterEach(() => {
  vi.clearAllTimers()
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

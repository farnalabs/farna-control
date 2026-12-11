/**
 * Live run-event stream (FAR-3134).
 *
 * One transport for a single run's events: a WebSocket that replays from the
 * durable `run_events` log (`GET /api/v1/runs/{run_id}/ws?since_event_seq=N`)
 * and, when the socket cannot be used at all (a proxy that blocks upgrades,
 * no WebSocket support), the REST events endpoint as a fallback.
 *
 * The frozen wire contract lives in
 * `docs/operations/run-event-continuity.md`. The rules this composable keeps:
 *
 * - `seq` is the cursor. Remember the last APPLIED seq and send it as
 *   `since_event_seq` on reconnect; deduplicate on `seq` because a replay/live
 *   overlap is expected, a gap is not.
 * - Three non-event frames: `cursor_expired` (refetch run state once, resume so
 *   the oldest retained event is not skipped), `terminal` (stop, never
 *   reconnect) and `run_not_found` (stop).
 * - Close codes 4001 (auth/cursor failure) and 4004 (unknown/out-of-scope run)
 *   are terminal: stop and surface the failure, never hot-loop.
 * - Any other unexpected close reconnects with capped exponential backoff and
 *   jitter.
 *
 * Auth: the socket handshake accepts a short-lived, single-use opaque ws-token
 * in the `token` query parameter (WebSockets cannot carry an Authorization
 * header). The token is minted per connection from
 * `POST /api/v1/auth/ws-token`, a normal authenticated request, so it reuses
 * the app's bearer token + refresh path (via `useApi`). The socket URL carries
 * that token and is therefore NEVER logged — every error message is passed
 * through `redact()`.
 */
import { getCurrentScope, onScopeDispose, ref, type Ref } from 'vue'
import { useApi } from './useApi'
import { ApiError, getApiErrorCode } from '@/lib/api/apiError'

export type RunStreamState =
  | 'idle'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'fallback'
  | 'stopped'
  | 'failed'

/** A normalised run event, shape-compatible with the REST `events[]` rows. */
export interface RunStreamEvent {
  seq: number
  event_type: string
  payload: { node_id?: string; chunk?: string; [key: string]: unknown }
}

/** Raw frames as delivered by the server (WS `type` or REST `event_type`). */
interface RawRunEventFrame {
  seq?: number
  type?: string
  event_type?: string
  payload?: Record<string, unknown>
  run_id?: string
  timestamp?: string
  ts?: string
}

interface CursorExpiredFrame {
  status: 'cursor_expired'
  requested_seq?: number
  oldest_seq?: number | null
  run_id?: string
}

interface TerminalFrame {
  status: 'terminal'
  run_status?: string | null
  run_id?: string
}

interface ErrorFrame {
  error: string
  detail?: string
}

/** Minimal WebSocket surface; a structural type so tests can double it. */
export interface RunWebSocket {
  onopen: ((ev: unknown) => void) | null
  onmessage: ((ev: { data: unknown }) => void) | null
  onerror: ((ev: unknown) => void) | null
  onclose: ((ev: { code?: number; reason?: string }) => void) | null
  close: (code?: number, reason?: string) => void
}

export interface RunEventStreamDeps {
  createWebSocket: (url: string) => RunWebSocket
  mintToken: () => Promise<string>
  fetchEvents: (runId: string, sinceSeq: number) => Promise<RawRunEventFrame[]>
  /** Jitter source in [0, 1); injected so reconnect delays are deterministic in tests. */
  random: () => number
}

export interface UseRunEventStreamOptions {
  /** The run to stream, or null before the route is ready. */
  getRunId: () => string | null
  /** Apply one NEW (deduplicated) event. */
  onEvent: (event: RunStreamEvent) => void
  /** Refetch authoritative run state (used after `cursor_expired`). */
  refetchRun: () => Promise<void> | void
  /** Stop the poller once the run is terminal. */
  isTerminal?: () => boolean
  /** Notified when the server reports the run ended; the socket will not reconnect. */
  onTerminal?: (runStatus: string | null) => void
  /** Called once when the socket cannot be used and the REST poll takes over. */
  onFallback?: () => void
  /** Test seams; production uses the defaults below. */
  deps?: Partial<RunEventStreamDeps>
}

// Reconnect/backoff constants mirror the global notification bus
// (composables/useEventStream.ts): capped exponential backoff with half
// jitter, never a hot loop. The bus itself is the app-wide SSE notification
// stream and is deliberately NOT imported here.
const RECONNECT_BASE_MS = 1000
const RECONNECT_MAX_MS = 30000
const BACKOFF_MAX_SHIFT = 10
/** REST fallback cadence — matches the poll it replaces. */
const FALLBACK_POLL_MS = 3000
/** Terminal WebSocket close codes (see run_ws.py). */
const CLOSE_AUTH_OR_CURSOR = 4001
const CLOSE_RUN_NOT_FOUND = 4004

/** States in which a transport (socket, reconnect timer or fallback poll) is
 *  already live, so a second `start()` must not open a competing transport. */
const ACTIVE_STATES: ReadonlySet<RunStreamState> = new Set<RunStreamState>([
  'connecting',
  'connected',
  'reconnecting',
  'fallback',
])

/** `read_since` selects `seq > since_seq`; `oldest_seq - 1` is the cursor that
 *  returns `oldest_seq` itself and no longer predates the retained window. */
function cursorBeforeOldest(oldestSeq: number): number {
  return Math.max(0, oldestSeq - 1)
}

/** Parse the oldest retained seq out of the REST 410 problem detail, if present. */
function parseOldestSeq(message: string | undefined): number | null {
  if (!message) return null
  const match = /oldest retained seq (\d+)/i.exec(message)
  if (!match) return null
  const value = Number(match[1])
  return Number.isFinite(value) ? value : null
}

function isCursorExpired(err: unknown): boolean {
  if (err instanceof ApiError && (err.code === 'cursor_expired' || err.status === 410)) {
    return true
  }
  // Lenient for non-ApiError doubles/older servers carrying the code.
  return getApiErrorCode(err) === 'cursor_expired'
}

function errorMessage(err: unknown): string {
  if (err instanceof Error) return err.message
  return String(err)
}

/** Strip any socket URL / token that could appear in an error string. */
function redact(message: string): string {
  return message
    .replace(/token=[^&\s"']+/gi, 'token=***')
    .replace(/wss?:\/\/[^\s"']+/gi, '[redacted ws url]')
}

function normaliseFrame(raw: RawRunEventFrame): RunStreamEvent | null {
  if (!raw || typeof raw.seq !== 'number' || !Number.isFinite(raw.seq)) return null
  let eventType = ''
  if (typeof raw.type === 'string') {
    eventType = raw.type
  } else if (typeof raw.event_type === 'string') {
    eventType = raw.event_type
  }
  if (!eventType) return null
  const payload =
    raw.payload && typeof raw.payload === 'object'
      ? (raw.payload as RunStreamEvent['payload'])
      : ({} as RunStreamEvent['payload'])
  return { seq: raw.seq, event_type: eventType, payload }
}

function urlFor(runId: string, sinceSeq: number, token: string): string {
  const secure = typeof window !== 'undefined' && window.location.protocol === 'https:'
  const host = typeof window !== 'undefined' && window.location.host ? window.location.host : 'localhost'
  const proto = secure ? 'wss:' : 'ws:'
  return `${proto}//${host}/api/v1/runs/${encodeURIComponent(runId)}/ws?since_event_seq=${sinceSeq}&token=${encodeURIComponent(token)}`
}

function defaultCreateWebSocket(url: string): RunWebSocket {
  const Ws = (globalThis as { WebSocket?: new (u: string) => RunWebSocket }).WebSocket
  if (!Ws) {
    // No WebSocket in this environment — the caller falls back to REST.
    throw new Error('WebSocket is not available in this environment')
  }
  return new Ws(url)
}

async function defaultMintToken(): Promise<string> {
  const data = await useApi().post<{ ws_token?: string }>('/api/v1/auth/ws-token')
  const token = data?.ws_token
  if (typeof token !== 'string' || token.length === 0) {
    throw new Error('ws-token response was empty')
  }
  return token
}

async function defaultFetchEvents(runId: string, sinceSeq: number): Promise<RawRunEventFrame[]> {
  const data = await useApi().get<{ events?: RawRunEventFrame[] }>(
    `/api/v1/runs/${encodeURIComponent(runId)}/events?since_seq=${sinceSeq}`,
  )
  return Array.isArray(data?.events) ? data.events : []
}

function defaultRandom(): number {
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    const buf = new Uint32Array(1)
    crypto.getRandomValues(buf)
    return buf[0] / 0x100000000
  }
  // Deterministic mid-jitter when WebCrypto is unavailable (test environments).
  return 0.5
}

function resolveDeps(overrides?: Partial<RunEventStreamDeps>): RunEventStreamDeps {
  return {
    createWebSocket: overrides?.createWebSocket ?? defaultCreateWebSocket,
    mintToken: overrides?.mintToken ?? defaultMintToken,
    fetchEvents: overrides?.fetchEvents ?? defaultFetchEvents,
    random: overrides?.random ?? defaultRandom,
  }
}

/**
 * Create the run-event stream for one run. Call it during component setup; the
 * stream is disposed automatically when the enclosing effect scope unmounts,
 * and `stop()` is exposed for an explicit teardown.
 */
export function useRunEventStream(options: UseRunEventStreamOptions) {
  const deps = resolveDeps(options.deps)

  const connectionState = ref<RunStreamState>('idle')
  const lastError = ref<string | null>(null)
  /** Highest seq actually applied (the dedupe boundary). */
  const lastSeq = ref(0)

  let resumeSeq = 0
  let stopped = false
  let fallbackActive = false
  let socket: RunWebSocket | null = null
  let opened = false
  let reconnectAttempts = 0
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null
  let pollTimer: ReturnType<typeof setInterval> | null = null
  let expiryHandled = false

  /** Deduplicate on seq, then hand a NEW event to the caller. */
  function applyEvent(raw: RawRunEventFrame): boolean {
    const event = normaliseFrame(raw)
    if (!event) return false
    if (event.seq <= lastSeq.value) return false
    lastSeq.value = event.seq
    if (event.seq > resumeSeq) resumeSeq = event.seq
    try {
      options.onEvent(event)
    } catch (err) {
      console.error('[RunEventStream] onEvent handler failed', err)
    }
    return true
  }

  async function safeRefetchRun(): Promise<void> {
    try {
      await options.refetchRun()
    } catch (err) {
      lastError.value = redact(`run refetch failed: ${errorMessage(err)}`)
    }
  }

  function stopSocket(): void {
    if (!socket) return
    const current = socket
    socket = null
    current.onopen = null
    current.onmessage = null
    current.onerror = null
    current.onclose = null
    try {
      current.close()
    } catch (err) {
      // Already closed / not constructed — surface it, never swallow silently.
      console.warn('[RunEventStream] socket close failed', err)
    }
  }

  function clearReconnectTimer(): void {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer)
      reconnectTimer = null
    }
  }

  function clearPollTimer(): void {
    if (pollTimer) {
      clearInterval(pollTimer)
      pollTimer = null
    }
  }

  function stop(): void {
    stopped = true
    clearReconnectTimer()
    clearPollTimer()
    stopSocket()
    connectionState.value = 'stopped'
  }

  function fail(): void {
    stopped = true
    clearReconnectTimer()
    clearPollTimer()
    stopSocket()
    connectionState.value = 'failed'
  }

  function handleControlFrame(frame: CursorExpiredFrame | TerminalFrame): void {
    if (frame.status === 'cursor_expired') {
      // Sent at most once per connection, before any replayed event.
      if (expiryHandled) return
      expiryHandled = true
      const oldest = typeof frame.oldest_seq === 'number' ? frame.oldest_seq : null
      if (oldest !== null && oldest > 0) {
        resumeSeq = Math.max(resumeSeq, cursorBeforeOldest(oldest))
      }
      void safeRefetchRun()
      return
    }
    if (frame.status === 'terminal') {
      stop()
      if (options.onTerminal) options.onTerminal(frame.run_status ?? null)
    }
  }

  function handleErrorFrame(frame: ErrorFrame): void {
    lastError.value = redact(`run event stream error: ${frame.error}`)
    if (frame.error === 'run_not_found') {
      fail()
    }
    // Other error frames (database_unavailable, server_error, ...) are followed
    // by a close that reconnects under capped backoff — never a hot loop.
  }

  function handleSocketData(data: unknown): void {
    let frame: unknown
    if (typeof data === 'string') {
      try {
        frame = JSON.parse(data)
      } catch {
        return
      }
    } else {
      frame = data
    }
    if (!frame || typeof frame !== 'object') return
    const record = frame as Record<string, unknown>
    if (typeof record.status === 'string') {
      handleControlFrame(frame as CursorExpiredFrame | TerminalFrame)
      return
    }
    if (typeof record.error === 'string') {
      handleErrorFrame(frame as ErrorFrame)
      return
    }
    applyEvent(frame as RawRunEventFrame)
  }

  function scheduleReconnect(): void {
    connectionState.value = 'reconnecting'
    reconnectAttempts += 1
    const shift = Math.min(reconnectAttempts - 1, BACKOFF_MAX_SHIFT)
    const ceiling = Math.min(RECONNECT_BASE_MS * 2 ** shift, RECONNECT_MAX_MS)
    // Half-jitter: spread retries so a fleet does not reconnect in lockstep.
    const delay = ceiling / 2 + deps.random() * (ceiling / 2)
    clearReconnectTimer()
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null
      void connect()
    }, delay)
  }

  function handleSocketClose(ev: { code?: number; reason?: string }): void {
    socket = null
    if (stopped) return
    const code = ev?.code
    if (code === CLOSE_AUTH_OR_CURSOR) {
      lastError.value = redact('run event stream rejected: authentication or cursor failure')
      fail()
      return
    }
    if (code === CLOSE_RUN_NOT_FOUND) {
      lastError.value = redact('run event stream rejected: run not found')
      fail()
      return
    }
    if (!opened) {
      // The socket never opened — the transport is unusable here. Fall back to
      // the REST events poll rather than hot-looping connection attempts.
      enterFallback()
      return
    }
    scheduleReconnect()
  }

  async function connect(): Promise<void> {
    if (stopped || fallbackActive) return
    const runId = options.getRunId()
    if (!runId) {
      fail()
      return
    }
    connectionState.value = reconnectAttempts > 0 ? 'reconnecting' : 'connecting'

    let token: string
    try {
      token = await deps.mintToken()
    } catch (err) {
      lastError.value = redact(`ws-token mint failed: ${errorMessage(err)}`)
      enterFallback()
      return
    }
    if (stopped || fallbackActive) return

    let ws: RunWebSocket
    try {
      ws = deps.createWebSocket(urlFor(runId, resumeSeq, token))
    } catch (err) {
      lastError.value = redact(`websocket unavailable: ${errorMessage(err)}`)
      enterFallback()
      return
    }

    socket = ws
    opened = false
    expiryHandled = false
    ws.onopen = () => {
      opened = true
      reconnectAttempts = 0
      lastError.value = null
      connectionState.value = 'connected'
    }
    ws.onmessage = (ev) => {
      if (!stopped) handleSocketData(ev.data)
    }
    ws.onerror = () => {
      // A close event follows; state transitions are handled there.
    }
    ws.onclose = (ev) => handleSocketClose(ev)
  }

  async function handleRestCursorExpired(err: unknown): Promise<void> {
    // Refetch authoritative state, then move the cursor so the next poll
    // resumes from the retained window instead of repeating the 410.
    await safeRefetchRun()
    if (stopped) return
    const oldest = parseOldestSeq(errorMessage(err))
    resumeSeq = oldest !== null && oldest > 0 ? Math.max(resumeSeq, cursorBeforeOldest(oldest)) : 0
    lastError.value = null
  }

  async function pollOnce(): Promise<void> {
    if (stopped) return
    const runId = options.getRunId()
    if (!runId) return
    if (options.isTerminal?.()) {
      stop()
      return
    }
    let events: RawRunEventFrame[]
    try {
      events = await deps.fetchEvents(runId, resumeSeq)
    } catch (err) {
      if (isCursorExpired(err)) {
        await handleRestCursorExpired(err)
      } else {
        // Best-effort: a transient fetch failure must not break the page, but
        // it is surfaced (never swallowed) for the fallback state readout.
        lastError.value = redact(`run event fetch failed: ${errorMessage(err)}`)
        // Log it too: the view need not render `lastError`, and a silent
        // live-output failure is exactly what this path must never be.
        console.warn('[RunEventStream] run event fetch failed', lastError.value)
      }
      return
    }
    if (stopped) return
    for (const event of events) {
      if (stopped) break
      applyEvent(event)
    }
  }

  function startFallbackPoll(): void {
    clearPollTimer()
    pollTimer = setInterval(() => {
      void pollOnce()
    }, FALLBACK_POLL_MS)
  }

  function enterFallback(): void {
    if (fallbackActive || stopped) return
    fallbackActive = true
    connectionState.value = 'fallback'
    stopSocket()
    clearReconnectTimer()
    if (options.onFallback) options.onFallback()
    startFallbackPoll()
    // One immediate read so live output appears without waiting a full cycle.
    void pollOnce()
  }

  function start(): void {
    // A second `start()` while a transport is already live must be a no-op:
    // re-entering from `reconnecting` or `fallback` would reset state and open
    // a second socket without cancelling the pending reconnect or fallback-poll
    // timer, leaving two transports (or an orphaned socket) behind. Only
    // idle / stopped / failed may (re)start.
    if (ACTIVE_STATES.has(connectionState.value)) return
    // Restart from idle / stopped / failed: clear any leftover transport before
    // opening a fresh one (defensive; stop()/fail() already clear, but this
    // keeps the invariant local to start()).
    clearReconnectTimer()
    clearPollTimer()
    stopSocket()
    stopped = false
    fallbackActive = false
    reconnectAttempts = 0
    connectionState.value = 'connecting'
    void connect()
  }

  if (getCurrentScope()) {
    onScopeDispose(stop)
  }

  return {
    connectionState: connectionState as Ref<RunStreamState>,
    lastError: lastError as Ref<string | null>,
    lastSeq: lastSeq as Ref<number>,
    applyEvent,
    start,
    stop,
  }
}

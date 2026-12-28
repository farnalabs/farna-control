import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * FAR-3337: window-level chunk-load recovery.
 *
 * A frontend roll replaces every hashed asset filename. A dynamic import
 * outside a route change (a lazy chart renderer, a lazily loaded panel) can
 * fail against a tab that loaded the previous index.html. Recovery must reload
 * the document once, preserve path/query/hash, and never loop when the chunk
 * is genuinely broken.
 *
 * `schedule` is injected synchronously in most tests so the deferred recovery
 * can be asserted without timers. The guard lives in sessionStorage, so
 * re-importing the module after `vi.resetModules()` simulates a new document.
 */
const CHUNK_ERROR = () =>
  new TypeError(
    'Failed to fetch dynamically imported module: https://control.farna.dev/assets/Charts-OLD123.js',
  )
const LOCATION = { pathname: '/pipelines', search: '?tab=runs&page=2', hash: '#row-5' }
const LOCATION_TARGET = '/pipelines?tab=runs&page=2#row-5'

type RecoveryModule = typeof import('../lib/chunkRecovery')

async function loadRecovery(): Promise<RecoveryModule> {
  vi.resetModules()
  return await import('../lib/chunkRecovery')
}

function dispatchPreloadError(target: Window, error: unknown): Event {
  // Match Vite's real handlePreloadError: a plain cancelable Event carrying
  // `.payload` (VitePreloadErrorEvent), not a CustomEvent with `.detail`.
  const event = new Event('vite:preloadError', { cancelable: true })
  Object.defineProperty(event, 'payload', { value: error })
  target.dispatchEvent(event)
  return event
}

function dispatchUnhandledRejection(target: Window, reason: unknown): Event {
  const event = new Event('unhandledrejection', { cancelable: true })
  Object.defineProperty(event, 'reason', { value: reason })
  target.dispatchEvent(event)
  return event
}

function dispatchErrorEvent(target: Window, init: { error?: unknown; message?: string }): Event {
  const event = new Event('error', { cancelable: true })
  if ('error' in init) Object.defineProperty(event, 'error', { value: init.error })
  Object.defineProperty(event, 'message', { value: init.message ?? '' })
  target.dispatchEvent(event)
  return event
}

const originalLocation = window.location

function useLocation(location: {
  pathname: string
  search: string
  hash: string
  assign?: (target: string) => void
}): void {
  Object.defineProperty(window, 'location', { configurable: true, value: location })
}

beforeEach(() => {
  sessionStorage.clear()
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
  Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
  sessionStorage.clear()
})

describe('window-level chunk recovery (FAR-3337)', () => {
  it('reloads once on a Vite preload error and preserves path, query and hash', async () => {
    const { installChunkLoadRecovery } = await loadRecovery()
    useLocation(LOCATION)
    const assign = vi.fn<(target: string) => void>()
    const dispose = installChunkLoadRecovery({
      assign,
      now: () => 1_000,
      schedule: (run) => run(),
    })

    try {
      const event = dispatchPreloadError(window, CHUNK_ERROR())

      expect(assign).toHaveBeenCalledTimes(1)
      expect(assign).toHaveBeenCalledWith(LOCATION_TARGET)
      // Vite rethrows only an uncancelled preload error; cancelling it would
      // suppress vue-router's onError before it can retry the destination.
      expect(event.defaultPrevented).toBe(false)
      expect(sessionStorage.getItem('farna-control.chunk-reload-once')).toBe('1000')
    } finally {
      dispose()
    }
  })

  it('reloads once on an unhandled rejection and an error event too', async () => {
    const recovery = await loadRecovery()
    useLocation(LOCATION)
    const assignRejection = vi.fn<(target: string) => void>()
    const disposeRejection = recovery.installChunkLoadRecovery({
      assign: assignRejection,
      now: () => 2_000,
      schedule: (run) => run(),
    })
    try {
      dispatchUnhandledRejection(window, CHUNK_ERROR())
      expect(assignRejection).toHaveBeenCalledTimes(1)
      expect(assignRejection).toHaveBeenCalledWith(LOCATION_TARGET)
    } finally {
      disposeRejection()
    }

    sessionStorage.clear()
    const assignError = vi.fn<(target: string) => void>()
    const disposeError = recovery.installChunkLoadRecovery({
      assign: assignError,
      now: () => 2_000,
      schedule: (run) => run(),
    })
    try {
      // An ErrorEvent whose `.error` is absent falls back to `.message`.
      dispatchErrorEvent(window, { message: 'Importing a module script failed.' })
      expect(assignError).toHaveBeenCalledTimes(1)
      expect(assignError).toHaveBeenCalledWith(LOCATION_TARGET)
    } finally {
      disposeError()
    }
  })

  it('does not reload a second time once the one-shot marker is spent, and surfaces the error', async () => {
    const { installChunkLoadRecovery } = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    const onReloadSpent = vi.fn()
    const dispose = installChunkLoadRecovery({
      assign,
      now: () => 3_000,
      schedule: (run) => run(),
      onReloadSpent,
    })

    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(assign).toHaveBeenCalledTimes(1)

      dispatchPreloadError(window, CHUNK_ERROR())
      expect(assign).toHaveBeenCalledTimes(1)
      expect(onReloadSpent).toHaveBeenCalledTimes(1)
    } finally {
      dispose()
    }
  })

  it('does not reload again on the next document load while the marker is fresh', async () => {
    const first = await loadRecovery()
    const firstAssign = vi.fn<(target: string) => void>()
    const disposeFirst = first.installChunkLoadRecovery({
      assign: firstAssign,
      now: () => 5_000,
      schedule: (run) => run(),
    })
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(firstAssign).toHaveBeenCalledTimes(1)
    } finally {
      disposeFirst()
    }

    // A new document: fresh module state, same sessionStorage.
    const second = await loadRecovery()
    const secondAssign = vi.fn<(target: string) => void>()
    const secondSpent = vi.fn()
    const disposeSecond = second.installChunkLoadRecovery({
      assign: secondAssign,
      now: () => 6_000,
      schedule: (run) => run(),
      onReloadSpent: secondSpent,
    })
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(secondAssign).not.toHaveBeenCalled()
      expect(secondSpent).toHaveBeenCalledTimes(1)
    } finally {
      disposeSecond()
    }
  })

  it('allows one new reload after the guard TTL expires', async () => {
    const recovery = await loadRecovery()
    let clock = 10_000
    const assign = vi.fn<(target: string) => void>()
    const dispose = recovery.installChunkLoadRecovery({
      assign,
      now: () => clock,
      schedule: (run) => run(),
    })
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      clock += recovery.CHUNK_RELOAD_TTL_MS + 1
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(assign).toHaveBeenCalledTimes(2)
    } finally {
      dispose()
    }
  })

  it('ignores non-chunk failures', async () => {
    const { installChunkLoadRecovery } = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    const onReloadSpent = vi.fn()
    const dispose = installChunkLoadRecovery({
      assign,
      now: () => 7_000,
      schedule: (run) => run(),
      onReloadSpent,
    })
    try {
      const event = dispatchPreloadError(window, new TypeError('Failed to fetch'))
      dispatchUnhandledRejection(window, new Error('network down'))
      expect(assign).not.toHaveBeenCalled()
      expect(onReloadSpent).not.toHaveBeenCalled()
      expect(event.defaultPrevented).toBe(false)
    } finally {
      dispose()
    }
  })

  it('coalesces a burst of chunk events into one scheduled recovery', async () => {
    const { installChunkLoadRecovery } = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    const scheduled: Array<() => void> = []
    const dispose = installChunkLoadRecovery({
      assign,
      now: () => 8_000,
      schedule: (run) => {
        scheduled.push(run)
      },
    })
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      dispatchUnhandledRejection(window, CHUNK_ERROR())
      expect(scheduled).toHaveLength(1)

      scheduled[0]?.()
      expect(assign).toHaveBeenCalledTimes(1)
    } finally {
      dispose()
    }
  })

  it('ignores a Vite preload event while the router is already handling without cancelling it', async () => {
    const recovery = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    const onReloadSpent = vi.fn()
    recovery.noteRouterChunkHandling(9_000)
    const dispose = recovery.installChunkLoadRecovery({
      assign,
      now: () => 9_100,
      schedule: (run) => run(),
      onReloadSpent,
    })
    try {
      const event = dispatchPreloadError(window, CHUNK_ERROR())
      expect(event.defaultPrevented).toBe(false)
      expect(assign).not.toHaveBeenCalled()
      expect(onReloadSpent).not.toHaveBeenCalled()
    } finally {
      dispose()
    }
  })

  it('defers when the router claims the rethrown error before the deferred recovery runs', async () => {
    const recovery = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    const onReloadSpent = vi.fn()
    const scheduled: Array<() => void> = []
    const dispose = recovery.installChunkLoadRecovery({
      assign,
      now: () => 9_500,
      schedule: (run) => {
        scheduled.push(run)
      },
      onReloadSpent,
    })
    try {
      // Real ordering: Vite dispatches the event first, does not cancel it,
      // then the rethrown rejection reaches router.onError before the deferred
      // recovery macrotask runs.
      const event = dispatchPreloadError(window, CHUNK_ERROR())
      expect(event.defaultPrevented).toBe(false)
      expect(scheduled).toHaveLength(1)

      recovery.noteRouterChunkHandling(9_500)
      scheduled[0]?.()

      expect(assign).not.toHaveBeenCalled()
      expect(onReloadSpent).not.toHaveBeenCalled()
    } finally {
      dispose()
    }
  })

  it('still reloads when the guard storage is unavailable', async () => {
    const { installChunkLoadRecovery } = await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const assign = vi.fn<(target: string) => void>()
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage disabled')
    })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('storage disabled')
    })
    const dispose = installChunkLoadRecovery({
      assign,
      now: () => 11_000,
      schedule: (run) => run(),
    })
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(assign).toHaveBeenCalledTimes(1)
      expect(warn).toHaveBeenCalledWith('[chunk-recovery] reload guard unavailable', expect.any(Error))
    } finally {
      dispose()
    }
  })

  it('uses window.location.assign and a deferred timer by default', async () => {
    vi.useFakeTimers()
    const { installChunkLoadRecovery } = await loadRecovery()
    const assign = vi.fn<(target: string) => void>()
    useLocation({ ...LOCATION, assign })
    const dispose = installChunkLoadRecovery()
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      expect(assign).not.toHaveBeenCalled()
      await vi.runAllTimersAsync()
      expect(assign).toHaveBeenCalledTimes(1)
      expect(assign).toHaveBeenCalledWith(LOCATION_TARGET)
    } finally {
      dispose()
    }
  })

  it('surfaces the default error state when the reload was already spent', async () => {
    vi.useFakeTimers()
    const { installChunkLoadRecovery } = await loadRecovery()
    const alert = vi.spyOn(window, 'alert').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const assign = vi.fn<(target: string) => void>()
    useLocation({ ...LOCATION, assign })
    const dispose = installChunkLoadRecovery()
    try {
      dispatchPreloadError(window, CHUNK_ERROR())
      await vi.runAllTimersAsync()
      dispatchPreloadError(window, CHUNK_ERROR())
      await vi.runAllTimersAsync()
      expect(assign).toHaveBeenCalledTimes(1)
      expect(alert).toHaveBeenCalledTimes(1)
      expect(String(alert.mock.calls[0]?.[0])).toContain('could not load')
    } finally {
      dispose()
    }
  })

  it('tolerates a blocked alert when surfacing the spent error state', async () => {
    const { reportChunkReloadSpent } = await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(console, 'error').mockImplementation(() => {})
    vi.spyOn(window, 'alert').mockImplementation(() => {
      throw new Error('alert blocked')
    })
    reportChunkReloadSpent()
    expect(warn).toHaveBeenCalledWith(
      '[chunk-recovery] could not show the chunk-recovery message',
      expect.any(Error),
    )
  })

  it('ignores a guard timestamp that is not numeric or lies in the future', async () => {
    const { consumeChunkReloadGuard } = await loadRecovery()
    sessionStorage.setItem('farna-control.chunk-reload-once', 'not-a-number')
    expect(consumeChunkReloadGuard(12_000)).toBe(true)
    sessionStorage.setItem('farna-control.chunk-reload-once', '13000')
    expect(consumeChunkReloadGuard(12_000)).toBe(true)
  })

  it('formats a location with path, query and fragment', async () => {
    const { currentChunkRecoveryLocation } = await loadRecovery()
    expect(currentChunkRecoveryLocation(LOCATION)).toBe(LOCATION_TARGET)
  })
})

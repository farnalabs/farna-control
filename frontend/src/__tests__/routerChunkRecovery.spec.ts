import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// The unit suite's setup.ts replaces `vue-router` with a bare stub
// (`createRouter` returns an object whose push/resolve do nothing), so the
// wiring block below would assert against the stub instead of the real router.
// Restore the real implementation for this file, exactly as
// `routerGuards.spec.ts` does.
vi.mock('vue-router', async () => await vi.importActual<typeof import('vue-router')>('vue-router'))

/**
 * FAR-2594: the route-chunk recovery contract.
 *
 * A tab left open across a deploy keeps the previous index.html in memory, so
 * any route it had not visited yet requests a chunk filename the deploy has
 * deleted. The click must not become a permanent silent no-op. The production
 * handlers are exported from `router/index.ts` because `router.onError` keeps
 * its listeners private — a navigation-based test would have to mount the
 * whole app graph (real components, plan store, API mocks) just to reach the
 * handler, and could not make a lazy chunk fail deterministically. The last
 * describe block covers the other half of that trade: that the real router
 * still registers both halves of the recovery.
 *
 * The retry budget is module state, so every test re-imports the module after
 * `vi.resetModules()` to start from a clean budget. The storm guard lives in
 * `sessionStorage`, which deliberately survives the module reset — that is how
 * the tests simulate a second document load.
 */
const CHUNK_ERROR = new TypeError(
  'Failed to fetch dynamically imported module: https://control.farna.dev/assets/AdminSpendLimitsView-DT2hhTK.js',
)
const DESTINATION = '/admin/costs/limits'
const OTHER_DESTINATION = '/admin/costs/controls'
const DASHBOARD = '/'
const RECOVERY_GUARD_KEY = 'modulo.chunk-recovery:/admin/costs/limits'
const DASHBOARD_RECOVERY_GUARD_KEY = 'modulo.chunk-recovery:/'

async function loadRecovery() {
  vi.resetModules()
  const mod = await import('../router')
  const router = mod.default
  const replace = vi.spyOn(router, 'replace').mockResolvedValue(undefined)
  // `vi.spyOn` can hand back the spy installed by an earlier test in this file
  // (the module namespace is cached per worker), so clear its history rather
  // than assume a fresh mock.
  replace.mockClear()
  // jsdom's `window.location` is non-configurable, so `Location.assign` cannot
  // be spied. The handler takes its document-navigation boundary as an
  // injectable argument (default `window.location.assign`) instead.
  const assign = vi.fn<(target: string) => void>()
  const alert = vi.spyOn(window, 'alert').mockImplementation(() => {})
  return { ...mod, router, replace, assign, alert }
}

beforeEach(() => {
  sessionStorage.clear()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('route-chunk recovery (FAR-2594)', () => {
  it('retries the attempted destination, never the route the user is already on', async () => {
    const { noteNavigationStarted, handleRouteChunkError, router, replace, assign } = await loadRecovery()

    // Precondition for the assertion below: a failed navigation never commits,
    // so `currentRoute` is still somewhere else (the page the user is on).
    expect(router.currentRoute.value.fullPath).not.toBe(DESTINATION)

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign)

    expect(replace).toHaveBeenCalledTimes(1)
    expect(replace).toHaveBeenCalledWith(DESTINATION)
    // The old implementation retried `router.currentRoute`, which cannot
    // re-attempt the chunk that actually failed.
    expect(replace.mock.calls[0]?.[0]).not.toBe(router.currentRoute.value.fullPath)
    expect(assign).not.toHaveBeenCalled()
  })

  it('retries only the in-flight destination when a superseded navigation fails late', async () => {
    const { noteNavigationStarted, handleRouteChunkError, replace, assign } = await loadRecovery()

    // The user clicked Spend Limits, then clicked Cost Controls before the
    // first chunk settled. A late error from the FIRST navigation must not
    // yank them back to it.
    noteNavigationStarted({ fullPath: DESTINATION })
    noteNavigationStarted({ fullPath: OTHER_DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign)

    expect(replace).toHaveBeenCalledTimes(1)
    expect(replace).toHaveBeenCalledWith(OTHER_DESTINATION)
    expect(replace).not.toHaveBeenCalledWith(DESTINATION)
  })

  it('keeps the retry budget across a FAILED navigation, so the hard load stays reachable', async () => {
    const { noteNavigationStarted, noteNavigationSettled, handleRouteChunkError, replace, assign } = await loadRecovery()

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    // `afterEach(to, from, failure)` — the retried navigation failed too.
    noteNavigationSettled(new Error('navigation aborted'))
    handleRouteChunkError(CHUNK_ERROR, assign) // budget exhausted: full document load

    expect(replace).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(DESTINATION)
  })

  it('refills the retry budget once a navigation actually lands', async () => {
    const { noteNavigationStarted, noteNavigationSettled, handleRouteChunkError, replace, assign } = await loadRecovery()

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    noteNavigationSettled(undefined) // `afterEach` with no failure: it landed
    handleRouteChunkError(CHUNK_ERROR, assign) // budget was refilled: in-app retry again

    expect(replace).toHaveBeenCalledTimes(2)
    expect(assign).not.toHaveBeenCalled()
  })

  it('falls back to a full document navigation to the destination, not a reload of the current page', async () => {
    const { noteNavigationStarted, handleRouteChunkError, router, assign } = await loadRecovery()

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted

    // Exactly one document navigation, and it goes to the destination the user
    // asked for. `reload()` would have re-opened the page they are stuck on.
    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(DESTINATION)
    expect(assign.mock.calls[0]?.[0]).not.toBe(router.currentRoute.value.fullPath)
  })

  it('does not reload forever when the destination chunk is still missing after the reload', async () => {
    // First document: retry, then one full load of the destination.
    const firstDocument = await loadRecovery()
    firstDocument.noteNavigationStarted({ fullPath: DESTINATION })
    firstDocument.handleRouteChunkError(CHUNK_ERROR, firstDocument.assign)
    firstDocument.handleRouteChunkError(CHUNK_ERROR, firstDocument.assign)

    expect(firstDocument.assign).toHaveBeenCalledTimes(1)
    expect(firstDocument.assign).toHaveBeenCalledWith(DESTINATION)
    // The guard survives the document load, keyed by the destination.
    expect(
      sessionStorage.getItem(RECOVERY_GUARD_KEY),
      'the reload guard must survive the document load',
    ).toBe('1')

    // Second document: a fresh bundle is still missing the same chunk. Without
    // the guard this assigns the destination again, forever.
    const secondDocument = await loadRecovery()
    secondDocument.noteNavigationStarted({ fullPath: DESTINATION })
    secondDocument.handleRouteChunkError(CHUNK_ERROR, secondDocument.assign)
    secondDocument.handleRouteChunkError(CHUNK_ERROR, secondDocument.assign)

    // It does NOT reload the broken destination a second time; it recovers to
    // the dashboard and tells the user, visibly.
    expect(secondDocument.assign).toHaveBeenCalledTimes(1)
    expect(secondDocument.assign, 'the second document must not reload the broken destination').toHaveBeenCalledWith(DASHBOARD)
    expect(secondDocument.assign).not.toHaveBeenCalledWith(DESTINATION)
    expect(secondDocument.alert).toHaveBeenCalledTimes(1)
    expect(String(secondDocument.alert.mock.calls[0]?.[0])).toContain('dashboard')
  })

  it('stops instead of reloading when the dashboard itself is the failing destination', async () => {
    // First document: the app is at the dashboard and its own chunk is missing.
    const firstDocument = await loadRecovery()
    firstDocument.noteNavigationStarted({ fullPath: DASHBOARD })
    firstDocument.handleRouteChunkError(CHUNK_ERROR, firstDocument.assign) // budget 1: in-app retry
    firstDocument.handleRouteChunkError(CHUNK_ERROR, firstDocument.assign) // exhausted: one full load

    expect(firstDocument.assign).toHaveBeenCalledTimes(1)
    expect(firstDocument.assign).toHaveBeenCalledWith(DASHBOARD)

    // Second document: a fresh bundle is still missing the dashboard chunk. The
    // old code assigned the dashboard again here — and on every document after
    // it, for ever, with a blocking alert each cycle.
    const secondDocument = await loadRecovery()
    secondDocument.noteNavigationStarted({ fullPath: DASHBOARD })
    secondDocument.handleRouteChunkError(CHUNK_ERROR, secondDocument.assign) // budget 1: in-app retry
    secondDocument.handleRouteChunkError(CHUNK_ERROR, secondDocument.assign) // guard spent: TERMINAL

    expect(
      secondDocument.assign,
      'the dashboard must not be reloaded a second time',
    ).not.toHaveBeenCalled()
    // It still tells the user, once, that it could not recover.
    expect(secondDocument.alert).toHaveBeenCalledTimes(1)
  })

  it('stops when the dashboard fallback guard is already spent', async () => {
    const { noteNavigationStarted, handleRouteChunkError, assign, alert } = await loadRecovery()
    // A previous document already spent both the destination guard and the
    // dashboard fallback guard, so neither destination is safe to reload.
    sessionStorage.setItem(RECOVERY_GUARD_KEY, '1')
    sessionStorage.setItem(DASHBOARD_RECOVERY_GUARD_KEY, '1')

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    handleRouteChunkError(CHUNK_ERROR, assign) // both guards spent: TERMINAL

    expect(assign, 'a spent dashboard fallback must not be reloaded again').not.toHaveBeenCalled()
    expect(alert).toHaveBeenCalledTimes(1)
  })

  it('clears the reload guard once a navigation lands, so a later deploy can recover', async () => {
    const { noteNavigationStarted, noteNavigationSettled, handleRouteChunkError, assign } = await loadRecovery()

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted: guard spent, reload
    expect(
      sessionStorage.getItem(RECOVERY_GUARD_KEY),
      'the guard is set while the destination is unreachable',
    ).toBe('1')

    noteNavigationSettled(undefined) // a navigation landed
    expect(sessionStorage.getItem(RECOVERY_GUARD_KEY)).toBeNull()

    // A later, unrelated deploy reaches exhaustion again and still reloads the
    // destination instead of inheriting the spent guard.
    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1 (reset by the landing)
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted again: reload again

    expect(assign).toHaveBeenCalledTimes(2)
    expect(assign).toHaveBeenLastCalledWith(DESTINATION)
  })

  it('preserves path, query and hash of the destination across the reload', async () => {
    const { noteNavigationStarted, handleRouteChunkError, replace, assign } = await loadRecovery()
    const destinationWithLocation = '/admin/costs/limits?window=7d&tab=spend#spend-cap'

    noteNavigationStarted({ fullPath: destinationWithLocation })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted: full document load

    expect(replace).toHaveBeenCalledWith(destinationWithLocation)
    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(destinationWithLocation)
  })

  it('claims the chunk error so the window-level recovery defers to the router', async () => {
    const { noteNavigationStarted, handleRouteChunkError, assign } = await loadRecovery()
    const recovery = await import('../lib/chunkRecovery')

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign)

    expect(recovery.routerChunkHandlingRecently()).toBe(true)
  })

  it('defers window recovery to the router after a real Vite preloadError event', async () => {
    const { noteNavigationStarted, handleRouteChunkError, replace, assign } = await loadRecovery()
    const recovery = await import('../lib/chunkRecovery')
    const scheduled: Array<() => void> = []
    const windowAssign = vi.fn<(target: string) => void>()
    const dispose = recovery.installChunkLoadRecovery({
      assign: windowAssign,
      schedule: (run) => {
        scheduled.push(run)
      },
    })
    try {
      noteNavigationStarted({ fullPath: DESTINATION })

      // Vite's real event contract: a plain cancelable Event with `.payload`.
      const event = new Event('vite:preloadError', { cancelable: true })
      Object.defineProperty(event, 'payload', { value: CHUNK_ERROR })
      window.dispatchEvent(event)
      expect(event.defaultPrevented).toBe(false)
      expect(scheduled).toHaveLength(1)

      // Vite rethrows the uncancelled error and vue-router.onError reaches the
      // handler, which claims the error before the deferred recovery runs.
      handleRouteChunkError(CHUNK_ERROR, assign)
      scheduled[0]?.()

      expect(replace).toHaveBeenCalledWith(DESTINATION)
      expect(assign).not.toHaveBeenCalled()
      expect(windowAssign).not.toHaveBeenCalled()
    } finally {
      dispose()
    }
  })

  it('ignores an error that is not a route-chunk load failure', async () => {
    const { noteNavigationStarted, handleRouteChunkError, replace, assign } = await loadRecovery()

    noteNavigationStarted({ fullPath: DESTINATION })
    // A plain fetch failure is not a stale chunk map; recovering from it by
    // reloading the document would discard the user's work for nothing.
    handleRouteChunkError(new TypeError('Failed to fetch'), assign)

    expect(replace).not.toHaveBeenCalled()
    expect(assign).not.toHaveBeenCalled()
  })

  it('ignores a chunk error before any navigation has started', async () => {
    const { handleRouteChunkError, replace, assign } = await loadRecovery()

    // Meanwhile the module is still initialising, or the error came from
    // outside a navigation: there is no destination to retry.
    handleRouteChunkError(CHUNK_ERROR, assign)

    expect(replace).not.toHaveBeenCalled()
    expect(assign).not.toHaveBeenCalled()
  })

  it('still reloads the destination when the recovery guard cannot be READ', async () => {
    const { noteNavigationStarted, handleRouteChunkError, assign } = await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    // A sandboxed frame / disabled storage throws on read. The guard is a
    // best-effort storm bound, so recovery must fail open with a log.
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('storage disabled')
    })

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted: guard read throws, still reload

    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(DESTINATION)
    expect(warn).toHaveBeenCalledWith('[router] chunk-recovery guard unavailable', expect.any(Error))
  })

  it('still reloads the destination when the recovery guard cannot be RECORDED', async () => {
    const { noteNavigationStarted, handleRouteChunkError, assign } = await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('quota exceeded')
    })

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    handleRouteChunkError(CHUNK_ERROR, assign) // exhausted: guard write throws, still reload

    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(DESTINATION)
    expect(warn).toHaveBeenCalledWith(
      '[router] could not record the chunk-recovery guard',
      expect.any(Error),
    )
  })

  it('still refills the retry budget when the guards cannot be CLEARED', async () => {
    const { noteNavigationStarted, noteNavigationSettled, handleRouteChunkError, replace, assign } =
      await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    sessionStorage.setItem('modulo.chunk-recovery:/somewhere', '1')
    vi.spyOn(Storage.prototype, 'key').mockImplementation(() => {
      throw new Error('storage unavailable')
    })

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    noteNavigationSettled(undefined) // landed: clearing throws, budget still refills
    handleRouteChunkError(CHUNK_ERROR, assign) // refilled: in-app retry again

    expect(replace).toHaveBeenCalledTimes(2)
    expect(warn).toHaveBeenCalledWith(
      '[router] could not clear the chunk-recovery guard',
      expect.any(Error),
    )
  })

  it('still falls back to the dashboard when the fallback message cannot be shown', async () => {
    const { noteNavigationStarted, handleRouteChunkError, assign } = await loadRecovery()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    sessionStorage.setItem(RECOVERY_GUARD_KEY, '1')
    vi.spyOn(window, 'alert').mockImplementation(() => {
      throw new Error('alert blocked')
    })

    noteNavigationStarted({ fullPath: DESTINATION })
    handleRouteChunkError(CHUNK_ERROR, assign) // budget 1: in-app retry
    handleRouteChunkError(CHUNK_ERROR, assign) // guard spent: dashboard, alert throws

    expect(assign).toHaveBeenCalledTimes(1)
    expect(assign).toHaveBeenCalledWith(DASHBOARD)
    expect(warn).toHaveBeenCalledWith(
      '[router] could not show the chunk-recovery message',
      expect.any(Error),
    )
  })

  it('navigates the document through window.location.assign by default', async () => {
    const { noteNavigationStarted, handleRouteChunkError } = await loadRecovery()
    const targets: string[] = []
    const originalLocation = window.location
    // Production omits the injectable boundary. jsdom cannot spy on the real
    // `Location.assign`, so replace the whole (configurable) location object.
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { assign: (target: string) => targets.push(target) },
    })

    try {
      noteNavigationStarted({ fullPath: DESTINATION })
      handleRouteChunkError(CHUNK_ERROR) // budget 1: in-app retry
      handleRouteChunkError(CHUNK_ERROR) // exhausted: full document navigation
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }

    expect(targets).toEqual([DESTINATION])
  })
})

describe('route-chunk recovery wiring (FAR-2594)', () => {
  it('the real router records the attempt and routes a chunk error into the recovery', async () => {
    vi.resetModules()
    const auth = await import('../lib/api/auth')
    const { default: router } = await import('../router')
    vi.spyOn(console, 'error').mockImplementation(() => {})

    // The guard needs an authenticated session; this route carries no manifest
    // gate, so no plan/tier response is needed.
    const b64url = (obj: Record<string, unknown>) =>
      btoa(JSON.stringify(obj)).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '')
    auth.setAccessToken(
      `${b64url({ alg: 'none', typ: 'JWT' })}.${b64url({ org_role: 'admin' })}.test-signature`,
    )

    const replace = vi.spyOn(router, 'replace').mockResolvedValue(undefined)
    replace.mockClear()

    const path = '/__far-2594-chunk-wiring'
    router.addRoute({
      path,
      name: 'far-2594-chunk-wiring',
      component: () =>
        Promise.reject(
          new TypeError(
            'Failed to fetch dynamically imported module: https://example.test/assets/Missing.js',
          ),
        ),
    })

    await router.push(path).catch(() => {})

    // Both registration lines are load-bearing here: without
    // `noteNavigationStarted(to)` in `beforeEach` there is no destination to
    // retry, and without the `router.onError(...)` hook the handler never runs.
    // Either one missing leaves `replace` untouched.
    await vi.waitFor(() => expect(replace).toHaveBeenCalledWith(path))

    auth.clearAccessToken()
  })
})

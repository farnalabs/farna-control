import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { refreshSession } from '../lib/api/auth'

// auth-04: the refresh path serialises attempts across tabs with the Web Locks
// API (`navigator.locks.request('modulo-auth-refresh', { mode: 'exclusive' })`)
// and gives up on the lock wait after a bounded timeout. jsdom does not
// implement Web Locks, so this suite installs a fake lock manager that models
// the two contract points the production code relies on:
//   - the lock is held for the duration of the callback and released when the
//     callback settles (so the next queued tab can acquire it), and
//   - an aborted wait rejects without ever invoking the callback.

const REFRESH_LOCK_NAME = 'modulo-auth-refresh'
// Mirrors REFRESH_TIMEOUT_MS in frontend/src/lib/api/auth.ts.
const REFRESH_TIMEOUT_MS = 20_000

interface LockRequestCall {
  name: string
  mode?: string
  signal?: AbortSignal
}

class FakeLockManager {
  calls: LockRequestCall[] = []
  held = false
  acquireCount = 0
  releaseCount = 0
  // Models another tab holding the lock: the request waits on the signal and
  // never invokes the callback (until the bounded wait aborts it).
  blockAcquisition = false
  // True while the callback is running, so a test can prove the refresh POST
  // happens under the lock rather than before it.
  callbackRunning = false

  request<T>(
    name: string,
    options: { mode?: string; signal?: AbortSignal } | undefined,
    callback: () => Promise<T> | T,
  ): Promise<T> {
    this.calls.push({ name, mode: options?.mode, signal: options?.signal })
    return new Promise<T>((resolve, reject) => {
      const signal = options?.signal
      // An aborted wait models another tab holding the lock for longer than
      // the bounded lock wait: reject and never invoke the callback.
      signal?.addEventListener('abort', () => {
        reject(new DOMException('The lock request was aborted', 'AbortError'))
      })
      if (signal?.aborted) {
        reject(new DOMException('The lock request was aborted', 'AbortError'))
        return
      }
      if (this.blockAcquisition) return

      this.acquireCount += 1
      this.held = true
      this.callbackRunning = true
      Promise.resolve()
        .then(() => callback())
        .then(resolve, reject)
        .finally(() => {
          this.callbackRunning = false
          this.held = false
          this.releaseCount += 1
        })
    })
  }
}

function installLocks(): FakeLockManager {
  const fake = new FakeLockManager()
  Object.defineProperty(navigator, 'locks', {
    configurable: true,
    value: fake as unknown as LockManager,
  })
  return fake
}

function removeLocks(): void {
  delete (navigator as { locks?: LockManager }).locks
}

function stubSuccessfulFetch(): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ access_token: 'new-access' }),
  }))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

beforeEach(() => {
  localStorage.clear()
  Object.defineProperty(document, 'cookie', {
    configurable: true,
    get: () => 'XSRF-TOKEN=csrf-value; modulo_refresh=ref-cookie',
  })
})

afterEach(() => {
  removeLocks()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('refreshSession under Web Locks', () => {
  it('acquires the exclusive modulo-auth-refresh lock and releases it when the refresh settles', async () => {
    const locks = installLocks()
    const fetchMock = stubSuccessfulFetch()

    await expect(refreshSession()).resolves.toBe('refreshed')

    expect(locks.calls).toHaveLength(1)
    expect(locks.calls[0]!.name).toBe(REFRESH_LOCK_NAME)
    expect(locks.calls[0]!.mode).toBe('exclusive')
    // The callback (the refresh request) ran while the lock was held.
    expect(fetchMock).toHaveBeenCalledTimes(1)
    // The lock is released once the callback settles, so a sibling tab can
    // take it next.
    expect(locks.held).toBe(false)
    expect(locks.releaseCount).toBe(1)
  })

  it('re-acquires the lock on a later refresh after releasing it', async () => {
    const locks = installLocks()
    stubSuccessfulFetch()

    await expect(refreshSession()).resolves.toBe('refreshed')
    await expect(refreshSession()).resolves.toBe('refreshed')

    expect(locks.acquireCount).toBe(2)
    expect(locks.releaseCount).toBe(2)
  })

  it('sends no request and returns unavailable when the bounded lock wait times out', async () => {
    vi.useFakeTimers()
    const locks = installLocks()
    // Another tab holds the lock for the whole bounded wait.
    locks.blockAcquisition = true
    const fetchMock = stubSuccessfulFetch()
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})

    const pending = refreshSession()
    // Let the fake `request` register its abort listener, then exhaust the
    // bounded lock wait (another tab is holding the lock).
    await vi.advanceTimersByTimeAsync(0)
    expect(locks.held).toBe(false)
    await vi.advanceTimersByTimeAsync(REFRESH_TIMEOUT_MS)

    await expect(pending).resolves.toBe('unavailable')

    // Giving up on the lock must not fire a refresh request at all.
    expect(fetchMock).not.toHaveBeenCalled()
    expect(locks.acquireCount).toBe(0)
    expect(warnSpy).toHaveBeenCalledWith('[auth] Timed out waiting for the token refresh lock')
  })
})

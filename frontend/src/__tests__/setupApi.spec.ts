import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  createFirstAdmin,
  fetchSetupStatus,
  getCachedSetupStatus,
  resetSetupStatusCache,
  SetupRequestError,
} from '../lib/api/setup'

function statusResponse(body: unknown, ok = true): Response {
  return { ok, status: ok ? 200 : 500, json: () => Promise.resolve(body) } as Response
}

function adminResponse(body: unknown, ok = true, statusCode = 201): Response {
  return { ok, status: statusCode, statusText: ok ? 'Created' : 'Conflict', json: () => Promise.resolve(body) } as Response
}

describe('setup API client', () => {
  afterEach(() => {
    resetSetupStatusCache()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('fetches the status once and caches it', async () => {
    const fetchMock = vi.fn().mockResolvedValue(statusResponse({ requires_setup: true, setup_allowed: true }))
    vi.stubGlobal('fetch', fetchMock)

    const first = await fetchSetupStatus()
    const second = await fetchSetupStatus()

    expect(first).toEqual({ requires_setup: true, setup_allowed: true })
    expect(second).toEqual(first)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(getCachedSetupStatus()).toEqual(first)
  })

  it('falls back to "no setup required" when the status read fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('network down')))
    await expect(fetchSetupStatus()).resolves.toEqual({ requires_setup: false, setup_allowed: false })
    expect(getCachedSetupStatus()).toBeNull()
  })

  it('shares one in-flight status request between concurrent callers', async () => {
    let resolveFetch: (response: Response) => void = () => {}
    const fetchMock = vi.fn().mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolveFetch = resolve
        }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const first = fetchSetupStatus()
    const second = fetchSetupStatus()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    resolveFetch(statusResponse({ requires_setup: true, setup_allowed: true }))
    const [firstResult, secondResult] = await Promise.all([first, second])

    expect(firstResult).toBe(secondResult)
    expect(firstResult).toEqual({ requires_setup: true, setup_allowed: true })
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('treats a non-ok status response as "no setup required"', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(statusResponse({ detail: 'unavailable' }, false)))
    await expect(fetchSetupStatus()).resolves.toEqual({ requires_setup: false, setup_allowed: false })
    expect(getCachedSetupStatus()).toBeNull()
  })

  it('returns 201 body and clears the cached setup status', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(adminResponse({ account_id: 'a', email: 'a@example.com', organisation_id: 'o' })),
    )
    await expect(
      createFirstAdmin({ email: 'a@example.com', password: 'C0rr3ct-Horse-Battery', display_name: null }),
    ).resolves.toEqual({ account_id: 'a', email: 'a@example.com', organisation_id: 'o' })
    expect(getCachedSetupStatus()).toBeNull()
  })

  it('throws a typed error carrying the HTTP status on 409', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(adminResponse({ detail: 'An account already exists' }, false, 409)))
    await expect(
      createFirstAdmin({ email: 'a@example.com', password: 'C0rr3ct-Horse-Battery', display_name: null }),
    ).rejects.toMatchObject({ name: 'SetupRequestError', status: 409, message: 'An account already exists' })
    expect(new SetupRequestError('x', 409)).toBeInstanceOf(Error)
  })

  it('keeps the status text when the error body is not JSON and logs a warning', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 502,
        statusText: 'Bad Gateway',
        json: () => Promise.reject(new Error('not json')),
      } as Response),
    )

    await expect(
      createFirstAdmin({ email: 'a@example.com', password: 'C0rr3ct-Horse-Battery', display_name: null }),
    ).rejects.toMatchObject({ name: 'SetupRequestError', status: 502, message: 'Bad Gateway' })
    expect(warn).toHaveBeenCalledWith('[setup] could not parse the error body', expect.any(Error))
  })

  it('falls back to a status-code message when the error body has no detail or status text', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: false, status: 500, statusText: '', json: () => Promise.resolve({}) } as Response),
    )

    await expect(
      createFirstAdmin({ email: 'a@example.com', password: 'C0rr3ct-Horse-Battery', display_name: null }),
    ).rejects.toMatchObject({ name: 'SetupRequestError', status: 500, message: 'Setup failed (HTTP 500)' })
  })
})

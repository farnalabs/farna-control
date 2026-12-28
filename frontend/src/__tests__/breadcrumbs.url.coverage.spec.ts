import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>()

describe('BreadcrumbCollector fetch wrapper url extraction (SonarCloud coverage)', () => {
  beforeEach(() => {
    fetchMock.mockReset()
    fetchMock.mockResolvedValue(new Response(JSON.stringify({}), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('extracts the url from string/URL/Request inputs', async () => {
    const { BreadcrumbCollector } = await import('../lib/error-tracking/breadcrumbs')
    const collector = new BreadcrumbCollector(50)
    collector.startAutoCapture()

    // string input -> url = input
    await globalThis.fetch('https://example.com/string')
    // URL input -> url = input.href
    await globalThis.fetch(new URL('https://example.com/url'))
    // Request-like input -> url = input.url
    await globalThis.fetch({ url: 'https://example.com/request' } as Request)

    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(fetchMock.mock.calls[0][0]).toBe('https://example.com/string')
    expect(fetchMock.mock.calls[1][0]).toBeInstanceOf(URL)
    expect((fetchMock.mock.calls[1][0] as URL).href).toBe('https://example.com/url')
    expect(fetchMock.mock.calls[2][0]).toMatchObject({ url: 'https://example.com/request' })
  })
})

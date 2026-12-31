import { beforeEach, describe, expect, it, vi } from 'vitest'

const getMock = vi.fn()

vi.mock('../lib/api/client', () => ({
  api: { GET: (...args: unknown[]) => getMock(...args) },
}))

import {
  MAX_MODEL_BACKEND_PAGES,
  MODEL_BACKEND_PAGE_SIZE,
  fetchAllModelBackends,
} from '../lib/api/modelBackends'

interface Query {
  page?: number
  page_size?: number
}

interface GetOptions {
  params?: { query?: Query }
}

function backend(id: number) {
  return {
    id: `mb-${id}`,
    organisation_id: 'org-1',
    name: `backend-${id}`,
    display_name: `Backend ${id}`,
    provider: 'openai',
    has_credentials: true,
  }
}

function pageItems(count: number, offset = 0) {
  return Array.from({ length: count }, (_, index) => backend(offset + index))
}

function requestedQuery(call: unknown[]): Query {
  const options = call[1] as GetOptions | undefined
  return options?.params?.query ?? {}
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('fetchAllModelBackends', () => {
  it('accumulates every page until one returns fewer than page_size items', async () => {
    const firstPage = pageItems(MODEL_BACKEND_PAGE_SIZE)
    const secondPage = pageItems(2, MODEL_BACKEND_PAGE_SIZE)
    getMock.mockImplementation(async (_url: string, options: GetOptions) => {
      const requested = options.params?.query?.page
      const items = requested === 1 ? firstPage : secondPage
      return { data: { items, total: 102 }, error: undefined }
    })

    const result = await fetchAllModelBackends()

    expect(result).toHaveLength(102)
    expect(result[0].id).toBe('mb-0')
    expect(result[101].id).toBe('mb-101')
    expect(getMock).toHaveBeenCalledTimes(2)
    expect(requestedQuery(getMock.mock.calls[0])).toEqual({ page: 1, page_size: 100 })
    expect(requestedQuery(getMock.mock.calls[1])).toEqual({ page: 2, page_size: 100 })
  })

  it('stops when the collected count reaches total even if the page is full', async () => {
    getMock.mockResolvedValue({ data: { items: pageItems(MODEL_BACKEND_PAGE_SIZE), total: 100 }, error: undefined })

    const result = await fetchAllModelBackends()

    expect(result).toHaveLength(100)
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('keeps walking full pages when the response carries no total', async () => {
    getMock.mockImplementation(async (_url: string, options: GetOptions) => {
      const requested = options.params?.query?.page
      const items = requested === 1 ? pageItems(MODEL_BACKEND_PAGE_SIZE) : pageItems(1, MODEL_BACKEND_PAGE_SIZE)
      return { data: { items }, error: undefined }
    })

    const result = await fetchAllModelBackends()

    expect(result).toHaveLength(101)
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('treats a response with no payload as an empty list', async () => {
    getMock.mockResolvedValue({ data: undefined, error: undefined })

    const result = await fetchAllModelBackends()

    expect(result).toHaveLength(0)
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('treats a response payload that omits items as an empty list', async () => {
    getMock.mockResolvedValue({ data: {}, error: undefined })

    const result = await fetchAllModelBackends()

    expect(result).toHaveLength(0)
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('propagates a read error and stops requesting further pages', async () => {
    const failure = { status: 500, detail: 'backends unavailable' }
    getMock.mockResolvedValue({ data: undefined, error: failure })

    await expect(fetchAllModelBackends()).rejects.toEqual(failure)
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('propagates a mid-walk page read error and stops walking', async () => {
    const failure = { status: 500, detail: 'page two unavailable' }
    getMock.mockImplementation(async (_url: string, options: GetOptions) => {
      const requested = options.params?.query?.page
      if (requested === 1) {
        return { data: { items: pageItems(MODEL_BACKEND_PAGE_SIZE), total: 150 }, error: undefined }
      }
      return { data: undefined, error: failure }
    })

    await expect(fetchAllModelBackends()).rejects.toEqual(failure)
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('forwards the abort signal to every page request', async () => {
    const controller = new AbortController()
    getMock.mockResolvedValue({ data: { items: pageItems(1) }, error: undefined })

    await fetchAllModelBackends({ signal: controller.signal })

    const options = getMock.mock.calls[0][1] as { signal?: AbortSignal }
    expect(options.signal).toBe(controller.signal)
  })

  it('rejects a response that is not ok when requireOkResponse is set', async () => {
    getMock.mockResolvedValue({
      data: { items: pageItems(1) },
      error: undefined,
      response: { ok: false, status: 401 },
    })

    await expect(fetchAllModelBackends({ requireOkResponse: true })).rejects.toThrow('non-OK response')
  })

  it('rejects a missing response envelope when requireOkResponse is set', async () => {
    getMock.mockResolvedValue({ data: { items: pageItems(1) }, error: undefined, response: undefined })

    await expect(fetchAllModelBackends({ requireOkResponse: true })).rejects.toThrow('non-OK response')
  })

  it('accepts an ok response when requireOkResponse is set', async () => {
    getMock.mockResolvedValue({
      data: { items: pageItems(1) },
      error: undefined,
      response: { ok: true, status: 200 },
    })

    await expect(fetchAllModelBackends({ requireOkResponse: true })).resolves.toHaveLength(1)
  })

  it('throws loudly when the page guard is exceeded', async () => {
    getMock.mockResolvedValue({
      data: { items: pageItems(MODEL_BACKEND_PAGE_SIZE), total: 1_000_000 },
      error: undefined,
    })

    await expect(fetchAllModelBackends()).rejects.toThrow(`more than ${MAX_MODEL_BACKEND_PAGES} pages`)
    expect(getMock).toHaveBeenCalledTimes(MAX_MODEL_BACKEND_PAGES)
  })
})

import type { components } from './client'
import { api } from './client'

export type ModelBackendListItem = components['schemas']['ModelBackendResponse']

/** Largest page the model-backends list endpoint accepts. */
export const MODEL_BACKEND_PAGE_SIZE = 100

/** Guard against an endpoint that never stops returning full pages. */
export const MAX_MODEL_BACKEND_PAGES = 50

export interface FetchAllModelBackendsOptions {
  /** Abort signal forwarded to every page request. */
  signal?: AbortSignal
  /**
   * Throw unless every page response reports `response.ok`. Callers that must
   * distinguish a settled success from an auth teardown (which resolves with
   * neither data nor response) opt in.
   */
  requireOkResponse?: boolean
}

/**
 * Fetch EVERY page of `GET /api/v1/model-backends`.
 *
 * The endpoint is offset-paginated (page/page_size, max page_size 100), and a
 * picker that reads only page 1 silently loses choices once an organisation has
 * more than 100 model backends. This walks page 1..N until a page returns fewer
 * than `page_size` items or the collected count reaches `total`.
 *
 * A failed page read throws (loud failure, never a silent partial list), and
 * exceeding `MAX_MODEL_BACKEND_PAGES` throws rather than looping forever.
 */
export async function fetchAllModelBackends(
  options: FetchAllModelBackendsOptions = {},
): Promise<ModelBackendListItem[]> {
  const collected: ModelBackendListItem[] = []
  for (let page = 1; page <= MAX_MODEL_BACKEND_PAGES; page += 1) {
    const { data, error, response } = await api.GET('/api/v1/model-backends', {
      params: { query: { page, page_size: MODEL_BACKEND_PAGE_SIZE } },
      signal: options.signal,
    })
    if (error) throw error
    if (options.requireOkResponse && !response?.ok) {
      throw new Error('Failed to list model backends: non-OK response')
    }
    const items = Array.isArray(data?.items) ? data.items : []
    collected.push(...items)
    const total = data?.total
    if (items.length < MODEL_BACKEND_PAGE_SIZE || (typeof total === 'number' && collected.length >= total)) {
      return collected
    }
  }
  throw new Error(`Failed to list model backends: more than ${MAX_MODEL_BACKEND_PAGES} pages`)
}

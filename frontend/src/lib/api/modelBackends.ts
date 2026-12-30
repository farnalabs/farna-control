import type { components } from './client'
import { api } from './client'

export type ModelBackendListItem = components['schemas']['ModelBackendResponse']

/** Largest page the model-backends list endpoint accepts. */
export const MODEL_BACKEND_PAGE_SIZE = 100

/** Guard against an endpoint that never stops returning full pages. */
export const MAX_MODEL_BACKEND_PAGES = 50

interface ModelBackendPageLike {
  items?: ModelBackendListItem[]
  total?: number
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
export async function fetchAllModelBackends(): Promise<ModelBackendListItem[]> {
  const collected: ModelBackendListItem[] = []
  for (let page = 1; page <= MAX_MODEL_BACKEND_PAGES; page += 1) {
    const { data, error } = await api.GET('/api/v1/model-backends', {
      params: { query: { page, page_size: MODEL_BACKEND_PAGE_SIZE } },
    })
    if (error) throw error
    const response = data as ModelBackendPageLike | null | undefined
    const items = Array.isArray(response?.items) ? response.items : []
    collected.push(...items)
    const total = response?.total
    if (items.length < MODEL_BACKEND_PAGE_SIZE || (typeof total === 'number' && collected.length >= total)) {
      return collected
    }
  }
  throw new Error(`Failed to list model backends: more than ${MAX_MODEL_BACKEND_PAGES} pages`)
}

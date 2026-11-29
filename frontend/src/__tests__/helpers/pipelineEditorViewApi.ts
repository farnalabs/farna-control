/**
 * Dependency-free module doubles for the PipelineEditorView specs that mock
 * `useDataFetch` and `useApi`.
 *
 * A spec's `vi.mock` factory is hoisted above its imports, so it may only reach
 * code that is safe to load before the view: this module imports `vitest` and
 * `vue` (for the refs the composable double hands back), never the view. The
 * router and mount host live in ./pipelineEditorViewHarness.
 */
import { vi } from 'vitest'
import { ref } from 'vue'

/** Shared spy bag for the mocked `useApi` composable. */
export const useApiFns = {
  get: vi.fn(),
  post: vi.fn(),
}

/** `vi.mock('../composables/useApi', async () => (await import('./helpers/pipelineEditorViewApi')).useApiMock())`. */
export function useApiMock() {
  return { useApi: () => useApiFns }
}

/** `vi.mock('../composables/useDataFetch', async () => (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock())`. */
export function useDataFetchMock() {
  const loadingRef = ref(false)
  return {
    useDataFetch: () => ({
      loading: loadingRef,
      error: ref(null),
      data: ref(undefined),
      fetched: ref(true),
      load: async () => {},
    }),
    __loadingRef: loadingRef,
  }
}

/** `vi.mock('../lib/api/client', async () => (await import('./helpers/pipelineEditorViewApi')).apiClientMock())`. */
export function apiClientMock() {
  const get = (url: string) => {
    if (url.includes('/pipelines/{pipeline_id}/graph')) {
      return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
    }
    if (url.includes('/api/v1/pipelines/{pipeline_id}')) {
      return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
    }
    if (url.includes('/parameter-schemas') && url.includes('/sets')) {
      return Promise.resolve({ data: [], error: undefined })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  }
  return {
    api: {
      GET: vi.fn(get),
      POST: vi.fn().mockResolvedValue({ data: {}, error: undefined }),
      PATCH: vi.fn().mockResolvedValue({ data: {}, error: undefined }),
      PUT: vi.fn().mockResolvedValue({ data: {}, error: undefined }),
      DELETE: vi.fn().mockResolvedValue({ data: {}, error: undefined }),
    },
    getAccessToken: vi.fn().mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`),
  }
}

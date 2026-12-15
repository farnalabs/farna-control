/**
 * Dependency-free module doubles for the PipelineEditorView specs that mock
 * `useDataFetch`, `useApi`, `useCurrentUser` and `api.client`.
 *
 * A spec's `vi.mock` factory is hoisted above its imports, so it may only reach
 * code that is safe to load before the view: this module imports `vitest` and
 * `vue` (for the refs/computeds the doubles hand back), never the view. The
 * router and mount host live in ./pipelineEditorViewHarness.
 */
import { vi } from 'vitest'
import { computed, ref } from 'vue'

/** Shared spy bag for the mocked `useApi` composable. */
export const useApiFns = {
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}

/** `vi.mock('../composables/useApi', async () => (await import('./helpers/pipelineEditorViewApi')).useApiMock())`. */
export function useApiMock() {
  return { useApi: () => useApiFns }
}

/**
 * `vi.mock('../composables/useDataFetch', async () => (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock())`.
 *
 * `__loadingRef` is exported for the specs that flip the loading branch, and
 * `__loadMock` for the ones that assert the fetcher was driven. `loading` seeds
 * the initial value for a spec that mounts into a loading state.
 */
export function useDataFetchMock(options: { loading?: boolean } = {}) {
  const loadingRef = ref(options.loading ?? false)
  const loadMock = vi.fn(async () => {})
  return {
    useDataFetch: () => ({
      loading: loadingRef,
      error: ref(null),
      data: ref(undefined),
      fetched: ref(true),
      load: loadMock,
    }),
    __loadingRef: loadingRef,
    __loadMock: loadMock,
  }
}

/**
 * `vi.mock('../composables/useCurrentUser', async () => (await import('./helpers/pipelineEditorViewApi')).useCurrentUserMock())`.
 *
 * The role is a getter so a spec that drives the signed-in role from mutable
 * state still reads the live value on every render.
 */
export function useCurrentUserMock(
  overrides: { orgRole?: () => string | null; isOperator?: () => boolean } = {},
) {
  const orgRole = overrides.orgRole ?? (() => 'admin')
  const isOperator =
    overrides.isOperator ?? (() => orgRole() === 'admin' || orgRole() === 'operator')
  return {
    useCurrentUser: () => ({
      jwtPayload: computed(() => null),
      userId: computed(() => 'user-1'),
      orgId: computed(() => 'org-1'),
      orgRole: computed(orgRole),
      isSystemAdmin: computed(() => false),
      isOperator: computed(isOperator),
      permissions: computed(() => null),
    }),
  }
}

/** A response body the mock client can answer with. */
export interface ApiResponse {
  data?: unknown
  error?: unknown
  response?: unknown
}

export type ApiGet = (url: string, init?: unknown) => Promise<ApiResponse>
export type ApiCall = (url: string, init?: unknown) => Promise<ApiResponse>

export interface ApiClientOptions {
  /** Replace a verb wholesale (pass a `vi.fn()` to keep `.mock` inspection). */
  GET?: ApiCall
  POST?: ApiCall
  PATCH?: ApiCall
  PUT?: ApiCall
  DELETE?: ApiCall
  /**
   * Extra GET branches, consulted in order before the default routing — for a
   * spec whose endpoint differs from the standard pipeline/graph/catalog set.
   */
  routes?: Array<{ match: string; respond: ApiGet }>
  /** `GET /pipelines/{pipeline_id}` response; defaults to the standard fixture. */
  pipeline?: () => ApiResponse
  /** `GET /pipelines/{pipeline_id}/graph` response; defaults to an empty graph. */
  graph?: () => ApiResponse
}

const ok = (data: unknown): ApiResponse => ({ data, error: undefined })

/**
 * `vi.mock('../lib/api/client', async () => (await import('./helpers/pipelineEditorViewApi')).apiClientMock())`.
 *
 * The api client substitutes path params internally, so the mock sees the
 * templated route (e.g. `/api/v1/pipelines/{pipeline_id}/graph`). A spec that
 * drives the pipeline or graph payload from mutable state passes the
 * `pipeline`/`graph` producers; one whose routing is bespoke replaces `GET`.
 */
export function apiClientMock(options: ApiClientOptions = {}) {
  const respond = (url: string, init?: unknown): Promise<ApiResponse> => {
    for (const route of options.routes ?? []) {
      if (url.includes(route.match)) return route.respond(url, init)
    }
    if (url.includes('/pipelines/{pipeline_id}/graph')) {
      return Promise.resolve(options.graph?.() ?? ok({ nodes: [], edges: [] }))
    }
    if (url.includes('/api/v1/pipelines/{pipeline_id}')) {
      return Promise.resolve(
        options.pipeline?.() ?? ok({ id: 'test-pipeline-id', name: 'Test Pipeline' }),
      )
    }
    if (url.includes('/parameter-schemas') && url.includes('/sets')) {
      return Promise.resolve(ok([]))
    }
    return Promise.resolve(ok({ items: [] }))
  }

  return {
    api: {
      GET: options.GET ?? vi.fn(respond),
      POST: options.POST ?? vi.fn().mockResolvedValue(ok({})),
      PATCH: options.PATCH ?? vi.fn().mockResolvedValue(ok({})),
      PUT: options.PUT ?? vi.fn().mockResolvedValue(ok({})),
      DELETE: options.DELETE ?? vi.fn().mockResolvedValue(ok({})),
    },
    getAccessToken: vi.fn().mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`),
  }
}

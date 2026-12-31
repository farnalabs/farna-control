import { describe, it, expect, vi, beforeEach } from 'vitest'
import { reactive } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { useRoute } from 'vue-router'
import type { RouteLocationNormalizedLoaded } from 'vue-router'

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    useRoute: vi.fn(),
  }
})

interface LooseRouteState {
  name: RouteLocationNormalizedLoaded['name'] | null
  params: Record<string, unknown>
  path: string
}

let route: LooseRouteState

function setRoute(patch: Partial<LooseRouteState>) {
  Object.assign(route, patch)
  vi.mocked(useRoute).mockReturnValue(route as unknown as RouteLocationNormalizedLoaded)
}

beforeEach(() => {
  vi.resetModules()
  setActivePinia(createPinia())
  route = reactive<LooseRouteState>({
    name: null,
    params: {},
    path: '/',
  })
  vi.mocked(useRoute).mockReturnValue(route as unknown as RouteLocationNormalizedLoaded)
})

async function setupContext() {
  const { useAssistantContext } = await import('../../composables/useAssistantContext')
  return useAssistantContext()
}

describe('useAssistantContext', () => {
  it('starts with an empty page context on a bare route', async () => {
    const ctx = await setupContext()
    expect(ctx.pageContext.value).toEqual({
      schema_version: 1,
      route: '/',
      params: {},
      entities: [],
      visible: [],
      typed: [],
      dirty: [],
      truncated: false,
    })
  })

  it('captures the route name, params and derived entities from the real run route', async () => {
    setRoute({
      name: 'run-detail',
      params: { id: 'run-123' },
      path: '/runs/run-123',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.route).toBe('run-detail')
    expect(ctx.pageContext.value.params).toEqual({ id: 'run-123' })
    expect(ctx.pageContext.value.entities).toEqual(['run:run-123'])
  })

  it('derives run entities from the real run-agent-activity route', async () => {
    setRoute({
      name: 'run-agent-activity',
      params: { id: 'run-456' },
      path: '/runs/run-456/activity',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.entities).toEqual(['run:run-456'])
  })

  it('derives pipeline entities from the real pipeline-editor id param', async () => {
    setRoute({
      name: 'pipeline-editor',
      params: { id: 'pipe-1' },
      path: '/pipelines/pipe-1/editor',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.params).toEqual({ id: 'pipe-1' })
    expect(ctx.pageContext.value.entities).toEqual(['pipeline:pipe-1'])
  })

  it('does not invent an entity for routes with no id', async () => {
    setRoute({
      name: 'settings-teams',
      params: {},
      path: '/settings/teams',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.entities).toEqual([])
  })

  it('omits entity prefixes for params it does not know', async () => {
    setRoute({
      name: 'settings',
      params: { orgId: 'org-1', foo: 'bar' },
      path: '/settings',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.entities).toEqual([])
    expect(ctx.pageContext.value.params).toEqual({ orgId: 'org-1', foo: 'bar' })
  })

  it('flattens array params to their first element', async () => {
    setRoute({
      name: 'run-detail',
      params: { id: ['run-1', 'run-2'], teamId: [] as never },
      path: '/runs/run-1',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.params).toEqual({ id: 'run-1', teamId: '' })
    expect(ctx.pageContext.value.entities).toEqual(['run:run-1'])
  })

  it('coerces non-string params to empty strings', async () => {
    setRoute({
      name: 'run-detail',
      params: { id: 42 as never, teamId: null as never },
      path: '/runs/42',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.params).toEqual({ id: '', teamId: '' })
    expect(ctx.pageContext.value.entities).toEqual([])
  })

  it('falls back to the route path when the route name is null without guessing an entity kind', async () => {
    setRoute({
      name: null,
      params: { id: 'run-9' },
      path: '/runs/run-9',
    })

    const ctx = await setupContext()
    expect(ctx.pageContext.value.route).toBe('/runs/run-9')
    expect(ctx.pageContext.value.entities).toEqual([])
  })

  it('recomputes the context when the route changes', async () => {
    setRoute({
      name: 'run-detail',
      params: { id: 'run-1' },
      path: '/runs/run-1',
    })
    const ctx = await setupContext()
    expect(ctx.pageContext.value.entities).toEqual(['run:run-1'])

    setRoute({
      name: 'pipeline-editor',
      params: { id: 'pipe-2' },
      path: '/pipelines/pipe-2/editor',
    })

    await vi.waitFor(() => {
      expect(ctx.pageContext.value.route).toBe('pipeline-editor')
      expect(ctx.pageContext.value.entities).toEqual(['pipeline:pipe-2'])
    })
  })
})

import { afterEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, reactive, ref } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { useRunDetailScrollAnchors } from '../../composables/useRunDetailScrollAnchors'

const scopes: Array<ReturnType<typeof effectScope>> = []

async function flushAsync() {
  for (let i = 0; i < 12; i++) await nextTick()
}

function mountComposable(options: {
  query?: Record<string, unknown> | undefined
  hash?: string
  runId?: string | null
  warnings?: readonly unknown[]
} = {}) {
  const routeState = reactive({
    query: ('query' in options ? options.query : {}) as Record<string, unknown> | undefined,
    hash: options.hash ?? '',
  })
  const runId = ref<string | null | undefined>(options.runId ?? null)
  const warnings = ref<readonly unknown[]>(options.warnings ?? [])
  const scope = effectScope()
  scopes.push(scope)
  scope.run(() => {
    useRunDetailScrollAnchors(
      routeState as unknown as RouteLocationNormalizedLoaded,
      () => runId.value,
      () => warnings.value,
    )
  })
  return { routeState, runId, warnings }
}

afterEach(() => {
  for (const scope of scopes.splice(0)) scope.stop()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  window.history.replaceState({}, '', '/')
})

describe('useRunDetailScrollAnchors', () => {
  it('does not scroll without a deep-link intent', async () => {
    const scrollIntoView = vi.fn()
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue({ scrollIntoView } as unknown as HTMLElement)
    const { warnings, runId } = mountComposable({ warnings: [{}], runId: 'run-1' })
    await flushAsync()
    warnings.value = [{ id: 1 }]
    runId.value = 'run-2'
    await flushAsync()
    expect(getElementById).not.toHaveBeenCalled()
    expect(scrollIntoView).not.toHaveBeenCalled()
  })

  it('scrolls to warnings from ?warn=1 after retrying until the strip mounts, then ignores later updates', async () => {
    const scrollIntoView = vi.fn()
    let calls = 0
    const getElementById = vi.spyOn(document, 'getElementById').mockImplementation((id: string) => {
      if (id !== 'warnings') return null
      calls += 1
      return calls >= 3 ? ({ scrollIntoView } as unknown as HTMLElement) : null
    })
    const { warnings } = mountComposable({ query: { warn: '1' } })
    await flushAsync()
    warnings.value = [{ id: 1 }]
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(3)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    warnings.value = [{ id: 2 }]
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(3)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
  })

  it('gives up after five attempts when the warnings strip never mounts', async () => {
    const scrollIntoView = vi.fn()
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue(null)
    mountComposable({ query: { warn: '1' }, warnings: [{}] })
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(5)
    expect(scrollIntoView).not.toHaveBeenCalled()
  })

  it('scrolls to warnings from a #warnings location hash', async () => {
    window.history.replaceState({}, '', '/#warnings')
    const scrollIntoView = vi.fn()
    vi.spyOn(document, 'getElementById').mockReturnValue({ scrollIntoView } as unknown as HTMLElement)
    mountComposable({ warnings: [{}] })
    await flushAsync()
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
  })

  it('tolerates an absent route query object', async () => {
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue(null)
    mountComposable({ query: undefined, warnings: [{}] })
    await flushAsync()
    expect(getElementById).not.toHaveBeenCalled()
  })

  it('scrolls to the execution trace from a #run-detail-logs route hash once per run', async () => {
    const scrollIntoView = vi.fn()
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue({ scrollIntoView } as unknown as HTMLElement)
    const { runId } = mountComposable({ hash: '#run-detail-logs' })
    await flushAsync()
    expect(getElementById).not.toHaveBeenCalled()
    runId.value = 'run-1'
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(1)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
    runId.value = 'run-2'
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(1)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
  })

  it('scrolls to the execution trace from a #run-detail-logs location hash after retrying', async () => {
    window.history.replaceState({}, '', '/#run-detail-logs')
    const scrollIntoView = vi.fn()
    let calls = 0
    const getElementById = vi.spyOn(document, 'getElementById').mockImplementation((id: string) => {
      if (id !== 'run-detail-logs') return null
      calls += 1
      return calls >= 2 ? ({ scrollIntoView } as unknown as HTMLElement) : null
    })
    mountComposable({ runId: 'run-1' })
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(2)
    expect(scrollIntoView).toHaveBeenCalledTimes(1)
  })

  it('gives up after five attempts when the execution trace anchor never mounts', async () => {
    const scrollIntoView = vi.fn()
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue(null)
    mountComposable({ hash: '#run-detail-logs', runId: 'run-1' })
    await flushAsync()
    expect(getElementById).toHaveBeenCalledTimes(5)
    expect(scrollIntoView).not.toHaveBeenCalled()
  })

  it('skips window hash checks when window is unavailable', async () => {
    vi.stubGlobal('window', undefined)
    const getElementById = vi.spyOn(document, 'getElementById').mockReturnValue(null)
    mountComposable({ warnings: [{}], runId: 'run-1' })
    await flushAsync()
    expect(getElementById).not.toHaveBeenCalled()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import type { Mock } from 'vitest'

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
    PUT: vi.fn(),
    DELETE: vi.fn(),
  },
}))

vi.mock('../composables/useProductAnalytics', () => ({
  useProductAnalytics: () => ({ track: vi.fn() }),
}))

import { useFirstRun } from '../composables/useFirstRun'
import { api } from '../lib/api/client'

const simplestWorkflow = {
  id: 'lib-simplest',
  primitive_type: 'workflow',
  name: 'Simplest Workflow',
  slug: 'simplest-workflow',
  description: 'One agent, no connectors',
  tags: ['simplest-workflow'],
  visibility: 'org',
}

const materialisedReady = {
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  primitive_id: 'lib-simplest',
  bundle_version: '1.0',
  already_installed: false,
  installed_entities: [{ entity_type: 'pipeline', entity_id: 'pipe-1' }],
  readiness: { runnable: true, unmet: [] },
  connector_checklist: [],
  warnings: [],
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: false,
  guardrail_summary: null,
}

const runIo = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: { 'spec-implementer': { output: 'Done: implemented greet()' } },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

interface MockOverrides {
  backendsTotal?: number
  backendsDataUndefined?: boolean
  backendsThrows?: boolean
  library?: unknown[]
  libraryError?: boolean
  libraryDataUndefined?: boolean
  materialised?: unknown
  materialiseError?: boolean
  run?: unknown
  runStatusError?: boolean
  runPostError?: boolean
  runIo?: unknown
  runIoError?: boolean
}

function mockApi(over: MockOverrides = {}) {
  ;(api.GET as Mock).mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends') {
      if (over.backendsThrows) throw new Error('backend check offline')
      if (over.backendsDataUndefined) return { data: {}, error: undefined }
      return { data: { total: over.backendsTotal ?? 1, items: [] }, error: undefined }
    }
    if (url === '/api/v1/libraries') {
      if (over.libraryError) return { data: undefined, error: { detail: 'library offline' } }
      if (over.libraryDataUndefined) return { data: undefined, error: undefined }
      return { data: { items: over.library ?? [simplestWorkflow] }, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}') {
      if (over.runStatusError) return { data: undefined, error: { detail: 'status offline' } }
      return { data: over.run ?? completedRun, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/io') {
      if (over.runIoError) return { data: undefined, error: { detail: 'io offline' } }
      return { data: over.runIo ?? runIo, error: undefined }
    }
    return { data: { items: [] }, error: undefined }
  })
  ;(api.POST as Mock).mockImplementation(async (url: string) => {
    if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
      if (over.materialiseError) return { data: undefined, error: { detail: 'materialise failed' } }
      return { data: over.materialised ?? materialisedReady, error: undefined }
    }
    if (url === '/api/v1/runs') {
      if (over.runPostError) return { data: undefined, error: { detail: 'run rejected' } }
      return { data: { run_id: 'run-1' }, error: undefined }
    }
    return { data: null, error: undefined }
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  mockApi()
})

describe('useFirstRun - model backend precondition', () => {
  it('reports present when the org has a model backend', async () => {
    const firstRun = useFirstRun()
    await firstRun.checkModelBackend()
    expect(api.GET).toHaveBeenCalledWith('/api/v1/model-backends', {
      params: { query: { page_size: 1 } },
    })
    expect(firstRun.modelBackendCheck.value).toBe('present')
  })

  it('reports missing when the org has none', async () => {
    mockApi({ backendsTotal: 0 })
    const firstRun = useFirstRun()
    await firstRun.checkModelBackend()
    expect(firstRun.modelBackendCheck.value).toBe('missing')
  })

  it('reports error with the formatted message when the check fails', async () => {
    ;(api.GET as Mock).mockImplementationOnce(async () => ({
      data: undefined,
      error: { detail: 'offline' },
    }))
    const firstRun = useFirstRun()
    await firstRun.checkModelBackend()
    expect(firstRun.modelBackendCheck.value).toBe('error')
    expect(firstRun.modelBackendError.value).toBeTruthy()
  })
})

describe('useFirstRun - fast path to a real run', () => {
  it('materialises the Simplest Workflow, runs it with the spec, and reads the real record + result', async () => {
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall).toBeTruthy()
    expect(onboardingCall?.[1]?.params?.path).toEqual({ primitive_id: 'lib-simplest' })
    expect(onboardingCall?.[1]?.body).toMatchObject({ name: 'Simplest Workflow' })

    const runCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
    expect(runCall?.[1]?.body).toMatchObject({
      pipeline_id: 'pipe-1',
      input_payload: { spec: 'Add a greet function' },
    })

    expect(firstRun.phase.value).toBe('done')
    expect(firstRun.runRecord.value?.status).toBe('complete')
    // The run detail wire shape is ``{ total_tokens }`` (not input/output/total).
    expect(firstRun.runRecord.value?.token_consumption).toEqual({ total_tokens: 150 })
    expect(firstRun.runResult.value?.outputs_json).toEqual(runIo.outputs_json)
    expect(firstRun.readinessRunnable.value).toBe(true)
  })

  it('polls an in-flight run until it reaches a terminal status', async () => {
    vi.useFakeTimers()
    try {
      let polls = 0
      ;(api.GET as Mock).mockImplementation(async (url: string) => {
        if (url === '/api/v1/model-backends') {
          return { data: { total: 1, items: [] }, error: undefined }
        }
        if (url === '/api/v1/libraries') {
          return { data: { items: [simplestWorkflow] }, error: undefined }
        }
        if (url === '/api/v1/runs/{run_id}') {
          polls += 1
          return {
            data: { ...completedRun, status: polls === 1 ? 'running' : 'complete' },
            error: undefined,
          }
        }
        if (url === '/api/v1/runs/{run_id}/io') {
          return { data: runIo, error: undefined }
        }
        return { data: { items: [] }, error: undefined }
      })

      const firstRun = useFirstRun({ pollIntervalMs: 1000 })
      await firstRun.startFirstRun('Add a greet function')

      // First poll returns a live run: not done, still polling.
      expect(firstRun.phase.value).toBe('running')
      expect(firstRun.runRecord.value?.status).toBe('running')

      for (let i = 0; i < 5 && firstRun.phase.value !== 'done'; i += 1) {
        await vi.advanceTimersByTimeAsync(1000)
        await Promise.resolve()
        await Promise.resolve()
      }

      expect(polls).toBe(2)
      expect(firstRun.phase.value).toBe('done')
      expect(firstRun.runRecord.value?.status).toBe('complete')
      expect(firstRun.runResult.value?.outputs_json).toEqual(runIo.outputs_json)
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps polling across consecutive live statuses before reaching a terminal one', async () => {
    vi.useFakeTimers()
    try {
      let polls = 0
      ;(api.GET as Mock).mockImplementation(async (url: string) => {
        if (url === '/api/v1/libraries') {
          return { data: { items: [simplestWorkflow] }, error: undefined }
        }
        if (url === '/api/v1/runs/{run_id}') {
          polls += 1
          return {
            data: { ...completedRun, status: polls < 3 ? 'running' : 'complete' },
            error: undefined,
          }
        }
        if (url === '/api/v1/runs/{run_id}/io') {
          return { data: runIo, error: undefined }
        }
        return { data: { items: [] }, error: undefined }
      })

      const firstRun = useFirstRun({ pollIntervalMs: 1000 })
      await firstRun.startFirstRun('Add a greet function')

      for (let i = 0; i < 6 && firstRun.phase.value !== 'done'; i += 1) {
        await vi.advanceTimersByTimeAsync(1000)
        await Promise.resolve()
        await Promise.resolve()
      }

      expect(polls).toBe(3)
      expect(firstRun.phase.value).toBe('done')
      expect(firstRun.runResult.value?.outputs_json).toEqual(runIo.outputs_json)
    } finally {
      vi.useRealTimers()
    }
  })

  it('hands off instead of declaring done when the poll budget is exhausted', async () => {
    vi.useFakeTimers()
    try {
      ;(api.GET as Mock).mockImplementation(async (url: string) => {
        if (url === '/api/v1/model-backends') {
          return { data: { total: 1, items: [] }, error: undefined }
        }
        if (url === '/api/v1/libraries') {
          return { data: { items: [simplestWorkflow] }, error: undefined }
        }
        if (url === '/api/v1/runs/{run_id}') {
          // Always non-terminal: the run never reaches a final status.
          return { data: { ...completedRun, status: 'running' }, error: undefined }
        }
        return { data: { items: [] }, error: undefined }
      })

      const firstRun = useFirstRun({ pollIntervalMs: 1000, maxPolls: 2 })
      await firstRun.startFirstRun('Add a greet function')

      for (let i = 0; i < 5 && firstRun.phase.value !== 'handed_off'; i += 1) {
        await vi.advanceTimersByTimeAsync(1000)
        await Promise.resolve()
        await Promise.resolve()
      }

      // Exhausting the budget must NOT render the success state; the live status survives.
      expect(firstRun.phase.value).toBe('handed_off')
      expect(firstRun.runRecord.value?.status).toBe('running')
      expect(firstRun.runResult.value).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not start a run when the readiness gate is blocked', async () => {
    mockApi({
      materialised: {
        ...materialisedReady,
        readiness: {
          runnable: false,
          unmet: [{ code: 'model_backend.missing', detail: 'No active model backend' }],
        },
      },
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('idle')
    expect(firstRun.readinessRunnable.value).toBe(false)
    expect(firstRun.readiness.value?.unmet).toHaveLength(1)
    const runCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
    expect(runCall).toBeUndefined()
  })

  it('flags a missing Simplest Workflow starter without starting a run', async () => {
    mockApi({
      library: [{ ...simplestWorkflow, id: 'other', slug: 'other', name: 'Other', primitive_type: 'workflow' }],
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.missingWorkflow.value).toBe(true)
    const runCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
    expect(runCall).toBeUndefined()
  })

  it('surfaces a library load failure as an error phase', async () => {
    mockApi({ libraryError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.error.value).toBeTruthy()
  })

  it('reset clears the record back to idle', async () => {
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')
    firstRun.reset()
    await flushPromises()
    expect(firstRun.phase.value).toBe('idle')
    expect(firstRun.runRecord.value).toBeNull()
    expect(firstRun.runResult.value).toBeNull()
  })
})

describe('useFirstRun - backend check and starter resolution edges', () => {
  it('reports missing when the backend response carries neither a total nor items', async () => {
    mockApi({ backendsDataUndefined: true })
    const firstRun = useFirstRun()
    await firstRun.checkModelBackend()

    expect(firstRun.modelBackendCheck.value).toBe('missing')
  })

  it('reports an error when the backend check throws', async () => {
    mockApi({ backendsThrows: true })
    const firstRun = useFirstRun()
    await firstRun.checkModelBackend()

    expect(firstRun.modelBackendCheck.value).toBe('error')
    expect(firstRun.modelBackendError.value).toBeTruthy()
  })

  it('flags a missing starter when the library response carries no data', async () => {
    mockApi({ libraryDataUndefined: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.missingWorkflow.value).toBe(true)
  })

  it('falls back to the shipped name when the slug is missing', async () => {
    mockApi({
      library: [
        { ...simplestWorkflow, id: 'lib-renamed', slug: 'renamed-workflow' },
      ],
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall?.[1]?.params?.path).toEqual({ primitive_id: 'lib-renamed' })
    expect(firstRun.phase.value).toBe('done')
  })

  it('does not treat a same-named primitive of another type as the starter', async () => {
    mockApi({
      library: [{ ...simplestWorkflow, id: 'lib-other', slug: 'other', primitive_type: 'pipeline_template' }],
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.missingWorkflow.value).toBe(true)
  })

  it('records a null description when the primitive has none', async () => {
    mockApi({ library: [{ ...simplestWorkflow, description: undefined }] })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall?.[1]?.body).toMatchObject({ description: null })
  })
})

describe('useFirstRun - failure and disposal paths', () => {
  it('keeps the run record when the result read fails', async () => {
    mockApi({ runIoError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    // The run record is observed truth; a missing IO read must not blank it.
    expect(firstRun.phase.value).toBe('done')
    expect(firstRun.runRecord.value?.status).toBe('complete')
    expect(firstRun.runResult.value).toBeNull()
  })

  it('surfaces a status-poll failure as an error phase', async () => {
    mockApi({ runStatusError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.error.value).toBeTruthy()
  })

  it('surfaces a pipeline materialisation failure', async () => {
    mockApi({ materialiseError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.missingWorkflow.value).toBe(false)
    expect(firstRun.error.value).toBeTruthy()
  })

  it('surfaces a run-start failure', async () => {
    mockApi({ runPostError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.error.value).toBeTruthy()
  })

  it('surfaces a thrown failure while starting', async () => {
    ;(api.GET as Mock).mockImplementation(async () => {
      throw new Error('transport exploded')
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.phase.value).toBe('error')
    expect(firstRun.error.value).toBeTruthy()
  })

  it('ignores a second start request while the first is materialising', async () => {
    const firstRun = useFirstRun()
    const first = firstRun.startFirstRun('first spec')
    const second = firstRun.startFirstRun('second spec')
    await second
    await first

    // Exactly one materialisation and one run: the second request was a no-op.
    const materialiseCalls = (api.POST as Mock).mock.calls.filter(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(materialiseCalls).toHaveLength(1)
    const runCalls = (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs')
    expect(runCalls).toHaveLength(1)
    expect(runCalls[0]?.[1]?.body).toMatchObject({ input_payload: { spec: 'first spec' } })
    expect(firstRun.phase.value).toBe('done')
  })

  it('stops polling when disposed before the first status poll', async () => {
    const firstRun = useFirstRun()
    firstRun.dispose()
    await firstRun.startFirstRun('Add a greet function')

    // The run started, but no status poll may be issued after disposal.
    expect(firstRun.phase.value).toBe('running')
    const pollCalls = (api.GET as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs/{run_id}')
    expect(pollCalls).toHaveLength(0)
  })

  it('ignores a status response that arrives after disposal', async () => {
    let resolveStatus: ((value: unknown) => void) | undefined
    ;(api.GET as Mock).mockImplementation(async (url: string) => {
      if (url === '/api/v1/libraries') return { data: { items: [simplestWorkflow] }, error: undefined }
      if (url === '/api/v1/runs/{run_id}') {
        return new Promise((resolve) => {
          resolveStatus = resolve
        })
      }
      return { data: { items: [] }, error: undefined }
    })
    const firstRun = useFirstRun()
    const starting = firstRun.startFirstRun('Add a greet function')
    await flushPromises()

    firstRun.dispose()
    resolveStatus?.({ data: completedRun, error: undefined })
    await starting

    expect(firstRun.phase.value).toBe('running')
    expect(firstRun.runRecord.value).toBeNull()
  })
})

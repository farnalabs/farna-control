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

const runLogs = {
  run_id: 'run-1',
  entries: [
    {
      run_id: 'run-1',
      source: 'structured_event',
      provenance: 'attested',
      excerpt: 'run_started',
      recorded_at: '2026-01-01T00:00:00Z',
    },
    {
      run_id: 'run-1',
      source: 'workspace_log_tail',
      provenance: 'observed',
      excerpt: 'agent tail',
      recorded_at: null,
    },
  ],
}

const runChecks = {
  items: [
    {
      id: 'check-result-1',
      run_id: 'run-1',
      node_id: null,
      check_id: 'check-def-1',
      outcome: 'pass',
      passed: true,
      score: 0.9,
      detail: null,
      error_code: null,
      judge_confidence_kind: null,
      evaluated_at: '2026-01-01T00:00:00Z',
      resolution: 'auto',
      resolution_reason: null,
      resolved_at: null,
      resolved_by: null,
    },
  ],
  total: 1,
  page: 1,
  page_size: 20,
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
  runLogs?: unknown
  runLogsError?: boolean
  runLogsThrows?: boolean
  runChecks?: unknown
  runChecksError?: boolean
  runChecksThrows?: boolean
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
    if (url === '/api/v1/runs/{run_id}/logs') {
      if (over.runLogsThrows) throw new Error('logs request threw')
      if (over.runLogsError) return { data: undefined, error: { detail: 'logs offline' } }
      return { data: over.runLogs ?? runLogs, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/checks') {
      if (over.runChecksThrows) throw new Error('checks request threw')
      if (over.runChecksError) return { data: undefined, error: { detail: 'checks offline' } }
      return { data: over.runChecks ?? runChecks, error: undefined }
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

  it('sends the selected model backend id to onboarding pipeline creation', async () => {
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function', 'backend-chosen')

    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall?.[1]?.body).toMatchObject({
      name: 'Simplest Workflow',
      model_backend_id: 'backend-chosen',
    })
    expect(firstRun.phase.value).toBe('done')
  })

  it('sends a null model backend id when no backend was selected', async () => {
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    const onboardingCall = (api.POST as Mock).mock.calls.find(
      ([url]) => url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline',
    )
    expect(onboardingCall?.[1]?.body).toMatchObject({ model_backend_id: null })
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

    expect(firstRun.phase.value).toBe('error')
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

  it('reuses one idempotency key across a retry and starts a new key after a terminal run', async () => {
    let failOnce = true
    const basePost = (api.POST as Mock).getMockImplementation()!
    ;(api.POST as Mock).mockImplementation(async (url: string, opts: unknown) => {
      if (url === '/api/v1/runs' && failOnce) {
        failOnce = false
        return { data: undefined, error: { detail: 'lost response' } }
      }
      return basePost(url, opts)
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')
    expect(firstRun.phase.value).toBe('error')

    await firstRun.startFirstRun('Add a greet function')
    expect(firstRun.phase.value).toBe('done')
    const runCalls = (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs')
    expect(runCalls).toHaveLength(2)
    const firstKey = runCalls[0][1]?.headers?.['Idempotency-Key']
    expect(typeof firstKey).toBe('string')
    expect(firstKey.length).toBeGreaterThan(0)
    expect(runCalls[1][1]?.headers?.['Idempotency-Key']).toBe(firstKey)

    await firstRun.startFirstRun('Add a greet function')
    const allRunCalls = (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs')
    expect(allRunCalls).toHaveLength(3)
    expect(allRunCalls[2][1]?.headers?.['Idempotency-Key']).not.toBe(firstKey)
  })

  it('uses a new idempotency key when the spec changes after a failed submit', async () => {
    let failOnce = true
    const basePost = (api.POST as Mock).getMockImplementation()!
    ;(api.POST as Mock).mockImplementation(async (url: string, opts: unknown) => {
      if (url === '/api/v1/runs' && failOnce) {
        failOnce = false
        return { data: undefined, error: { detail: 'lost response' } }
      }
      return basePost(url, opts)
    })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('First spec')
    await firstRun.startFirstRun('Second spec')

    const runCalls = (api.POST as Mock).mock.calls.filter(([url]) => url === '/api/v1/runs')
    expect(runCalls).toHaveLength(2)
    expect(runCalls[0][1]?.headers?.['Idempotency-Key']).not.toBe(runCalls[1][1]?.headers?.['Idempotency-Key'])
  })

  it('falls back to a CSPRNG v4 key when crypto.randomUUID is unavailable', async () => {
    vi.stubGlobal('crypto', {
      getRandomValues: (bytes: Uint8Array) => {
        bytes.fill(0xab)
        return bytes
      },
    })
    const randomSpy = vi.spyOn(Math, 'random').mockImplementation(() => {
      throw new Error('Math.random must not be used for an idempotency key')
    })
    try {
      const firstRun = useFirstRun()
      await firstRun.startFirstRun('Add a greet function')
      const fnCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
      expect(fnCall?.[1]?.headers?.['Idempotency-Key']).toBe(
        'onboarding-abababab-abab-4bab-abab-abababababab',
      )
    } finally {
      randomSpy.mockRestore()
      vi.unstubAllGlobals()
    }
  })

  it.each([
    ['crypto is unavailable', undefined],
    ['crypto lacks getRandomValues', {}],
  ])('fails closed without starting a run when %s', async (_label, cryptoApi) => {
    vi.stubGlobal('crypto', cryptoApi)
    try {
      const firstRun = useFirstRun()
      await firstRun.startFirstRun('Add a greet function')
      expect(firstRun.phase.value).toBe('error')
      expect(firstRun.error.value).toBeTruthy()
      const fnCall = (api.POST as Mock).mock.calls.find(([url]) => url === '/api/v1/runs')
      expect(fnCall).toBeUndefined()
    } finally {
      vi.unstubAllGlobals()
    }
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

describe('useFirstRun - first-run evidence (audit line + check result)', () => {
  it('reads the run audit events and check results after a terminal run', async () => {
    mockApi({ runLogs, runChecks })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(api.GET).toHaveBeenCalledWith('/api/v1/runs/{run_id}/logs', {
      params: { path: { run_id: 'run-1' } },
    })
    expect(api.GET).toHaveBeenCalledWith('/api/v1/runs/{run_id}/checks', {
      params: { path: { run_id: 'run-1' }, query: { page_size: 20 } },
    })
    expect(firstRun.runAudit.value).toHaveLength(1)
    expect(firstRun.runAudit.value?.[0]?.excerpt).toBe('run_started')
    expect(firstRun.runChecks.value).toHaveLength(1)
    expect(firstRun.runChecks.value?.[0]?.passed).toBe(true)
    expect(firstRun.runAuditError.value).toBe(false)
    expect(firstRun.runChecksError.value).toBe(false)
  })

  it('keeps observed and reported log rows out of the audit line', async () => {
    mockApi({ runLogs })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    // The projection carries observed (workspace tail) rows too; only the
    // attested audit events belong on the audit line.
    expect(firstRun.runAudit.value?.map((entry) => entry.provenance)).toEqual(['attested'])
    expect(firstRun.runAudit.value?.map((entry) => entry.excerpt)).not.toContain('agent tail')
  })

  it('treats an empty check list as no check attached, not as an error', async () => {
    mockApi({ runChecks: { items: [], total: 0, page: 1, page_size: 20 } })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.runChecks.value).toEqual([])
    expect(firstRun.runChecksError.value).toBe(false)
  })

  it('records an audit read failure instead of fabricating an audit line', async () => {
    mockApi({ runLogsError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.runAuditError.value).toBe(true)
    expect(firstRun.runAudit.value).toBeNull()
    // The run record is observed truth and must survive a failed audit read.
    expect(firstRun.phase.value).toBe('done')
    expect(firstRun.runRecord.value?.status).toBe('complete')
  })

  it('records an check read failure instead of fabricating a pass', async () => {
    mockApi({ runChecksError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')

    expect(firstRun.runChecksError.value).toBe(true)
    expect(firstRun.runChecks.value).toBeNull()
    expect(firstRun.phase.value).toBe('done')
    expect(firstRun.runRecord.value?.status).toBe('complete')
  })

  it('reset clears the audit and check evidence', async () => {
    mockApi({ runLogs, runChecks })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')
    firstRun.reset()

    expect(firstRun.runAudit.value).toBeNull()
    expect(firstRun.runAuditError.value).toBe(false)
    expect(firstRun.runChecks.value).toBeNull()
    expect(firstRun.runChecksError.value).toBe(false)
  })

  it('clears the audit and check error when a retry succeeds', async () => {
    mockApi({ runLogsError: true, runChecksError: true })
    const firstRun = useFirstRun()
    await firstRun.startFirstRun('Add a greet function')
    expect(firstRun.runAuditError.value).toBe(true)
    expect(firstRun.runChecksError.value).toBe(true)

    mockApi({ runLogs, runChecks })
    await firstRun.loadRunAudit('run-1')
    await firstRun.loadRunChecks('run-1')

    expect(firstRun.runAuditError.value).toBe(false)
    expect(firstRun.runAudit.value).toHaveLength(1)
    expect(firstRun.runChecksError.value).toBe(false)
    expect(firstRun.runChecks.value).toHaveLength(1)
  })

  it('records an audit read failure when the logs request throws', async () => {
    mockApi({ runLogsThrows: true })
    const firstRun = useFirstRun()
    await firstRun.loadRunAudit('run-1')

    expect(firstRun.runAuditError.value).toBe(true)
    expect(firstRun.runAudit.value).toBeNull()
  })

  it('records an check read failure when the checks request throws', async () => {
    mockApi({ runChecksThrows: true })
    const firstRun = useFirstRun()
    await firstRun.loadRunChecks('run-1')

    expect(firstRun.runChecksError.value).toBe(true)
    expect(firstRun.runChecks.value).toBeNull()
  })

  it('treats a nullish check items field as an empty list', async () => {
    // The projection may omit ``items`` entirely; that is still a genuine
    // "no check attached", not a failed read (covers the ``?? []`` fallback).
    mockApi({ runChecks: { items: null, total: 0, page: 1, page_size: 20 } })
    const firstRun = useFirstRun()
    await firstRun.loadRunChecks('run-1')

    expect(firstRun.runChecks.value).toEqual([])
    expect(firstRun.runChecksError.value).toBe(false)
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

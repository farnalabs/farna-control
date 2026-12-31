import { describe, it, expect, vi, beforeEach } from 'vitest'
import { useReferenceStackWizard } from '../composables/useReferenceStackWizard'

const apiMocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => apiMocks.get(...args),
    POST: (...args: unknown[]) => apiMocks.post(...args),
  },
}))

const preflight = {
  stack_tuple: 'python-uv-pytest',
  stack_status: 'not_yet_supported',
  packaging_shape: 'Linux amd64, Docker Engine, Compose v2, one host, one runner',
  ready_to_run: true,
  steps: [
    {
      key: 'connections',
      label: 'Connections',
      state: 'ready',
      summary: 'Issue tracker and repository host connected.',
      remedy: null,
      provenance: [
        { field: 'connections.tracker', provenance_class: 'observed', value: 'linear', method: null, author: null, reason: null },
      ],
    },
  ],
}

const receipt = {
  outcome: 'created',
  ticket_ref: 'FAR-123',
  repository: 'acme/repo',
  stack_tuple: 'python-uv-pytest',
  snapshot_identity: { run_id: 'run-1', minted_at: '2026-12-28T10:00:00Z', snapshot_digest: 'sha256:abc' },
  policy_decisions: [],
  per_field_provenance: [],
}

function ok(data: unknown) {
  return { data, error: undefined, response: { status: 200 } }
}

beforeEach(() => {
  apiMocks.get.mockReset()
  apiMocks.post.mockReset()
})

describe('useReferenceStackWizard', () => {
  it('loads the preflight steps and exposes readiness and stack facts', async () => {
    apiMocks.get.mockResolvedValue(ok(preflight))
    const wizard = useReferenceStackWizard()
    expect(wizard.stackTuple.value).toBeNull()
    expect(wizard.stackStatus.value).toBe('')
    expect(wizard.packagingShape.value).toBeNull()

    const result = await wizard.loadPreflight()

    expect(result).toEqual(preflight)
    expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/onboarding/reference-stack', expect.objectContaining({ signal: expect.any(AbortSignal) }))
    expect(wizard.steps.value).toHaveLength(1)
    expect(wizard.readyToRun.value).toBe(true)
    expect(wizard.stackTuple.value).toBe('python-uv-pytest')
    expect(wizard.stackStatus.value).toBe('not_yet_supported')
    expect(wizard.packagingShape.value).toContain('Docker Engine')
    expect(wizard.loadError.value).toBeNull()
    expect(wizard.loading.value).toBe(false)
  })

  it('surfaces the problem detail when loading the preflight fails', async () => {
    apiMocks.get.mockResolvedValue({
      data: undefined,
      error: { status: 403, type: 'urn:problem:modulo:forbidden', title: 'Forbidden', detail: 'Missing pipeline.list permission' },
      response: { status: 403 },
    })
    const wizard = useReferenceStackWizard()

    const result = await wizard.loadPreflight()

    expect(result).toBeNull()
    expect(wizard.loadError.value).toContain('Missing pipeline.list permission')
    expect(wizard.preflight.value).toBeNull()
  })

  it('surfaces a thrown request failure as a load error', async () => {
    apiMocks.get.mockRejectedValue(new Error('network down'))
    const wizard = useReferenceStackWizard()

    await wizard.loadPreflight()

    expect(wizard.loadError.value).toContain('network down')
    expect(wizard.loading.value).toBe(false)
  })

  it('aborts an in-flight preflight load on dispose without surfacing an error', async () => {
    const captured: { signal: AbortSignal | null } = { signal: null }
    apiMocks.get.mockImplementation((_url: string, options: { signal: AbortSignal }) => {
      captured.signal = options.signal
      return new Promise((resolve) => {
        options.signal.addEventListener('abort', () => resolve({ data: preflight, error: undefined }))
      })
    })
    const wizard = useReferenceStackWizard()
    const pending = wizard.loadPreflight()

    wizard.dispose()

    expect(captured.signal?.aborted).toBe(true)
    expect(wizard.loading.value).toBe(false)
    expect(wizard.loadError.value).toBeNull()
    expect(await pending).toBeNull()
  })

  it('runs the governed ticket-to-PR request and exposes the receipt', async () => {
    apiMocks.post.mockResolvedValue(ok(receipt))
    const wizard = useReferenceStackWizard()

    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(apiMocks.post).toHaveBeenCalledWith(
      '/api/v1/onboarding/reference-stack/run',
      expect.objectContaining({
        body: { ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' },
        signal: expect.any(AbortSignal),
      }),
    )
    expect(result).toEqual(receipt)
    expect(wizard.receipt.value).toEqual(receipt)
    expect(wizard.readyToRun.value).toBe(false)
    expect(wizard.running.value).toBe(false)
    expect(wizard.runError.value).toBeNull()
  })

  it('surfaces a refusal problem detail and keeps the wizard runnable', async () => {
    apiMocks.get.mockResolvedValue(ok(preflight))
    apiMocks.post.mockResolvedValue({
      data: undefined,
      error: { status: 409, type: 'urn:problem:modulo:conflict', title: 'Conflict', detail: 'Connect your issue tracker first.' },
      response: { status: 409 },
    })
    const wizard = useReferenceStackWizard()
    await wizard.loadPreflight()

    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(result).toBeNull()
    expect(wizard.runError.value).toContain('Connect your issue tracker first.')
    expect(wizard.receipt.value).toBeNull()
    expect(wizard.readyToRun.value).toBe(true)
  })

  it('ignores a second run while one is already in flight', async () => {
    const deferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.post.mockImplementation(() => new Promise((resolve) => { deferred.resolve = resolve }))
    const wizard = useReferenceStackWizard()

    const first = wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })
    const second = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(second).toBeNull()
    expect(apiMocks.post).toHaveBeenCalledTimes(1)
    deferred.resolve?.(ok(receipt))
    expect(await first).toEqual(receipt)
  })

  it('clears state on reset', async () => {
    apiMocks.get.mockResolvedValue(ok(preflight))
    apiMocks.post.mockResolvedValue(ok(receipt))
    const wizard = useReferenceStackWizard()
    await wizard.loadPreflight()
    await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    wizard.reset()

    expect(wizard.preflight.value).toBeNull()
    expect(wizard.receipt.value).toBeNull()
    expect(wizard.loadError.value).toBeNull()
    expect(wizard.runError.value).toBeNull()
  })
})


describe('useReferenceStackWizard edge paths', () => {
  it('returns null when loading or running after dispose', async () => {
    const wizard = useReferenceStackWizard()
    wizard.dispose()
    expect(await wizard.loadPreflight()).toBeNull()
    expect(await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })).toBeNull()
    expect(apiMocks.get).not.toHaveBeenCalled()
    expect(apiMocks.post).not.toHaveBeenCalled()
  })

  it('treats an aborted superseded load as benign', async () => {
    apiMocks.get.mockImplementationOnce((_url: string, options: { signal: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(new Error('aborted')))
      }),
    )
    apiMocks.get.mockResolvedValueOnce(ok(preflight))
    const wizard = useReferenceStackWizard()

    const first = wizard.loadPreflight()
    const second = await wizard.loadPreflight()

    expect(second).toEqual(preflight)
    expect(await first).toBeNull()
    expect(wizard.loadError.value).toBeNull()
  })

  it('surfaces an empty preflight response as a load error', async () => {
    apiMocks.get.mockResolvedValue({ data: undefined, error: undefined, response: { status: 204 } })
    const wizard = useReferenceStackWizard()
    const result = await wizard.loadPreflight()
    expect(result).toBeNull()
    expect(wizard.loadError.value).toContain('could not be loaded')
  })

  it('surfaces an empty run response as a run error', async () => {
    apiMocks.post.mockResolvedValue({ data: undefined, error: undefined, response: { status: 204 } })
    const wizard = useReferenceStackWizard()
    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })
    expect(result).toBeNull()
    expect(wizard.runError.value).toContain('did not return a receipt')
    expect(wizard.receipt.value).toBeNull()
  })

  it('surfaces a thrown run failure as a run error', async () => {
    apiMocks.post.mockRejectedValue(new Error('connection reset'))
    const wizard = useReferenceStackWizard()
    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })
    expect(result).toBeNull()
    expect(wizard.runError.value).toContain('connection reset')
    expect(wizard.running.value).toBe(false)
  })

  it('drops an aborted run that rejects after dispose', async () => {
    apiMocks.post.mockImplementation((_url: string, options: { signal: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(new Error('aborted')))
      }),
    )
    const wizard = useReferenceStackWizard()
    const pending = wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })
    wizard.dispose()
    expect(await pending).toBeNull()
    expect(wizard.runError.value).toBeNull()
    expect(wizard.running.value).toBe(false)
  })

  it('drops a run that resolves after dispose without setting a receipt', async () => {
    apiMocks.post.mockImplementation((_url: string, options: { signal: AbortSignal }) =>
      new Promise((resolve) => {
        options.signal.addEventListener('abort', () => resolve(ok(receipt)))
      }),
    )
    const wizard = useReferenceStackWizard()
    const pending = wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })
    wizard.dispose()
    expect(await pending).toBeNull()
    expect(wizard.receipt.value).toBeNull()
    expect(wizard.running.value).toBe(false)
  })
})


describe('useReferenceStackWizard stop states and repository probe', () => {
  const probePass = {
    outcome: 'pass',
    stack_id: 'python-uv-pytest',
    stack_name: 'Python with uv and pytest',
    reason_code: null,
    reason: null,
    commands: [],
    evidence: [],
  }

  function decline(overrides: Record<string, unknown> = {}) {
    return {
      outcome: 'decline',
      stack_id: 'python-uv-pytest',
      stack_name: 'Python with uv and pytest',
      reason_code: 'repository_unrecognised',
      reason: 'The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.',
      commands: [],
      evidence: [],
      ...overrides,
    }
  }

  it('exposes the preflight stop state and busy flag', async () => {
    const stop = {
      code: 'first_run.reference_stack.tracker_connection_missing',
      sentence: 'No active tracker connection is configured.',
      remedy: 'Open Connections and add one.',
    }
    apiMocks.get.mockResolvedValue(ok({ ...preflight, ready_to_run: false, stop_state: stop }))
    const wizard = useReferenceStackWizard()
    expect(wizard.preflightStopState.value).toBeNull()

    await wizard.loadPreflight()

    expect(wizard.preflightStopState.value).toEqual(stop)
    expect(wizard.busy.value).toBe(false)
  })

  it('captures the code, sentence and remedy from a refusal problem and clears on clearStopState', async () => {
    apiMocks.post.mockResolvedValue({
      data: undefined,
      error: {
        status: 409,
        type: 'urn:problem:modulo:conflict',
        title: 'Conflict',
        detail: 'No active model backend is configured.',
        code: 'first_run.reference_stack.model_routing_missing',
        remedy: 'Open Model routing and activate a model backend.',
      },
      response: { status: 409 },
    })
    const wizard = useReferenceStackWizard()

    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(result).toBeNull()
    expect(wizard.stopState.value).toEqual({
      code: 'first_run.reference_stack.model_routing_missing',
      sentence: 'No active model backend is configured.',
      remedy: 'Open Model routing and activate a model backend.',
    })
    wizard.clearStopState()
    expect(wizard.stopState.value).toBeNull()
    expect(wizard.runError.value).toBeNull()
  })

  it('falls back to formatApiError when a stop error has no problem detail', async () => {
    apiMocks.post.mockRejectedValue(new Error('connection reset'))
    const wizard = useReferenceStackWizard()

    await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(wizard.stopState.value).toEqual({ code: null, sentence: 'connection reset', remedy: null })
  })

  it('returns a passing repository probe and exposes the probing flag lifecycle', async () => {
    const deferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { deferred.resolve = resolve }))
    const wizard = useReferenceStackWizard()

    const pending = wizard.probeRepository('python-uv-pytest', '/srv/demo')
    expect(wizard.probing.value).toBe(true)
    expect(wizard.busy.value).toBe(true)

    deferred.resolve?.(ok(probePass))
    await expect(pending).resolves.toEqual(probePass)
    expect(wizard.probing.value).toBe(false)
    expect(wizard.stopState.value).toBeNull()
  })

  it('turns a declined repository probe into a named stop state with reason and remedy', async () => {
    apiMocks.post.mockResolvedValue(ok(decline()))
    const wizard = useReferenceStackWizard()

    const result = await wizard.probeRepository('python-uv-pytest', '/srv/unknown')

    expect(result).toEqual(decline())
    expect(wizard.stopState.value?.code).toBe('first_run.reference_stack.repository_probe_declined')
    expect(wizard.stopState.value?.sentence).toContain('no pyproject.toml')
    expect(wizard.stopState.value?.remedy).toContain('Python with uv and pytest stack')
  })

  it('falls back to the localized decline reason and stack id when the probe omits them', async () => {
    apiMocks.post.mockResolvedValue(ok(decline({ stack_name: null, reason: null })))
    const wizard = useReferenceStackWizard()

    await wizard.probeRepository('python-uv-pytest', '/srv/unknown')

    expect(wizard.stopState.value?.sentence).toBe('The repository does not match the supported stack.')
    expect(wizard.stopState.value?.remedy).toContain('python-uv-pytest stack')
  })

  it('surfaces a probe problem error and an empty probe response as stop states', async () => {
    apiMocks.post.mockResolvedValueOnce({ data: undefined, error: { detail: 'The check failed.' }, response: { status: 500 } })
    const wizard = useReferenceStackWizard()
    expect(await wizard.probeRepository('python-uv-pytest', '/srv/demo')).toBeNull()
    expect(wizard.stopState.value).toEqual({ code: null, sentence: 'The check failed.', remedy: null })

    apiMocks.post.mockResolvedValueOnce({ data: undefined, error: undefined, response: { status: 204 } })
    expect(await wizard.probeRepository('python-uv-pytest', '/srv/demo')).toBeNull()
    expect(wizard.stopState.value?.sentence).toContain('did not return a result')
  })

  it('surfaces a thrown probe failure and drops an aborted probe after dispose', async () => {
    apiMocks.post.mockRejectedValueOnce(new Error('probe offline'))
    const wizard = useReferenceStackWizard()
    expect(await wizard.probeRepository('python-uv-pytest', '/srv/demo')).toBeNull()
    expect(wizard.stopState.value?.sentence).toBe('probe offline')

    apiMocks.post.mockImplementationOnce((_url: string, options: { signal: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        options.signal.addEventListener('abort', () => reject(new Error('aborted')))
      }),
    )
    const pending = wizard.probeRepository('python-uv-pytest', '/srv/demo')
    wizard.dispose()
    expect(await pending).toBeNull()
    expect(wizard.probing.value).toBe(false)
    expect(wizard.stopState.value).toBeNull()
  })

  it('returns null when probing after dispose', async () => {
    const wizard = useReferenceStackWizard()
    wizard.dispose()
    expect(await wizard.probeRepository('python-uv-pytest', '/srv/demo')).toBeNull()
    expect(apiMocks.post).not.toHaveBeenCalled()
  })

  it('handles a non-object thrown rejection as a stop state', async () => {
    apiMocks.post.mockRejectedValue('plain failure')
    const wizard = useReferenceStackWizard()

    await wizard.probeRepository('python-uv-pytest', '/srv/demo')

    expect(wizard.stopState.value).toEqual({ code: null, sentence: 'plain failure', remedy: null })
  })

  it('handles a null thrown rejection as a stop state', async () => {
    apiMocks.post.mockRejectedValue(null)
    const wizard = useReferenceStackWizard()

    await wizard.probeRepository('python-uv-pytest', '/srv/demo')

    expect(wizard.stopState.value).toEqual({ code: null, sentence: 'Unknown error', remedy: null })
  })

  it('treats blank optional problem fields as absent stop-state values', async () => {
    apiMocks.post.mockResolvedValue({
      data: undefined,
      error: {
        status: 409,
        type: 'urn:problem:modulo:conflict',
        title: 'Conflict',
        detail: 'No active ticket tracker connection is configured.',
        code: '',
        remedy: '',
      },
      response: { status: 409 },
    })
    const wizard = useReferenceStackWizard()

    await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main', repository_path: '/srv/demo' })

    expect(wizard.stopState.value).toEqual({
      code: null,
      sentence: 'No active ticket tracker connection is configured.',
      remedy: null,
    })
  })

  it('drops a probe that resolves after dispose without setting a stop state', async () => {
    const deferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { deferred.resolve = resolve }))
    const wizard = useReferenceStackWizard()

    const pending = wizard.probeRepository('python-uv-pytest', '/srv/demo')
    wizard.dispose()
    deferred.resolve?.(ok(probePass))

    expect(await pending).toBeNull()
    expect(wizard.stopState.value).toBeNull()
    expect(wizard.probing.value).toBe(false)
  })

  it('aborts a superseded probe when a second probe starts', async () => {
    const firstDeferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.post.mockImplementationOnce(() => new Promise((resolve) => { firstDeferred.resolve = resolve }))
    const wizard = useReferenceStackWizard()

    const first = wizard.probeRepository('python-uv-pytest', '/srv/one')
    apiMocks.post.mockResolvedValueOnce(ok(probePass))
    const second = await wizard.probeRepository('python-uv-pytest', '/srv/two')
    firstDeferred.resolve?.(ok(probePass))

    expect(second).toEqual(probePass)
    expect(await first).toBeNull()
    expect(wizard.stopState.value).toBeNull()
  })
})

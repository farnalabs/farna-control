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

    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' })

    expect(apiMocks.post).toHaveBeenCalledWith(
      '/api/v1/onboarding/reference-stack/run',
      expect.objectContaining({
        body: { ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' },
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

    const result = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' })

    expect(result).toBeNull()
    expect(wizard.runError.value).toContain('Connect your issue tracker first.')
    expect(wizard.receipt.value).toBeNull()
    expect(wizard.readyToRun.value).toBe(true)
  })

  it('ignores a second run while one is already in flight', async () => {
    const deferred: { resolve: ((value: unknown) => void) | null } = { resolve: null }
    apiMocks.post.mockImplementation(() => new Promise((resolve) => { deferred.resolve = resolve }))
    const wizard = useReferenceStackWizard()

    const first = wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' })
    const second = await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' })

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
    await wizard.run({ ticket_ref: 'FAR-123', repository: 'acme/repo', base_branch: 'main' })

    wizard.reset()

    expect(wizard.preflight.value).toBeNull()
    expect(wizard.receipt.value).toBeNull()
    expect(wizard.loadError.value).toBeNull()
    expect(wizard.runError.value).toBeNull()
  })
})

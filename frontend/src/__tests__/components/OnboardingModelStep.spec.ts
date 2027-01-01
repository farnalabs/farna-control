import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
}))

import OnboardingModelStep from '../../components/onboarding/OnboardingModelStep.vue'
import ModelBackendFormFields from '../../components/model-backends/ModelBackendFormFields.vue'
import AppSelect from '../../components/shared/AppSelect.vue'

const presets = {
  items: [
    {
      id: 'openai',
      provider: 'openai',
      display_name: 'OpenAI',
      default_model_id: 'gpt-4o',
      description: 'OpenAI preset',
      api_key_docs_url: 'https://platform.openai.com/api-keys',
      default_params: {},
    },
  ],
  base_url_providers: [],
}

function backend(over: Record<string, unknown> = {}) {
  return {
    id: 'backend-1',
    organisation_id: 'org-1',
    name: 'primary',
    display_name: 'My OpenAI',
    provider: 'openai',
    model_id: 'gpt-4o',
    has_credentials: true,
    status: 'active',
    base_url: null,
    default_params: {},
    visibility: 'org',
    owner_team_id: null,
    tier: 'native',
    fallback_backend_ids: null,
    created_by: 'user-1',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    validation_level: null,
    pipeline_count: 0,
    ...over,
  }
}

const healthy = { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }

function mockApi(options: {
  backends?: Array<Record<string, unknown>>
  listError?: unknown
  listThrows?: unknown
  listBody?: unknown
  health?: Record<string, unknown> | (() => unknown) | undefined
  healthError?: unknown
  healthThrows?: unknown
  create?: unknown
  createError?: unknown
  presets?: unknown
} = {}) {
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends/presets') return { data: options.presets ?? presets, error: undefined }
    if (url === '/api/v1/model-backends') {
      if (options.listThrows) throw options.listThrows
      if (options.listError) return { data: undefined, error: options.listError }
      if (options.listBody !== undefined) return { data: options.listBody, error: undefined }
      return { data: { items: options.backends ?? [], total: (options.backends ?? []).length, page: 1, page_size: 100 }, error: undefined }
    }
    return { data: null, error: undefined }
  })
  postMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends') {
      if (options.createError) return { data: undefined, error: options.createError }
      return { data: options.create ?? backend({ id: 'backend-created', name: 'created', display_name: 'Created Model' }), error: undefined }
    }
    if (url.includes('/health-check')) {
      if (options.healthThrows) throw options.healthThrows
      if (options.healthError) return { data: undefined, error: options.healthError }
      const health = typeof options.health === 'function' ? options.health() : options.health ?? healthy
      return { data: health, error: undefined }
    }
    return { data: null, error: undefined }
  })
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
  await flushPromises()
  await nextTick()
}

function mountStep() {
  return mount(OnboardingModelStep)
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('OnboardingModelStep', () => {
  it('reuses an active backend silently with a compact summary and Change control', async () => {
    mockApi({ backends: [backend()] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-step"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('My OpenAI — OpenAI · gpt-4o')
    expect(wrapper.find('[data-testid="first-run-wizard-model-change"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(false)
    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-1' } },
    })
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
    expect(wrapper.emitted('ready')?.at(-1)).toEqual([{ backendId: 'backend-1', backendName: 'My OpenAI' }])
  })

  it('does not treat saved credentials as healthy until the bounded check passes', async () => {
    let resolveHealth: ((value: unknown) => void) | null = null
    mockApi({ backends: [backend()] })
    postMock.mockImplementation(() => new Promise((resolve) => {
      resolveHealth = resolve
    }))
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="first-run-wizard-model-health-checking"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(false)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])

    resolveHealth!({ data: healthy, error: undefined })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('shows the add form when no suitable backend exists and creates then health-checks it', async () => {
    mockApi({ backends: [], create: backend({ id: 'backend-created', name: 'created', display_name: 'Created Model' }) })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('created')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-secret-value')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-model-submit"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends', expect.objectContaining({
      body: expect.objectContaining({ name: 'created', api_key: 'sk-secret-value' }),
    }))
    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-created' } },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Created Model — OpenAI · gpt-4o')
    expect(JSON.stringify(wrapper.emitted())).not.toContain('sk-secret-value')

    const fields = wrapper.findComponent(ModelBackendFormFields)
    const reactiveForm = fields.props('formData') as { api_key: string }
    wrapper.unmount()
    expect(reactiveForm.api_key).toBe('')
  })

  it('does not reuse a team-private backend and shows the add form', async () => {
    mockApi({ backends: [backend({ visibility: 'team', owner_team_id: 'team-1' })] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', expect.anything())
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('does not reuse a backend without credentials and shows the add form', async () => {
    mockApi({ backends: [backend({ has_credentials: false })] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', expect.anything())
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('ignores a late backend list response after unmount', async () => {
    const pending = deferred<{ data: unknown; error: undefined }>()
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/model-backends/presets') return Promise.resolve({ data: presets, error: undefined })
      if (url === '/api/v1/model-backends') return pending.promise
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    wrapper.unmount()
    pending.resolve({ data: { items: [backend()], total: 1, page: 1, page_size: 100 }, error: undefined })
    await settle()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('ignores a rejected backend list response after unmount', async () => {
    const pending = deferred<never>()
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/model-backends/presets') return Promise.resolve({ data: presets, error: undefined })
      if (url === '/api/v1/model-backends') return pending.promise
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    wrapper.unmount()
    pending.reject(new Error('late failure'))
    await settle()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('does nothing when health retry is requested without a checked backend', async () => {
    mockApi({ backends: [] })
    const wrapper = mountStep()
    await settle()
    const vm = wrapper.vm as unknown as { retryHealth?: () => Promise<void> }
    expect(typeof vm.retryHealth).toBe('function')
    await vm.retryHealth?.()
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', expect.anything())
  })

  it('treats a backend list response with no payload as no configured backends', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presets, error: undefined }
      if (url === '/api/v1/model-backends') return { data: undefined, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-list-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('shows a loading state while the backend list loads', async () => {
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/model-backends/presets') return Promise.resolve({ data: presets, error: undefined })
      if (url === '/api/v1/model-backends') return new Promise(() => {})
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="first-run-wizard-model-loading"]').exists()).toBe(true)
  })

  it('uses an eligible backend that only appears on a later page', async () => {
    mockApi({})
    const firstPage = Array.from({ length: 100 }, (_, index) =>
      backend({ id: `ineligible-${index}`, has_credentials: false }),
    )
    const secondPage = [backend({ id: 'backend-page-2', display_name: 'Page Two Model' })]
    getMock.mockImplementation(async (url: string, options?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/model-backends/presets') return { data: presets, error: undefined }
      if (url === '/api/v1/model-backends') {
        const page = options?.params?.query?.page
        return { data: { items: page === 2 ? secondPage : firstPage, total: 101 }, error: undefined }
      }
      return { data: null, error: undefined }
    })
    mountStep()
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-page-2' } },
    })
  })

  it('retries after a backend list error', async () => {
    mockApi({ listError: { detail: 'list offline' } })
    const wrapper = mountStep()
    await settle()

    const listError = wrapper.find('[data-testid="first-run-wizard-model-list-error"]')
    expect(listError.exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-retry"]').exists()).toBe(true)

    mockApi({ backends: [backend()] })
    await wrapper.find('[data-testid="first-run-wizard-model-retry"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-list-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('My OpenAI — OpenAI · gpt-4o')
  })

  it('surfaces a presets error with a retry control', async () => {
    let presetCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') {
        presetCalls += 1
        if (presetCalls === 1) return { data: undefined, error: { detail: 'presets offline' } }
        return { data: presets, error: undefined }
      }
      if (url === '/api/v1/model-backends') {
        return { data: { items: [], total: 0, page: 1, page_size: 100 }, error: undefined }
      }
      return { data: null, error: undefined }
    })
    postMock.mockResolvedValue({ data: null, error: undefined })
    const wrapper = mountStep()
    await settle()

    const presetsError = wrapper.find('[data-testid="first-run-wizard-presets-error"]')
    expect(presetsError.exists()).toBe(true)
    expect(presetsError.attributes('role')).toBe('alert')
    expect(presetsError.text()).toContain('Could not load the model provider presets.')

    await wrapper.find('[data-testid="first-run-wizard-presets-retry"]').trigger('click')
    await settle()
    expect(presetCalls).toBe(2)
    expect(wrapper.find('[data-testid="first-run-wizard-presets-error"]').exists()).toBe(false)
  })

  it.each([
    ['invalid_credentials', 'rejected these credentials'],
    ['rate_limited', 'rate limiting requests'],
    ['model_not_found', 'does not recognise this model ID'],
    ['unreachable', 'could not be reached'],
    ['timeout', 'did not respond in time'],
    ['unknown', 'model check failed'],
  ])('shows specific recoverable copy for the %s failure reason', async (reasonCode, expectedCopy) => {
    mockApi({
      backends: [backend()],
      health: { status: 'unhealthy', detail: 'provider detail', reason_code: reasonCode, checked_at: '2026-01-01T00:00:00Z' },
    })
    const wrapper = mountStep()
    await settle()

    const error = wrapper.find('[data-testid="first-run-wizard-model-health-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain(expectedCopy)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-retry"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-change"]').exists()).toBe(true)
    expect(error.attributes('role')).toBe('alert')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('retries the health check and becomes ready when the retry passes', async () => {
    let calls = 0
    mockApi({
      backends: [backend()],
      health: () => {
        calls += 1
        return calls === 1
          ? { status: 'unhealthy', detail: '401', reason_code: 'invalid_credentials', checked_at: null }
          : healthy
      },
    })
    const wrapper = mountStep()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-model-health-retry"]').trigger('click')
    await settle()
    expect(calls).toBe(2)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('offers Choose another after a failure and opens the add form', async () => {
    mockApi({
      backends: [backend()],
      health: { status: 'unhealthy', detail: '401', reason_code: 'invalid_credentials', checked_at: null },
    })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-model-health-change"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('lists configured models as choices with provider and model identity and checks the chosen one', async () => {
    mockApi({
      backends: [backend(), backend({ id: 'backend-2', display_name: 'Second Model', provider: 'anthropic', model_id: 'claude' })],
    })
    const wrapper = mountStep()
    await settle()

    const select = wrapper.findComponent(AppSelect)
    expect(select.exists()).toBe(true)
    const options = select.props('options') as Array<{ value: string; label: string }>
    expect(options).toContainEqual({ value: 'backend-1', label: 'My OpenAI — OpenAI · gpt-4o' })
    expect(options).toContainEqual({ value: 'backend-2', label: 'Second Model — anthropic · claude' })

    select.vm.$emit('update:modelValue', 'backend-2')
    await settle()
    expect(postMock).toHaveBeenLastCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-2' } },
    })
  })

  it('shows the truthful not-applicable result and allows continuing without claiming verification', async () => {
    mockApi({
      backends: [backend()],
      health: { status: 'not_applicable', detail: null, reason_code: null, checked_at: null },
    })
    const wrapper = mountStep()
    await settle()

    const notice = wrapper.find('[data-testid="first-run-wizard-model-health-not-applicable"]')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('has not been verified')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('shows a recoverable error when the health check request fails', async () => {
    mockApi({ backends: [backend()] })
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'service unavailable' } })
    const wrapper = mountStep()
    await settle()

    const error = wrapper.find('[data-testid="first-run-wizard-model-health-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('could not be run')
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-retry"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('shows the creation error and does not run a health check when saving fails', async () => {
    mockApi({ backends: [], createError: { detail: 'invalid payload' } })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('created')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-bad')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()

    const formError = wrapper.find('[data-testid="first-run-wizard-model-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.attributes('role')).toBe('alert')
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', expect.anything())
  })

  it('exposes accessible names and live regions with Change as a native button', async () => {
    mockApi({ backends: [backend()] })
    const wrapper = mountStep()
    await settle()

    const section = wrapper.find('[data-testid="first-run-wizard-model-step"]')
    const heading = wrapper.find('#first-run-wizard-model-heading')
    expect(section.attributes('aria-labelledby')).toBe('first-run-wizard-model-heading')
    expect(heading.text()).toBe('Model backend')

    const pass = wrapper.find('[data-testid="first-run-wizard-model-health-pass"]')
    expect(pass.attributes('aria-live')).toBe('polite')

    const change = wrapper.find('[data-testid="first-run-wizard-model-change"]')
    expect(change.element.tagName).toBe('BUTTON')
    expect(change.text()).toBe('Change')
    expect(change.attributes('type')).toBe('button')
    await change.trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(false)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
    expect(wrapper.findComponent(AppSelect).exists()).toBe(true)

    wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'backend-1')
    await settle()
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('clears an unsaved API key from form state on unmount', async () => {
    mockApi({ backends: [] })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-live-secret')
    const fields = wrapper.findComponent(ModelBackendFormFields)
    const reactiveForm = fields.props('formData') as { api_key: string }
    expect(reactiveForm.api_key).toBe('sk-live-secret')

    wrapper.unmount()
    expect(reactiveForm.api_key).toBe('')
  })

  it('does not overwrite a model ID the user typed before presets arrive', async () => {
    let resolvePresets: ((value: unknown) => void) | null = null
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/model-backends/presets') {
        return new Promise((resolve) => { resolvePresets = resolve })
      }
      if (url === '/api/v1/model-backends') {
        return Promise.resolve({ data: { items: [], total: 0, page: 1, page_size: 100 }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('user-model')
    resolvePresets!({ data: presets, error: undefined })
    await settle()
    expect((wrapper.find('[data-testid="first-run-wizard-model-model-id"]').element as HTMLInputElement).value)
      .toBe('user-model')
  })

  it('does not overwrite a display name the user typed before presets arrive', async () => {
    let resolvePresets: ((value: unknown) => void) | null = null
    getMock.mockImplementation((url: string) => {
      if (url === '/api/v1/model-backends/presets') {
        return new Promise((resolve) => { resolvePresets = resolve })
      }
      if (url === '/api/v1/model-backends') {
        return Promise.resolve({ data: { items: [], total: 0, page: 1, page_size: 100 }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-display-name"]').setValue('Typed Name')
    resolvePresets!({ data: presets, error: undefined })
    await settle()
    expect((wrapper.find('[data-testid="first-run-wizard-model-display-name"]').element as HTMLInputElement).value)
      .toBe('Typed Name')
  })

  it('shows localized list error copy when the backend list fails', async () => {
    mockApi({ listError: { detail: 'list offline' } })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-list-error"]').text())
      .toContain('Could not load the configured model backends')
  })

  it('shows the recoverable error when the health check request throws', async () => {
    mockApi({ backends: [backend()], healthThrows: new Error('socket hang up') })
    const wrapper = mountStep()
    await settle()

    const error = wrapper.find('[data-testid="first-run-wizard-model-health-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('could not be run')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('shows the recoverable error when the health check returns no payload', async () => {
    mockApi({ backends: [backend()], health: undefined })
    postMock.mockResolvedValue({ data: undefined, error: undefined })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').exists()).toBe(true)
  })

  it('shows an error and does not become ready when a created backend fails its health check', async () => {
    mockApi({
      backends: [],
      health: { status: 'unhealthy', detail: '401', reason_code: 'invalid_credentials', checked_at: null },
    })
    const wrapper = mountStep()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('created')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-secret')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').text()).toContain('rejected these credentials')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('shows a list error when the backend list request throws', async () => {
    mockApi({ listThrows: new Error('network down') })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-list-error"]').exists()).toBe(true)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('treats a list response with no items array as no configured backends', async () => {
    mockApi({ listBody: {} })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('ignores an unknown backend choice and checks the selected backend only', async () => {
    mockApi({ backends: [backend(), backend({ id: 'backend-2', display_name: 'Second Model' })] })
    const wrapper = mountStep()
    await settle()
    const callsBefore = postMock.mock.calls.length
    const select = wrapper.findComponent(AppSelect)

    select.vm.$emit('update:modelValue', 'missing-id')
    await settle()
    expect(postMock.mock.calls.length).toBe(callsBefore)
  })

  it('resets the backend selection to the chooser after Choose another with several configured models', async () => {
    mockApi({
      backends: [backend(), backend({ id: 'backend-2', display_name: 'Second Model' })],
      health: { status: 'unhealthy', detail: '429', reason_code: 'rate_limited', checked_at: null },
    })
    const wrapper = mountStep()
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-model-health-change"]').trigger('click')
    await settle()
    const select = wrapper.findComponent(AppSelect)
    expect(select.props('modelValue')).toBe('')
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('deduplicates provider choices and falls back to the raw provider id when no preset matches', async () => {
    mockApi({
      backends: [backend({ provider: 'anthropic', model_id: 'claude' })],
      presets: {
        items: [
          presets.items[0],
          { ...presets.items[0], id: 'openai-fast', display_name: 'OpenAI fast', default_model_id: 'gpt-4o-mini' },
        ],
        base_url_providers: [],
      },
    })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.text()).toContain('My OpenAI — anthropic · claude')
  })

  it('renders the add form when presets are empty', async () => {
    mockApi({ backends: [], presets: { items: [], base_url_providers: [] } })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('falls back to the backend name when the display name is blank in the ready payload', async () => {
    mockApi({ backends: [backend({ display_name: '', name: 'fallback-name' })] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.emitted('ready')?.at(-1)).toEqual([{ backendId: 'backend-1', backendName: 'fallback-name' }])
  })

  it('does not reuse a disabled backend and shows the add form instead', async () => {
    mockApi({ backends: [backend({ status: 'disabled' })] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', expect.anything())
  })

  it('treats a backend response without a status field as active', async () => {
    mockApi({ backends: [backend({ status: undefined })] })
    const wrapper = mountStep()
    await settle()

    expect(wrapper.text()).toContain('My OpenAI — OpenAI · gpt-4o')
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([true])
  })

  it('ignores a late healthy response after the user opens Change', async () => {
    const pending = deferred<{ data: unknown; error: undefined }>()
    mockApi({ backends: [backend()] })
    postMock.mockImplementation(() => pending.promise)
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-checking"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-model-change"]').trigger('click')
    await settle()
    pending.resolve({ data: healthy, error: undefined })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-pass"]').exists()).toBe(false)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })

  it('ignores a late failed response after the user opens Change', async () => {
    const pending = deferred<{ data: unknown; error: undefined }>()
    mockApi({ backends: [backend()] })
    postMock.mockImplementation(() => pending.promise)
    const wrapper = mountStep()
    await nextTick()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="first-run-wizard-model-change"]').trigger('click')
    await settle()
    pending.reject(new Error('late failure'))
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-health-error"]').exists()).toBe(false)
    expect(wrapper.emitted('update:ready')?.at(-1)).toEqual([false])
  })
})

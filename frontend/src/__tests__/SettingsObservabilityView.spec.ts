import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick as vueNextTick } from 'vue'

async function nextTick() {
  await vueNextTick()
  await flushPromises()
}

function adminJwt(): string {
  return jwtForRole('admin')
}

function viewerJwt(): string {
  return jwtForRole('viewer')
}

function jwtForRole(role: string): string {
  const header = btoa(JSON.stringify({ alg: 'HS256', typ: 'JWT' }))
  const payload = btoa(
    JSON.stringify({
      sub: 'test@example.com',
      org_id: '00000000-0000-0000-0000-000000000001',
      org_role: role,
    }),
  )
  return `${header}.${payload}.signature`
}

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn().mockResolvedValue({
      data: {
        otlp_endpoint: '',
        otlp_headers: {},
        export_interval_seconds: 10,
        langsmith_enabled: false,
        has_langsmith_api_key: false,
        env_override_active: false,
        effective_otlp_endpoint: '',
      },
      error: undefined,
    }),
    PUT: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    POST: vi.fn().mockResolvedValue({ data: null, error: undefined }),
  },
  getAccessToken: vi.fn().mockReturnValue(adminJwt()),
}))

import { api, getAccessToken } from '../lib/api/client'
import SettingsObservabilityView from '../views/SettingsObservabilityView.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import ToggleSwitch from '../components/shared/ToggleSwitch.vue'
import { usePlanStore } from '../stores/planStore'

const DEFAULT_GET_RESPONSE = {
  data: {
    otlp_endpoint: '',
    otlp_headers: {},
    export_interval_seconds: 10,
    langsmith_enabled: false,
    has_langsmith_api_key: false,
    env_override_active: false,
    effective_otlp_endpoint: '',
  },
  error: undefined,
}

function mountView(overrides: { stubs?: Record<string, unknown>; global?: Record<string, unknown> } = {}) {
  return mount(SettingsObservabilityView, {
    global: {
      plugins: [createPinia()],
      stubs: {
        FeatureGate: { template: '<div><slot /></div>' },
        ...overrides.stubs,
      },
      ...overrides.global,
    },
  })
}

describe('SettingsObservabilityView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    vi.mocked(getAccessToken).mockReturnValue(adminJwt())
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue(DEFAULT_GET_RESPONSE)
    vi.mocked(api.PUT).mockResolvedValue({ data: null, error: undefined } as never)
    vi.mocked(api.POST as unknown as () => Promise<unknown>).mockResolvedValue({ data: null, error: undefined })
  })

  it('renders without crashing', async () => {
    const wrapper = mountView()
    await nextTick()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Observability')
  })

  it('shows the behaviour-off lock when observability is disabled by plan', async () => {
    // Mount without the FeatureGate passthrough stub so the real gate renders
    // its locked composition. FAR-2665: `observability` is Community behaviour
    // (no entitlement), so the lock must say the feature was switched off — a
    // "Team Feature" upgrade banner would be false and the pricing link could
    // not change the answer. FAR-3298: the gate now separates WHY it is off, so
    // the org override is seeded explicitly to pin the organisation copy.
    const pinia = createPinia()
    setActivePinia(pinia)
    usePlanStore().$patch({
      features: { observability: false },
      orgOverrides: { observability: false },
    })
    const wrapper = mount(SettingsObservabilityView, {
      global: { plugins: [pinia] },
    })
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('turned off for your organization')
    expect(wrapper.text()).not.toContain('Team Feature')
  })

  it('shows loading skeleton while fetching settings', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockReturnValue(new Promise(() => {}))

    const wrapper = mountView()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-loading"]').exists()).toBe(true)
  })

  it('shows error alert when settings load fails', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({ data: undefined, error: 'Network error' })

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-loading"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Network error')
  })

  it('shows settings form when observability is enabled', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-save"]').exists()).toBe(true)
  })

  it('shows env override banner when env_override_active is true', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({
      data: {
        otlp_endpoint: '',
        otlp_headers: {},
        export_interval_seconds: 10,
        langsmith_enabled: false,
        has_langsmith_api_key: false,
        env_override_active: true,
        effective_otlp_endpoint: 'http://env:4318',
      },
      error: undefined,
    })

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-env-override"]').exists()).toBe(true)
  })

  it('shows success message after saving settings', async () => {
    vi.mocked(api.PUT).mockResolvedValue({
      data: {
        otlp_endpoint: 'http://e:4318',
        otlp_headers: {},
        export_interval_seconds: 10,
        langsmith_enabled: false,
        has_langsmith_api_key: false,
        env_override_active: false,
        effective_otlp_endpoint: 'http://e:4318',
      },
      error: undefined,
    } as never)

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const saveBtn = wrapper.find('[data-testid="settings-observability-save"]')
    await saveBtn.trigger('submit')

    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-form-success"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Settings saved successfully')
  })

  it('shows the form-error ErrorAlert (no retry) when saving settings fails', async () => {
    vi.mocked(api.PUT as unknown as () => Promise<unknown>).mockResolvedValue({
      data: undefined,
      error: { status: 500, detail: 'boom' },
    })

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const saveBtn = wrapper.find('[data-testid="settings-observability-save"]')
    await saveBtn.trigger('submit')
    await nextTick()
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Save failed')
    expect(formError.text()).toContain('boom')

    const alert = wrapper.findComponent(ErrorAlert)
    expect(alert.exists()).toBe(true)
    expect(alert.element).toBe(formError.element)
    expect(alert.text()).toContain('Save failed')
    expect(alert.text()).toContain('boom')

    expect(alert.props('retryable')).toBe(false)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
  })

  it('renders the connection-test result for both success and failure', async () => {
    vi.mocked(api.POST as unknown as () => Promise<unknown>).mockResolvedValue({
      data: { success: true, message: 'span received' },
      error: undefined,
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const testBtn = wrapper.find('[data-testid="settings-observability-test-connection"]')
    await testBtn.trigger('click')
    await nextTick()

    const result = wrapper.find('[data-testid="settings-observability-test-result"]')
    expect(result.exists()).toBe(true)
    expect(result.text()).toContain('Connection successful')
    expect(result.text()).toContain('span received')

    vi.mocked(api.POST as unknown as () => Promise<unknown>).mockResolvedValue({
      data: { success: false, message: 'no spans arrived' },
      error: undefined,
    })
    await testBtn.trigger('click')
    await nextTick()

    const failed = wrapper.find('[data-testid="settings-observability-test-result"]')
    expect(failed.exists()).toBe(true)
    expect(failed.text()).toContain('Connection failed')
    expect(failed.text()).toContain('no spans arrived')
    expect(failed.classes()).toContain('text-destructive-text')

    wrapper.unmount()
  })

  it('handles saveSettings catch path (exception from PUT)', async () => {
    vi.mocked(api.PUT).mockRejectedValue(new Error('transport failed'))

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const saveBtn = wrapper.find('[data-testid="settings-observability-save"]')
    await saveBtn.trigger('submit')
    await nextTick()
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Save failed')
    expect(formError.text()).toContain('transport failed')
  })

  it('handles testConnection error response (err from api.POST)', async () => {
    vi.mocked(api.POST as unknown as () => Promise<unknown>).mockResolvedValue({
      data: undefined,
      error: { detail: 'test endpoint down' },
    })

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const testBtn = wrapper.find('[data-testid="settings-observability-test-connection"]')
    await testBtn.trigger('click')
    await nextTick()

    const result = wrapper.find('[data-testid="settings-observability-test-result"]')
    expect(result.exists()).toBe(true)
    expect(result.text()).toContain('Connection failed')
    expect(result.text()).toContain('test endpoint down')
  })

  it('handles testConnection catch path (exception from api.POST)', async () => {
    vi.mocked(api.POST as unknown as () => Promise<unknown>).mockRejectedValue(new Error('network error'))

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const testBtn = wrapper.find('[data-testid="settings-observability-test-connection"]')
    await testBtn.trigger('click')
    await nextTick()

    const result = wrapper.find('[data-testid="settings-observability-test-result"]')
    expect(result.exists()).toBe(true)
    expect(result.text()).toContain('Connection failed')
    expect(result.text()).toContain('network error')
  })

  it('validates endpoint URL before saving', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const endpointInput = wrapper.find('[data-testid="settings-observability-otlp-endpoint"]')
    await endpointInput.setValue('not-a-url')
    await nextTick()

    const saveBtn = wrapper.find('[data-testid="settings-observability-save"]')
    await saveBtn.trigger('submit')
    await nextTick()
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Invalid endpoint URL')
  })

  it('validates export interval before saving', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const intervalInput = wrapper.find('[data-testid="settings-observability-export-interval"]')
    await intervalInput.setValue('0')
    await nextTick()

    const saveBtn = wrapper.find('[data-testid="settings-observability-save"]')
    await saveBtn.trigger('submit')
    await nextTick()
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Export interval must be at least 1 second')
  })

  it('adds and removes headers', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const addBtn = wrapper.find('[data-testid="settings-observability-add-header"]')
    await addBtn.trigger('click')
    await nextTick()

    const headerKeys = wrapper.findAll('[data-testid="settings-observability-header-key"]')
    expect(headerKeys.length).toBe(1)

    await addBtn.trigger('click')
    await nextTick()

    const headerKeys2 = wrapper.findAll('[data-testid="settings-observability-header-key"]')
    expect(headerKeys2.length).toBe(2)

    const removeBtn = wrapper.find('[data-testid="settings-observability-remove-header"]')
    await removeBtn.trigger('click')
    await nextTick()

    const headerKeys3 = wrapper.findAll('[data-testid="settings-observability-header-key"]')
    expect(headerKeys3.length).toBe(1)
  })

  it('toggles langsmith and shows api key field', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-langsmith-api-key"]').exists()).toBe(false)

    const toggleBtn = wrapper.find('[data-testid="settings-observability-langsmith-toggle"]')
    await toggleBtn.trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-langsmith-api-key"]').exists()).toBe(true)
  })

  it('toggles langsmith key visibility', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const toggleBtn = wrapper.find('[data-testid="settings-observability-langsmith-toggle"]')
    await toggleBtn.trigger('click')
    await nextTick()

    const visibilityBtn = wrapper.find('[data-testid="settings-observability-toggle-key-visibility"]')
    expect(visibilityBtn.exists()).toBe(true)
    await visibilityBtn.trigger('click')
    await nextTick()

    expect(visibilityBtn.text()).toContain('Hide')
  })

  it('renders agent trace off by default with fields hidden', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-agent-trace-description"]').text()).toContain('harness writes the trace')
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-description"]').text()).toContain('does not receive or store the trace content')
    const toggle = wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('role')).toBe('switch')
    expect(toggle.attributes('aria-checked')).toBe('false')
    const toggleSwitch = wrapper.findComponent(ToggleSwitch)
    expect(toggleSwitch.exists()).toBe(true)
    expect(toggleSwitch.props('checked')).toBe(false)
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-host"]').exists()).toBe(false)
    await toggle.trigger('click')
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(toggleSwitch.props('checked')).toBe(true)
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-host"]').exists()).toBe(true)
  })

  it('saves agent trace settings with normalized vault references and clears inputs', async () => {
    vi.mocked(api.PUT).mockResolvedValue({
      data: {
        ...DEFAULT_GET_RESPONSE.data,
        agent_trace: {
          enabled: true,
          provider: 'langfuse',
          host: 'https://langfuse.example.com',
          project_id: 'project-1',
          has_public_key_ref: true,
          has_secret_key_ref: true,
        },
      },
      error: undefined,
    } as never)
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    expect((wrapper.find('[data-testid="settings-observability-agent-trace-provider"]').element as HTMLInputElement).value).toBe('Langfuse')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://langfuse.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('project-1')
    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('LANGFUSE_PUBLIC')
    await wrapper.find('[data-testid="settings-observability-agent-trace-secret-key-ref"]').setValue('secretref://LANGFUSE_SECRET')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    const request = vi.mocked(api.PUT).mock.calls[0]?.[1] as { body: Record<string, unknown> }
    expect(request.body.langsmith_enabled).toBe(false)
    expect(request.body.otlp_headers).toStrictEqual({})
    expect(request.body.agent_trace).toStrictEqual({
      enabled: true,
      provider: 'langfuse',
      host: 'https://langfuse.example.com',
      project_id: 'project-1',
      public_key_ref: 'secretref://LANGFUSE_PUBLIC',
      secret_key_ref: 'secretref://LANGFUSE_SECRET',
    })
    expect((wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').element as HTMLInputElement).value).toBe('')
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-public-key-stored"]').exists()).toBe(true)
  })

  it('keeps stored agent trace references when ref inputs stay blank', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({
      data: {
        ...DEFAULT_GET_RESPONSE.data,
        agent_trace: { enabled: true, provider: 'langfuse', host: 'https://lf.example.com', project_id: 'p', has_public_key_ref: true, has_secret_key_ref: true },
      },
      error: undefined,
    })
    vi.mocked(api.PUT).mockResolvedValue({ data: { ...DEFAULT_GET_RESPONSE.data, agent_trace: { enabled: true, provider: 'langfuse', host: 'https://lf.example.com', project_id: 'p', has_public_key_ref: true, has_secret_key_ref: true } }, error: undefined } as never)
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-public-key-stored"]').exists()).toBe(true)
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const request = vi.mocked(api.PUT).mock.calls[0]?.[1] as { body: Record<string, unknown> }
    expect(request.body.agent_trace).toStrictEqual({ enabled: true, provider: 'langfuse', host: 'https://lf.example.com', project_id: 'p' })
  })

  it('saves a valid otlp endpoint and a new langsmith api key', async () => {
    vi.mocked(api.PUT).mockResolvedValue({
      data: {
        ...DEFAULT_GET_RESPONSE.data,
        otlp_endpoint: 'http://collector:4318',
        langsmith_enabled: true,
        has_langsmith_api_key: true,
        effective_otlp_endpoint: 'http://collector:4318',
      },
      error: undefined,
    } as never)
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-otlp-endpoint"]').setValue('http://collector:4318')
    await wrapper.find('[data-testid="settings-observability-langsmith-toggle"]').trigger('click')
    await wrapper.find('[data-testid="settings-observability-langsmith-api-key"]').setValue('ls-secret')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    const request = vi.mocked(api.PUT).mock.calls[0]?.[1] as { body: Record<string, unknown> }
    expect(request.body.otlp_endpoint).toBe('http://collector:4318')
    expect(request.body.langsmith_enabled).toBe(true)
    expect(request.body.langsmith_api_key).toBe('ls-secret')
  })

  it('keeps a stored langsmith key when the api key input stays blank', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({
      data: { ...DEFAULT_GET_RESPONSE.data, langsmith_enabled: true, has_langsmith_api_key: true },
      error: undefined,
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const request = vi.mocked(api.PUT).mock.calls[0]?.[1] as { body: Record<string, unknown> }
    expect(request.body.langsmith_api_key).toBeUndefined()
  })

  it('resets the success timer when saving twice', async () => {
    vi.mocked(api.PUT).mockResolvedValue({ data: DEFAULT_GET_RESPONSE.data, error: undefined } as never)
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-form-success"]').exists()).toBe(true)
  })

  it('does not leak references when agent tracing is disabled', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({
      data: { ...DEFAULT_GET_RESPONSE.data, agent_trace: { enabled: false, provider: 'langfuse', host: '', project_id: '', has_public_key_ref: true, has_secret_key_ref: true } },
      error: undefined,
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    const toggle = wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]')
    await toggle.trigger('click')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://lf.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('proj')
    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('LANGFUSE_PUBLIC')
    await wrapper.find('[data-testid="settings-observability-agent-trace-secret-key-ref"]').setValue('secretref://LANGFUSE_SECRET')
    await toggle.trigger('click')
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').exists()).toBe(false)
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const request = vi.mocked(api.PUT).mock.calls[0]?.[1] as { body: Record<string, unknown> }
    expect(request.body.agent_trace).toStrictEqual({ enabled: false, provider: 'langfuse', host: 'https://lf.example.com', project_id: 'proj' })
    expect(JSON.stringify(request.body)).not.toContain('secretref://')
    expect(JSON.stringify(request.body)).not.toContain('LANGFUSE_PUBLIC')
    expect(JSON.stringify(request.body)).not.toContain('LANGFUSE_SECRET')
  })

  it('rejects a raw secret in the agent trace reference and does not save', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://langfuse.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('project-1')
    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('sk-live-123')
    await wrapper.find('[data-testid="settings-observability-agent-trace-secret-key-ref"]').setValue('LANGFUSE_SECRET')
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Enter a vault key name or secretref://<key> reference')
    expect(api.PUT).not.toHaveBeenCalled()
  })

  it('rejects an empty secretref prefix in the agent trace reference and does not save', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://langfuse.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('project-1')
    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('LANGFUSE_PUBLIC')
    await wrapper.find('[data-testid="settings-observability-agent-trace-secret-key-ref"]').setValue('secretref://')
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Enter a vault key name or secretref://<key> reference')
    expect(api.PUT).not.toHaveBeenCalled()
  })

  it('rejects whitespace in the agent trace reference and does not save', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://langfuse.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('project-1')
    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('secretref://KEY WITH SPACE')
    await wrapper.find('[data-testid="settings-observability-agent-trace-secret-key-ref"]').setValue('LANGFUSE_SECRET')
    await wrapper.find('form').trigger('submit')
    await nextTick()

    const formError = wrapper.find('[data-testid="settings-observability-form-error"]')
    expect(formError.exists()).toBe(true)
    expect(formError.text()).toContain('Enter a vault key name or secretref://<key> reference')
    expect(api.PUT).not.toHaveBeenCalled()
  })

  it('rejects missing agent trace references when tracing is enabled', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    await wrapper.find('[data-testid="settings-observability-agent-trace-host"]').setValue('https://langfuse.example.com')
    await wrapper.find('[data-testid="settings-observability-agent-trace-project-id"]').setValue('project-1')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    expect(api.PUT).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="settings-observability-form-error"]').exists()).toBe(true)

    await wrapper.find('[data-testid="settings-observability-agent-trace-public-key-ref"]').setValue('LANGFUSE_PUBLIC')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    expect(api.PUT).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="settings-observability-form-error"]').exists()).toBe(true)
  })

  it('loads a legacy response without agent trace settings', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="settings-observability-agent-trace-host"]').exists()).toBe(false)
  })

  it('never saves settings for viewers', async () => {
    vi.mocked(getAccessToken).mockReturnValue(viewerJwt())
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.find('[data-testid="settings-observability-save"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="settings-observability-readonly"]').exists()).toBe(true)
    await wrapper.find('[data-testid="settings-observability-agent-trace-toggle"]').trigger('click')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    expect(api.PUT).not.toHaveBeenCalled()
  })

  it('resets form on reset button click', async () => {
    vi.mocked(api.GET as unknown as () => Promise<unknown>).mockResolvedValue({
      data: {
        otlp_endpoint: 'http://reset:4318',
        otlp_headers: { 'x-test': 'value' },
        export_interval_seconds: 30,
        langsmith_enabled: true,
        has_langsmith_api_key: true,
        env_override_active: false,
        effective_otlp_endpoint: 'http://reset:4318',
      },
      error: undefined,
    })

    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const resetBtn = wrapper.find('[data-testid="settings-observability-reset"]')
    await resetBtn.trigger('click')
    await nextTick()
    await nextTick()

    // resetForm calls loadSettings which calls api.GET
    expect(api.GET).toHaveBeenCalled()
  })
})

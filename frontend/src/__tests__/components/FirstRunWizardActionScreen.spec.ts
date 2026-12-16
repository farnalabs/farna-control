import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
}))

import FirstRunWizardActionScreen from '../../components/onboarding/FirstRunWizardActionScreen.vue'
import ModelBackendFormFields from '../../components/model-backends/ModelBackendFormFields.vue'
import AppSelect from '../../components/shared/AppSelect.vue'

const presetsResponse = {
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
    {
      id: 'openai-fast',
      provider: 'openai',
      display_name: 'OpenAI fast',
      default_model_id: 'gpt-4o-mini',
      description: 'OpenAI fast preset',
      api_key_docs_url: 'https://platform.openai.com/api-keys',
      default_params: {},
    },
  ],
  base_url_providers: [],
}

const existingBackend = {
  id: 'backend-1',
  name: 'backend-one',
  display_name: 'My Anthropic',
  provider: 'anthropic',
  model_id: 'claude',
  visibility: 'org',
  status: 'active',
  tier: 'native',
  default_params: {},
  base_url: null,
}

const createdBackend = {
  ...existingBackend,
  id: 'backend-2',
  name: 'my-backend',
  display_name: 'My Model Backend',
}

function mountScreen(over: Record<string, unknown> = {}) {
  return mount(FirstRunWizardActionScreen, {
    props: {
      modelBackendConfigured: false,
      runnerReadiness: { state: 'ready', runner: 'bundled-runner', reason: null, fix: null, required_for_first_run: false },
      dismissing: false,
      dismissError: null,
      spec: 'Explain the first run.',
      ...over,
    },
  })
}

async function settle() {
  await nextTick()
  await flushPromises()
  await nextTick()
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
    if (url === '/api/v1/model-backends') return { data: { total: 1, items: [existingBackend] }, error: undefined }
    return { data: null, error: undefined }
  })
  postMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends') return { data: createdBackend, error: undefined }
    return { data: null, error: undefined }
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('FirstRunWizardActionScreen', () => {
  it('renders the concept strip with an honest runner fact for every runner state', async () => {
    const notReady = mountScreen({
      runnerReadiness: { state: 'not_ready', runner: null, reason: 'engine unreachable', fix: 'start it', required_for_first_run: false },
    })
    await settle()
    expect(notReady.find('[data-testid="first-run-wizard-concept-runner"]').attributes('data-runner-state')).toBe('not_ready')
    expect(notReady.find('[data-testid="first-run-wizard-runner-fact"]').text()).toContain('engine unreachable')
    expect(notReady.find('[data-testid="first-run-wizard-runner-fact"]').text()).not.toMatch(/ready/i)

    const unknown = mountScreen({
      runnerReadiness: { state: 'unknown', runner: 'bundled-runner', reason: 'probe stale', fix: 'recheck', required_for_first_run: false },
    })
    await settle()
    expect(unknown.find('[data-testid="first-run-wizard-concept-runner"]').attributes('data-runner-state')).toBe('unknown')
    expect(unknown.find('[data-testid="first-run-wizard-runner-fact"]').text()).toContain('probe stale')
    expect(unknown.find('[data-testid="first-run-wizard-runner-fact"]').text()).not.toMatch(/ready/i)

    const missing = mountScreen({ runnerReadiness: null })
    await settle()
    expect(missing.find('[data-testid="first-run-wizard-concept-runner"]').attributes('data-runner-state')).toBe('unknown')
    expect(missing.find('[data-testid="first-run-wizard-runner-fact"]').text()).not.toMatch(/ready/i)
  })

  it('renders the translated concept strip aria-label', async () => {
    const wrapper = mountScreen()
    await settle()
    const strip = wrapper.find('[data-testid="first-run-wizard-concept-strip"]')
    expect(strip.attributes('aria-label')).toBe('What this first run uses')
    expect(strip.attributes('aria-label')).not.toContain('$t(')
  })

  it('shows the ready runner fact and the pipeline summary', async () => {
    const wrapper = mountScreen()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-runner-fact"]').text()).toContain('bundled-runner')
    expect(wrapper.find('[data-testid="first-run-wizard-pipeline-summary"]').text()).toContain('Simplest Workflow')
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Not configured')
  })

  it('passes provider options derived from the curated presets endpoint to the shared form', async () => {
    const wrapper = mountScreen()
    await settle()
    const providerSelect = wrapper.findAllComponents(AppSelect)[0]
    const options = providerSelect.props('options') as Array<{ value: string; label: string }>
    expect(options).toContainEqual({ value: 'openai', label: 'OpenAI' })
    expect(options.filter(option => option.value === 'openai')).toHaveLength(1)
    expect(options.some(option => option.value === 'anthropic')).toBe(false)
    expect((wrapper.find('[data-testid="first-run-wizard-model-model-id"]').element as HTMLInputElement).value).toBe('gpt-4o')
  })

  it('covers the runner ready-without-name and default reason fallbacks', async () => {
    const ready = mountScreen({ runnerReadiness: { state: 'ready', runner: null, reason: null, fix: null, required_for_first_run: false } })
    await settle()
    expect(ready.find('[data-testid="first-run-wizard-runner-fact"]').text()).toBe('Runner ready')

    const notReady = mountScreen({ runnerReadiness: { state: 'not_ready', runner: null, reason: null, fix: null, required_for_first_run: false } })
    await settle()
    expect(notReady.find('[data-testid="first-run-wizard-runner-fact"]').text()).toContain('no Docker engine endpoint is configured')

    const unknown = mountScreen({ runnerReadiness: { state: 'unknown', runner: null, reason: null, fix: null, required_for_first_run: false } })
    await settle()
    expect(unknown.find('[data-testid="first-run-wizard-runner-fact"]').text()).toContain('no fresh health probe has reported yet')
  })

  it('disables Run it when the spec is empty', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true, spec: '   ' })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeDefined()
  })

  it('falls back to the generic configured summary when the existing backend cannot be read', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: undefined, error: { detail: 'unavailable' } }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.text()).toContain('Model backend configured')

    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') throw new Error('backend lookup failed')
      return { data: null, error: undefined }
    })
    const thrown = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(thrown.text()).toContain('Model backend configured')
  })

  it('falls back to the backend name when display_name is blank', async () => {
    postMock.mockResolvedValue({ data: { ...createdBackend, display_name: '', name: 'fallback-name' }, error: undefined })
    const wrapper = mountScreen()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('fallback-name')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-key')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendName: 'fallback-name' }]])
  })

  it('handles a backends list response without items', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0 }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.text()).toContain('Model backend configured')
  })

  it('only creates the backend when configured is false and the form is complete', async () => {
    const wrapper = mountScreen()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-provider"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-spec-input"]').setValue('')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeDefined()
  })

  it('retries loading presets after a presets error', async () => {
    let presetsCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') {
        presetsCalls += 1
        if (presetsCalls === 1) return { data: undefined, error: { detail: 'presets offline' } }
        return { data: presetsResponse, error: undefined }
      }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen()
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-presets-error"]').exists()).toBe(true)
    await wrapper.find('[data-testid="first-run-wizard-presets-retry"]').trigger('click')
    await settle()
    expect(presetsCalls).toBe(2)
    expect(wrapper.find('[data-testid="first-run-wizard-presets-error"]').exists()).toBe(false)
  })

  it('shows a collapsed summary with Change when a backend is already configured', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
    expect(wrapper.find('[data-testid="first-run-wizard-model-change"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Model backend configured: My Anthropic')
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-model-change"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('falls back to the backend name for the configured summary when display_name is blank', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') {
        return { data: { total: 1, items: [{ ...existingBackend, display_name: '', name: 'Fallback Existing' }] }, error: undefined }
      }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.text()).toContain('Model backend configured: Fallback Existing')
  })

  it('creates the model backend on Run it and emits only the display name', async () => {
    const wrapper = mountScreen()
    await settle()
    const runButton = wrapper.find('[data-testid="first-run-wizard-run"]')
    expect(runButton.attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('my-backend')
    await wrapper.find('[data-testid="first-run-wizard-model-display-name"]').setValue('My Model Backend')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-secret-key')
    await nextTick()
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends', expect.objectContaining({
      body: expect.objectContaining({ name: 'my-backend', display_name: 'My Model Backend', api_key: 'sk-secret-key' }),
    }))
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendName: 'My Model Backend' }]])
    expect(JSON.stringify(wrapper.emitted('run'))).not.toContain('sk-secret-key')
  })

  it('runs directly against an already-configured backend without creating another', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(postMock).not.toHaveBeenCalled()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendName: 'My Anthropic' }]])
  })

  it('keeps the api key out of emitted events and zeros it from the form state on exit', async () => {
    const wrapper = mountScreen()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-live-secret')
    await nextTick()
    const fields = wrapper.findComponent(ModelBackendFormFields)
    const reactiveForm = fields.props('formData') as { api_key: string }
    expect(reactiveForm.api_key).toBe('sk-live-secret')
    expect(JSON.stringify(wrapper.emitted())).not.toContain('sk-live-secret')

    wrapper.unmount()
    expect(reactiveForm.api_key).toBe('')
  })

  it('emits spec updates from the editable input and emits dismiss from Skip for now', async () => {
    const wrapper = mountScreen()
    await settle()
    const specInput = wrapper.find('[data-testid="first-run-wizard-spec-input"]')
    await specInput.setValue('Updated spec text')
    expect(wrapper.emitted('update:spec')).toEqual([['Updated spec text']])

    await wrapper.find('[data-testid="first-run-wizard-skip"]').trigger('click')
    expect(wrapper.emitted('dismiss')).toHaveLength(1)
  })

  it('shows the dismiss error and disables actions while dismissing', async () => {
    const wrapper = mountScreen({ dismissing: true, dismissError: 'Could not dismiss' })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-skip"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="first-run-wizard-dismiss-error"]').text()).toContain('Could not dismiss')
  })

  it('shows the form error when creating the backend fails and does not emit run', async () => {
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'bad key' } })
    const wrapper = mountScreen()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('my-backend')
    await wrapper.find('[data-testid="first-run-wizard-model-display-name"]').setValue('My Model Backend')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-bad')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-error"]').exists()).toBe(true)
    expect(wrapper.emitted('run')).toBeUndefined()
  })
})

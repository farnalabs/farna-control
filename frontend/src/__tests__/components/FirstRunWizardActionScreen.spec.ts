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
  has_credentials: true,
  visibility: 'org',
  status: 'active',
  tier: 'native',
  default_params: {},
  base_url: null,
}

const healthy = { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }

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
    if (url.includes('/health-check')) return { data: healthy, error: undefined }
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
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
  })

  it('passes provider options derived from the curated presets endpoint to the shared form', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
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

  it('reuses an active backend silently and shows its summary with a choice when several are configured', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') {
        return {
          data: {
            total: 2,
            items: [existingBackend, { ...existingBackend, id: 'backend-3', display_name: 'Another Backend' }],
          },
          error: undefined,
        }
      }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-backend-choice"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('My Anthropic — anthropic · claude')
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
  })

  it('falls back to the backend name when display_name is blank', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') {
        return { data: { ...createdBackend, display_name: '', name: 'fallback-name' }, error: undefined }
      }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('fallback-name')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-key')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-2', modelBackendName: 'fallback-name' }]])
  })

  it('does not report the model configured until the bounded health check passes', async () => {
    let resolveHealth: ((value: unknown) => void) | null = null
    postMock.mockImplementation(() => new Promise((resolve) => {
      resolveHealth = resolve
    }))
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Not configured')
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeDefined()

    resolveHealth!({ data: healthy, error: undefined })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()
  })

  it('shows the shared form only when no active backend exists and disables Run for an empty spec', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ spec: '' })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-provider"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeDefined()
  })

  it('retries loading the backend list after a list error', async () => {
    let listCalls = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') {
        listCalls += 1
        if (listCalls === 1) return { data: undefined, error: { detail: 'list offline' } }
        return { data: { total: 1, items: [existingBackend] }, error: undefined }
      }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen()
    await settle()
    const error = wrapper.find('[data-testid="first-run-wizard-model-list-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Could not load the configured model backends.')
    await wrapper.find('[data-testid="first-run-wizard-model-retry"]').trigger('click')
    await settle()
    expect(listCalls).toBe(2)
    expect(wrapper.find('[data-testid="first-run-wizard-model-list-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('My Anthropic — anthropic · claude')
  })

  it('shows a collapsed summary with Change when a backend is already configured', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
    expect(wrapper.find('[data-testid="first-run-wizard-model-change"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-presets-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(false)

    await wrapper.find('[data-testid="first-run-wizard-model-change"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(true)
  })

  it('emits the selected active backend id and name when an already-configured backend is used', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-1', modelBackendName: 'My Anthropic' }]])
  })

  it('saves and health-checks a new backend before Run emits its id and display name', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen()
    await settle()
    const runButton = wrapper.find('[data-testid="first-run-wizard-run"]')
    expect(runButton.attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('my-backend')
    await wrapper.find('[data-testid="first-run-wizard-model-display-name"]').setValue('My Model Backend')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-secret-key')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends', expect.objectContaining({
      body: expect.objectContaining({ name: 'my-backend', display_name: 'My Model Backend', api_key: 'sk-secret-key' }),
    }))
    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-2' } },
    })
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()

    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-2', modelBackendName: 'My Model Backend' }]])
    expect(JSON.stringify(wrapper.emitted('run'))).not.toContain('sk-secret-key')
  })

  it('runs directly against an already-configured backend without creating another', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/model-backends', expect.anything())
    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends/{backend_id}/health-check', {
      params: { path: { backend_id: 'backend-1' } },
    })
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-1', modelBackendName: 'My Anthropic' }]])
  })

  it('keeps the api key out of emitted events and zeros it from the form state on exit', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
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
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
      return { data: null, error: undefined }
    })
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'bad key' } })
    const wrapper = mountScreen()
    await settle()
    await wrapper.find('[data-testid="first-run-wizard-model-name"]').setValue('my-backend')
    await wrapper.find('[data-testid="first-run-wizard-model-display-name"]').setValue('My Model Backend')
    await wrapper.find('[data-testid="first-run-wizard-model-model-id"]').setValue('gpt-4o')
    await wrapper.find('[data-testid="first-run-wizard-model-api-key"]').setValue('sk-bad')
    await nextTick()
    await wrapper.find('[data-testid="first-run-wizard-model-submit"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-model-error"]').exists()).toBe(true)
    expect(wrapper.emitted('run')).toBeUndefined()
  })

  it('shows discovered commands with provenance when the repository probe passes', async () => {
    const observed = (field: string, value: string) => ({
      field,
      provenance_class: 'observed',
      value,
      method: null,
      author: null,
      reason: null,
    })
    const command = (role: string, text: string, evidence: Array<{ field: string, provenance_class: string, value: string, method: null, author: null, reason: null }>) => ({
      role,
      command: text,
      provenance: {
        field: `${role}_command`,
        provenance_class: 'derived',
        value: text,
        method: 'repository_probe.python-uv-pytest.v1',
        author: null,
        reason: null,
      },
      evidence,
    })
    const probePass = {
      outcome: 'pass',
      stack_id: 'python-uv-pytest',
      stack_name: 'Python with uv and pytest',
      reason_code: null,
      reason: null,
      commands: [
        command('toolchain', 'uv sync --frozen', [observed('toolchain.uv.lock', 'uv.lock present')]),
        command('test', 'uv run pytest', [observed('test.pytest.dependency', 'pyproject.toml declares the pytest dependency')]),
        command('lint', 'uv run ruff check .', [observed('lint.ruff.pyproject', 'pyproject.toml declares [tool.ruff]')]),
      ],
      evidence: [observed('toolchain.uv.lock', 'uv.lock present')],
    }
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') return { data: probePass, error: undefined }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-repository-check"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/onboarding/repository-probe', expect.objectContaining({
      body: { stack_id: 'python-uv-pytest', repository_path: '/srv/demo' },
    }))
    const pass = wrapper.find('[data-testid="first-run-wizard-repository-pass"]')
    expect(pass.exists()).toBe(true)
    expect(pass.text()).toContain('Python with uv and pytest')
    const commands = wrapper.find('[data-testid="first-run-wizard-repository-commands"]')
    expect(commands.text()).toContain('uv sync --frozen')
    expect(commands.text()).toContain('uv run pytest')
    expect(commands.text()).toContain('uv run ruff check .')
    expect(commands.text()).toContain('Derived')
    expect(commands.text()).toContain('repository_probe.python-uv-pytest.v1')
    expect(commands.text()).toContain('uv.lock present')
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()
  })

  it('stops the wizard and shows the decline reason when the repository probe declines', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') {
        return {
          data: {
            outcome: 'decline',
            stack_id: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            reason_code: 'repository_unrecognised',
            reason: 'The repository has no pyproject.toml, so it does not match the Python with uv and pytest stack.',
            commands: [],
            evidence: [],
          },
          error: undefined,
        }
      }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/unknown')
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()

    expect(postMock).toHaveBeenCalledWith('/api/v1/onboarding/repository-probe', expect.objectContaining({
      body: { stack_id: 'python-uv-pytest', repository_path: '/srv/unknown' },
    }))
    const decline = wrapper.find('[data-testid="first-run-wizard-repository-decline"]')
    expect(decline.exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-repository-decline-reason"]').text()).toContain('no pyproject.toml')
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeDefined()
    expect(wrapper.emitted('run')).toBeUndefined()
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/runs', expect.anything())
  })

  it('shows the repository probe error and does not claim a pass when the probe request fails', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') return { data: undefined, error: { detail: 'probe offline' } }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-repository-check"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-repository-error"]').text()).toContain('probe offline')
    expect(wrapper.find('[data-testid="first-run-wizard-repository-pass"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-repository-decline"]').exists()).toBe(false)
  })

  it('shows the generic repository probe error when the probe returns no data', async () => {
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-repository-check"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-repository-error"]').text()).toContain('The repository could not be checked')
  })

  it('shows the repository probe error when the probe request throws', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') throw new Error('network down')
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-repository-check"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-repository-error"]').text()).toContain('network down')
  })

  it('runs the first run after the repository probe passes when Run it is clicked', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') {
        return {
          data: {
            outcome: 'pass',
            stack_id: 'python-uv-pytest',
            stack_name: null,
            reason_code: null,
            reason: null,
            commands: [
              {
                role: 'test',
                command: 'uv run pytest',
                provenance: {
                  field: 'test_command',
                  provenance_class: 'derived',
                  value: 'uv run pytest',
                  method: 'repository_probe.python-uv-pytest.v1',
                  author: null,
                  reason: null,
                },
                evidence: [],
              },
            ],
            evidence: [],
          },
          error: undefined,
        }
      }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-repository-pass"]').text()).toContain('python-uv-pytest')
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-1', modelBackendName: 'My Anthropic' }]])
  })

  it('does not emit run when the repository probe fails during Run it', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') return { data: undefined, error: { detail: 'probe offline' } }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/demo')
    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-repository-error"]').exists()).toBe(true)
    expect(wrapper.emitted('run')).toBeUndefined()
  })

  it('clears a previous decline when the repository path changes', async () => {
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/repository-probe') {
        return {
          data: {
            outcome: 'decline',
            stack_id: 'python-uv-pytest',
            stack_name: 'Python with uv and pytest',
            reason_code: 'repository_unrecognised',
            reason: 'The repository has no pyproject.toml.',
            commands: [],
            evidence: [],
          },
          error: undefined,
        }
      }
      if (url.includes('/health-check')) return { data: healthy, error: undefined }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/unknown')
    await wrapper.find('[data-testid="first-run-wizard-repository-check"]').trigger('click')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-repository-decline"]').exists()).toBe(true)

    await wrapper.find('[data-testid="first-run-wizard-repository-path"]').setValue('/srv/other')
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-repository-decline"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()
  })
})

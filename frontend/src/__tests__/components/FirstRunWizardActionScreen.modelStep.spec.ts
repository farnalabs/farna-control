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

const existingBackend = {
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
  await flushPromises()
  await nextTick()
}

beforeEach(() => {
  getMock.mockReset()
  postMock.mockReset()
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends/presets') return { data: presets, error: undefined }
    if (url === '/api/v1/model-backends') {
      return { data: { items: [existingBackend], total: 1, page: 1, page_size: 100 }, error: undefined }
    }
    return { data: null, error: undefined }
  })
  postMock.mockImplementation(async (url: string) => {
    if (url.includes('/health-check')) {
      return { data: { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }, error: undefined }
    }
    return { data: null, error: undefined }
  })
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('FirstRunWizardActionScreen model step seam', () => {
  it('renders the live model step instead of the legacy inline form', async () => {
    const wrapper = mountScreen()
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-step"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-name"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="first-run-wizard-presets-retry"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('My OpenAI — OpenAI · gpt-4o')
  })

  it('keeps Run it disabled until the bounded model check passes then emits the backend display name', async () => {
    let resolveHealth: ((value: unknown) => void) | null = null
    postMock.mockImplementation(() => new Promise((resolve) => {
      resolveHealth = resolve
    }))
    const wrapper = mountScreen()
    await nextTick()
    await flushPromises()
    await nextTick()

    const runButton = wrapper.find('[data-testid="first-run-wizard-run"]')
    expect(runButton.attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Not configured')

    resolveHealth!({ data: { status: 'healthy', detail: null, reason_code: null, checked_at: null }, error: undefined })
    await settle()
    expect(wrapper.find('[data-testid="first-run-wizard-run"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')

    await wrapper.find('[data-testid="first-run-wizard-run"]').trigger('click')
    await settle()
    expect(wrapper.emitted('run')).toEqual([[{ modelBackendId: 'backend-1', modelBackendName: 'My OpenAI' }]])
  })

  it('keeps the live model step on the action screen with no off-by-default legacy path', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends/presets') return { data: presets, error: undefined }
      if (url === '/api/v1/model-backends') {
        return { data: { items: [existingBackend], total: 1, page: 1, page_size: 100 }, error: undefined }
      }
      return { data: null, error: undefined }
    })
    const wrapper = mountScreen({ modelBackendConfigured: true })
    await settle()

    expect(wrapper.find('[data-testid="first-run-wizard-model-step"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="first-run-wizard-model-state"]').text()).toBe('Configured')
    expect(wrapper.find('[data-testid="first-run-wizard-presets-retry"]').exists()).toBe(false)
  })
})

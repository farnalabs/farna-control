import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick as vueNextTick } from 'vue'

async function nextTick() { await vueNextTick(); await flushPromises() }

const { mockGet, mockPost, mockPatch, mockDelete } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
  mockDelete: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: {
    GET: mockGet,
    POST: mockPost,
    PUT: vi.fn(),
    PATCH: mockPatch,
    DELETE: mockDelete,
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

vi.mock('../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn().mockResolvedValue('ws-1'),
}))

import AdminModelBackendsView from '../views/AdminModelBackendsView.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import type { ProviderOption } from '../composables/useModelBackendForm'

const backend = (id: string, over: Record<string, unknown> = {}) => ({
  id,
  name: id,
  display_name: `Display ${id}`,
  provider: 'anthropic',
  model_id: 'claude-sonnet',
  has_credentials: true,
  default_params: {},
  visibility: 'org',
  tier: 'native',
  ...over,
})

const baseUrlCapableProviders = [
  'ai21', 'deepseek', 'fireworks', 'grok', 'groq', 'jan', 'llamacpp', 'lm_studio',
  'localai', 'ollama', 'openai', 'opencode', 'openrouter', 'perplexity', 'qwen',
  'tgi', 'togetherai', 'vllm',
]

function mockBackendsGet(items: unknown[], presets?: unknown[]) {
  mockGet.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends') return { data: { items }, error: undefined }
    if (url === '/api/v1/model-backends/presets') {
      return { data: { items: presets ?? [], base_url_providers: baseUrlCapableProviders }, error: undefined }
    }
    return { data: undefined, error: { detail: `unrouted: ${url}` } }
  })
}

const ModalDialogStub = {
  name: 'ModalDialog',
  props: ['visible'],
  emits: ['update:visible'],
  template: '<div v-if="visible" role="dialog"><slot name="header" /><slot /><slot name="footer" /></div>',
}

function mountView(options: { attachTo?: HTMLElement } = {}) {
  return mount(AdminModelBackendsView, {
    ...options,
    global: {
      stubs: {
        LoadingSpinner: true,
        TableSkeleton: true,
        FeatureGate: { template: '<div><slot /></div>' },
        ModalDialog: ModalDialogStub,
      },
    },
  })
}

async function openRowMenu(wrapper: ReturnType<typeof mountView>, backendId = 'mb-1') {
  const row = wrapper.find(`[data-testid="model-backend-row-${backendId}"]`)
  await row.find('[data-testid="admin-model-backends-action-menu"]').trigger('click')
  await nextTick()
}

async function chooseRowMenuItem(wrapper: ReturnType<typeof mountView>, label: string) {
  const item = wrapper.findAll('[role="menuitem"]').find((candidate) => candidate.text().includes(label))
  expect(item, `menu item ${label}`).toBeTruthy()
  if (!item) throw new Error(`menu item ${label} not found`)
  await item.trigger('click')
  await nextTick()
}

async function openEdit(wrapper: ReturnType<typeof mountView>, backendId: string) {
  await openRowMenu(wrapper, backendId)
  await chooseRowMenuItem(wrapper, 'Edit')
}

beforeEach(() => {
  vi.clearAllMocks()
  mockBackendsGet([backend('mb-1')])
  mockPost.mockResolvedValue({ data: backend('mb-new'), error: undefined })
  mockPatch.mockResolvedValue({ data: backend('mb-1'), error: undefined })
  mockDelete.mockResolvedValue({ response: { status: 204, ok: true }, error: undefined })
})

describe('AdminModelBackendsView — list', () => {
  it('shows the table skeleton while the initial GET is in flight', async () => {
    mockGet.mockReturnValue(new Promise(() => {}))
    const wrapper = mountView()
    await nextTick()

    const skeleton = wrapper.find('table-skeleton-stub')
    expect(skeleton.exists()).toBe(true)
    expect(skeleton.attributes('data-testid')).toBe('admin-model-backends-loading')
    expect(skeleton.attributes('columns')).toBe('8')
    wrapper.unmount()
  })

  it('renders backends with provider, model id, credentials state and visibility', async () => {
    mockBackendsGet([
      backend('mb-1', { has_credentials: true }),
      backend('mb-2', { has_credentials: false, visibility: 'private' }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Display mb-1')
    expect(wrapper.text()).toContain('anthropic')
    expect(wrapper.text()).toContain('claude-sonnet')
    expect(wrapper.text()).toContain('Configured')
    expect(wrapper.text()).toContain('Missing')
    expect(wrapper.text()).toContain('Organization')
    expect(wrapper.text()).toContain('Private')
    expect(wrapper.text()).not.toContain('private')
  })

  it('renders an em dash when a backend has no display name', async () => {
    mockBackendsGet([backend('mb-1', { display_name: '' })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="model-backend-row-mb-1"]').text()).toContain('—')
  })

  it('falls back to the raw visibility value or an em dash for unknown scopes', async () => {
    mockBackendsGet([
      backend('mb-1', { visibility: 'team' }),
      backend('mb-2', { visibility: '' }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const rowOne = wrapper.find('[data-testid="model-backend-row-mb-1"]')
    const rowTwo = wrapper.find('[data-testid="model-backend-row-mb-2"]')
    expect(rowOne.text()).toContain('team')
    expect(rowTwo.text()).toContain('—')
  })

  it('does not render the empty state when only preview backends exist', async () => {
    mockBackendsGet([backend('preview-1', { display_name: 'Preview Only', tier: 'preview' })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.text()).not.toContain('No model backends configured')
    expect(wrapper.find('[data-testid="model-backends-preview-section"]').exists()).toBe(true)
  })

  it('shows the empty state when no backends are configured (fe-003)', async () => {
    mockBackendsGet([])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('No model backends configured')
    expect(wrapper.find('[data-testid="model-backend-row-mb-1"]').exists()).toBe(false)
  })

  it('surfaces a load failure inline (fe-002 message path)', async () => {
    mockGet.mockResolvedValue({ data: undefined, error: { detail: 'backends down' } })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('backends down')
  })

  it('segregates preview model backends into a disclosure section and hides in-dev backends', async () => {
    mockBackendsGet([
      backend('native-1', { name: 'native-1', display_name: 'Native Backend' }),
      backend('preview-1', { name: 'preview-1', display_name: 'Preview Backend', tier: 'preview' }),
      backend('indev-1', { name: 'indev-1', display_name: 'InDev Backend', tier: 'in_dev' }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Native Backend')
    expect(wrapper.text()).not.toContain('InDev Backend')
    expect(wrapper.text()).not.toContain('indev-1')

    const previewSection = wrapper.find('[data-testid="model-backends-preview-section"]')
    expect(previewSection.exists()).toBe(true)
    expect(wrapper.find('[data-testid="model-backends-preview-summary"]').exists()).toBe(true)
    expect(previewSection.text()).toContain('preview-1')
  })
})

describe('AdminModelBackendsView — create', () => {
  async function openAddForm(wrapper: ReturnType<typeof mountView>) {
    await wrapper.find('[data-testid="admin-model-backends-add"]').trigger('click')
    await nextTick()
  }

  it('offers the same 13 providers the page has always offered, in order', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    // AppSelect keeps fallthrough attrs (the testid) on the inner control, so
    // locate the provider select by the control it renders.
    const providerSelect = wrapper
      .findAllComponents(AppSelect)
      .find((select) => select.find('[data-testid="admin-model-backends-provider-select"]').exists())
    expect(providerSelect).toBeDefined()
    const options = providerSelect!.props('options') as ProviderOption[]

    expect(options.map((option) => option.value)).toEqual([
      'anthropic',
      'openai',
      'opencode',
      'azure_openai',
      'ollama',
      'groq',
      'deepseek',
      'gemini',
      'mistral',
      'cohere',
      'togetherai',
      'fireworks',
      'openrouter',
    ])
    // The same label keys as before the extraction (far more than the 5 presets).
    expect(options.map((option) => option.label)).toEqual([
      'Anthropic',
      'OpenAI',
      'OpenCode',
      'Azure OpenAI',
      'Ollama',
      'Groq',
      'DeepSeek',
      'Gemini',
      'Mistral',
      'Cohere',
      'Together AI',
      'Fireworks',
      'OpenRouter',
    ])
  })

  it('opens the add form and disables submit until the required fields are filled', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    expect(wrapper.text()).toContain('New Model Backend')
    const submit = wrapper.find('[data-testid="admin-model-backends-submit"]')
    expect(submit.attributes('disabled')).toBeDefined()

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('my-backend')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('My Backend')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('claude')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('sk-1')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-submit"]').attributes('disabled')).toBeUndefined()
  })

  it('exposes the caller-supplied testid on the api key reveal toggle', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    const reveal = wrapper.find('[data-testid="admin-model-backends-api-key-reveal"]')
    expect(reveal.exists()).toBe(true)
    const input = () => wrapper.find('[data-testid="admin-model-backends-api-key-input"]').element as HTMLInputElement
    expect(input().type).toBe('password')

    await reveal.trigger('click')
    expect(input().type).toBe('text')
  })

  it('creates via POST with the trimmed form values and a native tier', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('  my-backend  ')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('My Backend')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue(' claude ')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('sk-1')
    await wrapper.find('[data-testid="admin-model-backends-params-input"]').setValue('{"temperature": 0.5}')
    await nextTick()

    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPost).toHaveBeenCalledTimes(1)
    const [url, opts] = mockPost.mock.calls[0]
    expect(url).toBe('/api/v1/model-backends')
    expect(opts.body).toMatchObject({
      name: 'my-backend',
      display_name: 'My Backend',
      provider: 'anthropic',
      model_id: 'claude',
      api_key: 'sk-1',
      default_params: { temperature: 0.5 },
      visibility: 'org',
      tier: 'native',
    })
    // Form closes and the list reloads.
    expect(wrapper.find('[data-testid="admin-model-backends-name-input"]').exists()).toBe(false)
    const listCalls = mockGet.mock.calls.filter((c: unknown[]) => c[0] === '/api/v1/model-backends')
    expect(listCalls.length).toBeGreaterThanOrEqual(2)
  })

  it('reveals the base url field for base-url providers and sends it as a top-level field', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    // anthropic does not show a base url field.
    expect(wrapper.find('[data-testid="admin-model-backends-base-url-input"]').exists()).toBe(false)

    const vm = wrapper.vm as unknown as { formData: { provider: string } }
    vm.formData.provider = 'ollama'
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-base-url-input"]').exists()).toBe(true)

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('ollama-1')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Ollama')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('llama3')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('x')
    await wrapper.find('[data-testid="admin-model-backends-base-url-input"]').setValue('https://localhost:11434/v1')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPost.mock.calls[0][1].body.base_url).toBe('https://localhost:11434/v1')
    expect(mockPost.mock.calls[0][1].body.default_params).toEqual({})
  })

  it.each([
    ['http://169.254.169.254/latest/meta-data', 'cloud metadata'],
    ['http://2852039166/latest/meta-data', 'cloud metadata'],
    ['http://0x7f000001/v1', 'http(s) URL'],
    ['http://[::ffff:169.254.169.254]/v1', 'cloud metadata'],
    ['http://[::ffff:a9fe:a9fe]/v1', 'cloud metadata'],
    ['http://example.com/v1', 'Allow plain HTTP'],
    ['https://user:pass@example.com/v1', 'http(s) URL'],
    ['https://example.com/v1?x=1', 'http(s) URL'],
  ])('rejects an invalid base url client-side before POST (%s)', async (baseUrl, expected) => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    const vm = wrapper.vm as unknown as { formData: { provider: string } }
    vm.formData.provider = 'openai'
    await nextTick()

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('custom-gateway')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Custom Gateway')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('m')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('k')
    await wrapper.find('[data-testid="admin-model-backends-base-url-input"]').setValue(baseUrl)
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()

    expect(mockPost).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(expected)
  })

  it('accepts an http base url only with the explicit opt-in checkbox', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    const vm = wrapper.vm as unknown as { formData: { provider: string } }
    vm.formData.provider = 'openai'
    await nextTick()

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('custom-gateway')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Custom Gateway')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('m')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('k')
    await wrapper.find('[data-testid="admin-model-backends-base-url-input"]').setValue('http://10.0.0.5:8000/v1')
    await wrapper.find('[data-testid="admin-model-backends-allow-insecure-http"]').setValue(true)
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost.mock.calls[0][1].body.base_url).toBe('http://10.0.0.5:8000/v1')
    expect(mockPost.mock.calls[0][1].body.allow_insecure_http).toBe(true)
  })

  it('ignores unparseable default params JSON with a console warning', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('bad-json')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Bad JSON')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('m')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('k')
    await wrapper.find('[data-testid="admin-model-backends-params-input"]').setValue('not-json{')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(warnSpy).toHaveBeenCalled()
    expect(mockPost.mock.calls[0][1].body.default_params).toEqual({})
    warnSpy.mockRestore()
  })

  it('shows a create failure in the form and keeps the form open', async () => {
    mockPost.mockResolvedValue({ data: undefined, error: { detail: 'duplicate name' } })
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('dup')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Dup')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('m')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('k')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('duplicate name')
    expect(wrapper.find('[data-testid="admin-model-backends-name-input"]').exists()).toBe(true)
  })

  it('cancel closes the add form', async () => {
    const wrapper = mountView()
    await nextTick()
    await openAddForm(wrapper)
    await wrapper.find('[data-testid="admin-model-backends-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-name-input"]').exists()).toBe(false)
  })
})

describe('AdminModelBackendsView — preset picker', () => {
  const preset = (id: string, over: Record<string, unknown> = {}) => ({
    id,
    provider: id,
    display_name: `${id.charAt(0).toUpperCase() + id.slice(1)} Preset`,
    default_model_id: `${id}-model`,
    description: `A preset for ${id}`,
    api_key_docs_url: `https://example.com/${id}/keys`,
    ...over,
  })

  async function openAddForm(wrapper: ReturnType<typeof mountView>) {
    await wrapper.find('[data-testid="admin-model-backends-add"]').trigger('click')
    await nextTick()
  }

  it('shows preset picker buttons when presets are available', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai'), preset('anthropic')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    expect(wrapper.find('[data-testid="admin-model-backends-preset-openai"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="admin-model-backends-preset-anthropic"]').exists()).toBe(true)
    // The picker section exposes a labelled heading (preset_picker_title key).
    expect(wrapper.text()).toContain('Choose a Provider Preset')
  })

  it('pre-fills provider and model_id when a preset is selected', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()

    const vm = wrapper.vm as unknown as { formData: { provider: string; model_id: string } }
    expect(vm.formData.provider).toBe('openai')
    expect(vm.formData.model_id).toBe('openai-model')
  })

  it('pre-fills display_name and default_params when a preset is selected', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai', { default_params: { temperature: 0.7 } })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()

    const vm = wrapper.vm as unknown as { formData: { display_name: string; default_params: string } }
    expect(vm.formData.display_name).toBe('Openai Preset')
    expect(JSON.parse(vm.formData.default_params)).toEqual({ temperature: 0.7 })
  })

  it('pre-fills an empty default_params string for a preset without default_params', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai', { default_params: {} })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()

    const vm = wrapper.vm as unknown as { formData: { default_params: string } }
    expect(vm.formData.default_params).toBe('')
  })

  it('renders an inline error when the presets GET fails and Retry re-fetches them', async () => {
    let presetCalls = 0
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') return { data: { items: [backend('mb-1')] }, error: undefined }
      if (url === '/api/v1/model-backends/presets') {
        presetCalls++
        if (presetCalls === 1) return { data: undefined, error: { detail: 'presets down' } }
        return { data: { items: [preset('openai')] }, error: undefined }
      }
      return { data: undefined, error: { detail: `unrouted: ${url}` } }
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    const alert = wrapper.find('[data-testid="admin-model-backends-presets-error"]')
    expect(alert.exists()).toBe(true)
    expect(alert.text()).toContain('presets down')

    await alert.find('[data-testid="error-alert-retry"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(presetCalls).toBe(2)
    expect(wrapper.find('[data-testid="admin-model-backends-presets-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-model-backends-preset-openai"]').exists()).toBe(true)
  })

  it('shows preset description and docs link after selection', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()

    expect(wrapper.text()).toContain('A preset for openai')
    const docsLink = wrapper.find('[data-testid="admin-model-backends-preset-docs-link"]')
    expect(docsLink.exists()).toBe(true)
    expect(docsLink.attributes('href')).toBe('https://example.com/openai/keys')
    expect(docsLink.attributes('target')).toBe('_blank')
    expect(docsLink.attributes('rel')).toBe('noopener noreferrer')
  })

  it.each([
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    ' javascript:alert(1)',
    ' JaVaScRiPt:alert(1)',
  ])('renders an unsafe preset docs URL as plain text: %s', async (docsUrl) => {
    mockBackendsGet([backend('mb-1')], [preset('openai', { api_key_docs_url: docsUrl })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)
    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()

    expect(wrapper.find('[data-testid="admin-model-backends-preset-docs-link"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Get an API key')
  })

  it('clears preset selection and shows picker again', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-preset-openai"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-preset-openai"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-model-backends-preset-clear"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-preset-openai"]').exists()).toBe(true)
  })

  it('manual entry hides the preset picker', async () => {
    mockBackendsGet([backend('mb-1')], [preset('openai')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openAddForm(wrapper)

    await wrapper.find('[data-testid="admin-model-backends-manual-entry-toggle"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-preset-openai"]').exists()).toBe(false)
  })
})

describe('AdminModelBackendsView — edit', () => {
  it('pre-fills the edit form and saves via PATCH without re-sending a blank api key', async () => {
    mockBackendsGet([
      backend('mb-1', { provider: 'openai', default_params: { temperature: 0.7 }, base_url: 'https://x' }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    expect((wrapper.find('[data-testid="admin-model-backends-edit-name"]').element as HTMLInputElement).value).toBe('mb-1')
    expect((wrapper.find('[data-testid="admin-model-backends-edit-display-name"]').element as HTMLInputElement).value).toBe('Display mb-1')
    expect((wrapper.find('[data-testid="admin-model-backends-edit-model-id"]').element as HTMLInputElement).value).toBe('claude-sonnet')
    expect((wrapper.find('[data-testid="admin-model-backends-edit-params"]').element as HTMLTextAreaElement).value).toContain('"temperature": 0.7')
    expect((wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').element as HTMLInputElement).value).toBe('https://x')
    expect(wrapper.text()).toContain('Edit Model Backend')

    await wrapper.find('[data-testid="admin-model-backends-edit-name"]').setValue('mb-1-renamed')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPatch).toHaveBeenCalledTimes(1)
    const [url, opts] = mockPatch.mock.calls[0]
    expect(url).toBe('/api/v1/model-backends/{backend_id}')
    expect(opts.params.path.backend_id).toBe('mb-1')
    expect(opts.body.name).toBe('mb-1-renamed')
    expect(opts.body.default_params).toEqual({ temperature: 0.7 })
    expect(opts.body.base_url).toBe('https://x')
    expect(opts.body.api_key).toBeUndefined()
    // Edit form closes.
    expect(wrapper.find('[data-testid="admin-model-backends-edit-name"]').exists()).toBe(false)
  })

  it('includes the api key in the PATCH body only when re-entered', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    await wrapper.find('[data-testid="admin-model-backends-edit-api-key"]').setValue('sk-rotated')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()
    expect(mockPatch.mock.calls[0][1].body.api_key).toBe('sk-rotated')
  })

  it('shows an update failure in the edit form', async () => {
    mockPatch.mockResolvedValue({ data: undefined, error: { detail: 'update rejected' } })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('update rejected')
  })

  it('pre-fills a legacy default_params base url and migrates it on save', async () => {
    mockBackendsGet([
      backend('mb-1', {
        provider: 'openai',
        default_params: { temperature: 0.7, base_url: 'https://legacy.internal.example/v1' },
      }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    expect(
      (wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').element as HTMLInputElement).value,
    ).toBe('https://legacy.internal.example/v1')

    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPatch).toHaveBeenCalledTimes(1)
    const body = mockPatch.mock.calls[0][1].body
    expect(body.base_url).toBe('https://legacy.internal.example/v1')
    expect(body.default_params).toEqual({ temperature: 0.7 })
    expect(body.allow_insecure_http).toBe(false)
  })

  it('requires the api key when the edit changes the endpoint', async () => {
    mockBackendsGet([backend('mb-1', { provider: 'openai', base_url: 'https://old.internal.example/v1' })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    await wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').setValue('https://new.internal.example/v1')
    await wrapper.find('form').trigger('submit')
    await nextTick()

    expect(mockPatch).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('requires re-entering the API key')

    await wrapper.find('[data-testid="admin-model-backends-edit-api-key"]').setValue('sk-fresh')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPatch).toHaveBeenCalledTimes(1)
    const body = mockPatch.mock.calls[0][1].body
    expect(body.base_url).toBe('https://new.internal.example/v1')
    expect(body.api_key).toBe('sk-fresh')
  })

  it('edits an incapable-provider legacy row and strips its legacy endpoint', async () => {
    mockBackendsGet([
      backend('mb-1', {
        provider: 'anthropic',
        default_params: { base_url: 'https://legacy.internal.example/v1', temperature: 0.7 },
      }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    // The Base URL field is not shown for a provider outside the capability map.
    expect(wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-model-backends-edit-display-name"]').setValue('Renamed')
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPatch).toHaveBeenCalledTimes(1)
    const body = mockPatch.mock.calls[0][1].body
    expect(body.display_name).toBe('Renamed')
    expect(body.default_params).toEqual({ temperature: 0.7 })
    expect(body.base_url).toBeUndefined()
  })

  it('cancel closes the edit form', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')
    await wrapper.find('[data-testid="admin-model-backends-edit-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-edit-name"]').exists()).toBe(false)
  })
})

describe('AdminModelBackendsView — delete', () => {
  async function openDeleteConfirm(wrapper: ReturnType<typeof mountView>) {
    await openRowMenu(wrapper, 'mb-1')
    await chooseRowMenuItem(wrapper, 'Delete')
  }

  it('asks for confirmation, DELETEs and reloads the list', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openDeleteConfirm(wrapper)

    expect(wrapper.text()).toContain('Delete "Display mb-1"?')
    expect(wrapper.text()).toContain('This action cannot be undone.')

    await wrapper.find('[data-testid="admin-model-backends-delete-confirm"]').trigger('click')
    await nextTick()
    await nextTick()

    expect(mockDelete).toHaveBeenCalledTimes(1)
    const [url, opts] = mockDelete.mock.calls[0]
    expect(url).toBe('/api/v1/model-backends/{backend_id}')
    expect(opts.params.path.backend_id).toBe('mb-1')
    const listCalls = mockGet.mock.calls.filter((c: unknown[]) => c[0] === '/api/v1/model-backends')
    expect(listCalls.length).toBeGreaterThanOrEqual(2)
  })

  it('surfaces a DELETE error envelope', async () => {
    mockDelete.mockResolvedValue({ response: { status: 409 }, error: { detail: 'backend in use' } })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openDeleteConfirm(wrapper)
    await wrapper.find('[data-testid="admin-model-backends-delete-confirm"]').trigger('click')
    await nextTick()
    await nextTick()
    expect(wrapper.text()).toContain('backend in use')
  })

  it('cancel closes the delete confirmation (FAR-608 fix)', async () => {
    // The delete-confirm Cancel button calls closeForm(), which now also
    // resets deleteConfirmBackendId, so the confirmation block disappears.
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openDeleteConfirm(wrapper)
    // Only the delete block's cancel button exists (the add form is closed).
    await wrapper.find('[data-testid="admin-model-backends-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).not.toContain('Delete "Display mb-1"?')
    expect(mockDelete).not.toHaveBeenCalled()
  })
})

describe('AdminModelBackendsView — pipeline references dialog', () => {
  const refItem = (pipelineId: string, over: Record<string, unknown> = {}) => ({
    pipeline_id: pipelineId,
    pipeline_name: `Pipeline ${pipelineId}`,
    agent_id: null,
    agent_name: null,
    reference_type: 'direct_node',
    ...over,
  })

  function mockRefsGet(refsHandler: (backendId: string, call: number) => unknown) {
    const refsCalls: Record<string, number> = {}
    mockGet.mockImplementation(async (url: string, opts?: { params?: { path?: { backend_id?: string } } }) => {
      if (url === '/api/v1/model-backends') {
        return { data: { items: [backend('mb-1', { pipeline_count: 2 })] }, error: undefined }
      }
      if (url === '/api/v1/model-backends/{backend_id}/pipeline-references') {
        const id = opts?.params?.path?.backend_id ?? ''
        refsCalls[id] = (refsCalls[id] ?? 0) + 1
        return refsHandler(id, refsCalls[id])
      }
      return { data: undefined, error: { detail: 'unrouted' } }
    })
    return refsCalls
  }

  async function openRefs(wrapper: ReturnType<typeof mountView>, backendId = 'mb-1') {
    await wrapper.find(`[data-testid="admin-model-backends-pipelines-count-${backendId}"]`).trigger('click')
    await nextTick()
  }

  it('shows the pipelines count and loads references into the dialog from the count action', async () => {
    mockRefsGet(() => ({
      data: { items: [refItem('p-1'), refItem('p-2', { agent_id: 'a-1', agent_name: 'Agent A', reference_type: 'via_agent' })], total: 2, page: 1, page_size: 20 },
      error: undefined,
    }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const countButton = wrapper.find('[data-testid="admin-model-backends-pipelines-count-mb-1"]')
    expect(countButton.text()).toBe('2')
    expect(countButton.attributes('aria-label')).toBe('View pipelines using mb-1')
    expect(wrapper.find('[data-testid="admin-model-backends-refs-dialog"]').exists()).toBe(false)

    await openRefs(wrapper)

    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/model-backends/{backend_id}/pipeline-references',
      expect.objectContaining({ params: { path: { backend_id: 'mb-1' }, query: { page: 1, page_size: 20 } } }),
    )
    const dialog = wrapper.find('[data-testid="admin-model-backends-refs-dialog"]')
    expect(dialog.exists()).toBe(true)
    const dialogId = dialog.attributes('id')
    expect(dialogId).toBeTruthy()
    const headerIds = dialog.findAll('[id]').map((el) => el.attributes('id'))
    expect(headerIds).toContain(`${dialogId}_header`)
    expect(wrapper.text()).toContain('Pipeline references for mb-1')
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
    expect(wrapper.text()).toContain('Direct')
    expect(wrapper.text()).toContain('Agent A')
    expect(wrapper.text()).toContain('Via Agent')
  })

  it('renders a non-action zero count when a backend has no references', async () => {
    mockBackendsGet([backend('mb-1', { pipeline_count: 0 })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const countCell = wrapper.find('[data-testid="admin-model-backends-pipelines-count-mb-1"]')
    expect(countCell.element.tagName).toBe('SPAN')
    expect(countCell.text()).toBe('0')
    const row = wrapper.find('[data-testid="model-backend-row-mb-1"]')
    expect(row.findAll('button')).toHaveLength(1)
  })

  it('treats a missing pipeline_count as zero', async () => {
    mockBackendsGet([backend('mb-1')])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-pipelines-count-mb-1"]').text()).toBe('0')
  })

  it('shows the count action and row menu on preview backends too', async () => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') return { data: { items: [backend('preview-1', { pipeline_count: 3, tier: 'preview' })] }, error: undefined }
      if (url === '/api/v1/model-backends/{backend_id}/pipeline-references') {
        return { data: { items: [{ pipeline_id: 'p-1', pipeline_name: 'Pipeline p-1', agent_id: null, agent_name: null, reference_type: 'direct_node' }], total: 1, page: 1, page_size: 20 }, error: undefined }
      }
      return { data: undefined, error: { detail: 'unrouted' } }
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    const countButton = wrapper.find('[data-testid="admin-model-backends-pipelines-count-preview-1"]')
    expect(countButton.text()).toBe('3')
    expect(countButton.attributes('aria-label')).toBe('View pipelines using preview-1')

    await countButton.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
    await wrapper.find('[data-testid="admin-model-backends-refs-close"]').trigger('click')
    await nextTick()

    await openRowMenu(wrapper, 'preview-1')
    await chooseRowMenuItem(wrapper, 'Edit')
    expect(wrapper.find('[data-testid="admin-model-backends-edit-name"]').exists()).toBe(true)
  })

  it('shows the empty message when the backend has no references', async () => {
    mockRefsGet(() => ({ data: { items: [], total: 0, page: 1, page_size: 20 }, error: undefined }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-empty"]').text()).toContain('No pipeline graph references found')
  })

  it('shows a refs load failure with a working retry button', async () => {
    mockRefsGet((_id, call) =>
      call === 1
        ? { data: undefined, error: { detail: 'refs down' } }
        : { data: { items: [refItem('p-1')], total: 1, page: 1, page_size: 20 }, error: undefined },
    )
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.text()).toContain('refs down')

    await wrapper.find('[data-testid="admin-model-backends-refs-retry"]').trigger('click')
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
  })

  it('stays in the loading-cleared state when the response carries neither data nor error', async () => {
    mockRefsGet(() => ({ data: undefined, error: undefined }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-empty"]').exists()).toBe(false)
  })

  it('treats a zero page_size response as a single page', async () => {
    mockRefsGet(() => ({
      data: { items: [refItem('p-1')], total: 1, page: 1, page_size: 0 },
      error: undefined,
    }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.text()).toContain('Page 1 of 1')
    expect(wrapper.find('[data-testid="admin-model-backends-refs-prev"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-next"]').exists()).toBe(false)
  })

  it('surfaces a thrown references fetch error', async () => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') return { data: { items: [backend('mb-1', { pipeline_count: 1 })] }, error: undefined }
      throw new Error('refs exploded')
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.text()).toContain('refs exploded')
  })

  it('shows loading while the references fetch is in flight', async () => {
    let resolveRefs: (value?: unknown) => void = () => {}
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') return { data: { items: [backend('mb-1', { pipeline_count: 1 })] }, error: undefined }
      return new Promise((resolve) => {
        resolveRefs = () => resolve({ data: { items: [refItem('p-1')], total: 1, page: 1, page_size: 20 }, error: undefined })
      })
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.findAll('loading-spinner-stub').length).toBe(1)

    resolveRefs()
    await nextTick()
    expect(wrapper.findAll('loading-spinner-stub').length).toBe(0)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
  })

  it('paginates references when there is more than one page', async () => {
    mockGet.mockImplementation(async (url: string, opts?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/model-backends') return { data: { items: [backend('mb-1', { pipeline_count: 45 })] }, error: undefined }
      if (url === '/api/v1/model-backends/{backend_id}/pipeline-references') {
        const page = opts?.params?.query?.page ?? 1
        return { data: { items: [refItem(`p-${page}`)], total: 45, page, page_size: 20 }, error: undefined }
      }
      return { data: undefined, error: { detail: 'unrouted' } }
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)

    expect(wrapper.text()).toContain('Page 1 of 3')
    expect(wrapper.find('[data-testid="admin-model-backends-refs-prev"]').exists()).toBe(false)

    await wrapper.find('[data-testid="admin-model-backends-refs-next"]').trigger('click')
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-2')
    expect(wrapper.text()).toContain('Page 2 of 3')

    await wrapper.find('[data-testid="admin-model-backends-refs-prev"]').trigger('click')
    await nextTick()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
    expect(wrapper.text()).toContain('Page 1 of 3')
  })

  it('ignores a stale references response after closing and switching backends', async () => {
    const resolvers: Record<string, (value?: unknown) => void> = {}
    mockGet.mockImplementation(async (url: string, opts?: { params?: { path?: { backend_id?: string } } }) => {
      if (url === '/api/v1/model-backends') {
        return { data: { items: [backend('mb-1', { pipeline_count: 1 }), backend('mb-2', { pipeline_count: 1 })] }, error: undefined }
      }
      const id = opts?.params?.path?.backend_id ?? ''
      return new Promise((resolve) => {
        resolvers[id] = () => resolve({ data: { items: [refItem(`p-${id}`)], total: 1, page: 1, page_size: 20 }, error: undefined })
      })
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper, 'mb-1')
    expect(wrapper.findAll('loading-spinner-stub').length).toBe(1)

    await wrapper.find('[data-testid="admin-model-backends-refs-close"]').trigger('click')
    await nextTick()
    await openRefs(wrapper, 'mb-2')
    resolvers['mb-1']()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(false)
    expect(wrapper.findAll('loading-spinner-stub').length).toBe(1)

    resolvers['mb-2']()
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-mb-2')
  })

  it('closes and clears the dialog when the modal reports visibility false', async () => {
    mockRefsGet(() => ({
      data: { items: [refItem('p-1')], total: 1, page: 1, page_size: 20 },
      error: undefined,
    }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(true)

    wrapper.findComponent(ModalDialogStub).vm.$emit('update:visible', false)
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(false)
  })

  it('closes the dialog, clears the loaded refs and refetches on reopen', async () => {
    const refsCalls = mockRefsGet(() => ({
      data: { items: [refItem('p-1')], total: 1, page: 1, page_size: 20 },
      error: undefined,
    }))
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRefs(wrapper)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(true)

    await wrapper.find('[data-testid="admin-model-backends-refs-close"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="admin-model-backends-refs-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').exists()).toBe(false)

    await openRefs(wrapper)
    expect(refsCalls['mb-1']).toBe(2)
    expect(wrapper.find('[data-testid="admin-model-backends-refs-table"]').text()).toContain('Pipeline p-1')
  })
})

describe('AdminModelBackendsView — row action menu', () => {
  it('opens a labelled action menu with Edit and Delete', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    const row = wrapper.find('[data-testid="model-backend-row-mb-1"]')
    const trigger = row.find('[data-testid="admin-model-backends-action-menu"]')
    expect(trigger.attributes('aria-label')).toBe('Actions for mb-1')
    expect(trigger.attributes('aria-haspopup')).toBe('menu')
    expect(wrapper.findAll('[role="menuitem"]')).toHaveLength(0)

    await openRowMenu(wrapper)

    const items = wrapper.findAll('[role="menuitem"]')
    expect(items).toHaveLength(2)
    expect(items[0].text()).toBe('Edit')
    expect(items[1].text()).toBe('Delete')
    expect(wrapper.find('[role="menu"]').attributes('aria-label')).toBe('Actions for mb-1')
  })

  it('opens the action menu from the keyboard and returns focus to the trigger on Escape', async () => {
    const wrapper = mountView({ attachTo: document.body })
    await nextTick()
    await nextTick()

    const trigger = wrapper.get('[data-testid="model-backend-row-mb-1"] [data-testid="admin-model-backends-action-menu"]')
    await trigger.trigger('keydown', { key: 'Enter' })
    await nextTick()
    expect(wrapper.find('[role="menu"]').exists()).toBe(true)

    await wrapper.get('[role="menu"]').trigger('keydown', { key: 'Escape' })
    await nextTick()
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('opens the edit form from the menu and returns focus to the trigger', async () => {
    const wrapper = mountView({ attachTo: document.body })
    await nextTick()
    await nextTick()

    const trigger = wrapper.get('[data-testid="model-backend-row-mb-1"] [data-testid="admin-model-backends-action-menu"]')
    await openRowMenu(wrapper)
    await chooseRowMenuItem(wrapper, 'Edit')

    expect(wrapper.find('[data-testid="admin-model-backends-edit-name"]').exists()).toBe(true)
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
    wrapper.unmount()
  })

  it('opens the delete confirmation from the menu', async () => {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openRowMenu(wrapper)
    await chooseRowMenuItem(wrapper, 'Delete')
    expect(wrapper.text()).toContain('Delete "Display mb-1"?')
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
  })
})

describe('AdminModelBackendsView — base url validation mirror', () => {
  async function openAddForProvider(provider: string) {
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await wrapper.find('[data-testid="admin-model-backends-add"]').trigger('click')
    await nextTick()
    const vm = wrapper.vm as unknown as { formData: { provider: string } }
    vm.formData.provider = provider
    await nextTick()
    return wrapper
  }

  async function fillCreateBaseUrl(wrapper: ReturnType<typeof mountView>, baseUrl: string) {
    await wrapper.find('[data-testid="admin-model-backends-name-input"]').setValue('gw')
    await wrapper.find('[data-testid="admin-model-backends-display-name-input"]').setValue('Gateway')
    await wrapper.find('[data-testid="admin-model-backends-model-id-input"]').setValue('m')
    await wrapper.find('[data-testid="admin-model-backends-api-key-input"]').setValue('k')
    await wrapper.find('[data-testid="admin-model-backends-base-url-input"]').setValue(baseUrl)
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
  }

  it.each([
    ['not a url', 'http(s) URL'],
    ['ftp://example.com/v1', 'http(s) URL'],
    ['https:foo', 'http(s) URL'],
    ['https://metadata.google.internal/v1', 'cloud metadata'],
    ['https://100.100.100.200/v1', 'cloud metadata'],
    ['https://[fd00:ec2::254]/v1', 'cloud metadata'],
    ['https://[::ffff:6464:64c8]/v1', 'cloud metadata'],
    ['https://999.999.999.999/v1', 'http(s) URL'],
  ])('rejects %s client-side with the mirrored rule', async (baseUrl, expected) => {
    const wrapper = await openAddForProvider('openai')
    await fillCreateBaseUrl(wrapper, baseUrl)

    expect(mockPost).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain(expected)
  })

  it.each([
    'https://[2001:db8::1]/v1',
    // IPv4-mapped but not a metadata address: both comparisons must be false.
    'https://[::ffff:808:808]/v1',
  ])('accepts a non-metadata IPv6 literal (%s)', async (baseUrl) => {
    const wrapper = await openAddForProvider('openai')
    await fillCreateBaseUrl(wrapper, baseUrl)
    await nextTick()

    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost.mock.calls[0][1].body.base_url).toBe(baseUrl)
  })

  it('omits an empty base url from the create body', async () => {
    const wrapper = await openAddForProvider('openai')
    await fillCreateBaseUrl(wrapper, '')
    await nextTick()

    expect(mockPost).toHaveBeenCalledTimes(1)
    expect(mockPost.mock.calls[0][1].body.base_url).toBeUndefined()
    expect(mockPost.mock.calls[0][1].body.allow_insecure_http).toBeUndefined()
  })

  it('sends an explicit null to clear the edit endpoint and honours the opt-in checkbox', async () => {
    mockBackendsGet([backend('mb-1', { provider: 'openai', base_url: 'https://old.internal.example/v1' })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    await wrapper.find('[data-testid="admin-model-backends-edit-allow-insecure-http"]').setValue(true)
    await wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').setValue('')
    await wrapper.find('[data-testid="admin-model-backends-edit-api-key"]').setValue('sk-fresh')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()
    await nextTick()

    expect(mockPatch).toHaveBeenCalledTimes(1)
    const body = mockPatch.mock.calls[0][1].body
    expect(body.base_url).toBeNull()
    expect(body.allow_insecure_http).toBe(true)
  })

  it('blocks the edit submit when the base url fails the client-side rules', async () => {
    mockBackendsGet([backend('mb-1', { provider: 'openai', base_url: 'https://old.internal.example/v1' })])
    const wrapper = mountView()
    await nextTick()
    await nextTick()
    await openEdit(wrapper, 'mb-1')

    await wrapper.find('[data-testid="admin-model-backends-edit-base-url"]').setValue('ftp://example.com/v1')
    await nextTick()
    await wrapper.find('form').trigger('submit')
    await nextTick()

    expect(mockPatch).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('http(s) URL')
  })
})

describe('AdminModelBackendsView — tier grouping', () => {
  it('tolerates a list response without an items field', async () => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/v1/model-backends') return { data: {}, error: undefined }
      if (url === '/api/v1/model-backends/presets') {
        return { data: { items: [], base_url_providers: baseUrlCapableProviders }, error: undefined }
      }
      return { data: undefined, error: { detail: 'unrouted' } }
    })
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('No model backends configured')
  })

  it('groups native and preview rows and tolerates a missing tier', async () => {
    mockBackendsGet([
      backend('mb-native'),
      { ...backend('mb-notier'), tier: undefined },
      backend('mb-preview', { tier: 'preview' }),
      backend('mb-indev', { tier: 'in_dev' }),
    ])
    const wrapper = mountView()
    await nextTick()
    await nextTick()

    expect(wrapper.text()).toContain('Display mb-native')
    expect(wrapper.text()).toContain('Display mb-notier')
    expect(wrapper.find('[data-testid="model-backends-preview-section"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('mb-preview')
    // in_dev rows belong to neither group and are intentionally not rendered.
    expect(wrapper.text()).not.toContain('mb-indev')
  })
})

describe('AdminModelBackendsView — refs dialog guards', () => {
  it('retryRefs and pageRefs ignore an unknown backend id', () => {
    const wrapper = mountView()
    const vm = wrapper.vm as unknown as {
      retryRefs: () => void
      pageRefs: (page: number) => void
      refsPage: () => number
      refsTotalPages: () => number
      refsHasPagination: () => boolean
    }

    // No dialog backend selected: helpers must be safe no-ops.
    expect(() => {
      vm.retryRefs()
      vm.pageRefs(2)
    }).not.toThrow()
    expect(vm.refsPage()).toBe(1)
    expect(vm.refsTotalPages()).toBe(1)
    expect(vm.refsHasPagination()).toBe(false)
    wrapper.unmount()
  })
})

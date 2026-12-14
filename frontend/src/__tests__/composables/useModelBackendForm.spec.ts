import { describe, it, expect, vi, beforeEach } from 'vitest'
import { defineComponent, h } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'

const { mockGet, mockPost, mockPatch } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPatch: vi.fn(),
}))

vi.mock('../../lib/api/client', () => ({
  api: { GET: mockGet, POST: mockPost, PATCH: mockPatch },
}))

import { useModelBackendForm } from '../../composables/useModelBackendForm'
import type {
  ModelBackendForm,
  ModelBackendItem,
  ModelBackendPresetListResponse,
  ProviderOption,
} from '../../composables/useModelBackendForm'

const presetsResponse: ModelBackendPresetListResponse = {
  items: [
    {
      id: 'openai',
      provider: 'openai',
      display_name: 'OpenAI',
      default_model_id: 'gpt-4o',
      description: 'OpenAI preset',
      api_key_docs_url: 'https://example.com/openai',
      default_params: { temperature: 0.7 },
    },
    {
      id: 'anthropic',
      provider: 'anthropic',
      display_name: 'Anthropic',
      default_model_id: 'claude-sonnet',
      description: 'Anthropic preset',
      api_key_docs_url: 'https://example.com/anthropic',
      default_params: {},
    },
  ],
  base_url_providers: ['openai'],
}

function backend(over: Partial<ModelBackendItem> = {}): ModelBackendItem {
  return {
    id: 'mb-1',
    organisation_id: 'org-1',
    name: 'mb-1',
    display_name: 'Display mb-1',
    provider: 'openai',
    model_id: 'gpt-4o',
    has_credentials: true,
    default_params: {},
    visibility: 'org',
    tier: 'native',
    created_by: 'user-1',
    created_at: '2026-12-13T00:00:00Z',
    updated_at: '2026-12-13T00:00:00Z',
    ...over,
  }
}

const suppliedChoices: ProviderOption[] = [
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'openai', label: 'OpenAI' },
]

async function mountForm(choices: ProviderOption[] = suppliedChoices): Promise<ModelBackendForm> {
  let form: ModelBackendForm | undefined
  const Host = defineComponent({
    setup() {
      form = useModelBackendForm(choices)
      return () => h('div')
    },
  })
  mount(Host)
  await flushPromises()
  return form!
}

describe('useModelBackendForm', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockGet.mockResolvedValue({ data: presetsResponse, error: undefined })
    mockPost.mockResolvedValue({ data: backend(), error: undefined })
    mockPatch.mockResolvedValue({ data: backend(), error: undefined })
  })

  it('renders the caller-supplied provider list in the caller-supplied order', async () => {
    const form = await mountForm([
      { value: 'openai', label: 'OpenAI' },
      { value: 'anthropic', label: 'Anthropic' },
    ])
    form.openAddForm()

    expect(form.providerOptions.value.map((option) => option.value)).toEqual(['openai', 'anthropic'])
    expect(form.providerOptions.value.map((option) => option.label)).toEqual(['OpenAI', 'Anthropic'])
  })

  it('never derives the provider list from the presets catalogue it fetches', async () => {
    mockGet.mockResolvedValue({
      data: {
        ...presetsResponse,
        items: [
          ...presetsResponse.items,
          {
            id: 'mistral',
            provider: 'mistral',
            display_name: 'Mistral',
            default_model_id: 'mistral-large',
            description: 'Mistral preset',
            api_key_docs_url: 'https://example.com/mistral',
            default_params: {},
          },
        ],
      },
      error: undefined,
    })
    const form = await mountForm([{ value: 'groq', label: 'Groq' }])
    form.openAddForm()

    // Only the supplied list (plus the held default provider), never a preset.
    expect(form.providerOptions.value.map((option) => option.value)).toEqual(['groq', 'anthropic'])
  })

  it('keeps an existing backend provider selectable when the supplied list omits it', async () => {
    const form = await mountForm()
    form.openEditForm(backend({ provider: 'ollama' }))

    expect(form.providerOptions.value.map((option) => option.value)).toEqual([
      'anthropic',
      'openai',
      'ollama',
    ])
  })

  it('sends base_url top-level and strips it out of default_params on create', async () => {
    const form = await mountForm()
    form.openAddForm()
    form.patchForm({
      name: 'gw',
      display_name: 'Gateway',
      provider: 'openai',
      model_id: 'm',
      api_key: 'sk-1',
      base_url: 'http://10.0.0.5:8000/v1',
      allow_insecure_http: true,
      default_params: '{"temperature": 0.5, "base_url": "https://legacy.example/v1"}',
    })

    const created = await form.createBackend()

    expect(created?.id).toBe('mb-1')
    expect(mockPost).toHaveBeenCalledTimes(1)
    const body = mockPost.mock.calls[0][1].body
    expect(body.base_url).toBe('http://10.0.0.5:8000/v1')
    expect(body.allow_insecure_http).toBe(true)
    expect(body.default_params).toEqual({ temperature: 0.5 })
    expect(body.tier).toBe('native')
    expect(form.formData.api_key).toBe('')
  })

  it('refuses a plain-http endpoint without the explicit opt-in and never posts it', async () => {
    const form = await mountForm()
    form.openAddForm()
    form.patchForm({
      name: 'gw',
      display_name: 'Gateway',
      provider: 'openai',
      model_id: 'm',
      api_key: 'sk-1',
      base_url: 'http://10.0.0.5:8000/v1',
    })

    const created = await form.createBackend()

    expect(created).toBeNull()
    expect(mockPost).not.toHaveBeenCalled()
    expect(form.formError.value).toContain('https')
  })

  it('requires a freshly entered credential when an edit changes the endpoint', async () => {
    const form = await mountForm()
    form.openEditForm(backend({ base_url: 'https://old.internal.example/v1' }))
    form.patchForm({ base_url: 'https://new.internal.example/v1' })

    const updated = await form.updateBackend()

    expect(updated).toBeNull()
    expect(mockPatch).not.toHaveBeenCalled()
    expect(form.formError.value).toContain('requires re-entering the API key')

    form.patchForm({ api_key: 'sk-fresh' })
    const accepted = await form.updateBackend()

    expect(accepted?.id).toBe('mb-1')
    expect(mockPatch.mock.calls[0][1].body.base_url).toBe('https://new.internal.example/v1')
    expect(mockPatch.mock.calls[0][1].body.api_key).toBe('sk-fresh')
  })

  it('clears the api key whenever the form closes', async () => {
    const form = await mountForm()
    form.openAddForm()
    form.patchForm({ api_key: 'sk-secret' })
    expect(form.formData.api_key).toBe('sk-secret')

    form.closeForm()
    expect(form.formData.api_key).toBe('')

    form.openEditForm(backend())
    form.patchForm({ api_key: 'sk-secret' })
    form.closeEditForm()
    expect(form.formData.api_key).toBe('')
  })

  it('pre-fills a legacy default_params endpoint and records the prior plain-http opt-in', async () => {
    const form = await mountForm()
    form.openEditForm(
      backend({ default_params: { base_url: 'http://legacy.internal.example/v1' } }),
    )

    expect(form.formData.base_url).toBe('http://legacy.internal.example/v1')
    expect(form.formData.allow_insecure_http).toBe(true)
    expect(form.formData.api_key).toBe('')
  })

  it('falls back to an empty preset list when the catalogue reports no items', async () => {
    mockGet.mockResolvedValue({ data: { base_url_providers: ['openai'] }, error: undefined })
    const form = await mountForm()

    expect(form.presets.value).toEqual([])
  })

  it('falls back to an empty preset list when the catalogue returns no payload at all', async () => {
    mockGet.mockResolvedValue({ data: null, error: undefined })
    const form = await mountForm()

    expect(form.presets.value).toEqual([])
  })

  it('uses the raw provider value as its label when no translation key exists', async () => {
    const form = await mountForm()
    form.openEditForm(backend({ provider: 'custom-provider' }))

    const appended = form.providerOptions.value.find((option) => option.value === 'custom-provider')
    expect(appended?.label).toBe('custom-provider')
  })

  it('translates the label of a held provider that is missing from the supplied list', async () => {
    const form = await mountForm([{ value: 'openai', label: 'OpenAI' }])
    form.openEditForm(backend({ provider: 'anthropic' }))

    const appended = form.providerOptions.value.find((option) => option.value === 'anthropic')
    expect(appended?.label).toBe('Anthropic')
  })

  it('resolves no selected preset when the selected id is not in the catalogue', async () => {
    const form = await mountForm()
    form.selectedPresetId.value = 'not-in-catalogue'

    expect(form.selectedPreset.value).toBeNull()
  })

  it('treats a backend with no default_params object as having an empty params map', async () => {
    const form = await mountForm()
    form.openEditForm(backend({ default_params: null as unknown as Record<string, unknown> }))

    expect(form.formData.default_params).toBe('{}')
  })

  it('refuses to create when required fields are missing', async () => {
    const form = await mountForm()
    form.openAddForm()

    const created = await form.createBackend()

    expect(created).toBeNull()
    expect(mockPost).not.toHaveBeenCalled()
  })

  it('returns null when a create succeeds with no response body', async () => {
    const form = await mountForm()
    form.openAddForm()
    form.patchForm({
      name: 'gw',
      display_name: 'Gateway',
      provider: 'openai',
      model_id: 'm',
      api_key: 'sk-1',
    })
    mockPost.mockResolvedValue({ data: null, error: undefined })

    const created = await form.createBackend()

    expect(created).toBeNull()
    expect(form.mode.value).toBe('create')
  })

  it('surfaces a thrown create failure as a form error', async () => {
    const form = await mountForm()
    form.openAddForm()
    form.patchForm({
      name: 'gw',
      display_name: 'Gateway',
      provider: 'openai',
      model_id: 'm',
      api_key: 'sk-1',
    })
    mockPost.mockRejectedValue(new Error('boom'))

    const created = await form.createBackend()

    expect(created).toBeNull()
    expect(form.formError.value).toBeTruthy()
    expect(form.saving.value).toBe(false)
  })

  it('refuses to update when no backend is being edited', async () => {
    const form = await mountForm()

    const updated = await form.updateBackend()

    expect(updated).toBeNull()
    expect(mockPatch).not.toHaveBeenCalled()
  })

  it('refuses to update when required fields are missing', async () => {
    const form = await mountForm()
    form.openEditForm(backend())
    form.patchForm({ display_name: '' })

    const updated = await form.updateBackend()

    expect(updated).toBeNull()
    expect(mockPatch).not.toHaveBeenCalled()
  })

  it('returns null when an update succeeds with no response body', async () => {
    const form = await mountForm()
    form.openEditForm(backend())
    mockPatch.mockResolvedValue({ data: null, error: undefined })

    const updated = await form.updateBackend()

    expect(updated).toBeNull()
    expect(form.editBackendId.value).toBe('mb-1')
  })

  it('surfaces a thrown update failure as a form error', async () => {
    const form = await mountForm()
    form.openEditForm(backend())
    mockPatch.mockRejectedValue(new Error('boom'))

    const updated = await form.updateBackend()

    expect(updated).toBeNull()
    expect(form.formError.value).toBeTruthy()
    expect(form.saving.value).toBe(false)
  })
})

import { describe, it, expect, beforeAll, afterAll, vi, beforeEach } from 'vitest'
import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { setActivePinia, createPinia } from 'pinia'
import { nextTick } from 'vue'

// The fixture and mount host live in ./helpers/adminAssistantViewHarness; the
// API doubles live in ./helpers/adminAssistantViewApi, so the branch spec
// shares them instead of carrying a second copy.
import {
  AdminAssistantView,
  mountAssistant,
  section,
  skill,
} from './helpers/adminAssistantViewHarness'
import type { components } from '../lib/api/schema'

vi.mock('../components/FeatureGate.vue', () => ({
  default: { template: '<div><slot /></div>' },
}))

vi.mock('../lib/api/client', async () => (await import('./helpers/adminAssistantViewApi')).adminAssistantApiMock())

type AssistantConfigUpdate = components['schemas']['AssistantConfigUpdate']
type SkillUpdate = components['schemas']['SkillUpdate']
type ContextSourceModeUpdate = components['schemas']['ContextSourceModeUpdate']

type RecordedPutBody = AssistantConfigUpdate | SkillUpdate | ContextSourceModeUpdate

interface RecordedPutRequest<Body extends RecordedPutBody> {
  body?: Body
  params?: { path?: Record<string, string> }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isStringRecord(value: unknown): value is Record<string, string> {
  return isRecord(value) && Object.values(value).every((entry) => typeof entry === 'string')
}

function putRequest<Body extends RecordedPutBody>(call: readonly unknown[]): RecordedPutRequest<Body> {
  const init = call[1]
  if (!isRecord(init)) {
    return {}
  }
  const body = isRecord(init.body) ? (init.body as Body) : undefined
  const params = isRecord(init.params) ? init.params : undefined
  const path = params !== undefined && isStringRecord(params.path) ? params.path : undefined
  return { body, params: path !== undefined ? { path } : undefined }
}

function errorResponse(detail: string) {
  return {
    error: {
      type: 'urn:problem:modulo:validation_error',
      title: 'Validation Error',
      status: 422,
      detail,
    },
    response: new Response(null, { status: 422 }),
  }
}

describe('AdminAssistantView', () => {
  let wrapper: VueWrapper | null = null

  beforeAll(async () => {
    setActivePinia(createPinia())
    wrapper = mount(AdminAssistantView)
    await vi.waitFor(() => {
      expect(wrapper!.text()).toContain('Configured Providers')
    }, { timeout: 60000, interval: 100 })
  }, 60000)

  afterAll(() => {
    wrapper?.unmount()
  })

  it('renders the config page title', () => {
    expect(wrapper!.text()).toContain('Assistant Configuration')
  })

  it('renders the system prompt section', () => {
    expect(wrapper!.text()).toContain('System Prompt')
  })

  it('renders the skills section', () => {
    expect(wrapper!.text()).toContain('Skills')
  })

  it('renders access list section', () => {
    expect(wrapper!.text()).toContain('Access List')
  })

  it('renders configured providers section', () => {
    expect(wrapper!.text()).toContain('Configured Providers')
  })
})

describe('AdminAssistantView — save flows', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('shows the loading skeleton before the config loads', async () => {
    const { api } = await import('../lib/api/client')
    vi.mocked(api.GET).mockImplementation(() => new Promise(() => {}))
    setActivePinia(createPinia())
    const wrapper = mount(AdminAssistantView)
    expect(wrapper.find('.animate-pulse').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders provider status from the model-backends list', async () => {
    const wrapper = await mountAssistant({
      backends: [{ provider: 'anthropic', has_credentials: true }],
    })

    const providers = wrapper.find('[data-testid="assistant-providers"]')
    expect(providers.text()).toContain('Anthropic')
    expect(providers.text()).toContain('OpenAI')
    expect(providers.text()).toContain('Configured')
    expect(providers.text()).toContain('Not set')
    wrapper.unmount()
  })

  it('saves the access list with the toggled role (readonly vue-query data fix, FAR-630)', async () => {
    // The config hydration spread-copies the query arrays into local reactive
    // state (vue-query data is deep-readonly), so toggleRole()'s push/splice
    // works and the saved access_list carries the toggled org_roles.
    const wrapper = await mountAssistant()

    const access = section(wrapper, 'Access List')!
    const operatorCheckbox = access.findAll('input[type="checkbox"]').find((c) => (c.element as HTMLInputElement).value === 'operator')
    await operatorCheckbox!.setValue(true)
    await nextTick()

    const save = access.findAll('button').find((b) => b.text().includes('Save Access List'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    // the toggle stuck: org_roles now ['admin', 'operator']
    expect(putRequest<AssistantConfigUpdate>(put).body?.access_list?.org_roles).toEqual(['admin', 'operator'])
    wrapper.unmount()
  })

  it('shows an access-list save failure inline', async () => {
    const { api } = await import('../lib/api/client')
    vi.mocked(api.PUT).mockResolvedValue(errorResponse('acl_denied'))
    const wrapper = await mountAssistant()

    const access = section(wrapper, 'Access List')!
    const save = access.findAll('button').find((b) => b.text().includes('Save Access List'))
    await save!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Failed to save access list')
    expect(wrapper.text()).toContain('acl_denied')
    wrapper.unmount()
  })

  it('saves the default model configuration with parsed allowed models', async () => {
    const wrapper = await mountAssistant()

    const model = section(wrapper, 'Default Model Configuration')!
    const nameInput = wrapper.find('[data-testid="assistant-model-name"]')
    await nameInput.setValue('claude-sonnet-4')
    const contextInput = wrapper.find('[data-testid="assistant-model-context"]')
    await contextInput.setValue('128000')
    const allowedModels = wrapper.find('[data-testid="assistant-allowed-models"]')
    await allowedModels.setValue('claude-sonnet-4, gpt-4o')

    const save = model.findAll('button').find((b) => b.text().includes('Save Model Config'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<AssistantConfigUpdate>(put).body).toEqual({
      default_provider: 'anthropic',
      default_model: 'claude-sonnet-4',
      default_context_window: 128000,
      allowed_providers: ['anthropic'],
      allowed_models: ['claude-sonnet-4', 'gpt-4o'],
      model_backend_id: '',
    })
    wrapper.unmount()
  })

  it('renders the system model backend select hydrated from config and saves the selected backend id', async () => {
    const backendId = '00000000-0000-0000-0000-000000000009'
    const wrapper = await mountAssistant({
      backends: [
        { id: backendId, name: 'main-backend', display_name: 'Main Backend', provider: 'anthropic', has_credentials: true },
      ],
      configOverrides: { model_backend_id: backendId },
    })

    const select = wrapper.findAllComponents({ name: 'Select' }).find((c) => c.attributes('data-testid') === 'assistant-model-backend')
    expect(select).toBeTruthy()
    expect(select!.props('modelValue')).toBe(backendId)
    expect(select!.text()).toContain('Main Backend')
    expect(select!.props('options')).toContainEqual({
      value: '',
      label: 'Use the first configured model backend',
    })

    await select!.emit('update:modelValue', '')
    await flushPromises()
    const model = section(wrapper, 'Default Model Configuration')!
    const save = model.findAll('button').find((b) => b.text().includes('Save Model Config'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<AssistantConfigUpdate>(put).body?.model_backend_id).toBe('')
    wrapper.unmount()
  })

  it('saves the hydrated non-empty model backend id', async () => {
    const backendId = '00000000-0000-0000-0000-000000000009'
    const wrapper = await mountAssistant({
      backends: [{ id: backendId, name: 'main-backend', provider: 'anthropic', has_credentials: true }],
      configOverrides: { model_backend_id: backendId },
    })

    const model = section(wrapper, 'Default Model Configuration')!
    const save = model.findAll('button').find((b) => b.text().includes('Save Model Config'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<AssistantConfigUpdate>(put).body?.model_backend_id).toBe(backendId)
    wrapper.unmount()
  })

  it('activates the allowed-provider chip on toggle (readonly vue-query data fix, FAR-630)', async () => {
    // Same readonly-hydration fix as the role toggles: modelConfig's
    // allowedProviders is spread-copied from the query data, so
    // toggleAllowedProvider()'s push works.
    const wrapper = await mountAssistant()

    const chip = wrapper.find('[data-testid="assistant-allowed-provider-openai"]')
    expect(chip.attributes('aria-pressed')).toBe('false')
    await chip.trigger('click')
    await nextTick()
    // the chip activated
    const chipAfter = wrapper.find('[data-testid="assistant-allowed-provider-openai"]')
    expect(chipAfter.attributes('aria-pressed')).toBe('true')
    wrapper.unmount()
  })

  it('saves the system prompt', async () => {
    const wrapper = await mountAssistant()

    const prompt = wrapper.find('[data-testid="assistant-system-prompt"]')
    await prompt.setValue('You are Assistant.')
    const promptSection = section(wrapper, 'System Prompt')
    const save = promptSection!.findAll('button').find((b) => b.text().includes('Save System Prompt'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<AssistantConfigUpdate>(put).body).toEqual({ system_prompt: 'You are Assistant.' })
    wrapper.unmount()
  })

  it('saves the additional guidance', async () => {
    const wrapper = await mountAssistant()

    const guidance = wrapper.find('[data-testid="assistant-guidance"]')
    await guidance.setValue('Always cite sources.')
    const guidanceSection = section(wrapper, 'Additional Guidance')
    const save = guidanceSection!.findAll('button').find((b) => b.text().includes('Save Guidance'))
    await save!.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<AssistantConfigUpdate>(put).body).toEqual({ additional_guidance: 'Always cite sources.' })
    wrapper.unmount()
  })

  it('renders the knowledge sources table and saves a source mode change', async () => {
    const wrapper = await mountAssistant({
      contextSources: { product_primer: 'always_on', page_context: 'tool', user_profile: 'off' },
    })

    const knowledge = section(wrapper, 'Knowledge Sources')
    expect(knowledge!.text()).toContain('Product Docs')
    expect(knowledge!.text()).toContain('search_documentation()')

    // all 7 context-source definitions render (missing modes default to always_on)
    const rows = knowledge!.findAll('tbody tr')
    expect(rows.length).toBe(7)

    // flip product_primer (first row) to tool via its PrimeVue Select
    const select = rows[0].findComponent({ name: 'Select' })
    await select.emit('update:modelValue', 'tool')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(put[0]).toBe('/api/v1/admin/assistant/context-sources/{source_key}')
    expect(putRequest<ContextSourceModeUpdate>(put).params?.path).toEqual({ source_key: 'product_primer' })
    expect(putRequest<ContextSourceModeUpdate>(put).body).toEqual({ source_mode: 'tool' })
    wrapper.unmount()
  })

  it('renders the skills table with triggers and toggles a skill inactive', async () => {
    const wrapper = await mountAssistant({ skills: [skill()] })

    const skills = wrapper.find('[data-testid="assistant-skills"]')
    expect(skills.text()).toContain('Deploy Helper')
    expect(skills.text()).toContain('deploy')
    expect(skills.text()).toContain('Active')

    const toggle = wrapper.find('[data-testid^="assistant-skill-toggle-"]')
    await toggle.trigger('click')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(put[0]).toBe('/api/v1/admin/assistant/skills/{skill_id}')
    expect(putRequest<SkillUpdate>(put).body).toEqual({ active: false })
    wrapper.unmount()
  })

  it('shows a skill toggle failure inline', async () => {
    const { api } = await import('../lib/api/client')
    const wrapper = await mountAssistant({ skills: [skill()] })
    vi.mocked(api.PUT).mockResolvedValue(errorResponse('skill_locked'))

    await wrapper.find('[data-testid^="assistant-skill-toggle-"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Failed to toggle skill')
    expect(wrapper.text()).toContain('skill_locked')
    wrapper.unmount()
  })

  it('renders the skills-as-knowledge table and saves a skill source mode', async () => {
    const wrapper = await mountAssistant({ skills: [skill()] })

    const skillsAsKnowledge = section(wrapper, 'Skills as Knowledge')
    expect(skillsAsKnowledge).toBeTruthy()

    const select = skillsAsKnowledge!.findAllComponents({ name: 'Select' })[0]
    await select.emit('update:modelValue', 'off')
    await flushPromises()

    const put = vi.mocked((await import('../lib/api/client')).api.PUT).mock.calls[0]
    expect(putRequest<ContextSourceModeUpdate>(put).params?.path).toEqual({ source_key: 'skill-1' })
    expect(putRequest<ContextSourceModeUpdate>(put).body).toEqual({ source_mode: 'off' })
    wrapper.unmount()
  })

  it('shows the no-skills empty state and hides the skills-as-knowledge section', async () => {
    const wrapper = await mountAssistant({ skills: [] })

    expect(wrapper.find('[data-testid="assistant-skills"]').text()).toContain('No skills configured yet')
    expect(section(wrapper, 'Skills as Knowledge')).toBeUndefined()
    wrapper.unmount()
  })

  it('does not render the dead primer-regenerate control (route never existed)', async () => {
    // FAR-1724: POST /api/v1/admin/assistant/primer/regenerate was never
    // implemented on the backend (routes/admin_assistant.py exposes only
    // /config, /available-providers, /skills, /context-sources), so the
    // control was removed. Pin the absence so it cannot silently return.
    const wrapper = await mountAssistant()

    expect(wrapper.find('[data-testid="assistant-primer-regenerate"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Regenerate Primer')
    wrapper.unmount()
  })
})

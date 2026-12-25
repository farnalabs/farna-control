import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick, reactive } from 'vue'

// The real vue-i18n plugin is installed by the global test setup, so this spec
// deliberately does NOT mock `vue-i18n` and does NOT stub `$t`: rendering the
// view exercises the real locale message compilation. That is the point of the
// first test - a literal `{{ diff }}` in the placeholder is a nested
// placeholder to vue-i18n and throws "Message compilation error: Not allowed
// nest placeholder" as the view renders (FAR-2901 review).
vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: vi.fn(),
    POST: vi.fn().mockResolvedValue({ data: {} }),
    PATCH: vi.fn().mockResolvedValue({ data: {} }),
  },
}))

import AgentEditorView from '../views/AgentEditorView.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import enUS from '../locales/en-US.js'
import { api } from '../lib/api/client'
import { useRoute, useRouter } from 'vue-router'

const apiGET = api.GET as ReturnType<typeof vi.fn>
const apiPOST = api.POST as ReturnType<typeof vi.fn>
const apiPATCH = api.PATCH as ReturnType<typeof vi.fn>
const route = (useRoute as unknown as () => {
  name: string | null
  params: Record<string, string>
  query: Record<string, string>
})()
const routerMock = useRouter() as unknown as {
  replace: ReturnType<typeof vi.fn>
  push: ReturnType<typeof vi.fn>
}

function seedCatalog() {
  apiGET.mockImplementation((url: string) => {
    if (url.includes('/model-backends')) {
      return Promise.resolve({
        data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] },
        error: undefined,
      })
    }
    if (url.includes('/schemas')) {
      return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  })
}

function mountEdit() {
  return mount(AgentEditorView, {
    global: { plugins: [createPinia()] },
  })
}

describe('AgentEditorView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    // A test may swap `useRoute` for a reactive route to exercise the
    // route-change watcher; restore the shared mock route afterwards.
    ;(useRoute as unknown as { mockReturnValue: (r: unknown) => void }).mockReturnValue(route)
    route.name = 'agent-create'
    route.params = {}
    route.query = {}
    seedCatalog()
  })

  function seedEditAgent() {
    apiGET.mockImplementation((url: string) => {
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [] }, error: undefined })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Agent One',
          description: 'Does things',
          prompt_template: 'Hello',
          model_backend_id: 'mb-1',
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
  }

  async function mountEditAndSave() {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    const wrapper = mountEdit()
    await flushPromises()
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await flushPromises()
    await nextTick()
    return wrapper
  }

  /**
   * Seed the catalog and, for an edit route, the agent under edit.
   *
   * Distinct from `seedEditAgent()` because the coverage cases need a populated
   * schema list (to change a binding) and need to force a per-request error, so
   * each test controls exactly which response fails.
   */
  function seedEditAgentWith(options: {
    backends?: Array<{ id: string; name: string; display_name?: string }>
    schemas?: Array<{ id: string; name: string }>
    agent?: Record<string, unknown>
    backendsError?: unknown
    schemasError?: unknown
    agentError?: unknown
  } = {}) {
    const agent = {
      id: 'agent-1',
      name: 'Agent One',
      description: 'Does things',
      prompt_template: 'Hello',
      model_backend_id: 'mb-1',
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-1',
      template_id: null,
      required_environment_capabilities: [],
      agent_commands: null,
      is_executable: true,
      ...options.agent,
    }
    apiGET.mockImplementation((url: string) => {
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: options.backends ?? [] }, error: options.backendsError })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: options.schemas ?? [] }, error: options.schemasError })
      }
      return Promise.resolve({ data: agent, error: options.agentError })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
  }

  /** Fill the create form's required fields, leaving the template id untouched. */
  async function fillRequiredCreate(wrapper: ReturnType<typeof mountEdit>) {
    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Agent')
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('Desc')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Prompt')
    const selects = wrapper.findAllComponents(AppSelect)
    await selects[0].vm.$emit('update:modelValue', 'mb-1')
    await selects[1].vm.$emit('update:modelValue', 'schema-1')
    await selects[2].vm.$emit('update:modelValue', 'schema-1')
    await nextTick()
  }

  it('renders the create form with the prompt placeholder compiled as literal text', async () => {
    const wrapper = mountEdit()
    await flushPromises()
    await nextTick()

    const prompt = wrapper.find('[data-testid="agent-editor-prompt"]')
    expect(prompt.exists()).toBe(true)
    // Without the i18n fix the mount above throws a message compilation error;
    // with it the placeholder resolves to the literal template example.
    expect(prompt.attributes('placeholder')).toBe('You are reviewing the following diff: {{ diff }}')
    // The subtitle names the outcome the page delivers.
    expect(wrapper.text()).toContain('New Agent')
  })

  it('compiles the prompt placeholder as literal text without a nested placeholder', () => {
    // The exact regression the review caught: a literal `{{ diff }}` is read by
    // vue-i18n as a nested placeholder and throws at render time. Compiling the
    // real bundled message must yield the literal template example.
    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    expect(() => i18n.global.t('views.AgentEditorView.prompt_template_placeholder')).not.toThrow()
    expect(i18n.global.t('views.AgentEditorView.prompt_template_placeholder')).toBe(
      'You are reviewing the following diff: {{ diff }}',
    )
  })

  it('clears the created notice query after saving an edited agent', async () => {
    seedEditAgent()
    route.query = { created: '1' }
    routerMock.replace.mockClear()
    const wrapper = await mountEditAndSave()

    expect(apiPATCH).toHaveBeenCalled()
    expect(routerMock.replace).toHaveBeenCalledWith({ name: 'agent-edit', params: { id: 'agent-1' }, query: {} })
    wrapper.unmount()
  })

  it('leaves the URL untouched when there is no created flag', async () => {
    seedEditAgent()
    route.query = {}
    routerMock.replace.mockClear()
    const wrapper = await mountEditAndSave()

    expect(apiPATCH).toHaveBeenCalled()
    expect(routerMock.replace).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('gives each labelled text control an accessible name via aria-label (FAR-366 a11y)', async () => {
    const wrapper = mountEdit()
    await flushPromises()
    await nextTick()

    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    const expected: Record<string, string> = {
      'agent-editor-name': i18n.global.t('views.AgentEditorView.name'),
      'agent-editor-description': i18n.global.t('views.AgentEditorView.description'),
      'agent-editor-prompt': i18n.global.t('views.AgentEditorView.prompt_template'),
      'agent-editor-template-id': i18n.global.t('views.AgentEditorView.template_id'),
      'agent-editor-capabilities': i18n.global.t('views.AgentEditorView.required_environment_capabilities'),
      'agent-editor-commands': i18n.global.t('views.AgentEditorView.agent_commands'),
    }
    for (const [testid, label] of Object.entries(expected)) {
      const control = wrapper.find(`[data-testid="${testid}"]`)
      expect(control.exists(), testid).toBe(true)
      expect(control.attributes('aria-label'), testid).toBe(label)
    }
    wrapper.unmount()
  })

  it('shows the loading state until the catalog request settles', async () => {
    let releaseCatalog!: () => void
    const catalogGate = new Promise<void>((resolve) => {
      releaseCatalog = resolve
    })
    apiGET.mockImplementation(async (url: string) => {
      await catalogGate
      if (url.includes('/model-backends')) {
        return { data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined }
      }
      return { data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined }
    })

    const wrapper = mountEdit()
    await nextTick()

    expect(wrapper.find('[data-testid="agent-editor-loading"]').exists()).toBe(true)
    expect(wrapper.find('form').exists()).toBe(false)

    releaseCatalog()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-loading"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('surfaces a model-backend load failure and recovers when retried', async () => {
    seedEditAgentWith({ backendsError: { detail: 'backends unavailable' } })

    const wrapper = mountEdit()
    const alert = () => wrapper.find('[data-testid="agent-editor-load-error"]')
    await vi.waitFor(() => expect(alert().exists()).toBe(true))
    expect(alert().text()).toContain('backends unavailable')
    expect(wrapper.find('form').exists()).toBe(false)

    // The retry affordance re-runs the load; a now-healthy catalog renders the form.
    seedCatalog()
    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(alert().exists()).toBe(false)
    wrapper.unmount()
  })

  it('surfaces a schema-catalog load failure', async () => {
    seedEditAgentWith({ schemasError: { detail: 'schemas unavailable' } })

    const wrapper = mountEdit()
    await vi.waitFor(() =>
      expect(wrapper.find('[data-testid="agent-editor-load-error"]').exists()).toBe(true),
    )
    expect(wrapper.find('[data-testid="agent-editor-load-error"]').text()).toContain('schemas unavailable')
    wrapper.unmount()
  })

  it('reports a missing agent id on the edit route rather than loading nothing', async () => {
    route.name = 'agent-edit'
    route.params = {}
    seedEditAgentWith()

    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    const wrapper = mountEdit()
    await vi.waitFor(() =>
      expect(wrapper.find('[data-testid="agent-editor-load-error"]').exists()).toBe(true),
    )
    expect(wrapper.find('[data-testid="agent-editor-load-error"]').text()).toContain(
      i18n.global.t('views.AgentEditorView.load_agent_failed'),
    )
    wrapper.unmount()
  })

  it('surfaces a failure to fetch the agent under edit', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    seedEditAgentWith({ agentError: { detail: 'agent not found' } })

    const wrapper = mountEdit()
    await vi.waitFor(() =>
      expect(wrapper.find('[data-testid="agent-editor-load-error"]').exists()).toBe(true),
    )
    expect(wrapper.find('[data-testid="agent-editor-load-error"]').text()).toContain('agent not found')
    wrapper.unmount()
  })

  it('creates an agent with a normalised payload and navigates to its edit route', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-9' }, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-name"]').setValue('  My Agent  ')
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('  Reviews diffs.  ')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('You are reviewing the following diff: {{ diff }}')
    await wrapper.find('[data-testid="agent-editor-template-id"]').setValue('  123e4567-e89b-12d3-a456-426614174000  ')
    await wrapper.find('[data-testid="agent-editor-capabilities"]').setValue('docker, network docker   gpu')
    await wrapper.find('[data-testid="agent-editor-commands"]').setValue('echo one\n\n  echo two  \n')
    await wrapper.find('[data-testid="agent-editor-executable"]').setValue(false)

    const selects = wrapper.findAllComponents(AppSelect)
    await selects[0].vm.$emit('update:modelValue', 'mb-1')
    await selects[1].vm.$emit('update:modelValue', 'schema-1')
    await selects[2].vm.$emit('update:modelValue', 'schema-1')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(routerMock.replace).toHaveBeenCalled())

    expect(apiPOST).toHaveBeenCalledTimes(1)
    expect(apiPOST.mock.calls[0][0]).toBe('/api/v1/agents')
    expect(apiPOST.mock.calls[0][1].body).toEqual({
      name: 'My Agent',
      description: 'Reviews diffs.',
      is_executable: false,
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-1',
      prompt_template: 'You are reviewing the following diff: {{ diff }}',
      model_backend_id: 'mb-1',
      prompt_always_visible: false,
      required_environment_capabilities: ['docker', 'network', 'gpu'],
      template_id: '123e4567-e89b-12d3-a456-426614174000',
      agent_commands: ['echo one', 'echo two'],
    })
    expect(routerMock.replace).toHaveBeenCalledWith({
      name: 'agent-edit',
      params: { id: 'agent-9' },
      query: { created: '1' },
    })
    wrapper.unmount()
  })

  it('creates an agent with empty optional fields sent as null or empty values', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-10' }, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Minimal')
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('Runs nothing')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Say nothing.')

    const selects = wrapper.findAllComponents(AppSelect)
    await selects[0].vm.$emit('update:modelValue', 'mb-1')
    await selects[1].vm.$emit('update:modelValue', 'schema-1')
    await selects[2].vm.$emit('update:modelValue', 'schema-1')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalled())

    const body = apiPOST.mock.calls[0][1].body
    expect(body.template_id).toBeNull()
    expect(body.required_environment_capabilities).toEqual([])
    expect(body.agent_commands).toBeNull()
    expect(body.is_executable).toBe(true)
    wrapper.unmount()
  })

  it('submits a blank template id as null and never shows a template error', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-11' }, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await fillRequiredCreate(wrapper)
    // The template id is deliberately left blank: it means "no template".
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(1))

    expect(apiPOST.mock.calls[0][1].body.template_id).toBeNull()
    expect(wrapper.find('#agent-editor-template-id-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('submits a valid UUID template id, trimmed', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-12' }, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await fillRequiredCreate(wrapper)
    await wrapper
      .find('[data-testid="agent-editor-template-id"]')
      .setValue('  123e4567-e89b-12d3-a456-426614174000  ')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(1))

    expect(apiPOST.mock.calls[0][1].body.template_id).toBe('123e4567-e89b-12d3-a456-426614174000')
    expect(wrapper.find('#agent-editor-template-id-error').exists()).toBe(false)
    wrapper.unmount()
  })

  it('rejects a non-UUID template id with a field error and does not submit', async () => {
    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await fillRequiredCreate(wrapper)
    // A name is not a template id: the API types template_id as a UUID FK.
    await wrapper.find('[data-testid="agent-editor-template-id"]').setValue('opencode')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()

    expect(apiPOST).not.toHaveBeenCalled()
    const fieldError = wrapper.find('#agent-editor-template-id-error')
    expect(fieldError.exists()).toBe(true)
    expect(fieldError.text()).toBe(i18n.global.t('views.AgentEditorView.template_id_invalid'))
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain(
      i18n.global.t('views.AgentEditorView.validation_failed'),
    )
    wrapper.unmount()
  })

  it('rejects a non-UUID template id on the edit route with a field error and no PATCH', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    seedEditAgentWith()
    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    // The edit form loads with a null template id; a name is still not a UUID.
    await wrapper.find('[data-testid="agent-editor-template-id"]').setValue('opencode')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()

    expect(apiPATCH).not.toHaveBeenCalled()
    const fieldError = wrapper.find('#agent-editor-template-id-error')
    expect(fieldError.exists()).toBe(true)
    expect(fieldError.text()).toBe(i18n.global.t('views.AgentEditorView.template_id_invalid'))
    wrapper.unmount()
  })

  it('surfaces a create failure and does not navigate away', async () => {
    apiPOST.mockResolvedValue({ data: undefined, error: { detail: 'name already taken' } })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Taken')
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('Dup')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Prompt')
    const selects = wrapper.findAllComponents(AppSelect)
    await selects[0].vm.$emit('update:modelValue', 'mb-1')
    await selects[1].vm.$emit('update:modelValue', 'schema-1')
    await selects[2].vm.$emit('update:modelValue', 'schema-1')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    const alert = () => wrapper.find('[data-testid="agent-editor-submit-error"]')
    await vi.waitFor(() => expect(alert().exists()).toBe(true))
    expect(alert().text()).toContain('name already taken')
    expect(routerMock.replace).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('catches a thrown create request and surfaces its message', async () => {
    apiPOST.mockRejectedValue(new Error('network down'))

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Network Agent')
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('Desc')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Prompt')
    const selects = wrapper.findAllComponents(AppSelect)
    await selects[0].vm.$emit('update:modelValue', 'mb-1')
    await selects[1].vm.$emit('update:modelValue', 'schema-1')
    await selects[2].vm.$emit('update:modelValue', 'schema-1')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    const alert = () => wrapper.find('[data-testid="agent-editor-submit-error"]')
    await vi.waitFor(() => expect(alert().exists()).toBe(true))
    expect(alert().text()).toContain('network down')
    wrapper.unmount()
  })

  it('blocks an empty create submit and shows every required-field error', async () => {
    const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()

    expect(apiPOST).not.toHaveBeenCalled()
    const text = wrapper.text()
    for (const key of [
      'name_required',
      'description_required',
      'prompt_template_required',
      'model_backend_required',
      'input_schema_required',
      'output_schema_required',
      'validation_failed',
    ] as const) {
      expect(text, key).toContain(i18n.global.t(`views.AgentEditorView.${key}`))
    }
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('sends only schema bindings that changed on an edit save', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    seedEditAgentWith({
      backends: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }],
      schemas: [
        { id: 'schema-1', name: 'Input' },
        { id: 'schema-2', name: 'Output' },
      ],
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    const selects = wrapper.findAllComponents(AppSelect)
    await selects[1].vm.$emit('update:modelValue', 'schema-2')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))
    // A second PATCH call after the post-save refetch has re-applied the agent.
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))

    const firstBody = apiPATCH.mock.calls[0][1].body
    expect(firstBody.input_schema_id).toBe('schema-2')
    expect('output_schema_id' in firstBody).toBe(false)

    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await wrapper.findAllComponents(AppSelect)[2].vm.$emit('update:modelValue', 'schema-2')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(2))

    const secondBody = apiPATCH.mock.calls[1][1].body
    expect(secondBody.output_schema_id).toBe('schema-2')
    expect('input_schema_id' in secondBody).toBe(false)
    wrapper.unmount()
  })

  it('surfaces an edit save failure', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    seedEditAgentWith()
    apiPATCH.mockResolvedValue({ data: undefined, error: { detail: 'agent not saved' } })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('form').trigger('submit.prevent')
    const alert = () => wrapper.find('[data-testid="agent-editor-submit-error"]')
    await vi.waitFor(() => expect(alert().exists()).toBe(true))
    expect(alert().text()).toContain('agent not saved')
    wrapper.unmount()
  })

  it('keeps the edited form usable when the post-save refetch fails', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    seedEditAgentWith()
    // First agent read succeeds; the read after the successful PATCH fails.
    const agentResponse = { data: undefined, error: { detail: 'refetch failed' } }
    let agentReads = 0
    apiGET.mockImplementation((url: string) => {
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      agentReads += 1
      if (agentReads === 1) {
        return Promise.resolve({
          data: {
            id: 'agent-1',
            name: 'Agent One',
            description: 'Does things',
            prompt_template: 'Hello',
            model_backend_id: 'mb-1',
            input_schema_id: 'schema-1',
            output_schema_id: 'schema-1',
            template_id: null,
            required_environment_capabilities: [],
            agent_commands: null,
            is_executable: true,
          },
          error: undefined,
        })
      }
      return Promise.resolve(agentResponse)
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Agent One Edited')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))
    await flushPromises()

    // The view stays mounted on the still-valid form; no submit error is raised
    // because the PATCH itself succeeded.
    expect(wrapper.find('form').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(false)
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe(
      'Agent One Edited',
    )
    wrapper.unmount()
  })

  it('navigates back to the pipelines list on cancel', async () => {
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await wrapper.find('[data-testid="agent-editor-cancel"]').trigger('click')
    expect(routerMock.push).toHaveBeenCalledWith({ name: 'pipeline-list' })
    wrapper.unmount()
  })

  it('resets submit state and reloads when the route switches to another agent', async () => {
    const reactiveRoute = reactive({
      name: 'agent-edit' as string | null,
      params: { id: 'agent-1' } as Record<string, string>,
      query: {} as Record<string, string>,
    })
    ;(useRoute as unknown as { mockReturnValue: (r: unknown) => void }).mockReturnValue(reactiveRoute)
    seedEditAgentWith()

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    // Leave a submit error on screen so the reset is observable.
    apiPATCH.mockResolvedValue({ data: undefined, error: { detail: 'save failed' } })
    await wrapper.find('form').trigger('submit.prevent')
    const submitError = () => wrapper.find('[data-testid="agent-editor-submit-error"]')
    await vi.waitFor(() => expect(submitError().exists()).toBe(true))

    const readsBefore = apiGET.mock.calls.length
    reactiveRoute.params = { id: 'agent-2' }

    await vi.waitFor(() => expect(apiGET.mock.calls.length).toBeGreaterThan(readsBefore))
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(submitError().exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows based-on provenance and flips to edited after the first save while keeping the source provenance', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    const source = {
      identifier: 'persona-pull-request-reviewer',
      version: '1.0.0',
      digest: 'sha256:' + 'a'.repeat(64),
      provenance_class: 'observed',
    }
    let agentReads = 0
    apiGET.mockImplementation((url: string) => {
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      }
      agentReads += 1
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Pull Request Reviewer',
          description: 'Reviews a pull request.',
          prompt_template: 'Original prompt',
          model_backend_id: null,
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
          catalogue_source: source,
          diverged_from_source: agentReads > 1,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    const provenance = () => wrapper.find('[data-testid="agent-editor-catalogue-source-provenance"]')
    const status = () => wrapper.find('[data-testid="agent-editor-catalogue-source-status"]')
    expect(provenance().text()).toContain(
      'Based on persona-pull-request-reviewer, version 1.0.0, digest ' + source.digest,
    )
    expect(status().text()).toBe('Matches source')

    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Edited prompt')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))
    await vi.waitFor(() => expect(status().text()).toBe('Edited from source'))

    expect(apiPATCH.mock.calls[0][1].body.prompt_template).toBe('Edited prompt')
    expect(apiPATCH.mock.calls[0][1].body.model_backend_id).toBeNull()
    expect(apiPATCH.mock.calls[0][1].body.catalogue_source).toBeUndefined()
    expect(provenance().text()).toContain(
      'Based on persona-pull-request-reviewer, version 1.0.0, digest ' + source.digest,
    )
    wrapper.unmount()
  })
})

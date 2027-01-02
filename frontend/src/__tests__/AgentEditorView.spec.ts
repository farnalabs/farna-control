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

vi.mock('../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn().mockResolvedValue('ws-1'),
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
    if (url === '/api/v1/auth/permissions') {
      return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
    }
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

function selectByTestId(wrapper: ReturnType<typeof mountEdit>, testid: string) {
  const target = wrapper.find(`[data-testid="${testid}"]`)
  expect(target.exists(), `${testid} must render`).toBe(true)
  const matches = wrapper.findAllComponents(AppSelect).filter((candidate) => {
    const el = candidate.element as HTMLElement
    return el === target.element || el.contains(target.element) || target.element.contains(el)
  })
  expect(matches.length, `${testid} must be one AppSelect`).toBe(1)
  return matches[0]
}

async function choose(wrapper: ReturnType<typeof mountEdit>, testid: string, value: string) {
  selectByTestId(wrapper, testid).vm.$emit('update:modelValue', value)
  await nextTick()
}

function selectedValue(wrapper: ReturnType<typeof mountEdit>, testid: string) {
  return selectByTestId(wrapper, testid).props('modelValue')
}

function optionCount(wrapper: ReturnType<typeof mountEdit>, testid: string) {
  return ((selectByTestId(wrapper, testid).props('options') as unknown[] | undefined) ?? []).length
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
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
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
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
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
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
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
      if (url === '/api/v1/auth/permissions') {
        return { data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined }
      }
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

    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
    await nextTick()

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(routerMock.replace).toHaveBeenCalled())

    expect(apiPOST).toHaveBeenCalledTimes(2)
    expect(apiPOST.mock.calls[0][0]).toBe('/api/v1/agents')
    expect(apiPOST.mock.calls[0][1].body).toEqual({
      name: 'My Agent',
      workspace_id: 'ws-1',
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
      kind: 'harness',
      slug: 'my-agent',
    })
    expect(apiPOST.mock.calls[1][0]).toBe('/api/v1/agents/{agent_id}/versions')
    expect(apiPOST.mock.calls[1][1].params).toEqual({ path: { agent_id: 'agent-9' } })
    expect(apiPOST.mock.calls[1][1].body).toMatchObject({
      kind: 'harness',
      harness: 'opencodev1',
      model_class: null,
      prompt_template: 'You are reviewing the following diff: {{ diff }}',
      model_backend_id: 'mb-1',
      input_schema_id: 'schema-1',
      output_schema_id: 'schema-1',
      required_environment_capabilities: ['docker', 'network', 'gpu'],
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

    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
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
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))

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
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))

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
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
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
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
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

    await choose(wrapper, 'agent-editor-input-schema', 'schema-2')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))
    // A second PATCH call after the post-save refetch has re-applied the agent.
    await vi.waitFor(() => expect(apiPATCH).toHaveBeenCalledTimes(1))

    const firstBody = apiPATCH.mock.calls[0][1].body
    expect(firstBody.input_schema_id).toBe('schema-2')
    expect('output_schema_id' in firstBody).toBe(false)

    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-output-schema', 'schema-2')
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
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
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
  it('clears edit form values when switching from edit to create', async () => {
    const reactiveRoute = reactive({
      name: 'agent-edit' as string | null,
      params: { id: 'agent-1' } as Record<string, string>,
      query: {} as Record<string, string>,
    })
    ;(useRoute as unknown as { mockReturnValue: (r: unknown) => void }).mockReturnValue(reactiveRoute)
    seedEditAgentWith()

    const wrapper = mountEdit()
    await vi.waitFor(() => expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('Agent One'))

    reactiveRoute.name = 'agent-create'
    reactiveRoute.params = {}
    await vi.waitFor(() => expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe(''))
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    wrapper.unmount()
  })

  it('applies existing and seeded start_from query when the route changes', async () => {
    const reactiveRoute = reactive({
      name: 'agent-edit' as string | null,
      params: { id: 'agent-1' } as Record<string, string>,
      query: {} as Record<string, string>,
    })
    ;(useRoute as unknown as { mockReturnValue: (r: unknown) => void }).mockReturnValue(reactiveRoute)
    seedEditAgentWith()

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    reactiveRoute.query = { start_from: 'existing' }
    reactiveRoute.name = 'agent-create'
    reactiveRoute.params = {}
    await vi.waitFor(() => expect(selectedValue(wrapper, 'agent-editor-start-mode')).toBe('existing'))

    reactiveRoute.query = { start_from: 'seeded' }
    reactiveRoute.params = { id: 'agent-2' }
    await vi.waitFor(() => expect(selectedValue(wrapper, 'agent-editor-start-mode')).toBe('seeded'))
    wrapper.unmount()
  })

  it('creates an inline LLM agent without creating a version draft and hides publish', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-inline' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await choose(wrapper, 'agent-editor-kind', 'inline_llm')
    await fillRequiredCreate(wrapper)
    expect(wrapper.find('[data-testid="agent-editor-publish"]').exists()).toBe(false)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(routerMock.replace).toHaveBeenCalled())

    expect(apiPOST).toHaveBeenCalledTimes(1)
    expect(apiPOST.mock.calls[0][0]).toBe('/api/v1/agents')
    expect(apiPOST.mock.calls[0][1].body.kind).toBe('inline_llm')
    wrapper.unmount()
  })

  it('starts from an existing agent version, pins the parent and shows based-on', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { id: 'draft-1' }, error: undefined })
      }
      return Promise.resolve({ data: { id: 'new-agent' }, error: undefined })
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      }
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: { items: [{ id: 'agent-9', name: 'Source Agent', description: 'Source desc', kind: 'harness', prompt_template: 'Source prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] },
          error: undefined,
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'ver-7', version_no: 7, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Version prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', required_environment_capabilities: ['docker'], agent_commands: ['echo hi'], token_budget: 512, parameter_schema_id: 'ps-7', schema_profile: 'provider-strict' },
              { id: 'ver-8', version_no: 8, status: 'draft', kind: 'harness', harness: 'opencodev1', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-7')
    await nextTick()

    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('Source Agent')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v7')
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('Source Agent copy')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Version prompt')
    expect((wrapper.find('[data-testid="agent-editor-model-class"]').element as HTMLInputElement).value).toBe('builder')

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))
    const versionCall = apiPOST.mock.calls[1]
    expect(versionCall[0]).toBe('/api/v1/agents/{agent_id}/versions')
    expect(versionCall[1].body.parent_version_id).toBe('ver-7')
    expect(versionCall[1].body.harness).toBe('opencodev1')
    expect(versionCall[1].body.model_class).toBe('builder')
    expect(versionCall[1].body.prompt_template).toBe('Version prompt')
    expect(versionCall[1].body.required_environment_capabilities).toEqual(['docker'])
    expect(versionCall[1].body.agent_commands).toEqual(['echo hi'])
    expect(versionCall[1].body.token_budget).toBe(512)
    expect(versionCall[1].body.parameter_schema_id).toBe('ps-7')
    expect(versionCall[1].body.schema_profile).toBe('provider-strict')
    expect(apiPOST.mock.calls[0][1].body.token_budget).toBe(512)
    wrapper.unmount()
  })

  it('does not show based-on or pin a parent for an inline agent source version', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockResolvedValue({ data: { id: 'new-inline' }, error: undefined })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      }
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      }
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: { items: [{ id: 'agent-inline', name: 'Inline Source', description: 'Desc', kind: 'inline_llm', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] },
          error: undefined,
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: { items: [{ id: 'ver-inline', version_no: 3, status: 'published', kind: 'inline_llm', prompt_template: 'Inline version', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-inline')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-inline')
    await nextTick()

    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Inline version')

    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(1))
    expect(apiPOST.mock.calls[0][0]).toBe('/api/v1/agents')
    expect(apiPOST.mock.calls[0][1].body.kind).toBe('inline_llm')
    wrapper.unmount()
  })

  it('starts from a seeded library example and links its library origin', async () => {
    route.query = { start_from: 'seeded' }
    apiPOST.mockResolvedValue({ data: { id: 'seeded-new' }, error: undefined })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      }
      if (url === '/api/v1/libraries') {
        return Promise.resolve({
          data: { items: [{ id: 'lib-1', name: 'Seeded Agent', slug: 'seeded-agent', description: 'Seeded desc', content_json: { prompt_template: 'Seeded prompt', kind: 'inline_llm' } }] },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-example"]').exists()).toBe(true))
    expect(apiGET).toHaveBeenCalledWith('/api/v1/libraries', {
      params: { query: { primitive_type: 'agent', page: 1, page_size: 100 } },
    })
    await choose(wrapper, 'agent-editor-start-example', 'lib-1')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('Seeded Agent')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Seeded prompt')
    expect(selectedValue(wrapper, 'agent-editor-kind')).toBe('inline_llm')

    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(routerMock.replace).toHaveBeenCalled())
    expect(apiPOST).toHaveBeenCalledTimes(1)
    expect(apiPOST.mock.calls[0][1].body.library_id).toBe('lib-1')
    expect(apiPOST.mock.calls[0][1].body.slug).toBe('seeded-agent')
    wrapper.unmount()
  })

  it('surfaces a start-from source load failure without blocking the form', async () => {
    route.query = { start_from: 'existing' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: undefined, error: { detail: 'agents unavailable' } })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-source-error"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-source-error"]').text()).toContain('agents unavailable')
    expect(wrapper.find('form').exists()).toBe(true)
    wrapper.unmount()
  })

  it('publishes a harness draft from the editor and announces the digest', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) {
        return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      }
      if (url.includes('/schemas')) {
        return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'draft-9', version_no: 3, status: 'draft', kind: 'harness', parent_version_id: 'ver-2', parent_version_no: 2, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', required_environment_capabilities: ['docker'], agent_commands: ['cmd'] },
              { id: 'ver-2', version_no: 2, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Published v2', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' },
              { id: 'ver-1', version_no: 1, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Published v1', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Harness Agent',
          description: 'Desc',
          kind: 'harness',
          slug: 'harness-agent',
          prompt_template: 'Legacy',
          model_backend_id: 'mb-1',
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          current_version_id: 'ver-2',
          current_version_no: 2,
          current_version_parent_no: 1,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: { id: 'draft-9' }, error: undefined })
      return Promise.resolve({ data: {}, error: undefined })
    })
    apiPOST.mockResolvedValue({
      data: { id: 'draft-9', version_no: 3, status: 'published', bundle_digest: 'sha256:published' },
      error: undefined,
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Draft prompt')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('Harness Agent')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v2')
    await choose(wrapper, 'agent-editor-parent-version', 'ver-1')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v1')
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Publish this prompt')

    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-published"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('Published version 3')
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('sha256:published')
    const versionPatch = apiPATCH.mock.calls.find((call) => String(call[0]).includes('/versions/'))
    expect(versionPatch?.[1].body.parent_version_id).toBe('ver-1')
    expect(versionPatch?.[1].body.prompt_template).toBe('Publish this prompt')
    expect(apiPOST).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}/publish', {
      params: { path: { agent_id: 'agent-1', version_id: 'draft-9' } },
    })
    wrapper.unmount()
  })

  it('validates model class before publishing and sends no publish request', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-x' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await nextTick()
    expect(wrapper.find('#agent-editor-model-class-error').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('fields need attention')
    expect(apiPOST).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('creates and publishes from the create page and announces the version and digest', async () => {
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { id: 'draft-1' }, error: undefined })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/publish') {
        return Promise.resolve({ data: { id: 'draft-1', version_no: 1, status: 'published', bundle_digest: 'sha256:created' }, error: undefined })
      }
      return Promise.resolve({ data: { id: 'agent-new' }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('builder')
    await nextTick()
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-published"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('Published version 1')
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('sha256:created')
    expect(apiPOST).toHaveBeenCalledTimes(3)
    expect(apiPOST.mock.calls[2][0]).toBe('/api/v1/agents/{agent_id}/versions/{version_id}/publish')
    expect(routerMock.replace).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('switches start modes, loads each source once and clears selections', async () => {
    let agentListCalls = 0
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') {
        agentListCalls += 1
        return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: 'Desc', kind: 'harness', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { items: [{ id: 'ver-1', version_no: 1, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'V', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      }
      if (url === '/api/v1/libraries') {
        return Promise.resolve({ data: { items: [{ id: 'lib-1', name: 'Example', slug: 'example', description: 'D', content_json: { prompt_template: 'E', kind: 'inline_llm' } }] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-agent')).toBe(2))
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await flushPromises()
    expect(agentListCalls).toBe(1)

    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-1')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(true)
    await choose(wrapper, 'agent-editor-start-agent', '')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)

    await choose(wrapper, 'agent-editor-start-mode', 'seeded')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-example')).toBe(2))
    await choose(wrapper, 'agent-editor-start-example', 'lib-1')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('E')
    await choose(wrapper, 'agent-editor-start-example', '')
    await nextTick()
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await nextTick()
    wrapper.unmount()
  })

  it('prefills a minimal source version and falls back to the source agent fields', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { id: 'draft-min' }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-min' }, error: undefined })
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents') {
        return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: null, kind: 'harness', prompt_template: 'Agent prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'ver-3', version_no: 3, status: 'published', kind: 'harness', harness: null, model_class: null, prompt_template: null, model_backend_id: null, input_schema_id: null, output_schema_id: null, required_environment_capabilities: null, agent_commands: null },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-3')
    await nextTick()
    await wrapper.find('[data-testid="agent-editor-description"]').setValue('Desc')
    await wrapper.find('[data-testid="agent-editor-slug"]').setValue('custom-slug')
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))
    const versionBody = apiPOST.mock.calls[1][1].body
    expect(versionBody.harness).toBeNull()
    expect(versionBody.model_class).toBeNull()
    expect(versionBody.prompt_template).toBe('Agent prompt')
    expect(versionBody.model_backend_id).toBe('mb-1')
    expect(versionBody.input_schema_id).toBe('schema-1')
    expect(versionBody.output_schema_id).toBe('schema-1')
    expect(versionBody.required_environment_capabilities).toEqual([])
    expect(versionBody.agent_commands).toBeNull()
    expect(versionBody.parent_version_id).toBe('ver-3')
    expect(apiPOST.mock.calls[0][1].body.slug).toBe('custom-slug')
    wrapper.unmount()
  })

  it('surfaces source version and seeded example load failures', async () => {
    route.query = { start_from: 'existing' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: 'D', kind: 'harness', prompt_template: 'P' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: undefined, error: { detail: 'versions unavailable' } })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const first = mountEdit()
    await vi.waitFor(() => expect(first.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(first, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(first.find('[data-testid="agent-editor-source-error"]').exists()).toBe(true))
    expect(first.find('[data-testid="agent-editor-source-error"]').text()).toContain('versions unavailable')
    first.unmount()

    route.query = { start_from: 'seeded' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/libraries') return Promise.resolve({ data: undefined, error: { detail: 'library unavailable' } })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const second = mountEdit()
    await vi.waitFor(() => expect(second.find('[data-testid="agent-editor-source-error"]').exists()).toBe(true))
    expect(second.find('[data-testid="agent-editor-source-error"]').text()).toContain('library unavailable')
    second.unmount()
  })

  it('prefills seeded harness examples and handles a null content payload', async () => {
    route.query = { start_from: 'seeded' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/libraries') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'lib-h', name: 'Harness Seed', slug: '', description: null, content_json: { kind: 'harness', harness: 'opencodev1', model_class: 'builder', required_environment_capabilities: ['docker', 7] } },
              { id: 'lib-n', name: 'Null Seed', slug: 'null-seed', description: 'Desc', content_json: null },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-example"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-example', 'lib-h')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-kind')).toBe('harness')
    expect(selectedValue(wrapper, 'agent-editor-harness')).toBe('opencodev1')
    expect((wrapper.find('[data-testid="agent-editor-model-class"]').element as HTMLInputElement).value).toBe('builder')
    expect((wrapper.find('[data-testid="agent-editor-capabilities"]').element as HTMLInputElement).value).toBe('docker')
    expect((wrapper.find('[data-testid="agent-editor-slug"]').element as HTMLInputElement).value).toBe('harness-seed')
    await choose(wrapper, 'agent-editor-start-example', 'lib-n')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-kind')).toBe('inline_llm')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-slug"]').element as HTMLInputElement).value).toBe('null-seed')
    wrapper.unmount()
  })

  it('loads a harness agent with a published current version and no draft', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'ver-2', version_no: 2, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Published v2', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', required_environment_capabilities: ['docker'], agent_commands: ['cmd'] },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Harness Agent',
          description: 'Desc',
          kind: 'harness',
          slug: 'harness-agent',
          prompt_template: 'Legacy',
          model_backend_id: 'mb-1',
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          current_version_id: 'ver-2',
          current_version_no: 2,
          current_version_parent_no: 1,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
    apiPOST.mockResolvedValue({ data: { id: 'draft-new' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Published v2')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v2')
    await choose(wrapper, 'agent-editor-parent-version', '')
    await nextTick()
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    await choose(wrapper, 'agent-editor-parent-version', 'ver-2')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(1))
    expect(apiPOST.mock.calls[0][0]).toBe('/api/v1/agents/{agent_id}/versions')
    expect(apiPOST.mock.calls[0][1].body.parent_version_id).toBe('ver-2')
    wrapper.unmount()
  })

  it('loads a harness agent with no versions and saves a draft with empty harness fields', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { items: [] }, error: undefined })
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Empty Harness',
          description: 'Desc',
          kind: 'harness',
          slug: 'empty-harness',
          prompt_template: 'Legacy',
          model_backend_id: null,
          input_schema_id: null,
          output_schema_id: null,
          current_version_id: null,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
    apiPOST.mockResolvedValue({ data: { id: 'draft-empty' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    await choose(wrapper, 'agent-editor-harness', '')
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('')
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(1))
    const body = apiPOST.mock.calls[0][1].body
    expect(body.harness).toBeNull()
    expect(body.model_class).toBeNull()
    expect(body.model_backend_id).toBe('mb-1')
    expect(body.input_schema_id).toBe('schema-1')
    wrapper.unmount()
  })

  it('surfaces a harness versions load error on edit', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: undefined, error: { detail: 'versions failed' } })
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-load-error"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-load-error"]').text()).toContain('versions failed')
    wrapper.unmount()
  })

  it('loads a draft with null parent and fields, and patches it on save', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'draft-null', version_no: 1, status: 'draft', kind: 'harness', parent_version_id: null, parent_version_no: null, harness: null, model_class: null, prompt_template: null, model_backend_id: null, input_schema_id: null, output_schema_id: null, required_environment_capabilities: null, agent_commands: null },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: { id: 'draft-null' }, error: undefined })
      return Promise.resolve({ data: {}, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    await wrapper.find('[data-testid="agent-editor-prompt"]').setValue('Prompt')
    await choose(wrapper, 'agent-editor-harness', 'opencodev1')
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('builder')
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => String(call[0]).includes('/versions/'))).toBe(true))
    const versionPatch = apiPATCH.mock.calls.find((call) => String(call[0]).includes('/versions/'))
    expect(versionPatch?.[1].body.parent_version_id).toBeNull()
    expect(versionPatch?.[1].body.harness).toBe('opencodev1')
    expect(versionPatch?.[1].body.model_class).toBe('builder')
    wrapper.unmount()
  })

  it('keeps a based-on version number for a draft whose parent belongs to another agent', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: { items: [{ id: 'draft-x', version_no: 2, status: 'draft', kind: 'harness', parent_version_id: 'other-ver', parent_version_no: 5, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v5')
    wrapper.unmount()
  })

  it('surfaces draft save, publish and missing-response failures', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { items: [{ id: 'draft-9', version_no: 3, status: 'draft', kind: 'harness', parent_version_id: 'ver-2', parent_version_no: 2, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      }
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: 'ver-2', template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: undefined, error: { detail: 'draft save failed' } })
      return Promise.resolve({ data: {}, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('draft save failed')

    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: { id: 'draft-9' }, error: undefined })
      return Promise.resolve({ data: {}, error: undefined })
    })
    apiPOST.mockResolvedValueOnce({ data: undefined, error: { detail: 'publish failed' } })
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('publish failed'))

    apiPOST.mockResolvedValueOnce({ data: undefined, error: undefined })
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('could not be saved'))
    wrapper.unmount()
  })

  it('reports missing ids and version-save failures on create', async () => {
    apiPOST.mockResolvedValueOnce({ data: undefined, error: undefined })
    const first = mountEdit()
    await vi.waitFor(() => expect(first.find('form').exists()).toBe(true))
    await fillRequiredCreate(first)
    await first.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(first.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true))
    expect(first.find('[data-testid="agent-editor-submit-error"]').text()).toContain('could not be saved')
    first.unmount()

    apiPOST.mockResolvedValueOnce({ data: { id: 'agent-v' }, error: undefined })
    apiPOST.mockResolvedValueOnce({ data: undefined, error: { detail: 'version create failed' } })
    const second = mountEdit()
    await vi.waitFor(() => expect(second.find('form').exists()).toBe(true))
    await fillRequiredCreate(second)
    await second.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(second.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true))
    expect(second.find('[data-testid="agent-editor-submit-error"]').text()).toContain('version create failed')
    second.unmount()

    apiPOST.mockResolvedValueOnce({ data: { id: 'agent-w' }, error: undefined })
    apiPOST.mockResolvedValueOnce({ data: {}, error: undefined })
    const third = mountEdit()
    await vi.waitFor(() => expect(third.find('form').exists()).toBe(true))
    await fillRequiredCreate(third)
    await third.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(third.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true))
    expect(third.find('[data-testid="agent-editor-submit-error"]').text()).toContain('could not be saved')
    third.unmount()
  })

  it('retries a failed create publish by updating the created agent and draft', async () => {
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { id: 'draft-r' }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/publish') {
        if (apiPOST.mock.calls.filter((call) => call[0] === url).length === 1) {
          return Promise.resolve({ data: undefined, error: { detail: 'publish failed once' } })
        }
        return Promise.resolve({ data: { id: 'draft-r', version_no: 1, status: 'published', resolved_digest: 'sha256:resolved' }, error: undefined })
      }
      return Promise.resolve({ data: { id: 'agent-r' }, error: undefined })
    })
    apiPATCH.mockResolvedValue({ data: { id: 'draft-r' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('builder')
    await nextTick()
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('publish failed once'))
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-published"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('Published version 1')
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('sha256:resolved')
    expect(apiPATCH).toHaveBeenCalled()
    expect(routerMock.replace).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('validates the harness target before publishing', async () => {
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('builder')
    await choose(wrapper, 'agent-editor-harness', '')
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await nextTick()
    expect(wrapper.find('#agent-editor-harness-error').exists()).toBe(true)
    expect(apiPOST).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('announces a resolved-digest publish and a not-available digest fallback', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { items: [{ id: 'draft-9', version_no: 3, status: 'draft', kind: 'harness', parent_version_id: 'ver-2', parent_version_no: 2, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      }
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: 'ver-2', template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: { id: 'draft-9' }, error: undefined })
      return Promise.resolve({ data: {}, error: undefined })
    })
    apiPOST.mockResolvedValueOnce({ data: { id: 'draft-9', version_no: 3, resolved_digest: 'sha256:resolved' }, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-published"]').exists()).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-published"]').text()).toContain('sha256:resolved')
    wrapper.unmount()

    apiPOST.mockResolvedValueOnce({ data: { id: 'draft-9', version_no: 3 }, error: undefined })
    const second = mountEdit()
    await vi.waitFor(() => expect(second.find('form').exists()).toBe(true))
    await second.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(second.find('[data-testid="agent-editor-published"]').exists()).toBe(true))
    expect(second.find('[data-testid="agent-editor-published"]').text()).toContain('Not available')
    second.unmount()
  })

  it('handles null source payloads and repeated seeded loads', async () => {
    route.query = { start_from: 'existing' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: 'D', kind: 'harness', prompt_template: 'P' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: undefined, error: undefined })
      if (url === '/api/v1/libraries') return Promise.resolve({ data: undefined, error: undefined })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-mode', 'seeded')
    await flushPromises()
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await choose(wrapper, 'agent-editor-start-mode', 'seeded')
    await flushPromises()
    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-agent')).toBe(2))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await flushPromises()
    wrapper.unmount()
  })

  it('loads a harness agent whose versions payload is null', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: undefined, error: undefined })
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    wrapper.unmount()
  })

  it('keeps the existing draft id when a draft patch returns no body', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { items: [{ id: 'draft-9', version_no: 1, status: 'draft', kind: 'harness', parent_version_id: null, parent_version_no: null, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: undefined, error: undefined })
      return Promise.resolve({ data: {}, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPATCH.mock.calls.some((call) => String(call[0]).includes('/versions/'))).toBe(true))
    expect(wrapper.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('returns null from saveHarnessDraft for an inline agent', async () => {
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-kind', 'inline_llm')
    await nextTick()
    const vm = wrapper.vm as unknown as { saveHarnessDraft: (id: string) => Promise<string | null> }
    await expect(vm.saveHarnessDraft('agent-1')).resolves.toBeNull()
    wrapper.unmount()
  })

  it('stops publish when the agent or draft save fails', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { items: [{ id: 'draft-9', version_no: 1, status: 'draft', kind: 'harness', parent_version_id: null, parent_version_no: null, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-1', name: 'Harness', description: 'D', kind: 'harness', slug: 'harness', prompt_template: 'Legacy', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', current_version_id: null, template_id: null, required_environment_capabilities: [], agent_commands: null, is_executable: true }, error: undefined })
    })
    apiPATCH.mockResolvedValueOnce({ data: undefined, error: { detail: 'agent save failed' } })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('agent save failed'))
    expect(apiPOST).not.toHaveBeenCalled()

    apiPATCH.mockImplementation((url: string) => {
      if (url.includes('/versions/')) return Promise.resolve({ data: undefined, error: { detail: 'version save failed' } })
      return Promise.resolve({ data: {}, error: undefined })
    })
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('version save failed'))
    expect(apiPOST).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('treats a null agents payload as an empty source list', async () => {
    route.query = { start_from: 'existing' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: undefined, error: undefined })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await flushPromises()
    expect(optionCount(wrapper, 'agent-editor-start-agent')).toBe(1)
    wrapper.unmount()
  })

  it('clears source selections and copied fields on mode change and resets the form on blank', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { id: 'draft-cleared' }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-cleared' }, error: undefined })
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: 'Desc', kind: 'harness', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { items: [{ id: 'ver-7', version_no: 7, status: 'published', kind: 'harness', harness: 'claudecode', model_class: 'reviewer', prompt_template: 'Version prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1', required_environment_capabilities: ['docker'], agent_commands: ['cmd'] }] }, error: undefined })
      }
      if (url === '/api/v1/libraries') {
        return Promise.resolve({ data: { items: [{ id: 'lib-1', name: 'Seeded Agent', slug: 'seeded-agent', description: 'Seeded desc', content_json: { kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Seeded prompt', required_environment_capabilities: ['docker'] } }] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-7')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('Source copy')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(true)

    await choose(wrapper, 'agent-editor-start-mode', 'seeded')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-example')).toBe(2))
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)

    await choose(wrapper, 'agent-editor-start-example', 'lib-1')
    await nextTick()
    await choose(wrapper, 'agent-editor-model-backend', 'mb-1')
    await choose(wrapper, 'agent-editor-input-schema', 'schema-1')
    await choose(wrapper, 'agent-editor-output-schema', 'schema-1')
    await nextTick()
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))
    expect(apiPOST.mock.calls[0][1].body.library_id).toBe('lib-1')
    expect(apiPOST.mock.calls[1][1].body.parent_version_id).toBeUndefined()
    expect(apiPOST.mock.calls[1][1].body.harness).toBe('opencodev1')

    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-start-agent')).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('')
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-name"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-slug"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-model-class"]').element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('rejects an invalid or overlong slug on normal submit', async () => {
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-name"]').setValue('Valid Name')
    await wrapper.find('[data-testid="agent-editor-slug"]').setValue('Invalid Slug')
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(wrapper.find('#agent-editor-slug-error').exists()).toBe(true)
    expect(apiPOST).not.toHaveBeenCalled()
    await wrapper.find('[data-testid="agent-editor-slug"]').setValue('a'.repeat(65))
    await wrapper.find('form').trigger('submit.prevent')
    await nextTick()
    expect(wrapper.find('#agent-editor-slug-error').exists()).toBe(true)
    expect(apiPOST).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('caps a long derived slug and accepts a 64-character typed slug', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'agent-slug' }, error: undefined })
    const longDerived = mountEdit()
    await vi.waitFor(() => expect(longDerived.find('form').exists()).toBe(true))
    await fillRequiredCreate(longDerived)
    await longDerived.find('[data-testid="agent-editor-name"]').setValue(`${'a'.repeat(63)} b`)
    await longDerived.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalled())
    expect(apiPOST.mock.calls[0][1].body.slug).toBe('a'.repeat(63))
    expect(longDerived.find('#agent-editor-slug-error').exists()).toBe(false)
    longDerived.unmount()

    apiPOST.mockClear()
    const boundary = mountEdit()
    await vi.waitFor(() => expect(boundary.find('form').exists()).toBe(true))
    await fillRequiredCreate(boundary)
    await boundary.find('[data-testid="agent-editor-slug"]').setValue('b'.repeat(64))
    await boundary.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalled())
    expect(apiPOST.mock.calls[0][1].body.slug).toBe('b'.repeat(64))
    expect(boundary.find('#agent-editor-slug-error').exists()).toBe(false)
    boundary.unmount()
  })

  it('clears copied source configuration when the source version is cleared', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { id: 'draft-cleared' }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-cleared' }, error: undefined })
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [{ id: 'agent-9', name: 'Source', description: 'Desc', kind: 'harness', prompt_template: 'P', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { items: [{ id: 'ver-1', version_no: 1, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Version prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' }] }, error: undefined })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-9')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-1')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Version prompt')
    await choose(wrapper, 'agent-editor-start-version', '')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    await fillRequiredCreate(wrapper)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))
    expect(apiPOST.mock.calls[1][0]).toBe('/api/v1/agents/{agent_id}/versions')
    expect(apiPOST.mock.calls[1][1].body.parent_version_id).toBeUndefined()
    wrapper.unmount()
  })

  it('clears copied source configuration when the source agent changes', async () => {
    route.query = { start_from: 'existing' }
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { id: 'draft-switched' }, error: undefined })
      return Promise.resolve({ data: { id: 'agent-switched' }, error: undefined })
    })
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'agent-a', name: 'Source A', description: 'Desc A', kind: 'harness', prompt_template: 'Agent prompt A' },
              { id: 'agent-b', name: 'Source B', description: 'Desc B', kind: 'harness', prompt_template: 'Agent prompt B' },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') return Promise.resolve({ data: { items: [{ id: 'ver-1', version_no: 1, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Version prompt' }] }, error: undefined })
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-agent"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-a')
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    await choose(wrapper, 'agent-editor-start-version', 'ver-1')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Version prompt')
    await choose(wrapper, 'agent-editor-start-agent', 'agent-b')
    await nextTick()
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').exists()).toBe(false)
    await fillRequiredCreate(wrapper)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(2))
    expect(apiPOST.mock.calls[1][1].body.parent_version_id).toBeUndefined()
    wrapper.unmount()
  })

  it('resets partial create state when switching start mode', async () => {
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents') return Promise.resolve({ data: { id: 'partial-agent' }, error: undefined })
      return Promise.resolve({ data: undefined, error: { detail: 'draft failed' } })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await nextTick()
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await nextTick()
    await fillRequiredCreate(wrapper)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(apiPOST).toHaveBeenCalledTimes(4))
    expect(apiPOST.mock.calls[2][0]).toBe('/api/v1/agents')
    expect(apiPATCH).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('resets the created agent and draft ids when switching start mode after a publish failure', async () => {
    let agentPosts = 0
    apiPOST.mockImplementation((url: string) => {
      if (url === '/api/v1/agents') {
        agentPosts += 1
        return Promise.resolve({ data: { id: `agent-${agentPosts}` }, error: undefined })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({ data: { id: `draft-${agentPosts}` }, error: undefined })
      }
      if (url.endsWith('/publish')) {
        return Promise.resolve({ data: undefined, error: { detail: 'publish failed' } })
      }
      return Promise.resolve({ data: { id: 'unexpected' }, error: undefined })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))
    await fillRequiredCreate(wrapper)
    await wrapper.find('[data-testid="agent-editor-model-class"]').setValue('builder')
    await nextTick()
    await wrapper.find('[data-testid="agent-editor-publish"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-submit-error"]').text()).toContain('publish failed'))
    expect(agentPosts).toBe(1)

    await choose(wrapper, 'agent-editor-start-mode', 'existing')
    await nextTick()
    await choose(wrapper, 'agent-editor-start-mode', 'blank')
    await nextTick()
    await fillRequiredCreate(wrapper)
    await wrapper.find('form').trigger('submit.prevent')
    await vi.waitFor(() => expect(agentPosts).toBe(2))
    expect(apiPATCH).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('resets config defaults before applying a sparse seeded example', async () => {
    route.query = { start_from: 'seeded' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/libraries') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'lib-full', name: 'Full Seed', slug: 'full-seed', description: 'Full', content_json: { kind: 'harness', harness: 'claudecode', model_class: 'reviewer', prompt_template: 'Full prompt', required_environment_capabilities: ['docker'], agent_commands: ['cmd'] } },
              { id: 'lib-sparse', name: 'Sparse Seed', slug: 'sparse-seed', description: 'Sparse', content_json: { kind: 'harness', prompt_template: 'Sparse prompt' } },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="agent-editor-start-example"]').exists()).toBe(true))
    await choose(wrapper, 'agent-editor-start-example', 'lib-full')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-harness')).toBe('claudecode')
    expect((wrapper.find('[data-testid="agent-editor-model-class"]').element as HTMLInputElement).value).toBe('reviewer')
    expect((wrapper.find('[data-testid="agent-editor-capabilities"]').element as HTMLInputElement).value).toBe('docker')
    await choose(wrapper, 'agent-editor-start-example', 'lib-sparse')
    await nextTick()
    expect(selectedValue(wrapper, 'agent-editor-kind')).toBe('harness')
    expect(selectedValue(wrapper, 'agent-editor-harness')).toBe('opencodev1')
    expect((wrapper.find('[data-testid="agent-editor-model-class"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-capabilities"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-commands"]').element as HTMLTextAreaElement).value).toBe('')
    expect((wrapper.find('[data-testid="agent-editor-prompt"]').element as HTMLTextAreaElement).value).toBe('Sparse prompt')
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
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.update'] }, error: undefined })
      }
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
    expect(wrapper.find('[data-testid="agent-editor-catalogue-source"]').classes()).toContain('card-base')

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

  it('ignores a stale source-versions response that resolves after a newer selection', async () => {
    route.query = { start_from: 'existing' }
    const pending: Record<string, (value: unknown) => void> = {}
    apiGET.mockImplementation((url: string, options?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'agent-a', name: 'Agent A', description: 'A', kind: 'harness', prompt_template: 'A' },
              { id: 'agent-b', name: 'Agent B', description: 'B', kind: 'harness', prompt_template: 'B' },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        const agentId = options?.params?.path?.agent_id ?? ''
        return new Promise((resolve) => {
          pending[agentId] = resolve
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-agent')).toBe(3))

    await choose(wrapper, 'agent-editor-start-agent', 'agent-a')
    await vi.waitFor(() => expect(typeof pending['agent-a']).toBe('function'))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-b')
    await vi.waitFor(() => expect(typeof pending['agent-b']).toBe('function'))

    pending['agent-b']({
      data: { items: [{ id: 'ver-b', version_no: 1, status: 'published', kind: 'harness', prompt_template: 'B1' }] },
      error: undefined,
    })
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    pending['agent-a']({
      data: { items: [{ id: 'ver-a', version_no: 9, status: 'published', kind: 'harness', prompt_template: 'A9' }] },
      error: undefined,
    })
    await flushPromises()
    await nextTick()

    const options = selectByTestId(wrapper, 'agent-editor-start-version').props('options') as Array<{ value: string }>
    expect(options.map((option) => option.value)).toEqual(['', 'ver-b'])
    wrapper.unmount()
  })

  it('represents a cross-agent parent version in the parent select and keeps it pinned', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: ['agent.create', 'agent.update', 'agent.publish'] }, error: undefined })
      }
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [{ id: 'mb-1', name: 'anthropic', display_name: 'Anthropic' }] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [{ id: 'schema-1', name: 'Input' }] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'draft-cross', version_no: 3, status: 'draft', kind: 'harness', parent_version_id: 'ver-other', parent_version_no: 5, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft prompt', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' },
              { id: 'ver-own', version_no: 2, status: 'published', kind: 'harness', harness: 'opencodev1', model_class: 'builder', prompt_template: 'Own v2', model_backend_id: 'mb-1', input_schema_id: 'schema-1', output_schema_id: 'schema-1' },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Harness Agent',
          description: 'Desc',
          kind: 'harness',
          slug: 'harness-agent',
          prompt_template: 'Legacy',
          model_backend_id: 'mb-1',
          input_schema_id: 'schema-1',
          output_schema_id: 'schema-1',
          current_version_id: 'ver-own',
          current_version_no: 2,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })
    apiPOST.mockResolvedValue({ data: { id: 'draft-cross' }, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    expect(selectedValue(wrapper, 'agent-editor-parent-version')).toBe('ver-other')
    const options = selectByTestId(wrapper, 'agent-editor-parent-version').props('options') as Array<{ value: string; label: string }>
    expect(options.map((option) => option.value)).toEqual(['', 'ver-own', 'ver-other'])
    expect(options.find((option) => option.value === 'ver-other')?.label).toContain('v5')
    expect(wrapper.find('[data-testid="agent-editor-based-on"]').text()).toContain('v5')
    wrapper.unmount()
  })

  it('shows a pinned parent id when the parent version number is unknown', async () => {
    route.name = 'agent-edit'
    route.params = { id: 'agent-1' }
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.update'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'draft-opaque', version_no: 1, status: 'draft', kind: 'harness', parent_version_id: 'ver-opaque', parent_version_no: null, harness: 'opencodev1', model_class: 'builder', prompt_template: 'Draft prompt', model_backend_id: null, input_schema_id: null, output_schema_id: null },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Harness Agent',
          description: 'Desc',
          kind: 'harness',
          slug: 'harness-agent',
          prompt_template: 'Legacy',
          model_backend_id: null,
          input_schema_id: null,
          output_schema_id: null,
          current_version_id: null,
          template_id: null,
          required_environment_capabilities: [],
          agent_commands: null,
          is_executable: true,
        },
        error: undefined,
      })
    })
    apiPATCH.mockResolvedValue({ data: {}, error: undefined })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(wrapper.find('form').exists()).toBe(true))

    const options = selectByTestId(wrapper, 'agent-editor-parent-version').props('options') as Array<{ value: string; label: string }>
    expect(options.map((option) => option.value)).toEqual(['', 'ver-opaque'])
    expect(options.find((option) => option.value === 'ver-opaque')?.label).toBe('ver-opaque')
    expect(selectedValue(wrapper, 'agent-editor-parent-version')).toBe('ver-opaque')
    wrapper.unmount()
  })

  it('ignores a stale source-versions rejection after switching source agents', async () => {
    route.query = { start_from: 'existing' }
    const pending: Record<string, { resolve: (value: unknown) => void; reject: (reason: unknown) => void }> = {}
    apiGET.mockImplementation((url: string, options?: { params?: { path?: { agent_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.create'] }, error: undefined })
      if (url.includes('/model-backends')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url.includes('/schemas')) return Promise.resolve({ data: { items: [] }, error: undefined })
      if (url === '/api/v1/agents') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'agent-a', name: 'Agent A', description: 'A', kind: 'harness', prompt_template: 'A' },
              { id: 'agent-b', name: 'Agent B', description: 'B', kind: 'harness', prompt_template: 'B' },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions') {
        const agentId = options?.params?.path?.agent_id ?? ''
        return new Promise((resolve, reject) => {
          pending[agentId] = { resolve: resolve as (value: unknown) => void, reject }
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })

    const wrapper = mountEdit()
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-agent')).toBe(3))
    await choose(wrapper, 'agent-editor-start-agent', 'agent-a')
    await vi.waitFor(() => expect(pending['agent-a']).toBeDefined())
    await choose(wrapper, 'agent-editor-start-agent', 'agent-b')
    await vi.waitFor(() => expect(pending['agent-b']).toBeDefined())

    pending['agent-b'].resolve({
      data: { items: [{ id: 'ver-b', version_no: 1, status: 'published', kind: 'harness', prompt_template: 'B1' }] },
      error: undefined,
    })
    await vi.waitFor(() => expect(optionCount(wrapper, 'agent-editor-start-version')).toBe(2))
    pending['agent-a'].reject(new Error('stale transport failure'))
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="agent-editor-source-error"]').exists()).toBe(false)
    const options = selectByTestId(wrapper, 'agent-editor-start-version').props('options') as Array<{ value: string }>
    expect(options.map((option) => option.value)).toEqual(['', 'ver-b'])
    wrapper.unmount()
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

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
import enUS from '../locales/en-US.js'
import { api } from '../lib/api/client'
import { useRoute, useRouter } from 'vue-router'

const apiGET = api.GET as ReturnType<typeof vi.fn>
const apiPATCH = api.PATCH as ReturnType<typeof vi.fn>
const route = (useRoute as unknown as () => {
  name: string | null
  params: Record<string, string>
  query: Record<string, string>
})()
const routerMock = useRouter() as unknown as { replace: ReturnType<typeof vi.fn> }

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
})

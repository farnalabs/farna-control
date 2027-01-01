import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'

vi.mock('../composables/useApi', () => ({
  useApi: vi.fn(() => ({
    get: vi.fn().mockResolvedValue([]),
    post: vi.fn().mockResolvedValue({}),
    put: vi.fn().mockResolvedValue({}),
    del: vi.fn().mockResolvedValue(undefined),
  })),
}))

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: vi.fn().mockResolvedValue({ data: { items: [] } }),
    POST: vi.fn().mockResolvedValue({ data: {} }),
    PUT: vi.fn().mockResolvedValue({ data: {} }),
    DELETE: vi.fn().mockResolvedValue({ data: {} }),
  },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

// A mutable route query lets a test seed ?pipeline_id= before mount; the
// replace spy proves the URL is kept in sync with the selector.
const routerMocks = vi.hoisted(() => ({
  push: vi.fn().mockResolvedValue(undefined),
  replace: vi.fn().mockResolvedValue(undefined),
  query: {} as Record<string, unknown>,
}))

vi.mock('vue-router', async () => {
  const { reactive } = await import('vue')
  const query = reactive<Record<string, unknown>>({})
  routerMocks.query = query
  // Behave like the real router for the one thing this page does: replacing
  // the query also updates the route the component reads back.
  const replace = vi.fn(async (to: { query?: Record<string, unknown> }) => {
    for (const key of Object.keys(query)) delete query[key]
    Object.assign(query, to?.query ?? {})
  })
  routerMocks.replace = replace
  return {
    useRoute: vi.fn(() => ({
      path: '/checks/editor',
      fullPath: '/checks/editor',
      params: {},
      query,
      hash: '',
      matched: [],
      name: 'check-editor',
      redirectedFrom: undefined,
      meta: {},
    })),
    useRouter: vi.fn(() => ({
      push: routerMocks.push,
      replace,
      resolve: vi.fn(),
      go: vi.fn(),
      back: vi.fn(),
      forward: vi.fn(),
      beforeEach: vi.fn(),
      afterEach: vi.fn(),
      onError: vi.fn(),
      currentRoute: { value: {} },
      getRoutes: vi.fn(() => []),
      addRoute: vi.fn(),
      removeRoute: vi.fn(),
      hasRoute: vi.fn(() => false),
      isReady: vi.fn().mockResolvedValue(undefined),
      install: vi.fn(),
    })),
  }
})

import CheckEditorView from '../views/CheckEditorView.vue'
import ErrorAlert from '../components/shared/ErrorAlert.vue'
import Notice from '../components/shared/Notice.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import { api, getAccessToken } from '../lib/api/client'
import PageTabs from '../components/PageTabs.vue'

const apiGET = api.GET as ReturnType<typeof vi.fn>
const apiPOST = api.POST as ReturnType<typeof vi.fn>
const apiPUT = api.PUT as ReturnType<typeof vi.fn>
const apiDELETE = api.DELETE as ReturnType<typeof vi.fn>
const getAccessTokenMock = getAccessToken as ReturnType<typeof vi.fn>

// FAR-2620: the check-editor delete affordance mirrors TWO backend gates — the
// `check.definition.delete` route permission (operator floor, resolved live by
// the store) AND an in-body `org_role == "admin"` check. These helpers seed a
// real caller identity so a test can pin exactly which half it is exercising.
const PERMISSIONS_URL = '/api/v1/auth/permissions'
const CHECK_DELETE_PERMISSION = 'check.definition.delete'

function fakeJwt(orgRole: string): string {
  const segment = (value: unknown) => btoa(JSON.stringify(value))
  return `${segment({ alg: 'none', typ: 'JWT' })}.${segment({
    sub: `${orgRole}-user`,
    org_id: 'org-1',
    org_role: orgRole,
  })}.test-signature`
}

function permissionsOk(permissions: string[]) {
  return { data: { permissions } }
}

function checkItem(over: Record<string, unknown> = {}) {
  return {
    id: 'check-1',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Existing Check',
    check_type: 'regex',
    config_json: { pattern: '.*' },
    pass_threshold: 0.9,
    suite_id: null,
    created_by: 'user-1',
    ...over,
  }
}

const stubs = { FeatureGate: { template: '<div><slot /></div>' } }

async function flush() {
  await flushPromises()
  await nextTick()
}

describe('CheckEditorView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    for (const key of Object.keys(routerMocks.query)) delete routerMocks.query[key]
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    apiGET.mockResolvedValue({ data: { items: [] } })
    apiPOST.mockResolvedValue({ data: {} })
    apiPUT.mockResolvedValue({ data: {} })
    apiDELETE.mockResolvedValue({ data: {} })
  })

  it('renders without crashing', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
    await nextTick()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('views.CheckEditorView.check_editor')
  })

  it('renders the three check-surface tabs, costs-style (FAR-2597)', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="check-editor-pipeline"]').exists()).toBe(true)
    })
    // Route-per-tab navigation, not query-state tabs: three destinations that
    // the shared PageTabs renders and highlights.
    const tabs = wrapper.findComponent(PageTabs)
    expect(tabs.exists()).toBe(true)
    expect(tabs.props('tabs')).toEqual([
      { label: 'views.ChecksListView.tabs_all', to: '/checks' },
      { label: 'views.ChecksListView.tabs_editor', to: '/checks/editor' },
      { label: 'views.ChecksListView.tabs_proposals', to: '/checks/proposals' },
    ])
  })

  it('renders a per-type config placeholder on the deterministic JSON textarea', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
    // The typed mechanism renders the builder; the JSON textarea is the
    // deterministic sub-axis (ADR 066 D19), so switch the mechanism first.
    ;(wrapper.vm as any).form.check_type = 'regex'
    await nextTick()
    const textarea = await vi.waitFor(() => {
      const el = wrapper.find('textarea[data-testid="check-editor-config"]')
      expect(el.exists()).toBe(true)
      return el
    })
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.regex')

    ;(wrapper.vm as any).form.check_type = 'json_schema'
    await nextTick()
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.json_schema')

    ;(wrapper.vm as any).form.check_type = 'custom_function'
    await nextTick()
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.custom_function')

    // An empty type must fall back to the model_judge placeholder, not render
    // a dangling `configPlaceholder.` key.
    ;(wrapper.vm as any).form.check_type = ''
    await nextTick()
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.model_judge')
  })

  it('seeds the custom function deterministic config with the set_relation operator', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
    await flush()

    const mechanismSelect = wrapper.find('[data-testid="check-editor-check-type"]')
    await mechanismSelect.trigger('click')
    await flush()
    const deterministicOption = wrapper.find('.p-select-option [data-value="deterministic"]')
    await deterministicOption.trigger('mousedown')
    await deterministicOption.trigger('click')
    await flush()

    const typeSelect = wrapper.find('[data-testid="check-editor-deterministic-type"]')
    await typeSelect.trigger('click')
    await flush()
    const customFunctionOption = wrapper.find('.p-select-option [data-value="custom_function"]')
    await customFunctionOption.trigger('mousedown')
    await customFunctionOption.trigger('click')
    await flush()

    const textarea = wrapper.find('textarea[data-testid="check-editor-config"]')
    expect(textarea.exists()).toBe(true)
    const seeded = JSON.parse((textarea.element as HTMLTextAreaElement).value) as {
      function: string
      function_config: { left_field: string; right_field: string; relation: string }
    }
    expect(seeded.function).toBe('set_relation')
    expect(seeded.function_config.left_field).toBe('expected')
    expect(seeded.function_config.right_field).toBe('actual')
    expect(seeded.function_config.relation).toBe('subset')
  })

  it('renders the derivation warning through the shared Notice danger variant (FAR-2766)', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="check-editor-verdict-kind"]').exists()).toBe(true)
    })
    ;(wrapper.vm as any).typedDraft.verdictKind = 'derivation'
    await nextTick()

    const warning = wrapper.find('[data-testid="check-editor-derivation-warning"]')
    expect(warning.exists()).toBe(true)

    // Structure: the alert is rendered by the shared Notice primitive, not a
    // hand-rolled banner div.
    const renderedByNotice = wrapper
      .findAllComponents(Notice)
      .some((notice) => notice.element === warning.element)
    expect(renderedByNotice).toBe(true)

    // Semantics: Notice's danger variant owns the destructive surface tokens
    // (the pre-Notice banner used the lighter /5 and /30 steps).
    expect(warning.classes()).toContain('bg-destructive/10')
    expect(warning.classes()).toContain('border-destructive/50')
    expect(warning.classes()).not.toContain('bg-destructive/5')
    expect(warning.classes()).not.toContain('border-destructive/30')

    // Live region: pinned on the rendered element, so a future Notice change
    // cannot silently drop the assertion. The view passes `live="assertive"`
    // explicitly; this proves it reaches the DOM with an alert role.
    expect(warning.attributes('role')).toBe('alert')
    expect(warning.attributes('aria-live')).toBe('assertive')
  })
})

describe('CheckEditorView — FAR-617 pipeline/node/check CRUD coverage', () => {
  const viewStubs = {
    ...stubs,
    LoadingSpinner: true,
    ErrorAlert: true,
    PageHeader: { template: '<div />' },
  }

  function mountView() {
    return mount(CheckEditorView, {
      global: { stubs: viewStubs, mocks: { $t: (key: string) => key } },
    })
  }

  function selectPipeline(wrapper: Awaited<ReturnType<typeof mountView>>, pipelineId: string) {
    ;(wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId = pipelineId
    return (wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }).onPipelineChange()
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    for (const key of Object.keys(routerMocks.query)) delete routerMocks.query[key]
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    apiGET.mockResolvedValue({ data: { items: [] } })
    apiPOST.mockResolvedValue({ data: {} })
    apiPUT.mockResolvedValue({ data: {} })
    apiDELETE.mockResolvedValue({ data: {} })
  })

  it('initial load fetches pipelines; save is disabled with no pipeline/name chosen', async () => {
    apiGET.mockResolvedValue({ data: { items: [{ id: 'p1', name: 'P One', description: null }] } })
    const wrapper = mountView()
    await flush()

    expect(apiGET).toHaveBeenCalledWith('/api/v1/pipelines', {
      params: { query: { page_size: 100 } },
    })
    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeDefined()

    // The select-prompt branch only renders when selectedPipelineId is cleared
    // entirely (it initialises to '__all__', so it is never shown on a fresh mount).
    ;(wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId = ''
    await nextTick()
    expect(wrapper.text()).toContain('views.CheckEditorView.prompt_select_pipeline')
  })

  it('selecting a pipeline loads its graph nodes and checks', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') return { data: { items: [{ id: 'p1', name: 'P One', description: null }] } }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return { data: { nodes: [{ id: 'n1', node_type: 'agent', label: 'Writer', agent_id: 'a1', position: { x: 0, y: 0 } }] } }
      }
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    expect(apiGET).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/graph', {
      params: { path: { pipeline_id: 'p1' } },
    })
    expect(apiGET).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
    expect(wrapper.text()).toContain('Existing Check')
    expect(wrapper.text()).toContain('regex')
    // FAR-2768: the existing-checks list sits on the page surface under its own
    // heading - the check rows are the only cards, never nested inside an outer one.
    const checksHeading = wrapper
      .findAll('h2')
      .find((h) => h.text() === 'views.CheckEditorView.existing_checks')
    expect(checksHeading).toBeDefined()
    expect(checksHeading!.element.closest('.card')).toBeNull()
  })

  it('falls back to empty collections when pipelines, graph and checks omit data', async () => {
    apiGET.mockImplementation(async () => ({ data: undefined }))
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    expect((wrapper.vm as unknown as { pipelines: unknown[] }).pipelines).toEqual([])
    expect((wrapper.vm as unknown as { nodes: unknown[] }).nodes).toEqual([])
    expect((wrapper.vm as unknown as { checks: unknown[] }).checks).toEqual([])
  })

  it('graph load failure shows the nodes error without crashing the page', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') throw new Error('graph down')
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    // UX conformance STATE-2: API failures render ErrorAlert with a Retry button.
    const nodesAlert = wrapper
      .findAllComponents(ErrorAlert)
      .find((a) => a.props('message') === 'views.CheckEditorView.failed_to_load_nodes')
    expect(nodesAlert?.exists()).toBe(true)
    // Retry reloads the graph.
    apiGET.mockResolvedValue({ data: { nodes: [] } })
    await (nodesAlert!.props('onRetry') as () => Promise<void>)()
    await flush()
    expect(apiGET).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/graph', {
      params: { path: { pipeline_id: 'p1' } },
    })
  })

  it('graph load failure via a resolved error envelope shows the nodes error', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return { data: undefined, error: { detail: 'graph rejected' } }
      }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    const nodesAlert = wrapper
      .findAllComponents(ErrorAlert)
      .find((a) => a.props('message') === 'views.CheckEditorView.failed_to_load_nodes')
    expect(nodesAlert?.exists()).toBe(true)
  })

  it('checks load failure via a resolved error envelope shows the checks error', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/checks') {
        return { data: undefined, error: { detail: 'checks rejected' } }
      }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    const checksAlert = wrapper
      .findAllComponents(ErrorAlert)
      .find((a) => a.props('message') === 'views.CheckEditorView.failed_to_load_checks')
    expect(checksAlert?.exists()).toBe(true)
  })

  it('checks load failure shows the checks error', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/checks') throw new Error('checks down')
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    // UX conformance STATE-2: API failures render ErrorAlert with a Retry button.
    const checksAlert = wrapper
      .findAllComponents(ErrorAlert)
      .find((a) => a.props('message') === 'views.CheckEditorView.failed_to_load_checks')
    expect(checksAlert?.exists()).toBe(true)
    // Retry reloads the checks.
    apiGET.mockResolvedValue({ data: { items: [] } })
    await (checksAlert!.props('onRetry') as () => Promise<void>)()
    await flush()
    expect(apiGET).toHaveBeenCalledWith('/api/v1/checks', {
      params: { query: { pipeline_id: 'p1' } },
    })
  })

  it('defaults a new model_judge config to a valid typed dialect', async () => {
    const wrapper = mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })

    const vm = wrapper.vm as unknown as {
      form: { check_type: string }
      buildConfigForSave: () => Record<string, unknown>
    }
    expect(vm.form.check_type).toBe('model_judge')
    const config = vm.buildConfigForSave()
    // ADR 066 D8: a default create must satisfy the real write validator.
    expect(config.answer_contract).toBe('typed_questions')
    expect(config.field).toBe('output')
    expect(config.backing).toEqual({ kind: 'model_backend' })
    expect((config.questions as Record<string, unknown>[])[0].type).toBe('noul')
    expect(config.pass_rule).toEqual({ kind: 'weighted_score_at_least', threshold: 0.5 })
    expect(config.verdict_kind).toBe('assessment')
    // The config's cut is pass_rule.threshold, never Check.pass_threshold.
    expect(config).not.toHaveProperty('pass_threshold')
  })

  it('save (create): POST body carries the parsed config, threshold; success message shown', async () => {
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-name"]').setValue('Fresh Check')
    const typedConfig = (
      wrapper.vm as unknown as { buildConfigForSave: () => Record<string, unknown> }
    ).buildConfigForSave()
    await wrapper.find('[data-testid="check-editor-pass-threshold"]').setValue('0.55')
    await nextTick()

    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click')
    await flush()

    expect(apiPOST).toHaveBeenCalledTimes(1)
    const [url, options] = apiPOST.mock.calls[0]
    expect(url).toBe('/api/v1/checks')
    expect(options.body).toEqual({
      pipeline_id: 'p1',
      node_id: null,
      name: 'Fresh Check',
      check_type: 'model_judge',
      config_json: typedConfig,
      pass_threshold: 0.55,
    })
    // FAR-631: the success flash now survives the form reset (reset runs
    // first, then the message is set), so the created message renders.
    expect((wrapper.vm as unknown as { formSuccess: string | null }).formSuccess).toBe(
      'views.CheckEditorView.check_created',
    )
    expect(wrapper.text()).toContain('views.CheckEditorView.check_created')
  })

  it('save with a specific node selected maps node_id into the body', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return { data: { nodes: [{ id: 'n1', node_type: 'agent', label: 'Writer', agent_id: 'a1', position: { x: 0, y: 0 } }] } }
      }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    ;(wrapper.vm as unknown as { form: { node_id: string } }).form.node_id = 'n1'
    await nextTick()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Node Check')
    await nextTick()

    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(apiPOST).toHaveBeenCalledTimes(1)
    expect(apiPOST.mock.calls[0][1].body.node_id).toBe('n1')
  })

  it('invalid config JSON disables save and renders the parse error', async () => {
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Broken')
    // The JSON textarea belongs to the deterministic mechanism (ADR 066 D19).
    ;(wrapper.vm as unknown as { onMechanismChange: (value: string) => void }).onMechanismChange(
      'deterministic',
    )
    await nextTick()
    await wrapper.find('textarea[data-testid="check-editor-config"]').setValue('{not json')
    await nextTick()

    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('views.CheckEditorView.invalid_json')
    expect(apiPOST).not.toHaveBeenCalled()
  })

  it('edit flow: startEdit prefills the form, PUT carries the check id, cancel resets', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="check-editor-name"]').element as HTMLInputElement).value).toBe('Existing Check')
    expect((wrapper.find('[data-testid="check-editor-config"]').element as HTMLTextAreaElement).value).toContain('"pattern"')
    expect(wrapper.text()).toContain('views.CheckEditorView.edit_check')

    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(apiPUT).toHaveBeenCalledTimes(1)
    const [url, options] = apiPUT.mock.calls[0]
    expect(url).toBe('/api/v1/checks/{check_id}')
    expect(options.params.path.check_id).toBe('check-1')
    expect(options.body.pass_threshold).toBe(0.9)
    // FAR-631: the updated message now survives the reset and renders (see
    // the create-path note above).
    expect((wrapper.vm as unknown as { formSuccess: string | null }).formSuccess).toBe(
      'views.CheckEditorView.check_updated',
    )
    expect(wrapper.text()).toContain('views.CheckEditorView.check_updated')

    // After a successful save the form is reset and editing state cleared.
    expect((wrapper.find('[data-testid="check-editor-name"]').element as HTMLInputElement).value).toBe('')

    // Cancel button only exists in edit mode; drive resetForm through a fresh edit.
    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect((wrapper.find('[data-testid="check-editor-name"]').element as HTMLInputElement).value).toBe('')
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  it('delete flow: confirm deletes via the API and removes the check from the list', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === PERMISSIONS_URL) return permissionsOk([CHECK_DELETE_PERMISSION])
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-delete"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="check-editor-confirm-delete"]').exists()).toBe(true)

    // Cancel first: no DELETE call, back to the single delete button.
    await wrapper.find('[data-testid="check-editor-cancel-delete"]').trigger('click')
    await nextTick()
    expect(apiDELETE).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="check-editor-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-confirm-delete"]').trigger('click')
    await flush()

    expect(apiDELETE).toHaveBeenCalledTimes(1)
    const [url, options] = apiDELETE.mock.calls[0]
    expect(url).toBe('/api/v1/checks/{check_id}')
    expect(options.params.path.check_id).toBe('check-1')
    expect(wrapper.text()).toContain('views.CheckEditorView.no_checks_yet')
  })

  it('delete failure with a 404 payload surfaces the already-deleted message', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === PERMISSIONS_URL) return permissionsOk([CHECK_DELETE_PERMISSION])
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    apiDELETE.mockRejectedValue(new Error('404 not found'))
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-confirm-delete"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('views.CheckEditorView.check_already_deleted')
  })

  it('delete failure via a resolved error envelope surfaces the error message', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === PERMISSIONS_URL) return permissionsOk([CHECK_DELETE_PERMISSION])
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    apiDELETE.mockResolvedValue({ data: undefined, error: { detail: 'delete rejected' } })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-confirm-delete"]').trigger('click')
    await flush()

    expect(wrapper.text()).toContain('delete rejected')
    expect(wrapper.text()).toContain('Existing Check')
  })

  it('empty checks list renders the EmptyState after a pipeline is selected', async () => {
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    expect(wrapper.text()).toContain('views.CheckEditorView.no_checks_yet')
  })

  it('ignores non-string values from the mechanism and type model-value events', async () => {
    const wrapper = mountView()
    await flush()

    const vm = wrapper.vm as unknown as {
      onMechanismChange: (value: unknown) => void
      onDeterministicTypeChange: (value: unknown) => void
      setQuestionType: (question: { type: string }, value: unknown) => void
    }

    expect(() => vm.onMechanismChange(42)).not.toThrow()
    expect(() => vm.onDeterministicTypeChange(42)).not.toThrow()

    vm.onDeterministicTypeChange('not-a-type')
    const question = { type: 'noul' }
    vm.setQuestionType(question, 'not-a-type')
    vm.setQuestionType(question, 42)
    expect(question.type).toBe('noul')
  })

  // FAR-2620: DELETE /api/v1/checks/{check_id} needs BOTH the
  // `check.definition.delete` permission AND an admin org role. The editor
  // route itself only requires create/update (operator), so the delete
  // affordance must not inherit the editor's audience.
  function far2620MountView(orgRole: string, permissions: string[]) {
    getAccessTokenMock.mockReturnValue(fakeJwt(orgRole))
    apiGET.mockImplementation(async (url: string) => {
      if (url === PERMISSIONS_URL) return permissionsOk(permissions)
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    return mountView()
  }

  async function mountWithRow(orgRole: string, permissions: string[]) {
    const wrapper = far2620MountView(orgRole, permissions)
    await flush()
    await selectPipeline(wrapper, 'p1')
    await flush()
    return wrapper
  }

  it('shows the check delete affordance for an admin the endpoint accepts (FAR-2620)', async () => {
    const wrapper = await mountWithRow('admin', [CHECK_DELETE_PERMISSION])

    // The row rendered (its edit action proves it), and the delete action is
    // offered because the caller satisfies both endpoint gates.
    expect(wrapper.find('[data-testid="check-editor-edit"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-delete"]').exists()).toBe(true)
  })

  it('hides the check delete affordance for an operator the endpoint refuses (FAR-2620)', async () => {
    // An operator holds `check.definition.delete` (it is an operator-floor
    // permission) and reaches the editor, but the endpoint's in-body
    // `org_role != "admin"` check answers 403 — so the action must be absent,
    // not a button that fails on click.
    const wrapper = await mountWithRow('operator', [CHECK_DELETE_PERMISSION])

    expect(wrapper.find('[data-testid="check-editor-edit"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-delete"]').exists()).toBe(false)
  })

  it('hides the check delete affordance from an admin lacking the delete permission (FAR-2620)', async () => {
    // The route-permission half, mirrored: a restricted (scoped) credential can
    // carry an admin org role yet not hold `check.definition.delete`, and the
    // endpoint refuses that caller at the permission gate. Fail closed.
    const wrapper = await mountWithRow('admin', ['check.definition.update'])

    expect(wrapper.find('[data-testid="check-editor-edit"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="check-editor-delete"]').exists()).toBe(false)
  })
})

describe('CheckEditorView — ?pipeline_id= deep link (FAR-2597)', () => {
  function mountView() {
    return mount(CheckEditorView, {
      global: {
        stubs: { FeatureGate: { template: '<div><slot /></div>' } },
        mocks: { $t: (key: string) => key },
      },
    })
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    for (const key of Object.keys(routerMocks.query)) delete routerMocks.query[key]
    apiPOST.mockResolvedValue({ data: {} })
    apiPUT.mockResolvedValue({ data: {} })
    apiDELETE.mockResolvedValue({ data: {} })
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        return { data: { items: [{ id: 'p1', name: 'Ingest', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return { data: { nodes: [{ id: 'n1', node_type: 'agent', label: 'Writer', agent_id: null, position: { x: 0, y: 0 } }] } }
      }
      if (url === '/api/v1/checks') return { data: { items: [checkItem()], total: 1 } }
      if (url === '/api/v1/checks/{check_id}') return { data: undefined, error: { detail: 'Check not found' } }
      return { data: { items: [] } }
    })
  })

  it('selects the linked pipeline and loads its nodes and checks', async () => {
    routerMocks.query.pipeline_id = 'p1'
    const wrapper = mountView()
    await flush()

    expect((wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId).toBe('p1')
    expect(apiGET).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)
    // A resolved link is already in the URL: nothing to rewrite on mount.
    expect(routerMocks.replace).not.toHaveBeenCalled()
  })

  it('falls back to all pipelines with a visible notice for an unknown id', async () => {
    routerMocks.query.pipeline_id = 'deleted-pipeline'
    const wrapper = mountView()
    await flush()

    expect((wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId).toBe('__all__')
    const notice = wrapper.find('[data-testid="check-editor-pipeline-link-notice"]')
    expect(notice.exists()).toBe(true)
    expect(notice.attributes('role')).toBe('status')
    expect(wrapper.find('[data-testid="check-editor-pipeline"]').exists()).toBe(true)
    // The stale id is dropped so a reload does not repeat the notice.
    const replacedQuery = (routerMocks.replace.mock.calls.at(-1)?.[0] as { query: Record<string, unknown> }).query
    expect(replacedQuery.pipeline_id).toBeUndefined()
  })

  it('keeps the URL in sync when the pipeline selector changes', async () => {
    const wrapper = mountView()
    await flush()
    const vm = wrapper.vm as unknown as {
      selectedPipelineId: string
      onPipelineChange: () => Promise<void>
    }

    vm.selectedPipelineId = 'p1'
    await vm.onPipelineChange()
    await flush()
    expect((routerMocks.replace.mock.calls.at(-1)?.[0] as { query: Record<string, unknown> }).query.pipeline_id).toBe('p1')

    vm.selectedPipelineId = '__all__'
    await vm.onPipelineChange()
    await flush()
    expect((routerMocks.replace.mock.calls.at(-1)?.[0] as { query: Record<string, unknown> }).query.pipeline_id).toBeUndefined()
  })

  it('reads the first value of an array query param and can write an check id back to the URL', async () => {
    // A repeated ?pipeline_id= arrives as an array; the first string value wins.
    routerMocks.query.pipeline_id = ['p1']
    const wrapper = mountView()
    await flush()

    const vm = wrapper.vm as unknown as {
      selectedPipelineId: string
      replacePipelineQuery: (pipelineId?: string, checkId?: string) => void
    }
    expect(vm.selectedPipelineId).toBe('p1')

    vm.replacePipelineQuery('p1', 'check-1')
    const replaced = (routerMocks.replace.mock.calls.at(-1)?.[0] as { query: Record<string, unknown> }).query
    expect(replaced.check_id).toBe('check-1')
    wrapper.unmount()
  })

  it('clears the stale-link notice when the pipeline selection changes again', async () => {
    routerMocks.query.pipeline_id = 'deleted-pipeline'
    const wrapper = mountView()
    await flush()
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(true)

    const vm = wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }
    await vm.onPipelineChange()
    await flush()

    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('preselects the check named by ?check_id= once its pipeline has loaded', async () => {
    routerMocks.query.pipeline_id = 'p1'
    routerMocks.query.check_id = 'check-1'
    const wrapper = mountView()
    await flush()

    const vm = wrapper.vm as unknown as { editingCheckId: string | null; form: { name: string } }
    expect(vm.editingCheckId).toBe('check-1')
    expect(vm.form.name).toBe('Existing Check')
  })

  it('preselects an check outside the paged list by reading it directly', async () => {
    // The pipeline list endpoint pages at 20 by default, so a pipeline with 21+
    // checks returns a first page that does not contain the linked check. The deep
    // link must still open it rather than silently drop the selection.
    const pagedChecks = Array.from({ length: 21 }, (_, i) =>
      checkItem({ id: `check-page-${i}`, name: `Paged check ${i}` }),
    )
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        return { data: { items: [{ id: 'p1', name: 'Ingest', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') return { data: { nodes: [] } }
      if (url === '/api/v1/checks') return { data: { items: pagedChecks, total: 21 } }
      if (url === '/api/v1/checks/{check_id}') {
        return { data: checkItem({ id: 'check-off-page', name: 'Off-page check' }) }
      }
      return { data: { items: [] } }
    })
    routerMocks.query.pipeline_id = 'p1'
    routerMocks.query.check_id = 'check-off-page'
    const wrapper = mountView()
    await flush()

    expect(apiGET).toHaveBeenCalledWith('/api/v1/checks/{check_id}', {
      params: { path: { check_id: 'check-off-page' } },
    })
    const vm = wrapper.vm as unknown as { editingCheckId: string | null; form: { name: string } }
    expect(vm.editingCheckId).toBe('check-off-page')
    expect(vm.form.name).toBe('Off-page check')
  })

  it('does not preselect a directly-fetched check that belongs to another pipeline', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        return { data: { items: [{ id: 'p1', name: 'Ingest', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') return { data: { nodes: [] } }
      if (url === '/api/v1/checks') return { data: { items: [], total: 0 } }
      if (url === '/api/v1/checks/{check_id}') {
        return { data: checkItem({ id: 'check-other', pipeline_id: 'p2' }) }
      }
      return { data: { items: [] } }
    })
    routerMocks.query.pipeline_id = 'p1'
    routerMocks.query.check_id = 'check-other'
    const wrapper = mountView()
    await flush()

    const vm = wrapper.vm as unknown as { editingCheckId: string | null; selectedPipelineId: string }
    expect(vm.selectedPipelineId).toBe('p1')
    expect(vm.editingCheckId).toBeNull()
  })

  it('ignores an check id that is no longer in the pipeline, keeping the pipeline open', async () => {
    routerMocks.query.pipeline_id = 'p1'
    routerMocks.query.check_id = 'check-deleted'
    const wrapper = mountView()
    await flush()

    const vm = wrapper.vm as unknown as { editingCheckId: string | null; selectedPipelineId: string }
    expect(vm.selectedPipelineId).toBe('p1')
    expect(vm.editingCheckId).toBeNull()
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)
  })

  it('treats a failed pipeline read as a load error, not as a missing pipeline', async () => {
    routerMocks.query.pipeline_id = 'p1'
    let pipelineAttempts = 0
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        pipelineAttempts += 1
        if (pipelineAttempts === 1) return { data: undefined, error: { detail: 'pipelines unavailable' } }
        return { data: { items: [{ id: 'p1', name: 'Ingest', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') return { data: { nodes: [] } }
      if (url === '/api/v1/checks') return { data: { items: [checkItem()], total: 1 } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    // A failed read is surfaced as a retryable load error…
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(true)
    // …never as "this pipeline does not exist".
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)

    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    await flush()

    const vm = wrapper.vm as unknown as { selectedPipelineId: string }
    expect(vm.selectedPipelineId).toBe('p1')
    expect(apiGET).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
  })

  it('labels node options by label, then node type, then short id', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        return { data: { items: [{ id: 'p1', name: 'P One', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return {
          data: {
            nodes: [
              { id: 'n1', node_type: 'agent', label: 'Writer', agent_id: 'a1', position: { x: 0, y: 0 } },
              { id: 'n2', node_type: 'agent', position: { x: 0, y: 0 } },
              { id: 'bbbbbbbb-2222-2222-2222-222222222222', position: { x: 0, y: 0 } },
            ],
          },
        }
      }
      if (url === '/api/v1/checks') return { data: { items: [] } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    ;(wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId = 'p1'
    await (wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }).onPipelineChange()
    await flush()

    const nodeSelect = wrapper
      .findAllComponents(AppSelect)
      .find((select) =>
        (select.props('options') as Array<{ label?: string }>).some(
          (option) => option.label === 'views.CheckEditorView.all_pipeline_outputs',
        ),
      )
    expect(nodeSelect?.exists()).toBe(true)
    const options = nodeSelect!.props('options') as Array<{ value: string; label: string }>
    expect(options).toEqual(
      expect.arrayContaining([
        { value: 'n1', label: 'Writer' },
        { value: 'n2', label: 'agent' },
        { value: 'bbbbbbbb-2222-2222-2222-222222222222', label: '#bbbbbbbb' },
      ]),
    )
  })

  it('surfaces a malformed legacy model_judge config as invalid JSON instead of writing it', async () => {
    apiGET.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines') {
        return { data: { items: [{ id: 'p1', name: 'P One', description: null }] } }
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') return { data: { nodes: [] } }
      if (url === '/api/v1/checks') {
        return { data: { items: [checkItem({ check_type: 'model_judge', config_json: undefined })] } }
      }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    ;(wrapper.vm as unknown as { selectedPipelineId: string }).selectedPipelineId = 'p1'
    await (wrapper.vm as unknown as { onPipelineChange: () => Promise<void> }).onPipelineChange()
    await flush()
    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await flush()

    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click')
    await flush()

    expect(apiPUT).not.toHaveBeenCalled()
    expect(apiPOST).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('views.CheckEditorView.config_json_is_invalid')
  })
})

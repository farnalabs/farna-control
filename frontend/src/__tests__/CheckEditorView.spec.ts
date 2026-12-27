import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { nextTick } from 'vue'
import type { components } from '../lib/api/schema'
import type { TypedJudgeDraft } from '../components/check/typedJudge'

interface ApiResponseFixture {
  data?: unknown
  error?: unknown
}

interface ApiRequestFixture {
  params?: {
    path?: Record<string, string>
    query?: Record<string, unknown>
  }
  body?: Record<string, unknown>
}

type ApiClientCall = (url: string, init?: ApiRequestFixture) => Promise<ApiResponseFixture>

interface RouteLocationFixture {
  query?: Record<string, unknown>
}

type RouterReplace = (to: RouteLocationFixture) => Promise<void>

const { apiGetMock, apiPostMock, apiPutMock, apiDeleteMock, getAccessTokenMock } = vi.hoisted(() => ({
  apiGetMock: vi.fn<ApiClientCall>().mockResolvedValue({ data: { items: [] } }),
  apiPostMock: vi.fn<ApiClientCall>().mockResolvedValue({ data: {} }),
  apiPutMock: vi.fn<ApiClientCall>().mockResolvedValue({ data: {} }),
  apiDeleteMock: vi.fn<ApiClientCall>().mockResolvedValue({ data: {} }),
  getAccessTokenMock: vi.fn<() => string>().mockReturnValue('mock-token'),
}))

vi.mock('../composables/useApi', () => ({
  useApi: vi.fn(() => ({
    get: vi.fn().mockResolvedValue([]),
    post: vi.fn().mockResolvedValue({}),
    put: vi.fn().mockResolvedValue({}),
    del: vi.fn().mockResolvedValue(undefined),
  })),
}))

vi.mock('../lib/api/client', () => ({
  getAccessToken: getAccessTokenMock,
  api: {
    GET: apiGetMock,
    POST: apiPostMock,
    PUT: apiPutMock,
    DELETE: apiDeleteMock,
  },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

// A mutable route query lets a test seed ?pipeline_id= before mount; the
// replace spy proves the URL is kept in sync with the selector.
const routerMocks = vi.hoisted(() => ({
  push: vi.fn<RouterReplace>().mockResolvedValue(undefined),
  replace: vi.fn<RouterReplace>().mockResolvedValue(undefined),
  query: {} as Record<string, unknown>,
}))

vi.mock('vue-router', async () => {
  const { reactive } = await import('vue')
  const query = reactive<Record<string, unknown>>({})
  routerMocks.query = query
  // Behave like the real router for the one thing this page does: replacing
  // the query also updates the route the component reads back.
  const replace = vi.fn<RouterReplace>(async (to) => {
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
import PageTabs from '../components/PageTabs.vue'

type CheckDefinitionResponse = components['schemas']['CheckDefinitionResponse']
type PipelineResponse = components['schemas']['PipelineResponse']
type PipelineGraphNode = components['schemas']['PipelineGraphNode']

type CheckDefinitionFixture = Omit<CheckDefinitionResponse, 'config_json'> & {
  config_json?: Record<string, unknown>
}

type PipelineFixture = Pick<PipelineResponse, 'id' | 'name' | 'description'>

type GraphNodeFixture = Pick<PipelineGraphNode, 'position'> & {
  id: string
  node_type?: string
  label?: string | null
  agent_id?: string | null
}

interface SelectOptionFixture {
  value?: string
  label?: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isRecordArray(value: unknown): value is Record<string, unknown>[] {
  return Array.isArray(value) && value.every(isRecord)
}

function isSelectOptionArray(value: unknown): value is SelectOptionFixture[] {
  return (
    Array.isArray(value) &&
    value.every(
      (item) =>
        isRecord(item) &&
        (item.label === undefined || typeof item.label === 'string') &&
        (item.value === undefined || typeof item.value === 'string'),
    )
  )
}

interface CheckEditorVm {
  form: {
    name: string
    node_id: string
    check_type: string
    config_json: string
    pass_threshold: number
  }
  typedDraft: TypedJudgeDraft
  selectedPipelineId: string
  pipelines: PipelineFixture[]
  nodes: GraphNodeFixture[]
  checks: CheckDefinitionFixture[]
  editingCheckId: string | null
  formSuccess: string | null
  onPipelineChange: () => Promise<void>
  onMechanismChange: (value: unknown) => void
  onDeterministicTypeChange: (value: unknown) => void
  setQuestionType: (question: { type: string }, value: unknown) => void
  buildConfigForSave: () => Record<string, unknown>
  replacePipelineQuery: (pipelineId?: string, checkId?: string) => void
}

function isCheckEditorVm(value: unknown): value is CheckEditorVm {
  if (!isRecord(value)) return false
  const { form, typedDraft } = value
  if (!isRecord(form)) return false
  if (!isRecord(typedDraft)) return false
  return (
    typeof form.name === 'string' &&
    typeof form.node_id === 'string' &&
    typeof form.check_type === 'string' &&
    typeof form.config_json === 'string' &&
    typeof form.pass_threshold === 'number' &&
    typeof typedDraft.verdictKind === 'string' &&
    Array.isArray(typedDraft.questions) &&
    typeof value.selectedPipelineId === 'string' &&
    Array.isArray(value.pipelines) &&
    Array.isArray(value.nodes) &&
    Array.isArray(value.checks) &&
    (value.editingCheckId === null || typeof value.editingCheckId === 'string') &&
    (value.formSuccess === null || typeof value.formSuccess === 'string') &&
    typeof value.onPipelineChange === 'function' &&
    typeof value.onMechanismChange === 'function' &&
    typeof value.onDeterministicTypeChange === 'function' &&
    typeof value.setQuestionType === 'function' &&
    typeof value.buildConfigForSave === 'function' &&
    typeof value.replacePipelineQuery === 'function'
  )
}

function viewVm(wrapper: { vm: unknown }): CheckEditorVm {
  const vm = wrapper.vm
  if (!isCheckEditorVm(vm)) {
    throw new Error('mounted CheckEditorView instance does not expose the expected setup bindings')
  }
  return vm
}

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

function permissionsOk(permissions: string[]): ApiResponseFixture {
  return { data: { permissions } }
}

function checkItem(over: Partial<CheckDefinitionFixture> = {}): CheckDefinitionFixture {
  return {
    id: 'check-1',
    pipeline_id: 'p1',
    node_id: null,
    name: 'Existing Check',
    check_type: 'regex',
    config_json: { pattern: '.*' },
    pass_threshold: 0.9,
    suite_id: null,
    version: 1,
    created_by: 'user-1',
    ...over,
  }
}

function lastReplacedQuery(): Record<string, unknown> {
  const call = routerMocks.replace.mock.calls.at(-1)
  const query = call?.[0].query
  if (!query) {
    throw new Error('expected router.replace to have been called with a query')
  }
  return query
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
    apiGetMock.mockResolvedValue({ data: { items: [] } })
    apiPostMock.mockResolvedValue({ data: {} })
    apiPutMock.mockResolvedValue({ data: {} })
    apiDeleteMock.mockResolvedValue({ data: {} })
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
    viewVm(wrapper).form.check_type = 'regex'
    await nextTick()
    const textarea = await vi.waitFor(() => {
      const el = wrapper.find('textarea[data-testid="check-editor-config"]')
      expect(el.exists()).toBe(true)
      return el
    })
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.regex')

    viewVm(wrapper).form.check_type = 'json_schema'
    await nextTick()
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.json_schema')

    viewVm(wrapper).form.check_type = 'custom_function'
    await nextTick()
    expect(textarea.attributes('placeholder')).toBe('views.CheckEditorView.configPlaceholder.custom_function')

    // An empty type must fall back to the model_judge placeholder, not render
    // a dangling `configPlaceholder.` key.
    viewVm(wrapper).form.check_type = ''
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

    const vm = viewVm(wrapper)
    vm.onDeterministicTypeChange('custom_function')
    await nextTick()

    expect(vm.form.check_type).toBe('custom_function')
    const seeded = JSON.parse(vm.form.config_json) as {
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
    viewVm(wrapper).typedDraft.verdictKind = 'derivation'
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
    const vm = viewVm(wrapper)
    vm.selectedPipelineId = pipelineId
    return vm.onPipelineChange()
  }

  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
    for (const key of Object.keys(routerMocks.query)) delete routerMocks.query[key]
    getAccessTokenMock.mockReturnValue(fakeJwt('admin'))
    apiGetMock.mockResolvedValue({ data: { items: [] } })
    apiPostMock.mockResolvedValue({ data: {} })
    apiPutMock.mockResolvedValue({ data: {} })
    apiDeleteMock.mockResolvedValue({ data: {} })
  })

  it('initial load fetches pipelines; save is disabled with no pipeline/name chosen', async () => {
    apiGetMock.mockResolvedValue({ data: { items: [{ id: 'p1', name: 'P One', description: null }] } })
    const wrapper = mountView()
    await flush()

    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/pipelines', {
      params: { query: { page_size: 100 } },
    })
    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeDefined()

    // The select-prompt branch only renders when selectedPipelineId is cleared
    // entirely (it initialises to '__all__', so it is never shown on a fresh mount).
    viewVm(wrapper).selectedPipelineId = ''
    await nextTick()
    expect(wrapper.text()).toContain('views.CheckEditorView.prompt_select_pipeline')
  })

  it('selecting a pipeline loads its graph nodes and checks', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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

    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/graph', {
      params: { path: { pipeline_id: 'p1' } },
    })
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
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
    apiGetMock.mockImplementation(async () => ({ data: undefined }))
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    const vm = viewVm(wrapper)
    expect(vm.pipelines).toEqual([])
    expect(vm.nodes).toEqual([])
    expect(vm.checks).toEqual([])
  })

  it('graph load failure shows the nodes error without crashing the page', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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
    apiGetMock.mockResolvedValue({ data: { nodes: [] } })
    const retry = nodesAlert!.props('onRetry')
    if (typeof retry !== 'function') {
      throw new Error('expected the nodes ErrorAlert to expose an onRetry handler')
    }
    await retry()
    await flush()
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/graph', {
      params: { path: { pipeline_id: 'p1' } },
    })
  })

  it('checks load failure shows the checks error', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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
    apiGetMock.mockResolvedValue({ data: { items: [] } })
    const retry = checksAlert!.props('onRetry')
    if (typeof retry !== 'function') {
      throw new Error('expected the checks ErrorAlert to expose an onRetry handler')
    }
    await retry()
    await flush()
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/checks', {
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

    const vm = viewVm(wrapper)
    expect(vm.form.check_type).toBe('model_judge')
    const config = vm.buildConfigForSave()
    // ADR 066 D8: a default create must satisfy the real write validator.
    expect(config.answer_contract).toBe('typed_questions')
    expect(config.field).toBe('output')
    expect(config.backing).toEqual({ kind: 'model_backend' })
    const questions = config.questions
    if (!isRecordArray(questions)) {
      throw new Error('expected buildConfigForSave to emit a questions array')
    }
    expect(questions[0].type).toBe('noul')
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
    const typedConfig = viewVm(wrapper).buildConfigForSave()
    await wrapper.find('[data-testid="check-editor-pass-threshold"]').setValue('0.55')
    await nextTick()

    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click')
    await flush()

    expect(apiPostMock).toHaveBeenCalledTimes(1)
    const [url, options] = apiPostMock.mock.calls[0]
    expect(url).toBe('/api/v1/checks')
    expect(options?.body).toEqual({
      pipeline_id: 'p1',
      node_id: null,
      name: 'Fresh Check',
      check_type: 'model_judge',
      config_json: typedConfig,
      pass_threshold: 0.55,
    })
    // FAR-631: the success flash now survives the form reset (reset runs
    // first, then the message is set), so the created message renders.
    expect(viewVm(wrapper).formSuccess).toBe(
      'views.CheckEditorView.check_created',
    )
    expect(wrapper.text()).toContain('views.CheckEditorView.check_created')
  })

  it('save with a specific node selected maps node_id into the body', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return { data: { nodes: [{ id: 'n1', node_type: 'agent', label: 'Writer', agent_id: 'a1', position: { x: 0, y: 0 } }] } }
      }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    viewVm(wrapper).form.node_id = 'n1'
    await nextTick()
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Node Check')
    await nextTick()

    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(apiPostMock).toHaveBeenCalledTimes(1)
    expect(apiPostMock.mock.calls[0][1]?.body?.node_id).toBe('n1')
  })

  it('invalid config JSON disables save and renders the parse error', async () => {
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await wrapper.find('[data-testid="check-editor-name"]').setValue('Broken')
    // The JSON textarea belongs to the deterministic mechanism (ADR 066 D19).
    viewVm(wrapper).onMechanismChange('deterministic')
    await nextTick()
    await wrapper.find('textarea[data-testid="check-editor-config"]').setValue('{not json')
    await nextTick()

    expect(wrapper.find('[data-testid="check-editor-save"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('views.CheckEditorView.invalid_json')
    expect(apiPostMock).not.toHaveBeenCalled()
  })

  it('edit flow: startEdit prefills the form, PUT carries the check id, cancel resets', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    const wrapper = mountView()
    await flush()

    await selectPipeline(wrapper, 'p1')
    await flush()

    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await nextTick()
    expect(wrapper.find<HTMLInputElement>('[data-testid="check-editor-name"]').element.value).toBe('Existing Check')
    expect(wrapper.find<HTMLTextAreaElement>('[data-testid="check-editor-config"]').element.value).toContain('"pattern"')
    expect(wrapper.text()).toContain('views.CheckEditorView.edit_check')

    await wrapper.find('[data-testid="check-editor-save"]').trigger('click')
    await flush()

    expect(apiPutMock).toHaveBeenCalledTimes(1)
    const [url, options] = apiPutMock.mock.calls[0]
    expect(url).toBe('/api/v1/checks/{check_id}')
    expect(options?.params?.path?.check_id).toBe('check-1')
    expect(options?.body?.pass_threshold).toBe(0.9)
    // FAR-631: the updated message now survives the reset and renders (see
    // the create-path note above).
    expect(viewVm(wrapper).formSuccess).toBe(
      'views.CheckEditorView.check_updated',
    )
    expect(wrapper.text()).toContain('views.CheckEditorView.check_updated')

    // After a successful save the form is reset and editing state cleared.
    expect(wrapper.find<HTMLInputElement>('[data-testid="check-editor-name"]').element.value).toBe('')

    // Cancel button only exists in edit mode; drive resetForm through a fresh edit.
    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-cancel"]').trigger('click')
    await nextTick()
    expect(wrapper.find<HTMLInputElement>('[data-testid="check-editor-name"]').element.value).toBe('')
    expect(wrapper.find('[data-testid="check-editor-cancel"]').exists()).toBe(false)
  })

  it('delete flow: confirm deletes via the API and removes the check from the list', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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
    expect(apiDeleteMock).not.toHaveBeenCalled()

    await wrapper.find('[data-testid="check-editor-delete"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="check-editor-confirm-delete"]').trigger('click')
    await flush()

    expect(apiDeleteMock).toHaveBeenCalledTimes(1)
    const [url, options] = apiDeleteMock.mock.calls[0]
    expect(url).toBe('/api/v1/checks/{check_id}')
    expect(options?.params?.path?.check_id).toBe('check-1')
    expect(wrapper.text()).toContain('views.CheckEditorView.no_checks_yet')
  })

  it('delete failure with a 404 payload surfaces the already-deleted message', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
      if (url === PERMISSIONS_URL) return permissionsOk([CHECK_DELETE_PERMISSION])
      if (url === '/api/v1/checks') return { data: { items: [checkItem()] } }
      return { data: { items: [] } }
    })
    apiDeleteMock.mockRejectedValue(new Error('404 not found'))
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

    const vm = viewVm(wrapper)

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
    apiGetMock.mockImplementation(async (url: string) => {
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
    apiPostMock.mockResolvedValue({ data: {} })
    apiPutMock.mockResolvedValue({ data: {} })
    apiDeleteMock.mockResolvedValue({ data: {} })
    apiGetMock.mockImplementation(async (url: string) => {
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

    expect(viewVm(wrapper).selectedPipelineId).toBe('p1')
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)
    // A resolved link is already in the URL: nothing to rewrite on mount.
    expect(routerMocks.replace).not.toHaveBeenCalled()
  })

  it('falls back to all pipelines with a visible notice for an unknown id', async () => {
    routerMocks.query.pipeline_id = 'deleted-pipeline'
    const wrapper = mountView()
    await flush()

    expect(viewVm(wrapper).selectedPipelineId).toBe('__all__')
    const notice = wrapper.find('[data-testid="check-editor-pipeline-link-notice"]')
    expect(notice.exists()).toBe(true)
    expect(notice.attributes('role')).toBe('status')
    expect(wrapper.find('[data-testid="check-editor-pipeline"]').exists()).toBe(true)
    // The stale id is dropped so a reload does not repeat the notice.
    expect(lastReplacedQuery().pipeline_id).toBeUndefined()
  })

  it('keeps the URL in sync when the pipeline selector changes', async () => {
    const wrapper = mountView()
    await flush()
    const vm = viewVm(wrapper)

    vm.selectedPipelineId = 'p1'
    await vm.onPipelineChange()
    await flush()
    expect(lastReplacedQuery().pipeline_id).toBe('p1')

    vm.selectedPipelineId = '__all__'
    await vm.onPipelineChange()
    await flush()
    expect(lastReplacedQuery().pipeline_id).toBeUndefined()
  })

  it('reads the first value of an array query param and can write an check id back to the URL', async () => {
    // A repeated ?pipeline_id= arrives as an array; the first string value wins.
    routerMocks.query.pipeline_id = ['p1']
    const wrapper = mountView()
    await flush()

    const vm = viewVm(wrapper)
    expect(vm.selectedPipelineId).toBe('p1')

    vm.replacePipelineQuery('p1', 'check-1')
    const replaced = lastReplacedQuery()
    expect(replaced.check_id).toBe('check-1')
    wrapper.unmount()
  })

  it('clears the stale-link notice when the pipeline selection changes again', async () => {
    routerMocks.query.pipeline_id = 'deleted-pipeline'
    const wrapper = mountView()
    await flush()
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(true)

    const vm = viewVm(wrapper)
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

    const vm = viewVm(wrapper)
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
    apiGetMock.mockImplementation(async (url: string) => {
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

    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/checks/{check_id}', {
      params: { path: { check_id: 'check-off-page' } },
    })
    const vm = viewVm(wrapper)
    expect(vm.editingCheckId).toBe('check-off-page')
    expect(vm.form.name).toBe('Off-page check')
  })

  it('does not preselect a directly-fetched check that belongs to another pipeline', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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

    const vm = viewVm(wrapper)
    expect(vm.selectedPipelineId).toBe('p1')
    expect(vm.editingCheckId).toBeNull()
  })

  it('ignores an check id that is no longer in the pipeline, keeping the pipeline open', async () => {
    routerMocks.query.pipeline_id = 'p1'
    routerMocks.query.check_id = 'check-deleted'
    const wrapper = mountView()
    await flush()

    const vm = viewVm(wrapper)
    expect(vm.selectedPipelineId).toBe('p1')
    expect(vm.editingCheckId).toBeNull()
    expect(wrapper.find('[data-testid="check-editor-pipeline-link-notice"]').exists()).toBe(false)
  })

  it('treats a failed pipeline read as a load error, not as a missing pipeline', async () => {
    routerMocks.query.pipeline_id = 'p1'
    let pipelineAttempts = 0
    apiGetMock.mockImplementation(async (url: string) => {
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

    const vm = viewVm(wrapper)
    expect(vm.selectedPipelineId).toBe('p1')
    expect(apiGetMock).toHaveBeenCalledWith('/api/v1/checks', { params: { query: { pipeline_id: 'p1' } } })
  })

  it('labels node options by label, then node type, then short id', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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

    const vm = viewVm(wrapper)
    vm.selectedPipelineId = 'p1'
    await vm.onPipelineChange()
    await flush()

    const nodeSelect = wrapper
      .findAllComponents(AppSelect)
      .find((select) => {
        const candidateOptions = select.props('options')
        return (
          isSelectOptionArray(candidateOptions) &&
          candidateOptions.some(
            (option) => option.label === 'views.CheckEditorView.all_pipeline_outputs',
          )
        )
      })
    expect(nodeSelect?.exists()).toBe(true)
    const nodeSelectOptions = nodeSelect!.props('options')
    if (!isSelectOptionArray(nodeSelectOptions)) {
      throw new Error('expected the node select to expose a list of options')
    }
    expect(nodeSelectOptions).toEqual(
      expect.arrayContaining([
        { value: 'n1', label: 'Writer' },
        { value: 'n2', label: 'agent' },
        { value: 'bbbbbbbb-2222-2222-2222-222222222222', label: '#bbbbbbbb' },
      ]),
    )
  })

  it('surfaces a malformed legacy model_judge config as invalid JSON instead of writing it', async () => {
    apiGetMock.mockImplementation(async (url: string) => {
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

    const vm = viewVm(wrapper)
    vm.selectedPipelineId = 'p1'
    await vm.onPipelineChange()
    await flush()
    await wrapper.find('[data-testid="check-editor-edit"]').trigger('click')
    await flush()

    const save = wrapper.find('[data-testid="check-editor-save"]')
    expect(save.attributes('disabled')).toBeUndefined()
    await save.trigger('click')
    await flush()

    expect(apiPutMock).not.toHaveBeenCalled()
    expect(apiPostMock).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('views.CheckEditorView.config_json_is_invalid')
  })
})

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createRouter, createWebHistory } from 'vue-router'
import { defineComponent, nextTick } from 'vue'

vi.mock('../composables/useApi', () => ({
  useApi: vi.fn(() => ({
    get: vi.fn().mockResolvedValue({
      id: 'test-id',
      primitive_type: 'pipeline_template',
      name: 'Test Template',
      description: 'A test template',
      author: 'Test Author',
      version: '1.0.0',
      tags: [],
      visibility: 'org',
      content_json: { agents: [] },
    }),
    post: vi.fn().mockResolvedValue({ id: 'new-id', name: 'Test Pipeline' }),
  })),
}))

vi.mock('../lib/api/client', () => ({
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  api: {
    GET: vi.fn(),
    POST: vi.fn(),
  },
}))

import LibraryPipelineWizard from '../views/LibraryPipelineWizard.vue'
import { api, getAccessToken } from '../lib/api/client'

const PRIMITIVE = {
  id: 'test-id',
  primitive_type: 'pipeline_template',
  name: 'Test Template',
  description: 'A test template',
  author: 'Test Author',
  version: '1.0.0',
  tags: [],
  visibility: 'org',
  content_json: { agents: [] },
}

const PRIMITIVE_WITH_SUB_GRAPH = {
  id: 'test-id-sub',
  primitive_type: 'pipeline_template',
  name: 'Composite Template',
  description: 'A composite template with sub-pipeline',
  author: 'Test Author',
  version: '1.0.0',
  tags: [],
  visibility: 'org',
  content_json: {
    agents: [],
    sub_pipeline_graph_json: {
      nodes: [
        { id: 'node-1', type: 'agent', position: { x: 100, y: 100 }, data: { label: 'Agent 1' } },
        { id: 'node-2', type: 'agent', position: { x: 300, y: 100 }, data: { label: 'Agent 2' } },
      ],
      edges: [
        { id: 'edge-1', source: 'node-1', target: 'node-2', type: 'smoothstep' },
      ],
    },
  },
}

const WORKFLOW_WITH_AGENT = {
  ...PRIMITIVE,
  primitive_type: 'workflow',
  name: 'Simplest Workflow',
  content_json: {
    nodes: [
      { id: 'no-agent' },
      'raw-node',
      null,
      { id: 'empty-agent', agent: '' },
      { id: 'spec-implementer', agent: 'spec-implementer' },
    ],
    edges: [],
  },
}

const NON_AGENT_WORKFLOW = {
  ...PRIMITIVE,
  primitive_type: 'workflow',
  name: 'Manual Workflow',
  content_json: {
    nodes: [
      { id: 'manual', agent: null },
      { id: 'no-agent' },
    ],
    edges: [],
  },
}

function makeBackend(overrides: Record<string, unknown> = {}) {
  return {
    id: 'backend-1',
    organisation_id: 'org-1',
    name: 'backend-one',
    display_name: 'Backend One',
    provider: 'openai',
    model_id: 'gpt-4.1',
    has_credentials: true,
    visibility: 'org',
    owner_team_id: null,
    tier: 'native',
    status: 'active',
    ...overrides,
  }
}

function backendsPayload(items: unknown[]) {
  return { items, total: items.length, page: 1, page_size: 100 }
}

type ApiResult = { data?: unknown; error?: unknown }
type GetOptions = { params?: { query?: Record<string, unknown> } }

function setGetHandler(handler: (url: string, options?: GetOptions) => ApiResult | Promise<ApiResult>) {
  vi.mocked(api.GET).mockImplementation(((url: string, options?: GetOptions) => Promise.resolve(handler(url, options))) as never)
}

function mockGets(primitive: unknown = PRIMITIVE, backends: unknown[] = []) {
  setGetHandler((url) => url === '/api/v1/model-backends'
    ? { data: backendsPayload(backends), error: undefined }
    : { data: primitive, error: undefined })
}

const AppSelectStub = defineComponent({
  name: 'AppSelect',
  inheritAttrs: false,
  props: {
    modelValue: { default: null },
    options: { type: Array, default: () => [] },
    optionLabel: { type: String, default: '' },
    optionValue: { type: String, default: '' },
    placeholder: { type: String, default: '' },
    label: { type: String, default: '' },
    id: { type: String, default: undefined },
  },
  emits: ['update:modelValue'],
  methods: {
    onChange(event: Event) {
      this.$emit('update:modelValue', (event.target as HTMLSelectElement).value)
    },
  },
  template: `
    <select :id="id" :value="modelValue ?? ''" :data-testid="$attrs['data-testid']" @change="onChange">
      <option value="">{{ placeholder }}</option>
      <option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option>
    </select>
  `,
})

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/library/:id/create-pipeline', name: 'library-pipeline-wizard', component: LibraryPipelineWizard },
    { path: '/library', name: 'library', component: { template: '<div/>' } },
  ],
})

async function mountWizard(stubs: Record<string, unknown> = {}) {
  router.push('/library/test-id/create-pipeline')
  await router.isReady()
  const wrapper = mount(LibraryPipelineWizard, {
    global: {
      plugins: [router],
      stubs: { OwnershipPicker: true, VueFlow: true, Background: true, ...stubs },
    },
  })
  await flushPromises()
  await nextTick()
  return wrapper
}

function lastPostBody(): Record<string, unknown> {
  const call = vi.mocked(api.POST).mock.calls.at(-1) as unknown as [string, { body: Record<string, unknown> }]
  return call[1].body
}

describe('LibraryPipelineWizard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getAccessToken).mockReturnValue(`header.${btoa(JSON.stringify({ org_id: 'org-1' }))}.sig`)
    mockGets()
    vi.mocked(api.POST).mockResolvedValue({ data: { id: 'new-id', name: 'Test Pipeline' }, error: undefined } as never)
  })

  it('renders without crashing', async () => {
    const wrapper = await mountWizard()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Create Pipeline from Template')
  })

  it('renders the shared ErrorAlert with a working Retry when pipeline creation fails (FAR-1655)', async () => {
    let postCalls = 0
    vi.mocked(api.POST).mockImplementation(async () => {
      postCalls += 1
      if (postCalls === 1) throw new Error('create exploded')
      return { data: { id: 'new-id', name: 'Test Pipeline' }, error: undefined } as never
    })

    const wrapper = await mountWizard()
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()

    const alert = wrapper.find('[data-testid="error-alert-retry"]')
    expect(alert.exists()).toBe(true)
    expect(wrapper.text()).toContain('create exploded')

    await alert.trigger('click')
    await flushPromises()

    expect(postCalls).toBe(2)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Test Pipeline')
  })

  it('surfaces an openapi-fetch { data: undefined, error } failure as the ErrorAlert with working Retry (FAR-1655)', async () => {
    let postCalls = 0
    vi.mocked(api.POST).mockImplementation(async () => {
      postCalls += 1
      if (postCalls === 1) {
        return { data: undefined, error: { detail: 'create backend down' } } as never
      }
      return { data: { id: 'new-id', name: 'Test Pipeline' }, error: undefined } as never
    })

    const wrapper = await mountWizard()
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()

    const retry = wrapper.find('[data-testid="error-alert-retry"]')
    expect(retry.exists()).toBe(true)
    expect(wrapper.text()).toContain('create backend down')
    expect(wrapper.find('[data-testid="library-wizard-view-pipeline"]').exists()).toBe(false)

    await retry.trigger('click')
    await flushPromises()

    expect(postCalls).toBe(2)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Test Pipeline')
    expect(wrapper.find('[data-testid="library-wizard-view-pipeline"]').exists()).toBe(true)
  })

  it('handles primitive load error and retry', async () => {
    setGetHandler((url) => url === '/api/v1/model-backends'
      ? { data: backendsPayload([]), error: undefined }
      : { data: undefined, error: { detail: 'load failed' } })
    const wrapper = await mountWizard()
    expect(wrapper.text()).toContain('load failed')
  })

  it('handles direct create API error and catch fallback', async () => {
    const wrapper = await mountWizard()

    vi.mocked(api.POST).mockResolvedValueOnce({ data: undefined, error: { detail: 'create error' } } as never)
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('create error')

    vi.mocked(api.POST).mockRejectedValueOnce(new Error('transport error'))
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('transport error')
  })

  it('renders sub-pipeline visualization for composites with sub_pipeline_graph_json', async () => {
    mockGets(PRIMITIVE_WITH_SUB_GRAPH)
    const wrapper = await mountWizard()

    // The sub-pipeline visualization section should be visible
    expect(wrapper.text()).toContain('Pipeline Visualization')
    expect(wrapper.text()).toContain('sub-pipeline internal')
  })

  it('renders primitive tags', async () => {
    mockGets({ ...PRIMITIVE, tags: ['tag1', 'tag2'] })
    const wrapper = await mountWizard()

    expect(wrapper.text()).toContain('tag1')
    expect(wrapper.text()).toContain('tag2')
  })

  it('renders primitive author and version', async () => {
    const wrapper = await mountWizard()

    expect(wrapper.text()).toContain('Test Author')
    expect(wrapper.text()).toContain('1.0.0')
  })

  it('filters sub-pipeline edges whose endpoints are absent from the laid-out nodes', async () => {
    mockGets({
      ...PRIMITIVE_WITH_SUB_GRAPH,
      content_json: { sub_pipeline_graph_json: {
        nodes: [{ id: 'node-1', type: 'agent', position: { x: 0, y: 0 }, data: {} }],
        edges: [{ source: 'node-1', target: 'missing' }, { source: 'missing', target: 'node-1' }],
      } },
    })
    const wrapper = await mountWizard()
    expect(wrapper.text()).toContain('Pipeline Visualization')
  })

  it('renders template agents with descriptions and connector refs', async () => {
    mockGets({ ...PRIMITIVE, content_json: { agents: [{ name: 'Builder', description: 'Builds artifacts', connector_type_refs: [{ connector_type: 'github' }] }] } })
    const wrapper = await mountWizard()
    expect(wrapper.text()).toContain('Builder')
    expect(wrapper.text()).toContain('Builds artifacts')
    expect(wrapper.text()).toContain('github')
  })

  it('renders an empty template-agent list when the payload omits agents', async () => {
    mockGets({ ...PRIMITIVE, content_json: {} })
    const wrapper = await mountWizard()
    expect(wrapper.exists()).toBe(true)
  })

  it('shows the model backend select for an agent workflow with multiple usable backends, blocks create until chosen, and posts model_backend_id', async () => {
    mockGets(WORKFLOW_WITH_AGENT, [
      makeBackend({ id: 'backend-1', display_name: 'Backend One' }),
      makeBackend({ id: 'backend-2', display_name: 'Backend Two', provider: 'anthropic' }),
    ])
    let resolvePost: (value: unknown) => void = () => {}
    vi.mocked(api.POST).mockReturnValue(new Promise((resolve) => { resolvePost = resolve }) as never)
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    const select = wrapper.find('[data-testid="library-wizard-model-backend"]')
    expect(select.exists()).toBe(true)
    expect(select.findAll('option').map(option => option.text())).toEqual([
      'Select a model backend',
      'Backend One (openai)',
      'Backend Two (anthropic)',
    ])

    const create = wrapper.find('[data-testid="library-wizard-create"]')
    expect(create.attributes('disabled')).toBeDefined()
    expect(vi.mocked(api.POST)).not.toHaveBeenCalled()

    await select.setValue('backend-2')
    await nextTick()
    expect(create.attributes('disabled')).toBeUndefined()

    await create.trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()

    resolvePost({ data: { id: 'created-id', name: 'Simplest Workflow' }, error: undefined })
    await flushPromises()

    const call = vi.mocked(api.POST).mock.calls.at(-1) as unknown as [string, { body: Record<string, unknown> }]
    expect(call[0]).toBe('/api/v1/libraries/{primitive_id}/create-pipeline')
    expect(call[1].body.model_backend_id).toBe('backend-2')
  })

  it('filters unusable model backends out of the select', async () => {
    vi.mocked(getAccessToken).mockReturnValue(`header.${btoa(JSON.stringify({ org_id: 'org-1' }))}.sig`)
    mockGets(WORKFLOW_WITH_AGENT, [
      makeBackend({ id: 'usable-a', display_name: 'Usable A' }),
      makeBackend({ id: 'usable-b', display_name: '', name: 'Fallback B' }),
      makeBackend({ id: 'other-org', organisation_id: 'org-2' }),
      makeBackend({ id: 'inactive', status: 'inactive' }),
      makeBackend({ id: 'in-dev', tier: 'in_dev' }),
      makeBackend({ id: 'team-private', visibility: 'team' }),
      makeBackend({ id: 'no-credentials', has_credentials: false }),
    ])
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    const select = wrapper.find('[data-testid="library-wizard-model-backend"]')
    expect(select.exists()).toBe(true)
    expect(select.findAll('option').map(option => option.attributes('value'))).toEqual(['', 'usable-a', 'usable-b'])
    expect(select.findAll('option').map(option => option.text())).toEqual([
      'Select a model backend',
      'Usable A (openai)',
      'Fallback B (openai)',
    ])
  })

  it('shows no select and posts no model_backend_id when exactly one backend is usable', async () => {
    mockGets(WORKFLOW_WITH_AGENT, [makeBackend()])
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.find('[data-testid="library-wizard-model-backend"]').exists()).toBe(false)
    const create = wrapper.find('[data-testid="library-wizard-create"]')
    expect(create.attributes('disabled')).toBeUndefined()

    await create.trigger('click')
    await flushPromises()
    expect('model_backend_id' in lastPostBody()).toBe(false)
  })

  it('shows no model backend select for a template with no agent steps', async () => {
    mockGets(NON_AGENT_WORKFLOW, [makeBackend({ id: 'backend-1' }), makeBackend({ id: 'backend-2' })])
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.find('[data-testid="library-wizard-model-backend"]').exists()).toBe(false)
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()
    expect('model_backend_id' in lastPostBody()).toBe(false)
  })

  it('shows no model backend select for a workflow without a nodes list', async () => {
    mockGets(
      { ...PRIMITIVE, primitive_type: 'workflow', content_json: {} },
      [makeBackend({ id: 'backend-1' }), makeBackend({ id: 'backend-2' })],
    )
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.find('[data-testid="library-wizard-model-backend"]').exists()).toBe(false)
  })

  it('surfaces a model-backend list error with a working retry and blocks create until the list loads', async () => {
    let backendCalls = 0
    setGetHandler((url) => {
      if (url === '/api/v1/model-backends') {
        backendCalls += 1
        if (backendCalls === 1) return { data: undefined, error: { detail: 'backends forbidden' } }
        return {
          data: backendsPayload([
            makeBackend({ id: 'backend-1', display_name: 'Backend One' }),
            makeBackend({ id: 'backend-2', display_name: 'Backend Two' }),
          ]),
          error: undefined,
        }
      }
      return { data: WORKFLOW_WITH_AGENT, error: undefined }
    })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.text()).toContain('Failed to load model backends: backends forbidden')
    expect(wrapper.find('[data-testid="library-wizard-model-backend"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()

    const retry = wrapper.find('[data-testid="library-wizard-model-backends-retry"]')
    expect(retry.exists()).toBe(true)
    await retry.trigger('click')
    await flushPromises()

    expect(backendCalls).toBe(2)
    expect(wrapper.text()).not.toContain('Failed to load model backends')
    const select = wrapper.find('[data-testid="library-wizard-model-backend"]')
    expect(select.exists()).toBe(true)
    expect(select.findAll('option')).toHaveLength(3)
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()

    await select.setValue('backend-2')
    await nextTick()
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeUndefined()
  })

  it('surfaces a thrown model-backend list failure as an inline error and blocks create', async () => {
    setGetHandler((url) => {
      if (url === '/api/v1/model-backends') return Promise.reject(new Error('list exploded'))
      return { data: WORKFLOW_WITH_AGENT, error: undefined }
    })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.text()).toContain('Failed to load model backends: list exploded')
    expect(wrapper.find('[data-testid="library-wizard-model-backend"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()
  })

  it('does not block create when the model-backend list fails for a template with no agent steps', async () => {
    setGetHandler((url) => url === '/api/v1/model-backends'
      ? { data: undefined, error: { detail: 'backends forbidden' } }
      : { data: NON_AGENT_WORKFLOW, error: undefined })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).not.toContain('Failed to load model backends')
  })

  it('disables create while the model-backend list read is in flight and enables it once the list resolves', async () => {
    let resolveBackends: (value: ApiResult) => void = () => {}
    setGetHandler((url) => {
      if (url === '/api/v1/model-backends') {
        return new Promise<ApiResult>((resolve) => { resolveBackends = resolve })
      }
      return { data: WORKFLOW_WITH_AGENT, error: undefined }
    })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()
    expect(vi.mocked(api.POST)).not.toHaveBeenCalled()

    resolveBackends({ data: backendsPayload([makeBackend()]), error: undefined })
    await flushPromises()

    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeUndefined()
  })

  it('loads every page of model backends so options from later pages are offered', async () => {
    const firstPage = Array.from({ length: 100 }, (_, i) => makeBackend({ id: `page-1-${i}`, display_name: `Page One ${i}` }))
    const secondPage = [
      makeBackend({ id: 'page-2-0', display_name: 'Page Two 0' }),
      makeBackend({ id: 'page-2-1', display_name: 'Page Two 1' }),
    ]
    const requestedPages: number[] = []
    setGetHandler((url, options) => {
      if (url === '/api/v1/model-backends') {
        const page = Number(options?.params?.query?.page ?? 1)
        requestedPages.push(page)
        const items = page === 1 ? firstPage : secondPage
        return { data: { items, total: 102, page, page_size: 100 }, error: undefined }
      }
      return { data: WORKFLOW_WITH_AGENT, error: undefined }
    })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(requestedPages).toEqual([1, 2])
    const select = wrapper.find('[data-testid="library-wizard-model-backend"]')
    expect(select.exists()).toBe(true)
    const values = select.findAll('option').map(option => option.attributes('value'))
    expect(values).toContain('page-1-0')
    expect(values).toContain('page-2-1')
    expect(values).toHaveLength(103)
  })

  it('stops paginating once every backend has been collected', async () => {
    const fullPage = Array.from({ length: 100 }, (_, i) => makeBackend({ id: `only-page-${i}`, display_name: `Only Page ${i}` }))
    const requestedPages: number[] = []
    setGetHandler((url, options) => {
      if (url === '/api/v1/model-backends') {
        const page = Number(options?.params?.query?.page ?? 1)
        requestedPages.push(page)
        return { data: { items: fullPage, total: 100, page, page_size: 100 }, error: undefined }
      }
      return { data: PRIMITIVE, error: undefined }
    })
    const wrapper = await mountWizard()

    expect(requestedPages).toEqual([1])
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeUndefined()
  })

  it('surfaces an error rather than truncating when the model-backend list exceeds the page guard', async () => {
    const fullPage = Array.from({ length: 100 }, (_, i) => makeBackend({ id: `guard-${i}`, display_name: `Guard ${i}` }))
    setGetHandler((url, options) => {
      if (url === '/api/v1/model-backends') {
        const page = Number(options?.params?.query?.page ?? 1)
        return { data: { items: fullPage, total: 100000, page, page_size: 100 }, error: undefined }
      }
      return { data: WORKFLOW_WITH_AGENT, error: undefined }
    })
    const wrapper = await mountWizard({ AppSelect: AppSelectStub })

    expect(wrapper.text()).toContain('Failed to load model backends: Could not list all model backends')
    expect(wrapper.find('[data-testid="library-wizard-create"]').attributes('disabled')).toBeDefined()
    const backendCalls = (api.GET as ReturnType<typeof vi.fn>).mock.calls.filter(call => call[0] === '/api/v1/model-backends')
    expect(backendCalls).toHaveLength(50)
  })

  it('omits a blank template name and description from the create payload', async () => {
    mockGets({ ...PRIMITIVE, name: '', description: null })
    const wrapper = await mountWizard()
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()

    const body = lastPostBody()
    expect(body.name).toBeUndefined()
    expect(body.description).toBeUndefined()
  })

  it('links View pipeline to the pipeline editor', async () => {
    const wrapper = await mountWizard()
    await wrapper.find('[data-testid="library-wizard-create"]').trigger('click')
    await flushPromises()

    const link = wrapper.find('[data-testid="library-wizard-view-pipeline"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/pipelines/new-id/editor')
  })
})

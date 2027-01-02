import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'

const mockGet = vi.hoisted(() => vi.fn())
const mockPost = vi.hoisted(() => vi.fn())
const mockGetAccessToken = vi.hoisted(() => vi.fn())
const mockIsOperator = vi.hoisted(() => ({ value: true }))
const mockIsSystemAdmin = vi.hoisted(() => ({ value: false }))
const mockSystemMapsFlag = vi.hoisted(() => ({ value: true }))
const mockPlanStore = vi.hoisted(() => ({
  loaded: true,
  currentTier: 'community',
  featureEnabled: (name: string) => (name === 'system_maps' ? mockSystemMapsFlag.value : false),
  userPermissions: ['system_maps_access', 'system.config.manage'],
  fetchPlan: vi.fn(),
  fetchPermissions: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet, POST: mockPost },
  getAccessToken: mockGetAccessToken,
}))
vi.mock('../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
}))

vi.mock('../stores/planStore', () => ({ usePlanStore: () => mockPlanStore }))
vi.mock('../composables/useCurrentUser', () => ({
  useCurrentUser: () => ({ isOperator: mockIsOperator, isSystemAdmin: mockIsSystemAdmin }),
}))

import {
  useSystemMapsStore,
  NODE_TYPES,
  RELATIONSHIP_TYPES,
} from '../stores/systemMaps'
import GraphEditor from '../components/system-maps/SystemMapGraphEditor.vue'
import DiscoveryPanel from '../components/system-maps/SystemMapDiscoveryPanel.vue'
import DiscoveryConfigPanel from '../components/system-maps/SystemMapDiscoveryConfigPanel.vue'
import { mergeDiscoverySelections } from '../components/system-maps/discoveryMerge'
import enUS from '../locales/en-US.js'

const i18n = createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })

function node(overrides: Record<string, unknown> = {}) {
  return {
    id: 'n1',
    organisation_id: 'org',
    revision_id: 'rev',
    node_key: 'pipeline:a',
    node_type: 'pipeline',
    display_name: 'Pipeline A',
    config_json: {},
    pipeline_id: null,
    connector_instance_id: null,
    owner_team_id: null,
    check_id: null,
    position_x: '40',
    position_y: '40',
    deleted_at: null,
    deleted_by: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

function relationship(overrides: Record<string, unknown> = {}) {
  return {
    id: 'r1',
    organisation_id: 'org',
    revision_id: 'rev',
    source_node_key: 'pipeline:a',
    target_node_key: 'connector:b',
    relationship_type: 'flow',
    config_json: {},
    deleted_at: null,
    deleted_by: null,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

describe('System Maps authoring vocabularies', () => {
  it('mirrors the backend node and relationship type vocabularies', () => {
    expect(NODE_TYPES).toEqual(['pipeline', 'agent', 'connector', 'improvement_loop', 'data_store', 'external_system'])
    expect(RELATIONSHIP_TYPES).toEqual(['flow', 'data', 'trigger', 'loop_back'])
  })
})

describe('GraphEditor', () => {
  const nodes = [node(), node({ id: 'n2', node_key: 'connector:b', node_type: 'connector', display_name: 'Connector B', position_x: '300', position_y: '200' })]
  const relationships = [relationship()]

  function mountEditor() {
    return mount(GraphEditor, {
      props: {
        nodes,
        relationships,
        loopConfigs: [],
        nodeTypes: NODE_TYPES,
        relationshipTypes: RELATIONSHIP_TYPES,
      },
      global: { plugins: [i18n] },
    })
  }

  // The relationship controls are design-system AppSelects (PrimeVue Select):
  // source, type and target in render order, located by the id they map to.
  async function chooseRelationship(
    wrapper: ReturnType<typeof mountEditor>,
    field: 'source' | 'type' | 'target',
    value: string,
  ): Promise<void> {
    const select = wrapper.findAllComponents({ name: 'Select' }).at(
      field === 'source' ? 0 : field === 'type' ? 1 : 2,
    )
    expect(select, `expected the relationship ${field} AppSelect`).toBeDefined()
    select!.vm.$emit('update:modelValue', value)
    await wrapper.vm.$nextTick()
  }

  it('draws each edge between its own node centres rather than fixed coordinates', () => {
    const wrapper = mountEditor()
    const line = wrapper.get('line')

    expect(line.attributes('x1')).toBe('160')
    expect(line.attributes('y1')).toBe('112')
    expect(line.attributes('x2')).toBe('420')
    expect(line.attributes('y2')).toBe('272')
  })

  it('adds a relationship using the selected source and target endpoints', async () => {
    const wrapper = mountEditor()

    // The three relationship pickers are design-system AppSelects, so a choice
    // is an `update:modelValue` emit on the inner Select.
    await chooseRelationship(wrapper, 'source', 'connector:b')
    await chooseRelationship(wrapper, 'target', 'pipeline:a')
    await chooseRelationship(wrapper, 'type', 'data')
    await wrapper.get('[data-testid="system-map-add-relationship"]').trigger('click')

    const emitted = wrapper.emitted('relationships-change')
    expect(emitted).toBeTruthy()
    const payload = emitted![emitted!.length - 1][0] as Array<Record<string, unknown>>
    const added = payload[payload.length - 1]
    expect(added.source_node_key).toBe('connector:b')
    expect(added.target_node_key).toBe('pipeline:a')
    expect(added.relationship_type).toBe('data')
  })
})

describe('DiscoveryPanel', () => {
  const discovery = {
    sources_inspected: [],
    node_count: 2,
    edge_count: 2,
    inferred_nodes: [
      { node_key: 'pipeline:a', node_type: 'pipeline', display_name: 'Pipeline A' },
      { node_key: 'connector:b', node_type: 'connector', display_name: 'Connector B' },
    ],
    inferred_edges: [
      { source_node_key: 'pipeline:a', target_node_key: 'connector:b', relationship_type: 'flow' },
      { source_node_key: 'connector:b', target_node_key: 'pipeline:a', relationship_type: 'data' },
    ],
    skipped: [],
    warnings: [],
    draft_map_id: 'map',
    draft_revision_id: 'rev',
    draft_revision_number: 1,
    published: false,
  }

  it('localizes a missing backend identity', () => {
    const wrapper = mount(DiscoveryPanel, {
      props: { discovery: { ...discovery, ai_assisted: true, provenance: { mode: 'ai_assisted', selected_backend_id: 'missing-backend' } }, backendNames: {} },
      global: { plugins: [i18n] },
    })

    expect(wrapper.text()).toContain('Unavailable')
  })

  it('only includes accepted suggestions in the save payload', async () => {
    const wrapper = mount(DiscoveryPanel, {
      props: { discovery },
      global: { plugins: [i18n] },
    })

    await wrapper.get('[data-testid="system-map-accept-node-pipeline:a"]').trigger('click')
    await wrapper.get('[data-testid="system-map-reject-node-connector:b"]').trigger('click')
    await wrapper.get('[data-testid="system-map-accept-edge-1"]').trigger('click')
    await wrapper.get('[data-testid="system-map-discovery-save"]').trigger('click')

    const emitted = wrapper.emitted('save')
    expect(emitted).toBeTruthy()
    expect(emitted![0][0]).toEqual({ acceptedNodes: [0], acceptedEdges: [1], rejectedNodes: [1], rejectedEdges: [] })
  })

  it('toggles a decision off when the same action is pressed twice', async () => {
    const wrapper = mount(DiscoveryPanel, {
      props: { discovery },
      global: { plugins: [i18n] },
    })

    const accept = wrapper.get('[data-testid="system-map-accept-node-pipeline:a"]')
    await accept.trigger('click')
    await accept.trigger('click')
    await wrapper.get('[data-testid="system-map-discovery-save"]').trigger('click')

    expect(wrapper.emitted('save')![0][0]).toEqual({ acceptedNodes: [], acceptedEdges: [], rejectedNodes: [], rejectedEdges: [] })
  })
})

describe('DiscoveryConfigPanel', () => {
  const backend = { id: 'backend-1', display_name: 'Primary', provider: 'openai', visibility: 'org', tier: 'ga' }
  const evaluation = { id: 'check-1', name: 'Judge', version: 3, check_type: 'model_judge' }

  // FAR-2612: the panel decides AI availability from org-readable resources
  // (model backends + model-judge checks). The system-admin-only
  // `/api/v1/admin/feature-flags` probe is gone, so an org admin is answered by
  // what their own organisation has configured.
  function mockOptions(overrides: { backends?: unknown[]; checks?: unknown[]; status?: number } = {}) {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/model-backends') {
        if (overrides.status) return Promise.resolve({ data: undefined, error: { detail: 'nope', status: overrides.status }, response: { status: overrides.status } })
        return Promise.resolve({ data: { items: overrides.backends ?? [] } })
      }
      if (path === '/api/v1/checks') return Promise.resolve({ data: { items: overrides.checks ?? [] } })
      return Promise.resolve({ data: {} })
    })
  }

  function mountConfig(props: Record<string, unknown> = {}) {
    return mount(DiscoveryConfigPanel, { props: { canUseAi: true, ...props }, global: { plugins: [i18n] } })
  }

  // The AI-assisted controls are design-system AppSelects: options come from
  // props and a choice is an `update:modelValue` emit on the inner Select.
  // The testids and the control ids differ for these two pickers; map them.
  const DISCOVERY_INPUT_ID: Record<string, string> = {
    'system-map-discovery-backend': 'discovery-backend',
    'system-map-discovery-check': 'discovery-check',
  }

  function discoverySelect(wrapper: ReturnType<typeof mountConfig>, testid: string) {
    const inputId = DISCOVERY_INPUT_ID[testid] ?? testid
    const found = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === inputId)
    expect(found, `expected an AppSelect with id "${testid}"`).toBeDefined()
    return found!
  }

  function discoveryOptions(
    wrapper: ReturnType<typeof mountConfig>,
    testid: string,
  ): Array<{ value: string; label: string }> {
    return discoverySelect(wrapper, testid).props('options') as Array<{ value: string; label: string }>
  }

  async function chooseDiscovery(
    wrapper: ReturnType<typeof mountConfig>,
    testid: string,
    value: string,
  ): Promise<void> {
    discoverySelect(wrapper, testid).vm.$emit('update:modelValue', value)
    await wrapper.vm.$nextTick()
  }

  function hasOption(wrapper: ReturnType<typeof mountConfig>, testid: string, value: string): boolean {
    return discoveryOptions(wrapper, testid).some((option) => option.value === value)
  }

  it('fails closed when AI option loading fails', async () => {
    mockGet.mockRejectedValue(new Error('unavailable'))
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.get('[data-testid="system-map-discovery-submit"]').attributes('disabled')).toBeDefined())
    expect(wrapper.text()).toContain('AI discovery options could not be loaded')
  })

  it('fails closed when AI option loading rejects with a non-Error value', async () => {
    mockGet.mockRejectedValue('offline')
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.text()).toContain('AI discovery options could not be loaded'))
  })

  it('offers AI discovery to an org admin who has a model backend, without the system-admin probe', async () => {
    // An ordinary org admin gets 403 from the system-admin-only feature-flags
    // endpoint. That probe used to hide AI mode; availability must now come
    // from the org's own model backend and check instead.
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/feature-flags') {
        return Promise.resolve({ data: undefined, error: { detail: 'nope' }, response: { status: 403 } })
      }
      if (path === '/api/v1/model-backends') return Promise.resolve({ data: { items: [backend] } })
      if (path === '/api/v1/checks') return Promise.resolve({ data: { items: [evaluation] } })
      return Promise.resolve({ data: {} })
    })

    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))

    expect(wrapper.text()).not.toContain('AI-assisted discovery is unavailable')
    expect(wrapper.find('[data-testid="system-map-discovery-no-model-backend"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="system-map-discovery-mode-ai"]').attributes('disabled')).toBeUndefined()

    await chooseDiscovery(wrapper, 'system-map-discovery-backend', 'backend-1')
    await chooseDiscovery(wrapper, 'system-map-discovery-check', 'check-1')
    await wrapper.get('[data-testid="system-map-discovery-submit"]').trigger('click')
    expect(wrapper.emitted('submit')![0][0]).toEqual(expect.objectContaining({ modelBackendId: 'backend-1', checkDefinitionId: 'check-1' }))
    expect(mockGet).not.toHaveBeenCalledWith('/api/v1/admin/feature-flags')
  })

  it('offers a model backend that only appears on a later page', async () => {
    const firstPage = Array.from({ length: 100 }, (_, index) => ({
      id: `in-dev-${index}`,
      display_name: `In dev ${index}`,
      provider: 'openai',
      visibility: 'org',
      tier: 'in_dev',
    }))
    mockGet.mockImplementation((path: string, options?: { params?: { query?: { page?: number } } }) => {
      if (path === '/api/v1/model-backends') {
        const page = options?.params?.query?.page
        return Promise.resolve({ data: { items: page === 2 ? [backend] : firstPage, total: 101 } })
      }
      if (path === '/api/v1/checks') return Promise.resolve({ data: { items: [evaluation] } })
      return Promise.resolve({ data: {} })
    })

    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))
  })

  it('tells an org admin with no model backend to configure one and links there', async () => {
    mockOptions({ backends: [], checks: [evaluation] })
    const wrapper = mountConfig()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="system-map-discovery-no-model-backend"]').exists()).toBe(true))

    const notice = wrapper.get('[data-testid="system-map-discovery-no-model-backend"]')
    expect(notice.text()).toContain('AI-assisted discovery needs an active organisation model backend')
    const link = notice.get('[data-testid="system-map-discovery-configure-backend-link"]')
    expect(link.attributes('href')).toBe('/admin/model-backends')
    // Deterministic discovery still works; only the AI mode is unavailable.
    expect(wrapper.get('[data-testid="system-map-discovery-mode-ai"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="system-map-discovery-submit"]').attributes('disabled')).toBeUndefined()
  })

  it('tells an author with no model-judge check to create one and links there', async () => {
    mockOptions({ backends: [backend], checks: [] })
    const wrapper = mountConfig()
    await vi.waitFor(() => expect(wrapper.find('[data-testid="system-map-discovery-no-check-judge"]').exists()).toBe(true))
    const link = wrapper.get('[data-testid="system-map-discovery-configure-check-link"]')
    expect(link.attributes('href')).toBe('/checks/editor')
    expect(wrapper.get('[data-testid="system-map-discovery-mode-ai"]').attributes('disabled')).toBeDefined()
  })

  it('does not offer a retry message when the options read is refused', async () => {
    mockOptions({ status: 403 })
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.text()).toContain('AI-assisted discovery is unavailable for this account or organisation'))
    expect(wrapper.text()).not.toContain('try again')
    expect(wrapper.get('[data-testid="system-map-discovery-submit"]').attributes('disabled')).toBeDefined()
  })

  it('reports a non-403 client error as unavailable', async () => {
    mockOptions({ status: 404 })
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.text()).toContain('AI-assisted discovery is unavailable for this account or organisation'))
  })

  it('fails closed when an AI options response is missing data', async () => {
    mockGet.mockImplementation(() => Promise.resolve({ data: undefined }))
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.text()).toContain('AI discovery options could not be loaded'))
  })

  it('retries the AI options read when AI mode is chosen after a failed load', async () => {
    // The panel loads as soon as authoring is allowed, so a failed first read
    // leaves options unloaded with nothing in flight. Selecting AI afterwards
    // must issue a fresh read instead of staying stuck on the error.
    mockGet.mockClear()
    let reads = 0
    mockGet.mockImplementation((path: string) => {
      reads += 1
      const firstLoad = reads <= 2
      if (path === '/api/v1/model-backends') {
        if (firstLoad) return Promise.resolve({ data: undefined, error: { detail: 'nope' }, response: { status: 500 } })
        return Promise.resolve({ data: { items: [backend] } })
      }
      if (path === '/api/v1/checks') {
        if (firstLoad) return Promise.resolve({ data: undefined, error: { detail: 'nope' }, response: { status: 500 } })
        return Promise.resolve({ data: { items: [evaluation] } })
      }
      return Promise.resolve({ data: {} })
    })

    const wrapper = mountConfig()
    await vi.waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2))
    await flushPromises()

    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))
    expect(mockGet).toHaveBeenCalledTimes(4)
  })

  it('renders only authorised org backends and model-judge checks', async () => {
    mockOptions({
      backends: [
        backend,
        { id: 'backend-2', display_name: 'Team only', provider: 'openai', visibility: 'team', tier: 'ga' },
        { id: 'backend-3', display_name: 'In dev', provider: 'openai', visibility: 'org', tier: 'in_dev' },
      ],
      checks: [
        evaluation,
        { id: 'check-2', name: 'Other', version: 1, check_type: 'quality' },
      ],
    })
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))

    const backendLabels = discoveryOptions(wrapper, 'system-map-discovery-backend').map((option) => option.label)
    expect(backendLabels).toContain('Primary (openai)')
    expect(backendLabels).not.toContain('Team only (openai)')
    expect(backendLabels).not.toContain('In dev (openai)')
    const checkLabels = discoveryOptions(wrapper, 'system-map-discovery-check').map((option) => option.label)
    expect(checkLabels).toContain('Judge (v3)')
    expect(checkLabels).not.toContain('Other (v1)')
  })

  it('submits AI-assisted discovery only once a backend and check are selected', async () => {
    mockOptions({ backends: [backend], checks: [evaluation] })
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))

    await chooseDiscovery(wrapper, 'system-map-discovery-backend', 'backend-1')
    await wrapper.get('[data-testid="system-map-discovery-submit"]').trigger('click')
    expect(wrapper.emitted('submit')).toBeUndefined()

    await chooseDiscovery(wrapper, 'system-map-discovery-check', 'check-1')
    await wrapper.get('[data-testid="system-map-discovery-submit"]').trigger('click')
    expect(wrapper.emitted('submit')![0][0]).toEqual({
      modelBackendId: 'backend-1',
      checkDefinitionId: 'check-1',
      modelBackendName: 'Primary',
      checkName: 'Judge',
      checkVersion: 3,
    })
  })

  it('does not submit while the authorised options are still loading', async () => {
    mockGet.mockReturnValue(new Promise(() => {}))
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(wrapper.text()).toContain('Loading authorised AI discovery options'))
    expect(discoverySelect(wrapper, 'system-map-discovery-backend').props('disabled')).toBe(true)
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('submit')).toBeUndefined()
  })

  it('does not reload authorised options when AI access is withdrawn', async () => {
    mockOptions({ backends: [backend], checks: [evaluation] })
    const wrapper = mountConfig()
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))
    mockGet.mockClear()

    await wrapper.setProps({ canUseAi: false })
    await vi.waitFor(() => expect(wrapper.find('[data-testid="system-map-discovery-mode-ai"]').exists()).toBe(false))
    expect(mockGet).not.toHaveBeenCalled()
  })

  it('ignores a stale options response that resolves after a newer load', async () => {
    const loads: Array<Array<{ resolve: (value: unknown) => void; reject: (reason?: unknown) => void }>> = []
    let optionsCalls = 0
    // Two reads per load: model backends + model-judge checks.
    mockGet.mockImplementation(() => {
      const loadIndex = Math.floor(optionsCalls++ / 2)
      const calls = loads[loadIndex] ?? (loads[loadIndex] = [])
      return new Promise((resolve, reject) => {
        calls.push({ resolve, reject })
      })
    })

    const wrapper = mountConfig()
    await vi.waitFor(() => expect(loads).toHaveLength(1))
    // A second load starts when access is withdrawn and then granted again.
    await wrapper.setProps({ canUseAi: false })
    await wrapper.setProps({ canUseAi: true })
    await vi.waitFor(() => expect(loads).toHaveLength(2))

    loads[1][0].resolve({ data: { items: [backend] } })
    loads[1][1].resolve({ data: { items: [evaluation] } })
    await vi.waitFor(() => expect(wrapper.get('[data-testid="system-map-discovery-mode-ai"]').attributes('disabled')).toBeUndefined())
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))

    loads[0][0].resolve({ data: { items: [] } })
    loads[0][1].resolve({ data: { items: [] } })
    await flushPromises()

    expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true)
    expect(wrapper.text()).not.toContain('AI discovery options could not be loaded')
  })

  it('ignores a stale options failure that rejects after a newer load', async () => {
    const loads: Array<Array<{ resolve: (value: unknown) => void; reject: (reason?: unknown) => void }>> = []
    let optionsCalls = 0
    mockGet.mockImplementation(() => {
      const loadIndex = Math.floor(optionsCalls++ / 2)
      const calls = loads[loadIndex] ?? (loads[loadIndex] = [])
      return new Promise((resolve, reject) => {
        calls.push({ resolve, reject })
      })
    })

    const wrapper = mountConfig()
    await vi.waitFor(() => expect(loads).toHaveLength(1))
    await wrapper.setProps({ canUseAi: false })
    await wrapper.setProps({ canUseAi: true })
    await vi.waitFor(() => expect(loads).toHaveLength(2))

    loads[1][0].resolve({ data: { items: [backend] } })
    loads[1][1].resolve({ data: { items: [evaluation] } })
    await vi.waitFor(() => expect(wrapper.get('[data-testid="system-map-discovery-mode-ai"]').attributes('disabled')).toBeUndefined())
    await wrapper.get('[data-testid="system-map-discovery-mode-ai"]').setValue(true)
    await vi.waitFor(() => expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true))

    loads[0][0].reject(new Error('stale load failed'))
    await flushPromises()

    expect(hasOption(wrapper, 'system-map-discovery-backend', 'backend-1')).toBe(true)
    expect(wrapper.text()).not.toContain('AI discovery options could not be loaded')
  })

  it('submits deterministic discovery with no options and closes from every control', async () => {
    const wrapper = mount(DiscoveryConfigPanel, { props: { canUseAi: false }, global: { plugins: [i18n] } })
    await wrapper.get('[data-testid="system-map-discovery-mode-deterministic"]').setValue(true)
    await wrapper.get('[data-testid="system-map-discovery-config-backdrop"]').trigger('click')
    await wrapper.get('[data-testid="system-map-discovery-config-close"]').trigger('click')
    await wrapper.get('[data-testid="system-map-discovery-config-cancel"]').trigger('click')
    await wrapper.get('[data-testid="system-map-discovery-submit"]').trigger('click')

    expect(wrapper.emitted('close')).toHaveLength(3)
    expect(wrapper.emitted('submit')![0]).toEqual([])
  })

  it('disables every control while a discovery request is in flight', () => {
    const wrapper = mount(DiscoveryConfigPanel, { props: { canUseAi: true, submitting: true }, global: { plugins: [i18n] } })

    expect(wrapper.get('[data-testid="system-map-discovery-config-backdrop"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="system-map-discovery-config-close"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="system-map-discovery-config-cancel"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="system-map-discovery-submit"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Discovering your system')
  })
})

describe('mergeDiscoverySelections', () => {
  const discovery = {
    sources_inspected: [],
    node_count: 2,
    edge_count: 2,
    inferred_nodes: [
      { node_key: 'pipeline:a', node_type: 'pipeline', display_name: 'Pipeline A', position_x: 0, position_y: 0 },
      { node_key: 'connector:b', node_type: 'connector', display_name: 'Connector B', position_x: 0, position_y: 0 },
    ],
    inferred_edges: [
      { source_node_key: 'pipeline:a', target_node_key: 'connector:b', relationship_type: 'flow' },
      { source_node_key: 'connector:b', target_node_key: 'pipeline:a', relationship_type: 'data' },
    ],
    skipped: [],
    warnings: [],
    draft_map_id: 'map',
    draft_revision_id: 'rev',
    draft_revision_number: 1,
    published: false,
  }

  it('merges only accepted suggestions and lays them out in a grid', () => {
    const merged = mergeDiscoverySelections([], [], discovery as never, { acceptedNodes: [0, 1], acceptedEdges: [0], rejectedNodes: [], rejectedEdges: [] })

    expect(merged.nodes.map((item) => item.node_key)).toEqual(['pipeline:a', 'connector:b'])
    expect(merged.nodes[0].position_x).toBe('40')
    expect(merged.nodes[1].position_x).toBe('260')
    expect(merged.relationships).toHaveLength(1)
    expect(merged.relationships[0].relationship_type).toBe('flow')
  })

  it('never duplicates a node or edge that is already in the draft', () => {
    const existingRel = relationship()
    const existingNodes = [node(), node({ id: 'n2', node_key: 'connector:b', node_type: 'connector', display_name: 'Connector B', position_x: '300', position_y: '200' })]
    const merged = mergeDiscoverySelections(existingNodes, [existingRel], discovery as never, { acceptedNodes: [0], acceptedEdges: [0], rejectedNodes: [], rejectedEdges: [] })

    expect(merged.nodes).toHaveLength(2)
    expect(merged.relationships).toHaveLength(1)
  })

  it('removes a rejected inferred node and the edges that reference it', () => {
    const existingNodes = [node(), node({ id: 'n2', node_key: 'connector:b', node_type: 'connector', display_name: 'Connector B', position_x: '300', position_y: '200' })]
    const merged = mergeDiscoverySelections(existingNodes, [relationship()], discovery as never, {
      acceptedNodes: [0],
      acceptedEdges: [],
      rejectedNodes: [1],
      rejectedEdges: [],
    })

    expect(merged.nodes.map((item) => item.node_key)).toEqual(['pipeline:a'])
    expect(merged.relationships).toHaveLength(0)
  })

  it('returns the graph unchanged when there is no discovery report', () => {
    const merged = mergeDiscoverySelections([node()], [], null, { acceptedNodes: [0], acceptedEdges: [0], rejectedNodes: [], rejectedEdges: [] })

    expect(merged.nodes).toHaveLength(1)
    expect(merged.relationships).toHaveLength(0)
  })
})

describe('useSystemMapsStore authoring', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    mockGet.mockReset()
    mockPost.mockReset()
    mockGetAccessToken.mockReturnValue('header.eyJzdWIiOiJvcGVyYXRvci0xIn0.signature')
  })

  it('posts the edited graph and reloads the saved revision', async () => {
    const revision = { id: 'rev-2', revision_number: 2, status: 'draft' }
    mockPost.mockResolvedValue({ data: revision })
    mockGet.mockResolvedValue({ data: { revision, nodes: [], relationships: [], loop_configs: [] } })

    const store = useSystemMapsStore()
    await store.saveDraft('map-1', [{
      node_key: 'pipeline:a',
      node_type: 'pipeline',
      display_name: 'Pipeline A',
      position_x: '10',
      position_y: '20',
    }], [], 'Manual save')

    expect(mockPost).toHaveBeenCalledWith('/api/v1/system-maps/{map_id}/revisions', {
      params: { path: { map_id: 'map-1' } },
      body: {
        nodes: [{ node_key: 'pipeline:a', node_type: 'pipeline', display_name: 'Pipeline A', position_x: '10', position_y: '20' }],
        relationships: [],
        loop_configs: [],
        notes: 'Manual save',
      },
    })
    expect(store.activeRevision?.id).toBe('rev-2')
    expect(store.revisions.some((item) => item.id === 'rev-2')).toBe(true)
  })

  it('surfaces a discovery report and loads its draft map', async () => {
    const report = { draft_map_id: 'map-2', inferred_nodes: [], inferred_edges: [] }
    mockPost.mockResolvedValue({ data: report })
    mockGet.mockResolvedValue({ data: { id: 'map-2', name: 'Discovered', published_revision_id: null } })

    const store = useSystemMapsStore()
    await store.discover('Discovered', 'desc')

    expect(mockPost).toHaveBeenCalledWith('/api/v1/system-maps/discover', { body: { name: 'Discovered', description: 'desc', workspace_id: 'ws-1' } })
    expect(store.discovery).toEqual(report)
    expect(store.activeMap?.id).toBe('map-2')
  })

  it('sends AI discovery selections only when both authorised IDs are selected', async () => {
    const report = { draft_map_id: 'map-3', inferred_nodes: [], inferred_edges: [] }
    mockPost.mockResolvedValue({ data: report })
    mockGet.mockResolvedValue({ data: { id: 'map-3', name: 'AI map', published_revision_id: null } })

    const store = useSystemMapsStore()
    await store.discover('AI map', 'desc', { modelBackendId: 'backend-1', checkDefinitionId: 'check-1' })

    expect(mockPost).toHaveBeenCalledWith('/api/v1/system-maps/discover', {
      body: { name: 'AI map', description: 'desc', model_backend_id: 'backend-1', check_definition_id: 'check-1', workspace_id: 'ws-1' },
    })
  })
})

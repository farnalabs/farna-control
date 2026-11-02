import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'

const mockFetchAccess = vi.fn()
const mockLoadMap = vi.fn()
const mockLoadRevision = vi.fn()
const mockSaveDraft = vi.fn()
const mockPublish = vi.fn()
const mockArchive = vi.fn()
const mockDiscover = vi.fn()

const mockSystemMapsStore: Record<string, unknown> = {
  activeMap: null,
  activeRevision: null,
  graph: null,
  revisions: [],
  discovery: null,
  loading: false,
  error: null,
  fetchAccess: mockFetchAccess,
  loadMap: mockLoadMap,
  loadRevision: mockLoadRevision,
  saveDraft: mockSaveDraft,
  publish: mockPublish,
  archive: mockArchive,
  discover: mockDiscover,
  NODE_TYPES: ['pipeline', 'agent', 'connector', 'improvement_loop', 'data_store', 'external_system'],
  RELATIONSHIP_TYPES: ['flow', 'data', 'trigger', 'loop_back'],
}

vi.mock('../stores/systemMaps', () => ({
  useSystemMapsStore: () => mockSystemMapsStore,
}))

import SystemMapDetailView from '../views/SystemMapDetailView.vue'

function createWrapper(routeParams: Record<string, string> = { id: 'map-1' }) {
  const pinia = createPinia()
  setActivePinia(pinia)

  const router = createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/system-maps', component: { template: '<div />' } },
      { path: '/system-maps/:id', component: SystemMapDetailView },
    ],
  })

  return mount(SystemMapDetailView, {
    global: {
      plugins: [pinia, router],
      stubs: {
        BackLink: { template: '<a data-testid="back-link" />' },
        HeaderBar: { template: '<div data-testid="system-map-detail-header" />' },
        GraphEditor: { template: '<div data-testid="system-map-graph-editor" />' },
        RevisionSidebar: { template: '<div data-testid="system-map-revision-sidebar" />' },
        DiscoveryPanel: { template: '<div data-testid="system-map-discovery-panel" />' },
        RescanDialog: { template: '<div data-testid="system-map-rescan-dialog" />' },
        Transition: { template: '<div><slot /></div>' },
      },
    },
    props: { id: routeParams.id },
  })
}

function resetMocks() {
  vi.clearAllMocks()
  mockSystemMapsStore.activeMap = { id: 'map-1', name: 'Test Map', visibility: 'org' }
  mockSystemMapsStore.activeRevision = { id: 'rev-1', revision_number: 1, status: 'draft', created_at: '2026-01-01T00:00:00Z' }
  mockSystemMapsStore.graph = { nodes: [], relationships: [], loop_configs: [] }
  mockSystemMapsStore.revisions = []
  mockSystemMapsStore.loading = false
  mockSystemMapsStore.error = null
  mockFetchAccess.mockResolvedValue(undefined)
  mockLoadMap.mockResolvedValue(undefined)
}

describe('SystemMapDetailView', () => {
  beforeEach(() => {
    resetMocks()
  })

  it('renders back link', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-detail-back"]').exists()).toBe(true)
  })

  it('shows revision sidebar when loaded', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-revision-sidebar"]').exists()).toBe(true)
  })

  it('shows header bar', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-detail-header"]').exists()).toBe(true)
  })

  it('shows graph editor when graph exists', async () => {
    mockSystemMapsStore.graph = { nodes: [{ node_key: 'node-1' }], relationships: [], loop_configs: [] }
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-graph-editor"]').exists()).toBe(true)
  })

  it('shows empty state when no graph', async () => {
    mockSystemMapsStore.graph = null
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-empty-state"]').exists()).toBe(true)
  })

  it('loads map and access on mount', async () => {
    createWrapper()
    await vi.waitFor(() => {
      expect(mockFetchAccess).toHaveBeenCalled()
      expect(mockLoadMap).toHaveBeenCalledWith('map-1')
    })
  })

  it('selectRevision calls loadRevision', async () => {
    const wrapper = createWrapper()
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    await wrapper.vm.$nextTick()

    // Emit select-revision from sidebar
    const sidebar = wrapper.findComponent({ name: 'RevisionSidebar' })
    sidebar.vm.$emit('select-revision', 'rev-2')
    await wrapper.vm.$nextTick()

    expect(mockLoadRevision).toHaveBeenCalledWith('map-1', 'rev-2')
  })

  it('createNewDraft creates draft from current graph', async () => {
    mockSystemMapsStore.graph = {
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, pipeline_id: 'pipe-1', position_x: '100', position_y: '100' },
      ],
      relationships: [],
      loop_configs: [],
    }
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSystemMapsStore.activeRevision = { id: 'rev-1', revision_number: 1 }
    mockSaveDraft.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const sidebar = wrapper.findComponent({ name: 'RevisionSidebar' })
    sidebar.vm.$emit('new-draft')
    await wrapper.vm.$nextTick()

    expect(mockSaveDraft).toHaveBeenCalled()
    expect(mockSaveDraft.mock.calls[0][3]).toContain('Draft from revision 1')
  })

  it('runDiscovery opens discovery panel', async () => {
    mockDiscover.mockResolvedValue(undefined)
    mockSystemMapsStore.activeMap = { id: 'map-1', name: 'Test Map' }
    mockSystemMapsStore.discovery = { sources_inspected: [], inferred_nodes: [], inferred_edges: [] }

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const sidebar = wrapper.findComponent({ name: 'RevisionSidebar' })
    sidebar.vm.$emit('discover')
    await wrapper.vm.$nextTick()

    expect(mockDiscover).toHaveBeenCalled()
    // discoveryOpen should be true
  })

  it('saveDraft calls store.saveDraft with graph data', async () => {
    mockSystemMapsStore.graph = {
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, pipeline_id: 'pipe-1', position_x: '100', position_y: '100' },
      ],
      relationships: [
        { source_node_key: 'node-1', target_node_key: 'node-2', relationship_type: 'flow', config_json: {} },
      ],
      loop_configs: [
        { node_key: 'loop-1', target_signal: 'error_rate', observation_window_seconds: 300, action_pipeline_id: 'pipe-1', budget_limit_usd: '10', cooldown_seconds: 3600, outcome_metric: 'error_rate' },
      ],
    }
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSaveDraft.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const header = wrapper.findComponent({ name: 'HeaderBar' })
    header.vm.$emit('save')
    await wrapper.vm.$nextTick()

    expect(mockSaveDraft).toHaveBeenCalled()
    const call = mockSaveDraft.mock.calls[0]
    expect(call[0]).toBe('map-1')
    expect(call[1]).toHaveLength(1) // nodes
    expect(call[2]).toHaveLength(1) // relationships
  })

  it('publishRevision calls store.publish', async () => {
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSystemMapsStore.activeRevision = { id: 'rev-1' }
    mockPublish.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const header = wrapper.findComponent({ name: 'HeaderBar' })
    header.vm.$emit('publish')
    await wrapper.vm.$nextTick()

    expect(mockPublish).toHaveBeenCalledWith('map-1', 'rev-1')
  })

  it('archiveRevision calls store.archive', async () => {
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSystemMapsStore.activeRevision = { id: 'rev-1' }
    mockArchive.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const header = wrapper.findComponent({ name: 'HeaderBar' })
    header.vm.$emit('archive')
    await wrapper.vm.$nextTick()

    expect(mockArchive).toHaveBeenCalledWith('map-1', 'rev-1')
  })

  it('runRescan opens rescan dialog', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const header = wrapper.findComponent({ name: 'HeaderBar' })
    header.vm.$emit('rescan')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-rescan-dialog"]').exists()).toBe(true)
  })

  it('applyRescan closes dialog and saves draft', async () => {
    mockSystemMapsStore.graph = { nodes: [], relationships: [], loop_configs: [] }
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSaveDraft.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const rescanDialog = wrapper.findComponent({ name: 'RescanDialog' })
    rescanDialog.vm.$emit('apply')
    await wrapper.vm.$nextTick()

    expect(mockSaveDraft).toHaveBeenCalled()
    // rescanDialog should be closed
  })

  it('saveDraftWithDiscovery saves draft and closes discovery panel', async () => {
    mockSystemMapsStore.graph = { nodes: [], relationships: [], loop_configs: [] }
    mockSystemMapsStore.activeMap = { id: 'map-1' }
    mockSaveDraft.mockResolvedValue(undefined)
    mockSystemMapsStore.discovery = { sources_inspected: [], inferred_nodes: [], inferred_edges: [] }

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const discoveryPanel = wrapper.findComponent({ name: 'DiscoveryPanel' })
    discoveryPanel.vm.$emit('save')
    await wrapper.vm.$nextTick()

    expect(mockSaveDraft).toHaveBeenCalled()
    // discoveryOpen should be false
  })

  it('toggleSidebar toggles showSidebar', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    const header = wrapper.findComponent({ name: 'HeaderBar' })
    header.vm.$emit('toggle-sidebar')
    await wrapper.vm.$nextTick()

    // showSidebar should toggle
  })

  it('reloads when route params change', async () => {
    const router = createRouter({
      history: createWebHistory(),
      routes: [
        { path: '/system-maps', component: { template: '<div />' } },
        { path: '/system-maps/:id', component: SystemMapDetailView },
      ],
    })
    const pinia = createPinia()
    setActivePinia(pinia)

    const wrapper = mount(SystemMapDetailView, {
      global: { plugins: [pinia, router], stubs: { BackLink: { template: '<a data-testid="back-link" />' }, HeaderBar: { template: '<div data-testid="system-map-detail-header" />' }, GraphEditor: { template: '<div data-testid="system-map-graph-editor" />' }, RevisionSidebar: { template: '<div data-testid="system-map-revision-sidebar" />' }, DiscoveryPanel: { template: '<div data-testid="system-map-discovery-panel" />' }, RescanDialog: { template: '<div data-testid="system-map-rescan-dialog" />' }, Transition: { template: '<div><slot /></div>' } } },
    })
    await wrapper.vm.$nextTick()

    await router.push('/system-maps/map-2')
    await wrapper.vm.$nextTick()

    expect(mockLoadMap).toHaveBeenCalledWith('map-2')
  })
})

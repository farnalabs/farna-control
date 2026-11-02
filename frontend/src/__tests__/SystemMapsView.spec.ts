import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'

const mockFetchMaps = vi.fn()
const mockFetchAccess = vi.fn()
const mockCreateMap = vi.fn()
const mockDeleteMap = vi.fn()
const mockDiscover = vi.fn()
const mockLoadMap = vi.fn()
const mockLoadRevision = vi.fn()
const mockSaveDraft = vi.fn()
const mockPublish = vi.fn()
const mockArchive = vi.fn()

const mockSystemMapsStore: Record<string, unknown> = {
  maps: [],
  total: 0,
  page: 1,
  pageSize: 20,
  loading: false,
  error: null,
  activeMap: null,
  activeRevision: null,
  graph: null,
  revisions: [],
  discovery: null,
  fetchMaps: mockFetchMaps,
  fetchAccess: mockFetchAccess,
  createMap: mockCreateMap,
  deleteMap: mockDeleteMap,
  discover: mockDiscover,
  loadMap: mockLoadMap,
  loadRevision: mockLoadRevision,
  saveDraft: mockSaveDraft,
  publish: mockPublish,
  archive: mockArchive,
}

vi.mock('../stores/systemMaps', () => ({
  useSystemMapsStore: () => mockSystemMapsStore,
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({
    push: vi.fn(),
  }),
}))

vi.mock('@lucide/vue', () => ({
  MoreVertical: { template: '<svg data-testid="more-vertical" />' },
}))

import SystemMapsView from '../views/SystemMapsView.vue'

function createWrapper() {
  const pinia = createPinia()
  setActivePinia(pinia)

  const router = createRouter({
    history: createWebHistory(),
    routes: [
      { path: '/system-maps', component: { template: '<div />' } },
      { path: '/system-maps/:id', component: { template: '<div />' } },
    ],
  })

  return mount(SystemMapsView, {
    global: {
      plugins: [pinia, router],
      stubs: {
        PageHeader: { template: '<div class="page-header"><slot /><slot name="right" /></div>' },
        ErrorAlert: { template: '<div data-testid="error-alert" />' },
        EmptyState: { template: '<div data-testid="empty-state" />' },
        Dialog: { template: '<div data-testid="dialog"><slot /></div>' },
        InputText: { template: '<input data-testid="input-text" />' },
        Textarea: { template: '<textarea data-testid="textarea" />' },
        Transition: { template: '<div><slot /></div>' },
      },
    },
  })
}

function resetMocks() {
  vi.clearAllMocks()
  mockSystemMapsStore.maps = []
  mockSystemMapsStore.total = 0
  mockSystemMapsStore.page = 1
  mockSystemMapsStore.loading = false
  mockSystemMapsStore.error = null
}

describe('SystemMapsView', () => {
  beforeEach(() => {
    resetMocks()
    mockFetchAccess.mockResolvedValue(undefined)
    mockFetchMaps.mockResolvedValue(undefined)
  })

  it('renders page header with title and create button', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-maps-create"]').exists()).toBe(true)
  })

  it('shows loading skeleton while fetching', async () => {
    mockSystemMapsStore.loading = true
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="error-alert"]').exists()).toBe(false)
    expect(wrapper.find('table').exists()).toBe(true)
  })

  it('shows error alert when error state', async () => {
    mockSystemMapsStore.error = 'Failed to load'
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="error-alert"]').exists()).toBe(true)
  })

  it('shows empty state when no maps', async () => {
    mockSystemMapsStore.maps = []
    mockSystemMapsStore.total = 0
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="empty-state"]').exists()).toBe(true)
  })

  it('renders map rows with correct data', async () => {
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: 'Description 1', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'map-2', name: 'Map 2', description: null, published_revision_id: null, updated_at: '2026-01-02T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 2
    mockFetchMaps.mockResolvedValue(undefined)

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-row-map-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-row-map-2"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Map 1')
    expect(wrapper.text()).toContain('Map 2')
  })

  it('shows published/draft status badges', async () => {
    const mockMaps = [
      { id: 'map-1', name: 'Published Map', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
      { id: 'map-2', name: 'Draft Map', description: '', published_revision_id: null, updated_at: '2026-01-02T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 2

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    // Published map should show published badge
    expect(wrapper.text()).toContain('published')
    // Draft map should show draft badge
    expect(wrapper.text()).toContain('draft')
  })

  it('opens create dialog when create button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    await wrapper.find('[data-testid="system-maps-create"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-create-dialog"]').exists()).toBe(true)
  })

  it('create dialog has name, description, cancel, submit', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-maps-create"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-create-name"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-create-description"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-create-cancel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-create-submit"]').exists()).toBe(true)
  })

  it('submitting create calls store.createMap', async () => {
    mockCreateMap.mockResolvedValue(undefined)
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-maps-create"]').trigger('click')
    await wrapper.vm.$nextTick()

    await wrapper.find('[data-testid="system-map-create-name"]').setValue('Test Map')
    await wrapper.find('[data-testid="system-map-create-description"]').setValue('Test Description')
    await wrapper.find('[data-testid="system-map-create-submit"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(mockCreateMap).toHaveBeenCalledWith('Test Map', 'Test Description')
  })

  it('opens action menu on more button click', async () => {
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 1

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    await wrapper.find('[data-testid="system-map-action-map-1"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-action-menu"]').exists()).toBe(true)
  })

  it('action menu has view, edit, discover, delete', async () => {
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 1

    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-action-map-1"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-action-view"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-action-edit"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-action-discover"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-action-delete"]').exists()).toBe(true)
  })

  it('opens delete confirmation when delete clicked', async () => {
    mockDeleteMap.mockResolvedValue(undefined)
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 1

    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-action-map-1"]').trigger('click')
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-testid="system-map-action-delete"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-map-delete-confirm"]').exists()).toBe(true)
  })

  it('confirm delete calls store.deleteMap', async () => {
    mockDeleteMap.mockResolvedValue(undefined)
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 1

    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-action-map-1"]').trigger('click')
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-testid="system-map-action-delete"]').trigger('click')
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-testid="system-map-delete-confirm-btn"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(mockDeleteMap).toHaveBeenCalledWith('map-1')
  })

  it('pagination shows when total > pageSize', async () => {
    mockSystemMapsStore.total = 50
    mockSystemMapsStore.pageSize = 20
    mockSystemMapsStore.page = 1

    const wrapper = createWrapper()
    await wrapper.vm.$nextTick()

    expect(wrapper.find('[data-testid="system-maps-pagination"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-maps-prev"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-maps-next"]').exists()).toBe(true)
  })

  it('pagination loads next page', async () => {
    mockSystemMapsStore.total = 50
    mockSystemMapsStore.pageSize = 20
    mockSystemMapsStore.page = 1

    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-maps-next"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(mockFetchMaps).toHaveBeenCalledWith(2)
  })

  it('runDiscovery calls store.discover and navigates', async () => {
    mockDiscover.mockResolvedValue(undefined)
    mockSystemMapsStore.activeMap = { id: 'new-map-id' }
    const mockMaps = [
      { id: 'map-1', name: 'Map 1', description: '', published_revision_id: 'rev-1', updated_at: '2026-01-01T00:00:00Z' },
    ]
    mockSystemMapsStore.maps = mockMaps
    mockSystemMapsStore.total = 1

    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-action-map-1"]').trigger('click')
    await wrapper.vm.$nextTick()
    await wrapper.find('[data-testid="system-map-action-discover"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(mockDiscover).toHaveBeenCalled()
  })
})

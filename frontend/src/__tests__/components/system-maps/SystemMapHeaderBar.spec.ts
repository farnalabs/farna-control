import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import SystemMapHeaderBar from '../../../components/system-maps/SystemMapHeaderBar.vue'

function createWrapper(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)

  return mount(SystemMapHeaderBar, {
    global: {
      plugins: [pinia],
    },
    props: {
      map: { id: 'map-1', name: 'Test Map' },
      revision: { id: 'rev-1', revision_number: 1, status: 'draft' },
      graph: { nodes: [], relationships: [], loop_configs: [] },
      loading: false,
      saving: false,
      showSidebar: true,
      dataTestId: 'system-map-header',
      ...props,
    },
  })
}

describe('SystemMapHeaderBar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders map name', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('Test Map')
  })

  it('renders revision status and number', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 2, status: 'published' },
    })
    expect(wrapper.text()).toContain('published')
    expect(wrapper.text()).toContain('2')
  })

  it('shows read_only badge for published revision', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    expect(wrapper.text()).toContain('read_only')
  })

  it('shows read_only badge for archived revision', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'archived' },
    })
    expect(wrapper.text()).toContain('read_only')
  })

  it('does not show read_only badge for draft revision', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'draft' },
    })
    expect(wrapper.text()).not.toContain('read_only')
  })

  it('renders toggle history button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-header-toggle-history"]').exists()).toBe(true)
  })

  it('emits toggle-sidebar when history button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-header-toggle-history"]').trigger('click')
    expect(wrapper.emitted('toggle-sidebar')).toBeTruthy()
  })

  it('renders save draft button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-save-draft"]').exists()).toBe(true)
  })

  it('emits save when save button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-save-draft"]').trigger('click')
    expect(wrapper.emitted('save')).toBeTruthy()
  })

  it('shows saving state', () => {
    const wrapper = createWrapper({ saving: true })
    expect(wrapper.text()).toContain('saving')
  })

  it('disables save button when readOnly', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    expect(wrapper.find('[data-testid="system-map-save-draft"]').attributes('disabled')).toBeDefined()
  })

  it('renders rescan button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-rescan"]').exists()).toBe(true)
  })

  it('emits rescan when clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-rescan"]').trigger('click')
    expect(wrapper.emitted('rescan')).toBeTruthy()
  })

  it('disables rescan when readOnly', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    expect(wrapper.find('[data-testid="system-map-rescan"]').attributes('disabled')).toBeDefined()
  })

  it('renders discover button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-discover"]').exists()).toBe(true)
  })

  it('emits discover when clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-discover"]').trigger('click')
    expect(wrapper.emitted('discover')).toBeTruthy()
  })

  it('renders publish button for draft', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'draft' },
    })
    expect(wrapper.find('[data-testid="system-map-publish"]').exists()).toBe(true)
  })

  it('emits publish when clicked', async () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'draft' },
    })
    await wrapper.find('[data-testid="system-map-publish"]').trigger('click')
    expect(wrapper.emitted('publish')).toBeTruthy()
  })

  it('disables publish for non-draft', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    expect(wrapper.find('[data-testid="system-map-publish"]').attributes('disabled')).toBeDefined()
  })

  it('renders archive button for published revision', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    expect(wrapper.find('[data-testid="system-map-archive"]').exists()).toBe(true)
  })

  it('emits archive when clicked', async () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'published' },
    })
    await wrapper.find('[data-testid="system-map-archive"]').trigger('click')
    expect(wrapper.emitted('archive')).toBeTruthy()
  })

  it('does not render archive button for draft', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'draft' },
    })
    expect(wrapper.find('[data-testid="system-map-archive"]').exists()).toBe(false)
  })

  it('does not render archive button for archived', () => {
    const wrapper = createWrapper({
      revision: { id: 'rev-1', revision_number: 1, status: 'archived' },
    })
    expect(wrapper.find('[data-testid="system-map-archive"]').exists()).toBe(false)
  })
})

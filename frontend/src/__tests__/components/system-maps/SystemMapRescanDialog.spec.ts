import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import SystemMapRescanDialog from '../../../components/system-maps/SystemMapRescanDialog.vue'

function createWrapper(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)

  return mount(SystemMapRescanDialog, {
    global: {
      plugins: [pinia],
      stubs: {
        DiffRow: { template: '<div data-testid="diff-row" />' },
        Transition: { template: '<div><slot /></div>' },
      },
    },
    props: {
      diff: null,
      loading: false,
      dataTestId: 'system-map-rescan-dialog',
      ...props,
    },
  })
}

describe('SystemMapRescanDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders close button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-rescan-cancel"]').exists()).toBe(true)
  })

  it('emits close when close button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-rescan-cancel"]').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('emits close when backdrop clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('.bg-black\\/50').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('shows loading state', () => {
    const wrapper = createWrapper({ loading: true })
    expect(wrapper.text()).toContain('scanning')
  })

  it('shows diff sections when diff provided', () => {
    const diff = {
      added_nodes: [{ node_key: 'node-3' }],
      removed_nodes: [{ node_key: 'node-1' }],
      added_relationships: [{ source: 'node-3', target: 'node-2' }],
      removed_relationships: [],
      ambiguous_matches: [{ node_key: 'node-2', reason: 'fuzzy match' }],
    }
    const wrapper = createWrapper({ diff, loading: false })
    expect(wrapper.findComponent({ name: 'DiffRow' }).exists()).toBe(true)
    expect(wrapper.text()).toContain('added_nodes')
    expect(wrapper.text()).toContain('removed_nodes')
    expect(wrapper.text()).toContain('added_relationships')
    expect(wrapper.text()).toContain('removed_relationships')
    expect(wrapper.text()).toContain('ambiguous_matches')
  })

  it('shows rescan preserves edits note', () => {
    const diff = { added_nodes: [], removed_nodes: [] }
    const wrapper = createWrapper({ diff, loading: false })
    expect(wrapper.text()).toContain('rescan_preserves_edits')
  })

  it('shows cancel button', () => {
    const diff = { added_nodes: [], removed_nodes: [] }
    const wrapper = createWrapper({ diff, loading: false })
    expect(wrapper.find('[data-testid="system-map-rescan-cancel"]').exists()).toBe(true)
  })

  it('shows apply button', () => {
    const diff = { added_nodes: [], removed_nodes: [] }
    const wrapper = createWrapper({ diff, loading: false })
    expect(wrapper.find('[data-testid="system-map-rescan-apply"]').exists()).toBe(true)
  })

  it('emits apply when apply button clicked', async () => {
    const diff = { added_nodes: [], removed_nodes: [] }
    const wrapper = createWrapper({ diff, loading: false })
    await wrapper.find('[data-testid="system-map-rescan-apply"]').trigger('click')
    expect(wrapper.emitted('apply')).toBeTruthy()
  })

  it('disables apply button when loading', () => {
    const wrapper = createWrapper({ loading: true })
    expect(wrapper.find('[data-testid="system-map-rescan-apply"]').attributes('disabled')).toBeDefined()
  })

  it('shows empty diff sections gracefully', () => {
    const diff = {
      added_nodes: [],
      removed_nodes: [],
      added_relationships: [],
      removed_relationships: [],
      ambiguous_matches: [],
    }
    const wrapper = createWrapper({ diff, loading: false })
    expect(wrapper.findComponent({ name: 'DiffRow' }).exists()).toBe(true)
  })

  it('renders title', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('rescan_title')
  })

  it('renders hint text', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('rescan_hint')
  })
})

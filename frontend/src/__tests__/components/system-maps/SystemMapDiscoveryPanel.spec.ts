import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import SystemMapDiscoveryPanel from '../../../components/system-maps/SystemMapDiscoveryPanel.vue'

function createWrapper(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)

  return mount(SystemMapDiscoveryPanel, {
    global: {
      plugins: [pinia],
      stubs: {
        Transition: { template: '<div><slot /></div>' },
      },
    },
    props: {
      discovery: null,
      graph: {},
      dataTestId: 'system-map-discovery-panel',
      ...props,
    },
  })
}

describe('SystemMapDiscoveryPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders close button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-discovery-close"]').exists()).toBe(true)
  })

  it('emits close when close button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-discovery-close"]').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('emits close when backdrop clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('.bg-black\\/50').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('shows discovery results when discovery prop provided', () => {
    const discovery = {
      sources_inspected: [
        { kind: 'pipeline', identifier: 'pipe-1', name: 'Pipeline 1' },
        { kind: 'trigger', identifier: 'trigger-1', name: 'Trigger 1' },
      ],
      inferred_nodes: [
        { node_key: 'pipe-1', node_type: 'pipeline', display_name: 'Pipeline 1' },
        { node_key: 'trigger-1', node_type: 'trigger', display_name: 'Trigger 1' },
      ],
      inferred_edges: [
        { source_node_key: 'trigger-1', target_node_key: 'pipe-1', relationship_type: 'trigger' },
      ],
      skipped: [],
      warnings: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.text()).toContain('sources_inspected')
    expect(wrapper.text()).toContain('Pipeline 1')
    expect(wrapper.text()).toContain('Trigger 1')
    expect(wrapper.text()).toContain('inferred_nodes')
    expect(wrapper.text()).toContain('inferred_relationships')
  })

  it('shows accept/reject buttons for nodes', () => {
    const discovery = {
      inferred_nodes: [
        { node_key: 'pipe-1', node_type: 'pipeline', display_name: 'Pipeline 1' },
      ],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.find('[data-testid="system-map-accept-node-pipe-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-reject-node-pipe-1"]').exists()).toBe(true)
  })

  it('emits accept when node accept clicked', async () => {
    const discovery = {
      inferred_nodes: [
        { node_key: 'pipe-1', node_type: 'pipeline', display_name: 'Pipeline 1' },
      ],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    await wrapper.find('[data-testid="system-map-accept-node-pipe-1"]').trigger('click')
    expect(wrapper.emitted('accept')).toBeTruthy()
    expect(wrapper.emitted('accept')?.[0][0]).toBe('pipe-1')
  })

  it('emits reject when node reject clicked', async () => {
    const discovery = {
      inferred_nodes: [
        { node_key: 'pipe-1', node_type: 'pipeline', display_name: 'Pipeline 1' },
      ],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    await wrapper.find('[data-testid="system-map-reject-node-pipe-1"]').trigger('click')
    expect(wrapper.emitted('reject')).toBeTruthy()
    expect(wrapper.emitted('reject')?.[0][0]).toBe('pipe-1')
  })

  it('shows accept/reject buttons for edges', () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [
        { source_node_key: 'trigger-1', target_node_key: 'pipe-1', relationship_type: 'trigger' },
      ],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.find('[data-testid="system-map-accept-edge-0"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-reject-edge-0"]').exists()).toBe(true)
  })

  it('emits accept when edge accept clicked', async () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [
        { source_node_key: 'trigger-1', target_node_key: 'pipe-1', relationship_type: 'trigger' },
      ],
    }
    const wrapper = createWrapper({ discovery })
    await wrapper.find('[data-testid="system-map-accept-edge-0"]').trigger('click')
    expect(wrapper.emitted('accept')).toBeTruthy()
    expect(wrapper.emitted('accept')?.[0][0]).toBe('edge-0')
  })

  it('shows skipped sources section', () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [],
      skipped: [
        { source: 'trigger-2', reason: 'Pipeline not found' },
      ],
      warnings: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.text()).toContain('skipped_sources')
    expect(wrapper.text()).toContain('Pipeline not found')
  })

  it('shows warnings section', () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [],
      skipped: [],
      warnings: ['Empty inventory'],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.text()).toContain('warnings')
    expect(wrapper.text()).toContain('Empty inventory')
  })

  it('shows cancel button', () => {
    const discovery = {
      sources_inspected: [],
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.find('[data-testid="system-map-discovery-cancel"]').exists()).toBe(true)
  })

  it('shows apply changes button', () => {
    const discovery = {
      sources_inspected: [],
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.find('[data-testid="system-map-discovery-save"]').exists()).toBe(true)
  })

  it('emits save when apply changes clicked', async () => {
    const discovery = {
      sources_inspected: [],
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    await wrapper.find('[data-testid="system-map-discovery-save"]').trigger('click')
    expect(wrapper.emitted('save')).toBeTruthy()
  })

  it('emits close when cancel clicked', async () => {
    const discovery = {
      sources_inspected: [],
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    await wrapper.find('[data-testid="system-map-discovery-cancel"]').trigger('click')
    expect(wrapper.emitted('close')).toBeTruthy()
  })

  it('shows no_inferred_nodes when empty', () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.text()).toContain('no_inferred_nodes')
  })

  it('shows no_inferred_edges when empty', () => {
    const discovery = {
      inferred_nodes: [],
      inferred_edges: [],
    }
    const wrapper = createWrapper({ discovery })
    expect(wrapper.text()).toContain('no_inferred_edges')
  })
})

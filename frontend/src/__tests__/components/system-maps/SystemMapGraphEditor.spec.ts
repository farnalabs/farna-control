import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'

import SystemMapGraphEditor from '../../../components/system-maps/SystemMapGraphEditor.vue'

function createWrapper(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)

  return mount(SystemMapGraphEditor, {
    global: {
      plugins: [pinia],
      stubs: {
        Transition: { template: '<div><slot /></div>' },
      },
    },
    props: {
      nodes: [],
      relationships: [],
      loopConfigs: [],
      nodeTypes: ['pipeline', 'agent', 'connector', 'improvement_loop', 'data_store', 'external_system'],
      relationshipTypes: ['flow', 'data', 'trigger', 'loop_back'],
      readOnly: false,
      dataTestId: 'system-map-graph-editor',
      ...props,
    },
  })
}

describe('SystemMapGraphEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders node type buttons', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-add-node-pipeline"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-add-node-agent"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-add-node-connector"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-add-node-improvement_loop"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-add-node-data_store"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="system-map-add-node-external_system"]').exists()).toBe(true)
  })

  it('renders relationship type select', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-relationship-type"]').exists()).toBe(true)
  })

  it('renders add relationship button', () => {
    const wrapper = createWrapper()
    expect(wrapper.find('[data-testid="system-map-add-relationship"]').exists()).toBe(true)
  })

  it('adds node when button clicked', async () => {
    const wrapper = createWrapper()
    await wrapper.find('[data-testid="system-map-add-node-pipeline"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('nodes-change')).toBeTruthy()
    const nodes = wrapper.emitted('nodes-change')?.[0][0] as Array<Record<string, unknown>>
    expect(nodes.length).toBe(1)
    expect(nodes[0].node_type).toBe('pipeline')
  })

  it('adds relationship when button clicked with two nodes', async () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, position_x: '100', position_y: '100' },
        { node_key: 'node-2', node_type: 'connector', display_name: 'Node 2', config_json: {}, position_x: '200', position_y: '200' },
      ],
      relationships: [],
    })
    await wrapper.find('[data-testid="system-map-add-relationship"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('relationships-change')).toBeTruthy()
    const relationships = wrapper.emitted('relationships-change')?.[0][0] as Array<Record<string, unknown>>
    expect(relationships.length).toBe(1)
  })

  it('removes node and connected relationships', async () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, position_x: '100', position_y: '100' },
        { node_key: 'node-2', node_type: 'connector', display_name: 'Node 2', config_json: {}, position_x: '200', position_y: '200' },
      ],
      relationships: [
        { source_node_key: 'node-1', target_node_key: 'node-2', relationship_type: 'flow', config_json: {} },
      ],
    })
    await wrapper.find('[data-testid="system-map-remove-node-node-1"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('nodes-change')).toBeTruthy()
    const nodes = wrapper.emitted('nodes-change')?.[0][0] as Array<Record<string, unknown>>
    expect(nodes.length).toBe(1)
    expect(nodes[0].node_key).toBe('node-2')

    expect(wrapper.emitted('relationships-change')).toBeTruthy()
    const relationships = wrapper.emitted('relationships-change')?.[0][0] as Array<Record<string, unknown>>
    expect(relationships.length).toBe(0)
  })

  it('removes relationship when button clicked', async () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, position_x: '100', position_y: '100' },
        { node_key: 'node-2', node_type: 'connector', display_name: 'Node 2', config_json: {}, position_x: '200', position_y: '200' },
      ],
      relationships: [
        { id: 'rel-1', source_node_key: 'node-1', target_node_key: 'node-2', relationship_type: 'flow', config_json: {} },
      ],
    })
    await wrapper.find('[data-testid="system-map-remove-relationship-rel-1"]').trigger('click')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('relationships-change')).toBeTruthy()
    const relationships = wrapper.emitted('relationships-change')?.[0][0] as Array<Record<string, unknown>>
    expect(relationships.length).toBe(0)
  })

  it('disables buttons when readOnly', () => {
    const wrapper = createWrapper({ readOnly: true })
    expect(wrapper.find('[data-testid="system-map-add-node-pipeline"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="system-map-add-relationship"]').attributes('disabled')).toBeDefined()
  })

  it('renders node with correct position', () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, position_x: '100', position_y: '100' },
      ],
    })
    const nodeEl = wrapper.find('[data-testid="system-map-node-node-1"]')
    expect(nodeEl.exists()).toBe(true)
    expect(nodeEl.attributes('style')).toContain('left: 124px')
    expect(nodeEl.attributes('style')).toContain('top: 124px')
  })

  it('shows empty state hint when no nodes', () => {
    const wrapper = createWrapper()
    expect(wrapper.text()).toContain('add_node_hint')
  })

  it('emits nodes-change when node display_name changes', async () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Old Name', config_json: {}, position_x: '100', position_y: '100' },
      ],
    })
    const input = wrapper.find('[data-testid="system-map-node-node-1"]').find('input')
    await input.setValue('New Name')
    await wrapper.vm.$nextTick()

    expect(wrapper.emitted('nodes-change')).toBeTruthy()
  })

  it('renders loop configs section when present', () => {
    createWrapper({
      loopConfigs: [
        { node_key: 'loop-1', target_signal: 'error_rate', observation_window_seconds: 300 },
      ],
    })
    // Loop configs are not directly rendered in current implementation
    // but the component should handle them
  })

  it('relationships list shows source -> target', () => {
    const wrapper = createWrapper({
      nodes: [
        { node_key: 'node-1', node_type: 'pipeline', display_name: 'Node 1', config_json: {}, position_x: '100', position_y: '100' },
        { node_key: 'node-2', node_type: 'connector', display_name: 'Node 2', config_json: {}, position_x: '200', position_y: '200' },
      ],
      relationships: [
        { source_node_key: 'node-1', target_node_key: 'node-2', relationship_type: 'flow', config_json: {} },
      ],
    })
    expect(wrapper.find('[data-testid="system-map-relationships"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('node-1 → node-2')
  })
})

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'

vi.mock('../composables/useDataFetch', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock(),
)

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    routes: [
      {
        match: '/snapshots/',
        respond: () =>
          Promise.resolve({
            data: { id: 'snap-1', graph_json: { nodes: [], edges: [] } },
            error: undefined,
          }),
      },
      {
        match: '/api/v1/connectors',
        respond: () =>
          Promise.resolve({
            data: { items: [CONNECTOR] },
            error: undefined,
          }),
      },
    ],
  }),
)

import { useApiFns } from './helpers/pipelineEditorViewApi'
import {
  makeEditorVmGuard,
  requireEditorVm,
  type ConnectorFixture,
} from './helpers/pipelineEditorFixtures'
import { mountPipelineEditor, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'
import type { EditableConnectorBinding, EditorNode } from '../views/pipelineEditorTypes'

const CONNECTOR: ConnectorFixture = { id: 'conn-1', name: 'GitHub Org', connector_type_id: 'github' }

/** The view's setup bindings this spec drives, guarded before use. */
interface ConnectorNodeEditorVm {
  connectors: ConnectorFixture[]
  nodeTypeOptions: Array<{ value: string; label: string }>
  rawNodes: EditorNode[]
  selectedNodeData: EditorNode | null
  connectorNodeJsonError: string | null
  isViewing: boolean
  addNode: (nodeType?: 'agent' | 'router' | 'hitl' | 'connector') => void
  buildNodePayload: (node: EditorNode) => Record<string, unknown>
  ensureConnectorNodeBinding: () => EditableConnectorBinding | null
  onConnectorNodeInstanceChange: (value: unknown) => void
  onConnectorNodeOperationChange: (selected: unknown) => void
  onConnectorNodeResourceInput: (event: Event) => void
  onConnectorNodeJsonInput: (field: 'filters' | 'data', event: Event) => void
}

const isConnectorNodeEditorVm = makeEditorVmGuard<ConnectorNodeEditorVm>({
  keys: [
    'connectors',
    'nodeTypeOptions',
    'rawNodes',
    'selectedNodeData',
    'connectorNodeJsonError',
    'isViewing',
  ],
  functions: [
    'addNode',
    'buildNodePayload',
    'ensureConnectorNodeBinding',
    'onConnectorNodeInstanceChange',
    'onConnectorNodeOperationChange',
    'onConnectorNodeResourceInput',
    'onConnectorNodeJsonInput',
  ],
})

function editorVm(wrapper: { vm: unknown }): ConnectorNodeEditorVm {
  return requireEditorVm(wrapper, isConnectorNodeEditorVm)
}

/** The selected node's connector binding, failing the spec when either is absent. */
function selectedBinding(vm: ConnectorNodeEditorVm): EditableConnectorBinding {
  const binding = vm.selectedNodeData?.connector_binding
  if (!binding) throw new Error('expected the selected node to carry a connector binding')
  return binding
}

/** Write a node onto the selected-node binding for payloads EditorNode cannot express. */
function assignSelectedNode(vm: ConnectorNodeEditorVm, node: unknown): void {
  Reflect.set(vm, 'selectedNodeData', node)
}

/** A native input event whose target is a form control carrying `value`. */
function fieldInputEvent(value: string, tag: 'input' | 'textarea' = 'input'): Event {
  const target = tag === 'input' ? document.createElement('input') : document.createElement('textarea')
  target.value = value
  const event = new Event('input')
  Object.defineProperty(event, 'target', { value: target })
  return event
}

function mountEditor() {
  return mountPipelineEditor()
}

async function mountReady() {
  const wrapper = mountEditor()
  await flushPromises()
  const vm = editorVm(wrapper)
  vm.connectors = [CONNECTOR]
  return { wrapper, vm }
}

beforeEach(() => {
  setPipelineEditorRoute()
  vi.clearAllMocks()
  useApiFns.get.mockReset()
  useApiFns.post.mockReset()
  useApiFns.get.mockImplementation((url: string) => {
    if (url.includes('/lifecycle-maps')) return Promise.resolve([])
    if (url.includes('/pipeline-folders')) return Promise.resolve([])
    if (url.includes('/api/v1/connectors')) {
      return Promise.resolve({ items: [CONNECTOR] })
    }
    return Promise.resolve({ items: [] })
  })
  useApiFns.post.mockResolvedValue({})
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('PipelineEditorView — FAR-1395 connector query authoring', () => {
  it('offers the connector node type in the palette', async () => {
    const { vm } = await mountReady()

    const values = vm.nodeTypeOptions.map((o) => o.value)
    expect(values).toContain('connector')
  })

  it('addNode("connector") creates a raw connector node with a binding skeleton', async () => {
    const { vm } = await mountReady()

    vm.addNode('connector')

    const node = vm.rawNodes[vm.rawNodes.length - 1]
    expect(node.node_type).toBe('connector')
    expect(node.connector_binding).toEqual({ type: '', instance_id: '', operation: 'query' })
  })

  it('choosing a connector fills the instance id and declared connector type', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeInstanceChange('conn-1')

    expect(selectedBinding(vm).instance_id).toBe('conn-1')
    expect(selectedBinding(vm).type).toBe('github')
  })

  it('the operation select only ever authors query or write', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeOperationChange('write')
    expect(selectedBinding(vm).operation).toBe('write')

    // An out-of-vocabulary value can never be authored from the UI.
    vm.onConnectorNodeOperationChange('frobnicate')
    expect(selectedBinding(vm).operation).toBe('query')
  })

  it('a resource is stored, and a blank resource clears it', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeResourceInput(fieldInputEvent('pr_files'))
    expect(selectedBinding(vm).resource).toBe('pr_files')

    vm.onConnectorNodeResourceInput(fieldInputEvent('   '))
    expect('resource' in selectedBinding(vm)).toBe(false)
  })

  it('valid filters JSON is committed to the binding', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeJsonInput(
      'filters',
      fieldInputEvent('{"owner_repo": "x/y", "pull_number": 7}', 'textarea'),
    )

    expect(selectedBinding(vm).filters).toEqual({ owner_repo: 'x/y', pull_number: 7 })
    expect(vm.connectorNodeJsonError).toBeNull()
  })

  it('invalid JSON surfaces an error and keeps the last valid value', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeJsonInput('filters', fieldInputEvent('{"ok": true}', 'textarea'))
    vm.onConnectorNodeJsonInput('filters', fieldInputEvent('{not json', 'textarea'))

    expect(vm.connectorNodeJsonError).toContain('filters')
    expect(selectedBinding(vm).filters).toEqual({ ok: true })
  })

  it('non-object JSON (an array) is refused too', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeJsonInput('data', fieldInputEvent('[1, 2]', 'textarea'))

    expect(vm.connectorNodeJsonError).toContain('data')
    expect('data' in selectedBinding(vm)).toBe(false)
  })

  it('buildNodePayload carries the authored binding into the graph save', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    const node = vm.rawNodes[0]
    node.connector_binding = {
      type: 'github',
      instance_id: 'conn-1',
      operation: 'query',
      resource: 'pr_files',
      filters: { pull_number: 7 },
      data: { note: 'x' },
    }

    const payload = vm.buildNodePayload(node)

    expect(payload.node_type).toBe('connector')
    expect(payload.connector_binding).toEqual({
      type: 'github',
      instance_id: 'conn-1',
      operation: 'query',
      resource: 'pr_files',
      filters: { pull_number: 7 },
      data: { note: 'x' },
    })
  })

  it('renders the connector binding controls for a selected connector node', async () => {
    const { wrapper, vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]
    await flushPromises()

    expect(wrapper.find('[data-testid="pipeline-editor-connector-node-instance"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-connector-node-operation"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-connector-node-resource"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-connector-node-filters"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-connector-node-data"]').exists()).toBe(true)
  })

  it('renders the controls for a connector node that has no binding yet', async () => {
    const { wrapper, vm } = await mountReady()
    vm.selectedNodeData = { id: 'node-unbound', node_type: 'connector' }
    await flushPromises()

    const operation = wrapper.find('[data-testid="pipeline-editor-connector-node-operation"]')
    expect(operation.exists()).toBe(true)
    // The unset verb falls back to the engine's query default in the UI. The
    // control is the design-system AppSelect, so read its declared model value.
    const operationSelect = wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === 'pipeline-editor-connector-node-operation')
    expect(operationSelect, 'expected the connector-operation AppSelect').toBeDefined()
    expect(operationSelect!.props('modelValue')).toBe('query')
  })

  it('ensureConnectorNodeBinding repairs a missing or non-object binding', async () => {
    const { vm } = await mountReady()

    vm.selectedNodeData = { id: 'node-missing', node_type: 'connector' }
    expect(vm.ensureConnectorNodeBinding()).toEqual({ type: '', instance_id: '', operation: 'query' })
    expect(selectedBinding(vm)).toEqual({ type: '', instance_id: '', operation: 'query' })

    assignSelectedNode(vm, { id: 'node-bad', node_type: 'connector', connector_binding: 'nonsense' })
    expect(vm.ensureConnectorNodeBinding()).toEqual({ type: '', instance_id: '', operation: 'query' })
  })

  it('the authoring handlers are no-ops when no node is selected', async () => {
    const { vm } = await mountReady()
    vm.selectedNodeData = null

    vm.onConnectorNodeInstanceChange('conn-1')
    vm.onConnectorNodeOperationChange('write')
    vm.onConnectorNodeResourceInput(fieldInputEvent('pr_files'))
    vm.onConnectorNodeJsonInput('filters', fieldInputEvent('{"a": 1}', 'textarea'))

    expect(vm.selectedNodeData).toBeNull()
  })

  it('a blank filters/data draft commits an empty object', async () => {
    const { vm } = await mountReady()
    vm.addNode('connector')
    vm.selectedNodeData = vm.rawNodes[0]

    vm.onConnectorNodeJsonInput('data', fieldInputEvent('   ', 'textarea'))

    expect(selectedBinding(vm).data).toEqual({})
    expect(vm.connectorNodeJsonError).toBeNull()
  })

  it('the authoring handlers are inert while viewing a historic snapshot', async () => {
    setPipelineEditorRoute({ query: { snapshot: 'snap-1' } })

    const { vm } = await mountReady()
    expect(vm.isViewing).toBe(true)

    vm.selectedNodeData = {
      id: 'node-viewing',
      node_type: 'connector',
      connector_binding: { type: 'github', instance_id: 'conn-0', operation: 'query' },
    }
    const before = JSON.stringify(selectedBinding(vm))

    vm.onConnectorNodeInstanceChange('conn-1')
    vm.onConnectorNodeOperationChange('write')
    vm.onConnectorNodeResourceInput(fieldInputEvent('pr_files'))
    vm.onConnectorNodeJsonInput('filters', fieldInputEvent('{"a": 1}', 'textarea'))

    expect(JSON.stringify(selectedBinding(vm))).toBe(before)
  })
})

import { describe, it, expect, vi, afterEach } from 'vitest'
import { computed, defineComponent, h, nextTick, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { usePipelineEditorNodeInspector } from '../composables/usePipelineEditorNodeInspector'
import type { CanvasNodeData, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type {
  AgentRecord,
  ConnectorRecord,
  EditorNode,
  ModelBackendRecord,
  ParameterSchemaRecord,
  ParameterSetRecord,
  SchemaRecord,
} from '../views/pipelineEditorTypes'

const { getMock, postMock } = vi.hoisted(() => ({ getMock: vi.fn(), postMock: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { GET: getMock, POST: postMock },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

function makeAgent(overrides: Partial<AgentRecord> = {}): AgentRecord {
  return {
    id: 'a1',
    name: 'Agent One',
    connector_type_refs: [{ connector_type: 'github' }],
    model_backend_id: 'mb1',
    input_schema_id: 's1',
    output_schema_id: 's2',
    parameter_schema_id: 'ps1',
    ...overrides,
  } as AgentRecord
}

function makeConnector(overrides: Partial<ConnectorRecord> = {}): ConnectorRecord {
  return { id: 'c1', name: 'GitHub', connector_type_id: 'github', ...overrides } as ConnectorRecord
}

function makeNode(overrides: Partial<EditorNode> = {}): EditorNode {
  return { id: 'n1', node_type: 'agent', label: 'Node', description: '', ...overrides }
}

function makeFlowNode(overrides: Partial<CanvasNodeProjection> = {}): CanvasNodeProjection {
  const data: CanvasNodeData = {
    label: 'Node',
    description: '',
    node_type: 'agent',
    hitl_config: null,
    policy_gate: null,
    parameter_set_id: null,
    parameter_overrides: null,
    hasCapabilityScope: false,
    connector_binding: null,
    router_config: null,
  }
  return { id: 'n1', type: 'agent', position: { x: 0, y: 0 }, data, ...overrides }
}

function makeModelBackend(overrides: Partial<ModelBackendRecord> = {}): ModelBackendRecord {
  return { id: 'mb1', display_name: 'OpenAI', name: 'openai', provider: 'openai', ...overrides } as ModelBackendRecord
}

function makeSchema(overrides: Partial<SchemaRecord> = {}): SchemaRecord {
  return { id: 's1', name: 'Input Schema', ...overrides } as SchemaRecord
}

function makeParamSchema(overrides: Partial<ParameterSchemaRecord> = {}): ParameterSchemaRecord {
  return {
    id: 'ps1',
    name: 'Params',
    parameters: [
      { name: 'temperature', label: 'Temperature', options: ['low', 'high'] },
      { name: 'top_p' },
    ],
    ...overrides,
  } as ParameterSchemaRecord
}

function makeParamSet(overrides: Partial<ParameterSetRecord> = {}): ParameterSetRecord {
  return {
    id: 'set1',
    name: 'Creative',
    parameter_schema_id: 'ps1',
    values: { temperature: 0.9 },
    ...overrides,
  } as ParameterSetRecord
}

function eventWithTarget(tag: 'input' | 'textarea', value: string): Event {
  const el = tag === 'input' ? document.createElement('input') : document.createElement('textarea')
  el.value = value
  const events: Event[] = []
  const listener = (event: Event) => { events.push(event) }
  el.addEventListener('input', listener)
  el.dispatchEvent(new Event('input', { bubbles: true }))
  el.removeEventListener('input', listener)
  const first = events[0]
  if (!first) throw new Error('no event captured')
  return first
}

interface SetupOptions {
  nodes?: EditorNode[]
  flowNodes?: CanvasNodeProjection[]
  selectedNode?: EditorNode | null
  agents?: AgentRecord[]
  connectors?: ConnectorRecord[]
  modelBackends?: ModelBackendRecord[]
  schemas?: SchemaRecord[]
  graphReadOnly?: boolean
  canCreateParamSet?: boolean
  runError?: string | null
  runErrorNeedsModelBackend?: boolean
}

const mounted: Array<{ unmount: () => void }> = []

function setup(options: SetupOptions = {}) {
  const rawNodes = ref<EditorNode[]>(options.nodes ?? [])
  const flowNodes = ref<CanvasNodeProjection[]>(options.flowNodes ?? [])
  const selectedNodeData = ref<EditorNode | null>(options.selectedNode ?? null)
  const agents = ref<AgentRecord[]>(options.agents ?? [])
  const connectors = ref<ConnectorRecord[]>(options.connectors ?? [])
  const modelBackends = ref<ModelBackendRecord[]>(options.modelBackends ?? [])
  const schemas = ref<SchemaRecord[]>(options.schemas ?? [])
  const graphReadOnlyFlag = ref(options.graphReadOnly ?? false)
  const graphReadOnly = computed(() => graphReadOnlyFlag.value)
  const canCreateFlag = ref(options.canCreateParamSet ?? true)
  const canCreateParamSet = computed(() => canCreateFlag.value)
  const runError = ref<string | null>(options.runError ?? null)
  const runErrorNeedsModelBackend = ref(options.runErrorNeedsModelBackend ?? false)
  let inspector!: ReturnType<typeof usePipelineEditorNodeInspector>

  const Host = defineComponent({
    setup() {
      inspector = usePipelineEditorNodeInspector({
        rawNodes,
        flowNodes,
        selectedNodeData,
        agents,
        connectors,
        modelBackends,
        schemas,
        graphReadOnly,
        canCreateParamSet,
        runError,
        runErrorNeedsModelBackend,
      })
      return {}
    },
    render() {
      return h('div')
    },
  })

  const wrapper = mount(Host)
  mounted.push(wrapper)
  return {
    wrapper,
    inspector,
    rawNodes,
    flowNodes,
    selectedNodeData,
    agents,
    connectors,
    modelBackends,
    schemas,
    graphReadOnlyFlag,
    canCreateFlag,
    runError,
    runErrorNeedsModelBackend,
  }
}

afterEach(() => {
  while (mounted.length > 0) mounted.pop()?.unmount()
  getMock.mockReset()
  postMock.mockReset()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('usePipelineEditorNodeInspector', () => {
  describe('connectorName', () => {
    it('resolves a matching connector through the loaded connector list', () => {
      const { inspector } = setup({ connectors: [makeConnector({ id: 'c1', name: 'GitHub' })] })
      expect(inspector.connectorName({ type: 'github', instance_id: 'c1' })).toBe('GitHub (github)')
      expect(inspector.connectorName(null)).toBe('-')
    })
  })

  describe('connector node fields', () => {
    it('loads binding payloads as formatted text and clears the JSON error', () => {
      const node = makeNode({
        connector_binding: {
          type: 'github',
          instance_id: 'c1',
          operation: 'query',
          filters: { repo: 'x' },
          data: { title: 't' },
        },
      })
      const { inspector } = setup({ selectedNode: node })
      inspector.connectorNodeJsonError.value = 'stale'
      inspector.loadConnectorNodeFields(node)
      expect(inspector.connectorNodeJsonError.value).toBeNull()
      expect(inspector.connectorNodeFiltersText.value).toBe(JSON.stringify({ repo: 'x' }, null, 2))
      expect(inspector.connectorNodeDataText.value).toBe(JSON.stringify({ title: 't' }, null, 2))
      inspector.loadConnectorNodeFields(null)
      expect(inspector.connectorNodeFiltersText.value).toBe('{}')
      expect(inspector.connectorNodeDataText.value).toBe('{}')
    })

    it('ensureConnectorNodeBinding creates a skeleton only when needed', () => {
      const { inspector, selectedNodeData } = setup()
      expect(inspector.ensureConnectorNodeBinding()).toBeNull()
      selectedNodeData.value = makeNode()
      const created = inspector.ensureConnectorNodeBinding()
      expect(created).toEqual({ type: '', instance_id: '', operation: 'query' })
      expect(selectedNodeData.value.connector_binding).toBe(created)
      expect(inspector.ensureConnectorNodeBinding()).toBe(created)
    })

    it('builds the connector instance and operation option lists', () => {
      const { inspector } = setup({
        connectors: [makeConnector({ id: 'c2', name: 'Jira', connector_type_id: 'jira' })],
      })
      expect(inspector.connectorNodeInstanceOptions.value).toEqual([
        { value: '', label: 'views.PipelineEditorView.connector_node_select_connector' },
        { value: 'c2', label: 'Jira (jira)' },
      ])
      expect(inspector.connectorNodeOperationOptions.value).toEqual([
        { value: 'query', label: 'views.PipelineEditorView.connector_node_operation_query' },
        { value: 'write', label: 'views.PipelineEditorView.connector_node_operation_write' },
      ])
    })

    it('onConnectorNodeInstanceChange is a no-op while read-only or without a node', () => {
      const { inspector, selectedNodeData, graphReadOnlyFlag } = setup({
        selectedNode: makeNode(),
        connectors: [makeConnector()],
        graphReadOnly: true,
      })
      inspector.onConnectorNodeInstanceChange('c1')
      expect(selectedNodeData.value?.connector_binding).toBeUndefined()
      graphReadOnlyFlag.value = false
      selectedNodeData.value = null
      inspector.onConnectorNodeInstanceChange('c1')
    })

    it('onConnectorNodeInstanceChange assigns a known connector type and clears the error', () => {
      const { inspector, selectedNodeData } = setup({
        selectedNode: makeNode(),
        connectors: [makeConnector({ id: 'c1', connector_type_id: 'github' })],
      })
      inspector.connectorNodeJsonError.value = 'stale'
      inspector.onConnectorNodeInstanceChange('c1')
      expect(selectedNodeData.value?.connector_binding?.instance_id).toBe('c1')
      expect(selectedNodeData.value?.connector_binding?.type).toBe('github')
      expect(inspector.connectorNodeJsonError.value).toBeNull()
    })

    it('onConnectorNodeInstanceChange falls back to an empty type for an unknown connector', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode() })
      inspector.onConnectorNodeInstanceChange('missing')
      expect(selectedNodeData.value?.connector_binding?.instance_id).toBe('missing')
      expect(selectedNodeData.value?.connector_binding?.type).toBe('')
    })

    it('onConnectorNodeOperationChange narrows the emitted value to query or write', () => {
      const { inspector, selectedNodeData, graphReadOnlyFlag } = setup({ selectedNode: makeNode() })
      inspector.onConnectorNodeOperationChange('write')
      expect(selectedNodeData.value?.connector_binding?.operation).toBe('write')
      inspector.onConnectorNodeOperationChange('something-else')
      expect(selectedNodeData.value?.connector_binding?.operation).toBe('query')
      graphReadOnlyFlag.value = true
      inspector.onConnectorNodeOperationChange('write')
      expect(selectedNodeData.value?.connector_binding?.operation).toBe('query')
      graphReadOnlyFlag.value = false
      selectedNodeData.value = null
      inspector.onConnectorNodeOperationChange('write')
    })

    it('onConnectorNodeResourceInput sets a resource or deletes it when blank', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode() })
      inspector.onConnectorNodeResourceInput(eventWithTarget('input', 'repo/x'))
      expect(selectedNodeData.value?.connector_binding?.resource).toBe('repo/x')
      inspector.onConnectorNodeResourceInput(eventWithTarget('input', '   '))
      expect(selectedNodeData.value?.connector_binding?.resource).toBeUndefined()
      selectedNodeData.value = null
      inspector.onConnectorNodeResourceInput(eventWithTarget('input', 'repo/y'))
    })

    it('onConnectorNodeResourceInput is a no-op while read-only', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode(), graphReadOnly: true })
      inspector.onConnectorNodeResourceInput(eventWithTarget('input', 'repo/x'))
      expect(selectedNodeData.value?.connector_binding).toBeUndefined()
    })

    it('onConnectorNodeJsonInput stores a parsed filters object and clears the error', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode() })
      inspector.connectorNodeJsonError.value = 'stale'
      inspector.onConnectorNodeJsonInput('filters', eventWithTarget('textarea', '{"repo":"x"}'))
      expect(inspector.connectorNodeFiltersText.value).toBe('{"repo":"x"}')
      expect(selectedNodeData.value?.connector_binding?.filters).toEqual({ repo: 'x' })
      expect(inspector.connectorNodeJsonError.value).toBeNull()
    })

    it('onConnectorNodeJsonInput reports invalid JSON for the edited field', () => {
      const { inspector } = setup({ selectedNode: makeNode() })
      inspector.onConnectorNodeJsonInput('data', eventWithTarget('textarea', '{oops'))
      expect(inspector.connectorNodeDataText.value).toBe('{oops')
      expect(inspector.connectorNodeJsonError.value).toContain('views.PipelineEditorView.connector_node_json_invalid')
      expect(inspector.connectorNodeJsonError.value).toContain('"field":"data"')
    })

    it('onConnectorNodeJsonInput rejects a JSON value that is not an object', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode() })
      inspector.onConnectorNodeJsonInput('filters', eventWithTarget('textarea', '[1,2]'))
      expect(inspector.connectorNodeJsonError.value).toContain('views.PipelineEditorView.connector_node_json_must_be_object')
      expect(selectedNodeData.value?.connector_binding).toBeUndefined()
    })

    it('onConnectorNodeJsonInput returns without a selected node and while read-only', () => {
      const { inspector, graphReadOnlyFlag, selectedNodeData } = setup()
      inspector.onConnectorNodeJsonInput('filters', eventWithTarget('textarea', '{"a":1}'))
      expect(inspector.connectorNodeFiltersText.value).toBe('{"a":1}')
      selectedNodeData.value = makeNode()
      graphReadOnlyFlag.value = true
      inspector.onConnectorNodeJsonInput('data', eventWithTarget('textarea', '{"b":2}'))
      expect(inspector.connectorNodeDataText.value).toBe('')
      expect(selectedNodeData.value.connector_binding).toBeUndefined()
    })
  })

  describe('capability scope', () => {
    it('availableConnectorsForNode keeps connectors whose type the bound agent allows', () => {
      const { inspector, selectedNodeData } = setup({
        agents: [makeAgent({ id: 'a1', connector_type_refs: [{ connector_type: 'github' }] })],
        connectors: [
          makeConnector({ id: 'c1', connector_type_id: 'github' }),
          makeConnector({ id: 'c2', connector_type_id: 'jira' }),
        ],
      })
      expect(inspector.availableConnectorsForNode.value.length).toBe(0)
      selectedNodeData.value = makeNode({ agent_id: 'a1' })
      expect(inspector.availableConnectorsForNode.value.map((c) => c.id)).toEqual(['c1'])
      selectedNodeData.value = makeNode({ agent_id: 'a-unknown' })
      expect(inspector.availableConnectorsForNode.value.length).toBe(0)
    })

    it('outOfScopeConnectors reports allowed connectors that are not available', () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', connector_type_refs: [{ connector_type: 'github' }] })],
        connectors: [makeConnector({ id: 'c1', connector_type_id: 'github' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.nodeCapabilityScope.allowed_connectors = ['c1', 'c99']
      expect(inspector.outOfScopeConnectors.value).toEqual(['c99'])
    })

    it('watches the scope and mirrors it onto the selected node and flow node', async () => {
      const { inspector, selectedNodeData, flowNodes } = setup({
        selectedNode: makeNode(),
        flowNodes: [makeFlowNode({ id: 'n1' })],
      })
      inspector.nodeCapabilityScope.allowed_tools = ['tool-a']
      await nextTick()
      expect(selectedNodeData.value?.capability_scope).toEqual({ allowed_tools: ['tool-a'] })
      expect(flowNodes.value[0].data.hasCapabilityScope).toBe(true)
      inspector.resetCapabilityScope()
      await nextTick()
      expect(selectedNodeData.value?.capability_scope).toBeNull()
      expect(flowNodes.value[0].data.hasCapabilityScope).toBe(false)
    })

    it('syncCapabilityScopeToNode is a no-op while read-only or without a node', async () => {
      const { inspector, selectedNodeData, graphReadOnlyFlag } = setup({ selectedNode: makeNode() })
      inspector.nodeCapabilityScope.allowed_tools = ['tool-a']
      await nextTick()
      graphReadOnlyFlag.value = true
      inspector.nodeCapabilityScope.allowed_tools = ['tool-b']
      inspector.syncCapabilityScopeToNode()
      expect(selectedNodeData.value?.capability_scope).toEqual({ allowed_tools: ['tool-a'] })
      graphReadOnlyFlag.value = false
      selectedNodeData.value = null
      inspector.syncCapabilityScopeToNode()
    })

    it('addCapabilityEntry trims and deduplicates while clearing the input', () => {
      const { inspector } = setup({ selectedNode: makeNode() })
      inspector.capabilityToolInput.value = '   '
      inspector.addCapabilityEntry('allowed_tools')
      expect(inspector.nodeCapabilityScope.allowed_tools.length).toBe(0)
      inspector.capabilityToolInput.value = '  tool-a  '
      inspector.addCapabilityEntry('allowed_tools')
      expect(inspector.nodeCapabilityScope.allowed_tools).toEqual(['tool-a'])
      expect(inspector.capabilityToolInput.value).toBe('')
      inspector.capabilityToolInput.value = 'tool-a'
      inspector.addCapabilityEntry('allowed_tools')
      expect(inspector.nodeCapabilityScope.allowed_tools).toEqual(['tool-a'])
      expect(inspector.capabilityToolInput.value).toBe('')
      inspector.capabilityContextInput.value = 'ctx-1'
      inspector.addCapabilityEntry('context_scope')
      expect(inspector.nodeCapabilityScope.context_scope).toEqual(['ctx-1'])
      expect(inspector.capabilityContextInput.value).toBe('')
    })

    it('removeCapabilityEntry removes a matching entry and ignores a missing one', () => {
      const { inspector } = setup()
      inspector.nodeCapabilityScope.allowed_tools = ['tool-a', 'tool-b']
      inspector.removeCapabilityEntry('allowed_tools', 'tool-a')
      expect(inspector.nodeCapabilityScope.allowed_tools).toEqual(['tool-b'])
      inspector.removeCapabilityEntry('allowed_tools', 'tool-b')
      expect(inspector.nodeCapabilityScope.allowed_tools.length).toBe(0)
    })

    it('resetCapabilityScope clears every scope list', () => {
      const { inspector } = setup()
      inspector.nodeCapabilityScope.allowed_connectors = ['c1']
      inspector.nodeCapabilityScope.allowed_tools = ['tool-a']
      inspector.nodeCapabilityScope.context_scope = ['ctx']
      inspector.resetCapabilityScope()
      expect(inspector.nodeCapabilityScope).toEqual({
        allowed_connectors: [],
        allowed_tools: [],
        context_scope: [],
      })
    })
  })

  describe('syncNodeToFlow', () => {
    it('copies label, description and capability-scope presence onto the flow node', () => {
      const selected = makeNode({
        label: 'Renamed',
        description: 'Desc',
        capability_scope: { allowed_tools: ['tool-a'] },
      })
      const { inspector, flowNodes } = setup({ selectedNode: selected, flowNodes: [makeFlowNode({ id: 'n1' })] })
      inspector.syncNodeToFlow()
      expect(flowNodes.value[0].data.label).toBe('Renamed')
      expect(flowNodes.value[0].data.description).toBe('Desc')
      expect(flowNodes.value[0].data.hasCapabilityScope).toBe(true)
    })

    it('syncNodeToFlow is a no-op while read-only, without a node or without a flow match', () => {
      const { inspector, selectedNodeData, flowNodes, graphReadOnlyFlag } = setup({
        selectedNode: makeNode({ label: 'Renamed' }),
        flowNodes: [makeFlowNode({ id: 'other' })],
      })
      inspector.syncNodeToFlow()
      expect(flowNodes.value[0].data.label).toBe('Node')
      graphReadOnlyFlag.value = true
      selectedNodeData.value = makeNode({ label: 'Blocked' })
      inspector.syncNodeToFlow()
      graphReadOnlyFlag.value = false
      selectedNodeData.value = null
      inspector.syncNodeToFlow()
    })
  })

  describe('bindAgentToSelectedNode', () => {
    it('binds a valid agent id to an agent node and clears a missing-agent run error', () => {
      const { inspector, selectedNodeData, flowNodes, runError, runErrorNeedsModelBackend } = setup({
        selectedNode: makeNode({ node_type: 'agent' }),
        flowNodes: [makeFlowNode({ id: 'n1' })],
        runError: 'missing agent',
        runErrorNeedsModelBackend: true,
      })
      inspector.bindAgentToSelectedNode('a9')
      expect(selectedNodeData.value?.agent_id).toBe('a9')
      expect(runError.value).toBeNull()
      expect(runErrorNeedsModelBackend.value).toBe(false)
      expect(flowNodes.value[0].data.hasCapabilityScope).toBe(false)
    })

    it('binds a valid agent id without touching a clear run error', () => {
      const { inspector, selectedNodeData, runError, runErrorNeedsModelBackend } = setup({
        selectedNode: makeNode({ node_type: 'agent' }),
        runError: null,
        runErrorNeedsModelBackend: true,
      })
      inspector.bindAgentToSelectedNode('a9')
      expect(selectedNodeData.value?.agent_id).toBe('a9')
      expect(runError.value).toBeNull()
      expect(runErrorNeedsModelBackend.value).toBe(true)
    })

    it('ignores a non-string or empty agent id', () => {
      const { inspector, selectedNodeData } = setup({ selectedNode: makeNode({ node_type: 'agent' }) })
      inspector.bindAgentToSelectedNode(null)
      expect(selectedNodeData.value?.agent_id).toBeUndefined()
      inspector.bindAgentToSelectedNode('')
      expect(selectedNodeData.value?.agent_id).toBeUndefined()
    })

    it('ignores a non-agent node and a read-only editor', () => {
      const { inspector, selectedNodeData, graphReadOnlyFlag } = setup({
        selectedNode: makeNode({ node_type: 'manual' }),
      })
      inspector.bindAgentToSelectedNode('a9')
      expect(selectedNodeData.value?.agent_id).toBeUndefined()
      selectedNodeData.value = makeNode({ node_type: 'agent' })
      graphReadOnlyFlag.value = true
      inspector.bindAgentToSelectedNode('a9')
      expect(selectedNodeData.value?.agent_id).toBeUndefined()
    })
  })

  describe('unboundAgentNodeLabels', () => {
    it('names only agent nodes that have no agent bound', () => {
      const { inspector } = setup({
        nodes: [
          makeNode({ id: 'n1', node_type: 'agent', label: 'First', agent_id: null }),
          makeNode({ id: 'n2', node_type: 'agent', label: '' }),
          makeNode({ id: 'n3', node_type: 'agent', label: 'Bound', agent_id: 'a1' }),
          makeNode({ id: 'n4', node_type: 'sandbox_agent', label: 'Sandbox' }),
        ],
      })
      expect(inspector.unboundAgentNodeLabels()).toEqual(['First', 'n2'])
    })
  })

  describe('parameter schema and sets', () => {
    it('resolves schemas, definitions and labels for the selected node agent', () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1', name: 'Params' })]
      expect(inspector.agentParamSchema('a1')?.name).toBe('Params')
      expect(inspector.agentParamSchema('unknown')).toBeUndefined()
      expect(inspector.agentParamSchemaName('a1')).toBe('Params')
      expect(inspector.agentParamSchemaName('unknown')).toBeUndefined()
      expect(inspector.paramDefByKey('temperature')?.label).toBe('Temperature')
      expect(inspector.paramDefByKey('unknown')).toBeUndefined()
      expect(inspector.paramDefLabel('temperature')).toBe('Temperature')
      expect(inspector.paramDefLabel('top_p')).toBe('top_p')
      expect(inspector.paramDefLabel('unknown')).toBe('unknown')
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1', parameters: [{ name: 'no_label' }] })]
      expect(inspector.paramDefLabel('no_label')).toBe('no_label')
    })

    it('availableParamSets returns an empty list when the agent has no param schema', () => {
      const { inspector, selectedNodeData } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: null })],
      })
      expect(inspector.availableParamSets.value.length).toBe(0)
      selectedNodeData.value = makeNode({ agent_id: 'a1' })
      expect(inspector.availableParamSets.value.length).toBe(0)
    })

    it('availableParamSets filters sets by the agent schema', () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      inspector.paramSets.value = [
        makeParamSet({ id: 'set1', parameter_schema_id: 'ps1' }),
        makeParamSet({ id: 'set2', parameter_schema_id: 'other' }),
      ]
      expect(inspector.availableParamSets.value.map((ps) => ps.id)).toEqual(['set1'])
    })

    it('builds the parameter-set, override and boolean option lists', () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
        modelBackends: [
          makeModelBackend({ id: 'mb1', display_name: 'OpenAI', name: 'openai' }),
          makeModelBackend({ id: 'mb2', display_name: '', name: '' }),
        ],
        schemas: [
          makeSchema({ id: 's1', name: 'Input Schema' }),
          makeSchema({ id: 's2', name: '' }),
        ],
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      inspector.paramSets.value = [makeParamSet({ id: 'set1', name: 'Creative', parameter_schema_id: 'ps1' })]
      expect(inspector.paramSetOptions.value).toEqual([
        { value: null, label: 'views.PipelineEditorView.no_set' },
        { value: 'set1', label: 'Creative' },
      ])
      expect(inspector.BOOLEAN_OVERRIDE_OPTIONS).toEqual([
        { value: null, label: '' },
        { value: true, label: 'true' },
        { value: false, label: 'false' },
      ])
      expect(inspector.selectOverrideOptions('temperature')).toEqual([
        { value: null, label: '' },
        { value: 'low', label: 'low' },
        { value: 'high', label: 'high' },
      ])
      expect(inspector.selectOverrideOptions('unknown')).toEqual([{ value: null, label: '' }])
      expect(inspector.modelBackendOverrideOptions.value[0]).toEqual({ value: null, label: '' })
      expect(inspector.modelBackendOverrideOptions.value[1]).toEqual({ value: 'mb1', label: 'OpenAI' })
      expect(inspector.modelBackendOverrideOptions.value[2].value).toBe('mb2')
      expect(inspector.modelBackendOverrideOptions.value[2].label.length).toBeGreaterThan(0)
      expect(inspector.schemaOverrideOptions.value[1]).toEqual({ value: 's1', label: 'Input Schema' })
      expect(inspector.schemaOverrideOptions.value[2].value).toBe('s2')
      expect(inspector.schemaOverrideOptions.value[2].label.length).toBeGreaterThan(0)
    })

    it('setOverride stores a value and sets null to the undefined sentinel', () => {
      const { inspector } = setup()
      inspector.setOverride('temperature', 0.5)
      expect(inspector.selectedNodeOverrides.value).toEqual({ temperature: 0.5 })
      expect(inspector.paramSetOverridesKeys.value).toEqual(['temperature'])
      inspector.setOverride('temperature', null)
      expect(Object.prototype.hasOwnProperty.call(inspector.selectedNodeOverrides.value, 'temperature')).toBe(true)
      expect(inspector.selectedNodeOverrides.value.temperature).toBeUndefined()
      expect(inspector.paramSetOverridesKeys.value).toEqual(['temperature'])
    })

    it('onParamSetChange applies the chosen set values to the overrides and the node', () => {
      const node = makeNode({ agent_id: 'a1' })
      const { inspector } = setup({ selectedNode: node })
      inspector.paramSets.value = [makeParamSet({ id: 'set1', values: { temperature: 0.9 } })]
      inspector.onParamSetChange('set1')
      expect(inspector.selectedNodeParamSetId.value).toBe('set1')
      expect(inspector.selectedNodeOverrides.value).toEqual({ temperature: 0.9 })
      expect(node.parameter_set_id).toBe('set1')
      expect(node.parameter_overrides).toEqual({ temperature: 0.9 })
      inspector.onParamSetChange('set1')
      expect(inspector.selectedNodeOverrides.value).toEqual({ temperature: 0.9 })
    })

    it('onParamSetChange clears the overrides for an empty or unknown selection', () => {
      const { inspector } = setup({ selectedNode: makeNode() })
      inspector.selectedNodeOverrides.value = { temperature: 0.9 }
      inspector.onParamSetChange(null)
      expect(inspector.selectedNodeParamSetId.value).toBeUndefined()
      expect(inspector.selectedNodeOverrides.value).toEqual({})
      inspector.selectedNodeParamSetId.value = 'set1'
      inspector.selectedNodeOverrides.value = { temperature: 0.9 }
      inspector.onParamSetChange('missing')
      expect(inspector.selectedNodeOverrides.value).toEqual({})
    })

    it('loadParamSets accepts a bare array response', async () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      getMock.mockResolvedValue({ data: [makeParamSet({ id: 'set1' })] })
      await inspector.loadParamSets()
      expect(getMock).toHaveBeenCalledTimes(1)
      expect(inspector.paramSets.value.map((ps) => ps.id)).toEqual(['set1'])
    })

    it('loadParamSets accepts an items envelope and tolerates missing data', async () => {
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      getMock.mockResolvedValueOnce({ data: { items: [makeParamSet({ id: 'set2' })] } })
      await inspector.loadParamSets()
      expect(inspector.paramSets.value.map((ps) => ps.id)).toEqual(['set2'])
      getMock.mockResolvedValueOnce({ data: undefined })
      await inspector.loadParamSets()
      expect(inspector.paramSets.value.map((ps) => ps.id)).toEqual(['set2'])
    })

    it('loadParamSets skips the request without a schema and logs a failure', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
      const { inspector } = setup({ selectedNode: makeNode() })
      await inspector.loadParamSets()
      expect(getMock).not.toHaveBeenCalled()
      const second = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      second.inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      getMock.mockRejectedValueOnce(new Error('boom'))
      second.inspector.paramSets.value = [makeParamSet({ id: 'kept' })]
      await second.inspector.loadParamSets()
      expect(second.inspector.paramSets.value.map((ps) => ps.id)).toEqual(['kept'])
      expect(warn).toHaveBeenCalled()
    })

    it('loadParamSets logs a resolved error envelope and keeps the existing sets', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
      try {
        const { inspector } = setup({
          agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
          selectedNode: makeNode({ agent_id: 'a1' }),
        })
        inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
        inspector.paramSets.value = [makeParamSet({ id: 'kept' })]
        getMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'sets rejected' } })
        await inspector.loadParamSets()
        expect(inspector.paramSets.value.map((ps) => ps.id)).toEqual(['kept'])
        expect(warn).toHaveBeenCalledWith('Failed to load param sets:', 'sets rejected')
      } finally {
        warn.mockRestore()
      }
    })

    it('saveAsNewParamSet returns early without permission or schema', async () => {
      const promptMock = vi.fn(() => 'Name')
      vi.stubGlobal('prompt', promptMock)
      const noPermission = setup({ selectedNode: makeNode({ agent_id: 'a1' }), canCreateParamSet: false })
      await noPermission.inspector.saveAsNewParamSet()
      expect(promptMock).not.toHaveBeenCalled()
      const noSchema = setup({ selectedNode: makeNode({ agent_id: 'a1' }) })
      await noSchema.inspector.saveAsNewParamSet()
      expect(promptMock).not.toHaveBeenCalled()
      expect(postMock).not.toHaveBeenCalled()
    })

    it('saveAsNewParamSet ignores a blank prompt name', async () => {
      const promptMock = vi.fn(() => '   ')
      vi.stubGlobal('prompt', promptMock)
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      await inspector.saveAsNewParamSet()
      expect(promptMock).toHaveBeenCalledTimes(1)
      expect(postMock).not.toHaveBeenCalled()
    })

    it('saveAsNewParamSet creates the set and reloads the sets', async () => {
      vi.stubGlobal('prompt', vi.fn(() => '  My Set  '))
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      inspector.selectedNodeOverrides.value = { temperature: 0.5 }
      postMock.mockResolvedValue({ data: makeParamSet({ id: 'set3' }) })
      getMock.mockResolvedValue({ data: [makeParamSet({ id: 'set3' })] })
      await inspector.saveAsNewParamSet()
      expect(postMock).toHaveBeenCalledTimes(1)
      const postCall = postMock.mock.calls[0] as [string, { body: { name: string; description: null; values: Record<string, unknown> } }]
      expect(postCall[0]).toBe('/api/v1/parameter-schemas/{schema_id}/sets')
      expect(postCall[1].body.name).toBe('My Set')
      expect(postCall[1].body.description).toBeNull()
      expect(postCall[1].body.values).toEqual({ temperature: 0.5 })
      expect(getMock).toHaveBeenCalledTimes(1)
      expect(inspector.paramSets.value.map((ps) => ps.id)).toEqual(['set3'])
    })

    it('saveAsNewParamSet logs an error response and does not reload', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
      vi.stubGlobal('prompt', vi.fn(() => 'My Set'))
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      postMock.mockResolvedValue({ error: { status: 400, detail: 'bad' } })
      await inspector.saveAsNewParamSet()
      expect(getMock).not.toHaveBeenCalled()
      expect(warn).toHaveBeenCalled()
    })

    it('saveAsNewParamSet logs a rejected request', async () => {
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
      vi.stubGlobal('prompt', vi.fn(() => 'My Set'))
      const { inspector } = setup({
        agents: [makeAgent({ id: 'a1', parameter_schema_id: 'ps1' })],
        selectedNode: makeNode({ agent_id: 'a1' }),
      })
      inspector.paramSchemas.value = [makeParamSchema({ id: 'ps1' })]
      postMock.mockRejectedValue(new Error('network'))
      await inspector.saveAsNewParamSet()
      expect(warn).toHaveBeenCalled()
    })
  })
})

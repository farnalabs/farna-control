import { describe, it, expect, vi, beforeEach } from 'vitest'
import { computed, ref } from 'vue'
import type { Connection } from '@vue-flow/core'
import { usePipelineEditorCanvasInteraction } from '../composables/usePipelineEditorCanvasInteraction'
import { defaultEdgeForm } from '../views/pipelineEditorConstants'
import type { EdgeFormState } from '../views/pipelineEditorEdgeForm'
import { buildEdgePayload, buildNodePayload } from '../views/pipelineEditorPayloads'
import type {
  CanvasEdgeClickEvent,
  CanvasNodeClickEvent,
  EditorEdge,
  EditorNode,
} from '../views/pipelineEditorTypes'
import type { ParameterValueMap } from '../views/parameterValues'

const { putMock, validateGraphSpy } = vi.hoisted(() => ({
  putMock: vi.fn(),
  validateGraphSpy: vi.fn(),
}))

vi.mock('../lib/api/client', () => ({
  api: { PUT: putMock },
}))

vi.mock('../types/pipeline-graph', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../types/pipeline-graph')>()
  validateGraphSpy.mockImplementation(actual.validateCanonicalGraph)
  return {
    ...actual,
    validateCanonicalGraph: (graph: unknown) => validateGraphSpy(graph),
  }
})

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

const PIPELINE_ID = 'pipeline-1'

function makeNode(overrides: Partial<EditorNode> = {}): EditorNode {
  const base: EditorNode = {
    id: 'n1',
    node_type: 'agent',
    label: 'Node One',
    position: { x: 0, y: 0 },
  }
  return { ...base, ...overrides }
}

function makeEdge(overrides: Partial<EditorEdge> = {}): EditorEdge {
  const base = {
    id: 'e1',
    source_node_id: 'n1',
    target_node_id: 'n2',
    edge_type: 'loop',
    condition_expression: 'x > 1',
    max_iterations: 2,
    routing_label: '',
    hitl_review_config: null,
    source_port: 'out',
    target_port: 'in',
  }
  return { ...base, ...overrides } as EditorEdge
}

interface HarnessOptions {
  graphReadOnly?: boolean
  hitlDescriptionTooShort?: boolean
  inspectNodes?: EditorNode[]
  inspectEdges?: EditorEdge[]
}

function makeHarness(options: HarnessOptions = {}) {
  const rawNodes = ref<EditorNode[]>([
    makeNode({ id: 'n1', label: 'Node One' }),
    makeNode({ id: 'n2', label: 'Node Two', position: { x: 20, y: 20 } }),
  ])
  const rawEdges = ref<EditorEdge[]>([
    makeEdge(),
    makeEdge({
      id: 'e2',
      source_node_id: 'n2',
      target_node_id: 'n1',
      edge_type: 'normal',
      condition_expression: null,
      max_iterations: 0,
      routing_label: '',
    }),
  ])
  const selectedNodeData = ref<EditorNode | null>(null)
  const selectedEdgeData = ref<EditorEdge | null>(null)
  const readOnly = ref(options.graphReadOnly ?? false)
  const edgeForm: EdgeFormState = { ...defaultEdgeForm }
  const descriptionTooShort = ref(options.hitlDescriptionTooShort ?? false)
  const inspectNodes = ref<EditorNode[]>(options.inspectNodes ?? rawNodes.value)
  const inspectEdges = ref<EditorEdge[]>(options.inspectEdges ?? rawEdges.value)
  const keyboardConnectSourceId = ref<string | null>(null)
  const clearKeyboardConnectSourceId = vi.fn(() => {
    keyboardConnectSourceId.value = null
  })
  const connectNodes = vi.fn()
  const loadConnectorNodeFields = vi.fn()
  const nodeCapabilityScope = {
    allowed_connectors: ['stale-connector'],
    allowed_tools: ['stale-tool'],
    context_scope: ['stale-context'],
  }
  const capabilityToolInput = ref('stale tool input')
  const capabilityContextInput = ref('stale context input')
  const selectedNodeParamSetId = ref<string | undefined>('stale-set')
  const selectedNodeOverrides = ref<ParameterValueMap>({ stale: 'value' })
  const loadParamSets = vi.fn(async () => {})
  const closeCanvasPalette = vi.fn()
  const showSaveAsDropdown = ref(true)
  const loadGraph = vi.fn(async (_preserveDraftOwnership?: boolean) => true)

  const interaction = usePipelineEditorCanvasInteraction({
    pipelineId: PIPELINE_ID,
    rawNodes,
    rawEdges,
    selectedNodeData,
    selectedEdgeData,
    graphReadOnly: computed(() => readOnly.value),
    edgeForm,
    hitlDescriptionTooShort: computed(() => descriptionTooShort.value),
    inspectSourceNodes: () => inspectNodes.value,
    inspectSourceEdges: () => inspectEdges.value,
    keyboardConnectSourceId: () => keyboardConnectSourceId.value,
    clearKeyboardConnectSourceId,
    connectNodes,
    loadConnectorNodeFields,
    nodeCapabilityScope,
    capabilityToolInput,
    capabilityContextInput,
    selectedNodeParamSetId,
    selectedNodeOverrides,
    loadParamSets,
    closeCanvasPalette,
    showSaveAsDropdown,
    loadGraph,
  })

  return {
    rawNodes,
    rawEdges,
    selectedNodeData,
    selectedEdgeData,
    readOnly,
    edgeForm,
    descriptionTooShort,
    inspectNodes,
    inspectEdges,
    keyboardConnectSourceId,
    clearKeyboardConnectSourceId,
    connectNodes,
    loadConnectorNodeFields,
    nodeCapabilityScope,
    capabilityToolInput,
    capabilityContextInput,
    selectedNodeParamSetId,
    selectedNodeOverrides,
    loadParamSets,
    closeCanvasPalette,
    showSaveAsDropdown,
    loadGraph,
    interaction,
  }
}

function putInit(): {
  params: { path: { pipeline_id: string } }
  body: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> }
} {
  const call = putMock.mock.calls[putMock.mock.calls.length - 1]
  return call[1] as {
    params: { path: { pipeline_id: string } }
    body: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> }
  }
}

function lastValidatedGraph(): { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> } {
  const call = validateGraphSpy.mock.calls[validateGraphSpy.mock.calls.length - 1]
  return call[0] as { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> }
}

function announcement(source: string, target: string, type: string): string {
  return `views.PipelineEditorView.connection_selected:${JSON.stringify({ source, target, type })}`
}

beforeEach(() => {
  vi.clearAllMocks()
  putMock.mockResolvedValue({ data: {}, error: undefined })
})

describe('usePipelineEditorCanvasInteraction — onNodeClick', () => {
  it('clears edge selection and the announcement then returns for a null node', () => {
    const h = makeHarness()
    const existingNode = makeNode({ id: 'n9' })
    h.selectedNodeData.value = existingNode
    h.selectedEdgeData.value = makeEdge({ id: 'e9' })
    h.interaction.connectionAnnouncement.value = 'old announcement'

    h.interaction.onNodeClick({ node: null } as CanvasNodeClickEvent)

    expect(h.selectedEdgeData.value).toBeNull()
    expect(h.interaction.connectionAnnouncement.value).toBe('')
    expect(h.selectedNodeData.value).toEqual(existingNode)
    expect(h.connectNodes).not.toHaveBeenCalled()
    expect(h.clearKeyboardConnectSourceId).not.toHaveBeenCalled()
    expect(h.loadConnectorNodeFields).not.toHaveBeenCalled()
  })

  it('completes a pending keyboard connect when a different node is clicked', () => {
    const h = makeHarness()
    h.keyboardConnectSourceId.value = 'n1'

    h.interaction.onNodeClick({ node: { id: 'n2' } })

    expect(h.connectNodes).toHaveBeenCalledWith('n1', 'n2')
    expect(h.clearKeyboardConnectSourceId).toHaveBeenCalledTimes(1)
    expect(h.keyboardConnectSourceId.value).toBeNull()
  })

  it('does not complete a keyboard connect when the graph is read-only', () => {
    const h = makeHarness({ graphReadOnly: true })
    h.keyboardConnectSourceId.value = 'n1'

    h.interaction.onNodeClick({ node: { id: 'n2' } })

    expect(h.connectNodes).not.toHaveBeenCalled()
    expect(h.clearKeyboardConnectSourceId).not.toHaveBeenCalled()
    expect(h.keyboardConnectSourceId.value).toBe('n1')
  })

  it('does not complete a keyboard connect when the source node itself is clicked', () => {
    const h = makeHarness()
    h.keyboardConnectSourceId.value = 'n1'

    h.interaction.onNodeClick({ node: { id: 'n1' } })

    expect(h.connectNodes).not.toHaveBeenCalled()
    expect(h.clearKeyboardConnectSourceId).not.toHaveBeenCalled()
    expect(h.keyboardConnectSourceId.value).toBe('n1')
  })

  it('does not connect when no keyboard connect is pending', () => {
    const h = makeHarness()

    h.interaction.onNodeClick({ node: { id: 'n2' } })

    expect(h.connectNodes).not.toHaveBeenCalled()
    expect(h.clearKeyboardConnectSourceId).not.toHaveBeenCalled()
  })

  it('selects the backend node and loads connector fields with scope and parameter state', () => {
    const h = makeHarness()
    const connectors = ['c1', 'c2']
    const tools = ['t1']
    const context = ['ctx1']
    const backendNode = makeNode({
      id: 'n1',
      label: 'Backend One',
      capability_scope: {
        allowed_connectors: connectors,
        allowed_tools: tools,
        context_scope: context,
      },
      parameter_set_id: 'ps-9',
      parameter_overrides: { count: 2, label: 'alpha', nested: { skipped: true }, flag: false },
    })
    h.inspectNodes.value = [backendNode]

    h.interaction.onNodeClick({ node: { id: 'n1' } })

    expect(h.selectedNodeData.value).toEqual(backendNode)
    expect(h.loadConnectorNodeFields).toHaveBeenCalledWith(backendNode)
    expect(h.nodeCapabilityScope.allowed_connectors).toEqual(['c1', 'c2'])
    expect(h.nodeCapabilityScope.allowed_tools).toEqual(['t1'])
    expect(h.nodeCapabilityScope.context_scope).toEqual(['ctx1'])
    expect(h.nodeCapabilityScope.allowed_connectors).not.toBe(connectors)
    expect(h.nodeCapabilityScope.allowed_tools).not.toBe(tools)
    expect(h.nodeCapabilityScope.context_scope).not.toBe(context)
    expect(h.selectedNodeParamSetId.value).toBe('ps-9')
    expect(h.selectedNodeOverrides.value).toEqual({ count: 2, label: 'alpha', flag: false })
    expect(h.loadParamSets).toHaveBeenCalledTimes(1)
  })

  it('copies present scope arrays and empties missing ones', () => {
    const h = makeHarness()
    h.inspectNodes.value = [
      makeNode({
        id: 'n1',
        capability_scope: { allowed_connectors: ['c1'], allowed_tools: null, context_scope: undefined },
      }),
    ]

    h.interaction.onNodeClick({ node: { id: 'n1' } })

    expect(h.nodeCapabilityScope.allowed_connectors).toEqual(['c1'])
    expect(h.nodeCapabilityScope.allowed_tools).toEqual([])
    expect(h.nodeCapabilityScope.context_scope).toEqual([])
  })

  it('resets parameter state and scope when the node has neither', () => {
    const h = makeHarness()
    h.inspectNodes.value = [makeNode({ id: 'n1' })]

    h.interaction.onNodeClick({ node: { id: 'n1' } })

    expect(h.selectedNodeParamSetId.value).toBeUndefined()
    expect(h.selectedNodeOverrides.value).toEqual({})
    expect(h.nodeCapabilityScope.allowed_connectors).toEqual([])
    expect(h.nodeCapabilityScope.allowed_tools).toEqual([])
    expect(h.nodeCapabilityScope.context_scope).toEqual([])
    expect(h.loadParamSets).not.toHaveBeenCalled()
  })

  it('selects null and clears scope when the clicked node is not in the graph', () => {
    const h = makeHarness()
    h.inspectNodes.value = []
    h.selectedNodeData.value = makeNode({ id: 'previous' })

    h.interaction.onNodeClick({ node: { id: 'missing' } })

    expect(h.selectedNodeData.value).toBeNull()
    expect(h.loadConnectorNodeFields).toHaveBeenCalledWith(null)
    expect(h.nodeCapabilityScope.allowed_connectors).toEqual([])
    expect(h.nodeCapabilityScope.allowed_tools).toEqual([])
    expect(h.nodeCapabilityScope.context_scope).toEqual([])
    expect(h.selectedNodeParamSetId.value).toBeUndefined()
    expect(h.selectedNodeOverrides.value).toEqual({})
    expect(h.loadParamSets).not.toHaveBeenCalled()
  })
})

describe('usePipelineEditorCanvasInteraction — onEdgeClick', () => {
  it('clears node selection and returns when no edge is clicked', () => {
    const h = makeHarness()
    const existingEdge = makeEdge({ id: 'e-existing', edge_type: 'loop' })
    h.selectedNodeData.value = makeNode({ id: 'n1' })
    h.selectedEdgeData.value = existingEdge
    h.edgeForm.edge_type = 'conditional'
    h.interaction.connectionAnnouncement.value = 'old announcement'

    h.interaction.onEdgeClick({ edge: null } as CanvasEdgeClickEvent)

    expect(h.selectedNodeData.value).toBeNull()
    expect(h.selectedEdgeData.value).toEqual(existingEdge)
    expect(h.edgeForm.edge_type).toBe('conditional')
    expect(h.interaction.connectionAnnouncement.value).toBe('old announcement')
  })

  it('selects the backend edge populates the form and announces both labels', () => {
    const h = makeHarness()
    const edge = makeEdge({
      id: 'e1',
      source_node_id: 'n1',
      target_node_id: 'n2',
      edge_type: 'loop',
      condition_expression: 'x > 1',
      max_iterations: 4,
    })
    h.inspectEdges.value = [edge]
    h.inspectNodes.value = [
      makeNode({ id: 'n1', label: 'Node One' }),
      makeNode({ id: 'n2', label: 'Node Two' }),
    ]
    h.selectedNodeData.value = makeNode({ id: 'previous' })

    h.interaction.onEdgeClick({ edge: { id: 'e1' } })

    expect(h.selectedNodeData.value).toBeNull()
    expect(h.selectedEdgeData.value).toEqual(edge)
    expect(h.edgeForm.edge_type).toBe('loop')
    expect(h.edgeForm.condition_expression).toBe('x > 1')
    expect(h.edgeForm.max_iterations).toBe(4)
    expect(h.interaction.connectionAnnouncement.value).toBe(announcement('Node One', 'Node Two', 'loop'))
  })

  it('falls back to the node id and normal edge type in the announcement', () => {
    const h = makeHarness()
    const edge = makeEdge({
      id: 'e3',
      source_node_id: 'ghost',
      target_node_id: 'n2',
      edge_type: '',
    })
    h.inspectEdges.value = [edge]
    h.inspectNodes.value = [makeNode({ id: 'n2', label: '' })]

    h.interaction.onEdgeClick({ edge: { id: 'e3' } })

    expect(h.selectedEdgeData.value).toEqual(edge)
    expect(h.interaction.connectionAnnouncement.value).toBe(announcement('ghost', 'n2', 'normal'))
  })

  it('does nothing beyond clearing node selection when the edge is not in the graph', () => {
    const h = makeHarness()
    const existingEdge = makeEdge({ id: 'e-existing' })
    h.inspectEdges.value = []
    h.selectedNodeData.value = makeNode({ id: 'n1' })
    h.selectedEdgeData.value = existingEdge
    h.edgeForm.edge_type = 'conditional'
    h.interaction.connectionAnnouncement.value = 'old announcement'

    h.interaction.onEdgeClick({ edge: { id: 'missing' } })

    expect(h.selectedNodeData.value).toBeNull()
    expect(h.selectedEdgeData.value).toEqual(existingEdge)
    expect(h.edgeForm.edge_type).toBe('conditional')
    expect(h.interaction.connectionAnnouncement.value).toBe('old announcement')
  })
})

describe('usePipelineEditorCanvasInteraction — saveEdgeConfig', () => {
  it('returns early when the graph is read-only', async () => {
    const h = makeHarness({ graphReadOnly: true })
    const edge = h.rawEdges.value[0]
    h.selectedEdgeData.value = edge

    await h.interaction.saveEdgeConfig()

    expect(validateGraphSpy).not.toHaveBeenCalled()
    expect(putMock).not.toHaveBeenCalled()
    expect(h.loadGraph).not.toHaveBeenCalled()
    expect(h.interaction.edgeSaveError.value).toBeNull()
    expect(h.interaction.savingEdge.value).toBe(false)
    expect(h.selectedEdgeData.value).toEqual(edge)
  })

  it('returns early when no edge is selected', async () => {
    const h = makeHarness()
    h.selectedEdgeData.value = null

    await h.interaction.saveEdgeConfig()

    expect(validateGraphSpy).not.toHaveBeenCalled()
    expect(putMock).not.toHaveBeenCalled()
    expect(h.loadGraph).not.toHaveBeenCalled()
    expect(h.interaction.edgeSaveError.value).toBeNull()
  })

  it('blocks the save and sets the HITL description error when the description is too short', async () => {
    const h = makeHarness({ hitlDescriptionTooShort: true })
    h.selectedEdgeData.value = h.rawEdges.value[0]

    await h.interaction.saveEdgeConfig()

    expect(h.interaction.edgeSaveError.value).toBe('views.PipelineEditorView.hitl_description_required')
    expect(validateGraphSpy).not.toHaveBeenCalled()
    expect(putMock).not.toHaveBeenCalled()
    expect(h.interaction.savingEdge.value).toBe(false)
  })

  it('saves a loop edge with HITL overrides then reselects and repopulates the reloaded edge', async () => {
    const h = makeHarness()
    const selectedEdge = h.rawEdges.value[0]
    const untouchedEdge = h.rawEdges.value[1]
    h.selectedEdgeData.value = selectedEdge
    h.interaction.edgeSaveError.value = 'previous failure'
    h.edgeForm.edge_type = 'loop'
    h.edgeForm.condition_expression = 'x > 1'
    h.edgeForm.max_iterations = 5
    h.edgeForm.routing_label = 'ignored-for-loop'
    h.edgeForm.hitl_enabled = true
    h.edgeForm.label = ''
    h.edgeForm.description = 'Gate with a sufficiently long description'
    h.edgeForm.claim_expiry_minutes = 30
    h.edgeForm.human_only = true
    h.edgeForm.condition_type = 'none'

    let resolvePut: (value: unknown) => void = () => {}
    putMock.mockImplementationOnce(() => new Promise((resolve) => {
      resolvePut = resolve
    }))
    const refreshedEdge = makeEdge({
      id: 'e1',
      source_node_id: 'n1',
      target_node_id: 'n2',
      edge_type: 'loop',
      condition_expression: 'saved',
      max_iterations: 9,
      routing_label: 'saved-routing',
      hitl_review_config: null,
    })
    h.loadGraph.mockImplementationOnce(async () => {
      await Promise.resolve()
      h.rawEdges.value = [refreshedEdge]
      return true
    })

    const saving = h.interaction.saveEdgeConfig()
    expect(h.interaction.savingEdge.value).toBe(true)
    expect(h.interaction.edgeSaveError.value).toBeNull()
    resolvePut({ data: {}, error: undefined })
    await saving

    expect(validateGraphSpy).toHaveBeenCalledTimes(1)
    const validated = lastValidatedGraph()
    expect(validated.nodes).toEqual(
      h.rawNodes.value.map((node) => ({
        idempotent: true,
        join_partial_policy: 'collect_and_proceed',
        ...buildNodePayload(node),
      })),
    )
    expect(validated.edges).toHaveLength(2)
    expect(validated.edges[0]).toMatchObject({
      id: 'e1',
      source_node_id: 'n1',
      target_node_id: 'n2',
      edge_type: 'loop',
      condition_expression: 'x > 1',
      max_iterations: 5,
      hitl_review_config: {
        label: 'views.PipelineEditorView.review_gate',
        description: 'Gate with a sufficiently long description',
        reject_target: null,
        claim_expiry_minutes: 30,
        human_only: true,
        required_team_id: null,
      },
    })
    expect(validated.edges[0].routing_label).toBeUndefined()
    expect(validated.edges[1]).toEqual(buildEdgePayload(untouchedEdge))

    expect(putMock).toHaveBeenCalledTimes(1)
    expect(putMock.mock.calls[0][0]).toBe('/api/v1/pipelines/{pipeline_id}/graph')
    const init = putInit()
    expect(init.params.path.pipeline_id).toBe(PIPELINE_ID)
    expect(init.body.edges[0]).toMatchObject({
      id: 'e1',
      edge_type: 'loop',
      condition_expression: 'x > 1',
      max_iterations: 5,
    })
    expect(init.body.edges[1]).toEqual(buildEdgePayload(untouchedEdge))
    expect(init.body.nodes).toHaveLength(2)
    expect(init.body.nodes[0]).toMatchObject({ id: 'n1', node_type: 'agent', label: 'Node One' })

    expect(h.loadGraph).toHaveBeenCalledTimes(1)
    expect(h.selectedEdgeData.value).toEqual(refreshedEdge)
    expect(h.edgeForm.edge_type).toBe('loop')
    expect(h.edgeForm.condition_expression).toBe('saved')
    expect(h.edgeForm.max_iterations).toBe(9)
    expect(h.edgeForm.routing_label).toBe('saved-routing')
    expect(h.edgeForm.hitl_enabled).toBe(false)
    expect(h.interaction.savingEdge.value).toBe(false)
    expect(h.interaction.edgeSaveError.value).toBeNull()
  })

  it('omits optional overrides for an edge that is neither loop nor llm', async () => {
    const h = makeHarness()
    h.selectedEdgeData.value = h.rawEdges.value[0]
    h.edgeForm.edge_type = 'conditional'
    h.edgeForm.condition_expression = ''
    h.edgeForm.max_iterations = 4
    h.edgeForm.routing_label = 'kept-only-for-llm'
    h.edgeForm.hitl_enabled = false

    await h.interaction.saveEdgeConfig()

    const validated = lastValidatedGraph()
    expect(validated.edges[0]).toMatchObject({
      id: 'e1',
      edge_type: 'conditional',
      condition_expression: null,
      hitl_review_config: null,
    })
    expect(validated.edges[0].max_iterations).toBeUndefined()
    expect(validated.edges[0].routing_label).toBeUndefined()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(h.interaction.savingEdge.value).toBe(false)
    expect(h.interaction.edgeSaveError.value).toBeNull()
  })

  it('uses zero for a loop edge with an unset max_iterations', async () => {
    const h = makeHarness()
    h.selectedEdgeData.value = h.rawEdges.value[0]
    h.edgeForm.edge_type = 'loop'
    h.edgeForm.condition_expression = ''
    h.edgeForm.max_iterations = 0
    h.edgeForm.hitl_enabled = false

    await h.interaction.saveEdgeConfig()

    const validated = lastValidatedGraph()
    expect(validated.edges[0]).toMatchObject({
      id: 'e1',
      edge_type: 'loop',
      condition_expression: null,
      max_iterations: 0,
    })
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(h.interaction.edgeSaveError.value).toBeNull()
  })

  it('passes the llm routing_label override into validation even though llm is not canonical', async () => {
    const h = makeHarness()
    h.selectedEdgeData.value = h.rawEdges.value[0]
    h.edgeForm.edge_type = 'llm'
    h.edgeForm.hitl_enabled = false

    h.edgeForm.routing_label = 'beta'
    await h.interaction.saveEdgeConfig()
    expect(lastValidatedGraph().edges[0]).toMatchObject({ edge_type: 'llm', routing_label: 'beta' })
    expect(h.interaction.edgeSaveError.value).toContain('invalid edge_type')

    h.edgeForm.routing_label = ''
    await h.interaction.saveEdgeConfig()
    expect(lastValidatedGraph().edges[0].routing_label).toBeUndefined()
    expect(putMock).not.toHaveBeenCalled()
    expect(h.interaction.savingEdge.value).toBe(false)
  })

  it('leaves the selection and form alone when the reloaded graph has no matching edge', async () => {
    const h = makeHarness()
    const selectedEdge = h.rawEdges.value[0]
    h.selectedEdgeData.value = selectedEdge
    h.edgeForm.edge_type = 'conditional'
    h.edgeForm.condition_expression = 'edited'
    h.edgeForm.hitl_enabled = false
    h.loadGraph.mockImplementationOnce(async () => {
      h.rawEdges.value = [h.rawEdges.value[1]]
      return true
    })

    await h.interaction.saveEdgeConfig()

    expect(h.loadGraph).toHaveBeenCalledTimes(1)
    expect(h.selectedEdgeData.value).toEqual(selectedEdge)
    expect(h.edgeForm.edge_type).toBe('conditional')
    expect(h.edgeForm.condition_expression).toBe('edited')
    expect(h.interaction.edgeSaveError.value).toBeNull()
    expect(h.interaction.savingEdge.value).toBe(false)
  })

  it('sets edgeSaveError when the PUT fails and clears savingEdge', async () => {
    const h = makeHarness()
    const selectedEdge = h.rawEdges.value[0]
    h.selectedEdgeData.value = selectedEdge
    h.edgeForm.edge_type = 'normal'
    h.edgeForm.condition_expression = ''
    h.edgeForm.hitl_enabled = false
    putMock.mockRejectedValueOnce(new Error('save exploded'))

    await h.interaction.saveEdgeConfig()

    expect(h.interaction.edgeSaveError.value).toBe('save exploded')
    expect(h.interaction.savingEdge.value).toBe(false)
    expect(h.loadGraph).not.toHaveBeenCalled()
    expect(h.selectedEdgeData.value).toEqual(selectedEdge)
  })
})

describe('usePipelineEditorCanvasInteraction — onPaneClick', () => {
  it('clears selection announcement scope inputs and connector fields', () => {
    const h = makeHarness()
    h.keyboardConnectSourceId.value = 'n1'
    h.selectedNodeData.value = makeNode({ id: 'n1' })
    h.selectedEdgeData.value = makeEdge()
    h.interaction.connectionAnnouncement.value = 'announcement'
    h.selectedNodeParamSetId.value = 'ps-1'
    h.selectedNodeOverrides.value = { a: 1 }

    h.interaction.onPaneClick()

    expect(h.closeCanvasPalette).toHaveBeenCalledTimes(1)
    expect(h.clearKeyboardConnectSourceId).toHaveBeenCalledTimes(1)
    expect(h.keyboardConnectSourceId.value).toBeNull()
    expect(h.selectedNodeData.value).toBeNull()
    expect(h.selectedEdgeData.value).toBeNull()
    expect(h.interaction.connectionAnnouncement.value).toBe('')
    expect(h.showSaveAsDropdown.value).toBe(false)
    expect(h.selectedNodeParamSetId.value).toBeUndefined()
    expect(h.selectedNodeOverrides.value).toEqual({})
    expect(h.nodeCapabilityScope.allowed_connectors).toEqual([])
    expect(h.nodeCapabilityScope.allowed_tools).toEqual([])
    expect(h.nodeCapabilityScope.context_scope).toEqual([])
    expect(h.capabilityToolInput.value).toBe('')
    expect(h.capabilityContextInput.value).toBe('')
    expect(h.loadConnectorNodeFields).toHaveBeenCalledWith(null)
  })
})

describe('usePipelineEditorCanvasInteraction — onConnect', () => {
  it('delegates the dragged connection to connectNodes', () => {
    const h = makeHarness()

    h.interaction.onConnect({ source: 'n1', target: 'n2' } as Connection)

    expect(h.connectNodes).toHaveBeenCalledWith('n1', 'n2')
  })
})

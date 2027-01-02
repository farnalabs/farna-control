import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { usePipelineEditorNodeActions } from '../composables/usePipelineEditorNodeActions'
import { spotlight } from '../composables/useSpotlight'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { AgentRecord, ConnectorRecord, EditorNode } from '../views/pipelineEditorTypes'

const { postMock, uuidMock } = vi.hoisted(() => ({ postMock: vi.fn(), uuidMock: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { POST: postMock },
}))

vi.mock('../lib/randomId', () => ({
  randomUuid: uuidMock,
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

const PIPELINE_ID = 'test-pipeline-id'
const NEW_NODE_ID = '11111111-2222-4333-8444-555555555555'
const NEW_NODE_LABEL = 'views.PipelineEditorView.new_node_label'
const NODE_ADDED_ANNOUNCEMENT = 'views.PipelineEditorView.canvas_node_added'

type NodePaletteType = 'agent' | 'router' | 'hitl' | 'connector'

function makeAgent(overrides: Partial<AgentRecord> = {}): AgentRecord {
  return {
    id: 'agent-1',
    name: 'Agent One',
    connector_type_refs: [{ connector_type: 'slack' }],
    model_backend_id: 'mb-1',
    input_schema_id: 's-in',
    output_schema_id: 's-out',
    parameter_schema_id: 'ps-1',
    ...overrides,
  } as AgentRecord
}

function makeConnector(overrides: Partial<ConnectorRecord> = {}): ConnectorRecord {
  return { id: 'conn-1', name: 'Slack Dev', connector_type_id: 'slack', ...overrides } as ConnectorRecord
}

function makeNode(overrides: Partial<EditorNode> = {}): EditorNode {
  return { id: 'node-manual', node_type: 'manual', label: 'Manual Step', description: '', ...overrides }
}

function makeFlowNode(id: string): CanvasNodeProjection {
  return {
    id,
    type: 'agent',
    position: { x: 0, y: 0 },
    data: {
      label: 'Existing',
      description: '',
      node_type: 'agent',
      hitl_config: null,
      policy_gate: null,
      parameter_set_id: null,
      parameter_overrides: null,
      hasCapabilityScope: false,
      connector_binding: null,
      router_config: null,
    },
  }
}

interface SetupOptions {
  graphReadOnly?: boolean
  newNodeType?: NodePaletteType
  isViewing?: boolean
  canCreatePipeline?: boolean
  selectedNode?: EditorNode | null
  rawNodes?: EditorNode[]
  flowNodes?: CanvasNodeProjection[]
  agents?: AgentRecord[]
  connectors?: ConnectorRecord[]
  pickerAgentId?: string
  pickerConnectorId?: string
  revertSnapshotId?: string
  saveAsName?: string
  saveAsDescription?: string
  saveAsSelectedNodeIds?: string[]
}

function setup(options: SetupOptions = {}) {
  const router = useRouter()
  const pushSpy = vi.mocked(router.push)
  const newNodeType = ref<NodePaletteType>(options.newNodeType ?? 'agent')
  const graphReadOnlyFlag = ref(options.graphReadOnly ?? false)
  const graphReadOnly = computed(() => graphReadOnlyFlag.value)
  const flowNodes = ref<CanvasNodeProjection[]>(options.flowNodes ?? [])
  const rawNodes = ref<EditorNode[]>(options.rawNodes ?? [])
  const canvasAnnouncement = ref('')
  const convertError = ref<string | null>(null)
  const pickerAgentId = ref(options.pickerAgentId ?? '__all__')
  const pickerConnectorId = ref(options.pickerConnectorId ?? '__all__')
  const showAgentPicker = ref(false)
  const revertError = ref<string | null>(null)
  const revertSnapshotId = ref(options.revertSnapshotId ?? '__all__')
  const showRevertDialog = ref(false)
  const showSaveAsDropdown = ref(false)
  const saveAsName = ref(options.saveAsName ?? '')
  const saveAsDescription = ref(options.saveAsDescription ?? '')
  const saveAsSelectedNodeIds = ref<string[]>(options.saveAsSelectedNodeIds ?? [])
  const saveAsError = ref<string | null>(null)
  const showSaveAsComposite = ref(false)
  const saving = ref(false)
  const isViewingFlag = ref(options.isViewing ?? false)
  const isViewing = computed(() => isViewingFlag.value)
  const canCreatePipelineFlag = ref(options.canCreatePipeline ?? true)
  const canCreatePipeline = computed(() => canCreatePipelineFlag.value)
  const selectedNodeData = ref<EditorNode | null>(options.selectedNode ?? null)
  const agents = ref<AgentRecord[]>(options.agents ?? [])
  const connectors = ref<ConnectorRecord[]>(options.connectors ?? [])
  const loadGraph = vi.fn(async () => true)
  const revertLoading = ref(false)

  const canConvert = computed(() => pickerAgentId.value !== '__all__' && pickerConnectorId.value !== '__all__')
  const selectedAgent = computed(() => agents.value.find((a) => a.id === pickerAgentId.value) || null)

  const actions = usePipelineEditorNodeActions({
    pipelineId: PIPELINE_ID,
    router,
    newNodeType,
    graphReadOnly,
    flowNodes,
    rawNodes,
    canvasAnnouncement,
    convertError,
    pickerAgentId,
    pickerConnectorId,
    showAgentPicker,
    revertError,
    revertSnapshotId,
    showRevertDialog,
    showSaveAsDropdown,
    saveAsName,
    saveAsDescription,
    saveAsSelectedNodeIds,
    saveAsError,
    showSaveAsComposite,
    saving,
    isViewing,
    canCreatePipeline,
    canConvert,
    selectedNodeData,
    selectedAgent,
    connectors,
    loadGraph,
    revertLoading,
  })

  return {
    actions,
    pushSpy,
    newNodeType,
    graphReadOnlyFlag,
    flowNodes,
    rawNodes,
    canvasAnnouncement,
    convertError,
    pickerAgentId,
    pickerConnectorId,
    showAgentPicker,
    revertError,
    revertSnapshotId,
    showRevertDialog,
    showSaveAsDropdown,
    saveAsName,
    saveAsDescription,
    saveAsSelectedNodeIds,
    saveAsError,
    showSaveAsComposite,
    saving,
    isViewingFlag,
    canCreatePipelineFlag,
    selectedNodeData,
    loadGraph,
    revertLoading,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  uuidMock.mockReturnValue(NEW_NODE_ID)
})

afterEach(() => {
  spotlight.dismiss()
  vi.restoreAllMocks()
})

describe('usePipelineEditorNodeActions — startEmptyStateWalkthrough', () => {
  it('starts the three-step spotlight walkthrough with the translated messages', () => {
    const ctx = setup()

    ctx.actions.startEmptyStateWalkthrough()

    expect(spotlight.active.value).toBe(true)
    expect(spotlight.target.value).toBe('pipeline-editor-empty-add-node')
    expect(spotlight.message.value).toBe('views.PipelineEditorView.empty_state_walkthrough_add_node')
    expect(spotlight.hasNext.value).toBe(true)
    spotlight.next()
    expect(spotlight.target.value).toBe('pipeline-editor-canvas')
    expect(spotlight.message.value).toBe('views.PipelineEditorView.empty_state_walkthrough_canvas')
    spotlight.next()
    expect(spotlight.target.value).toBe('pipeline-editor-arrange-graph')
    expect(spotlight.message.value).toBe('views.PipelineEditorView.empty_state_walkthrough_arrange')
  })
})

describe('usePipelineEditorNodeActions — openTemplateLibrary', () => {
  it('routes to the library filtered to pipeline templates', () => {
    const ctx = setup()

    ctx.actions.openTemplateLibrary()

    expect(ctx.pushSpy).toHaveBeenCalledWith({ name: 'library', query: { type: 'pipeline_template' } })
  })
})

describe('usePipelineEditorNodeActions — addNode', () => {
  it('does nothing while the graph is read-only', () => {
    const ctx = setup()
    ctx.graphReadOnlyFlag.value = true

    ctx.actions.addNode('agent')

    expect(ctx.flowNodes.value).toStrictEqual([])
    expect(ctx.rawNodes.value).toStrictEqual([])
    expect(ctx.canvasAnnouncement.value).toBe('')
    expect(uuidMock).not.toHaveBeenCalled()
  })

  it('appends a canvas projection and a raw node of the palette type', () => {
    const ctx = setup({
      flowNodes: [makeFlowNode('node-existing')],
      rawNodes: [makeNode({ id: 'node-existing', node_type: 'agent', label: 'Existing' })],
    })

    ctx.actions.addNode()

    expect(uuidMock).toHaveBeenCalledTimes(1)
    expect(ctx.flowNodes.value).toStrictEqual([
      makeFlowNode('node-existing'),
      {
        id: NEW_NODE_ID,
        type: 'agent',
        position: { x: 250, y: 100 },
        data: {
          label: NEW_NODE_LABEL,
          description: '',
          node_type: 'agent',
          hitl_config: null,
          policy_gate: null,
          parameter_set_id: null,
          parameter_overrides: null,
          hasCapabilityScope: false,
          connector_binding: null,
          router_config: null,
        },
      },
    ])
    expect(ctx.rawNodes.value).toStrictEqual([
      { id: 'node-existing', node_type: 'agent', label: 'Existing', description: '' },
      {
        id: NEW_NODE_ID,
        node_type: 'agent',
        label: NEW_NODE_LABEL,
        description: '',
        position: { x: 250, y: 100 },
      },
    ])
    expect(ctx.canvasAnnouncement.value).toBe(NODE_ADDED_ANNOUNCEMENT)
  })

  it('uses the palette selection when no explicit type is passed', () => {
    const ctx = setup()
    ctx.newNodeType.value = 'hitl'

    ctx.actions.addNode()

    expect(ctx.rawNodes.value[0].node_type).toBe('hitl')
    expect(ctx.flowNodes.value[0].type).toBe('hitl')
    expect(ctx.rawNodes.value[0].connector_binding).toBeUndefined()
  })

  it('adds the connector binding skeleton for a connector node', () => {
    const ctx = setup()

    ctx.actions.addNode('connector')

    expect(ctx.rawNodes.value).toStrictEqual([
      {
        id: NEW_NODE_ID,
        node_type: 'connector',
        label: NEW_NODE_LABEL,
        description: '',
        position: { x: 250, y: 100 },
        connector_binding: { type: '', instance_id: '', operation: 'query' },
      },
    ])
    expect(ctx.flowNodes.value[0].data.connector_binding).toBeNull()
  })
})

describe('usePipelineEditorNodeActions — picker and dialog openers', () => {
  it('openAgentPicker clears the conversion error and picker selections and opens the dialog', () => {
    const ctx = setup({ pickerAgentId: 'agent-1', pickerConnectorId: 'conn-1' })
    ctx.convertError.value = 'old conversion error'

    ctx.actions.openAgentPicker()

    expect(ctx.convertError.value).toBeNull()
    expect(ctx.pickerAgentId.value).toBe('__all__')
    expect(ctx.pickerConnectorId.value).toBe('__all__')
    expect(ctx.showAgentPicker.value).toBe(true)
  })

  it('openRevertDialog clears the revert error and snapshot and opens the dialog', () => {
    const ctx = setup({ revertSnapshotId: 'snap-1' })
    ctx.revertError.value = 'old revert error'

    ctx.actions.openRevertDialog()

    expect(ctx.revertError.value).toBeNull()
    expect(ctx.revertSnapshotId.value).toBe('__all__')
    expect(ctx.showRevertDialog.value).toBe(true)
  })

  it('onAgentChange resets pickerConnectorId to __all__', () => {
    const ctx = setup({ pickerConnectorId: 'conn-1' })

    ctx.actions.onAgentChange()

    expect(ctx.pickerConnectorId.value).toBe('__all__')
  })
})

describe('usePipelineEditorNodeActions — openSaveAsComposite', () => {
  it('clears the dropdown, name, description and error, preselects every node and opens the dialog', () => {
    const ctx = setup({
      rawNodes: [makeNode({ id: 'node-1' }), makeNode({ id: 'node-2' })],
      saveAsName: 'Stale name',
      saveAsDescription: 'Stale description',
      saveAsSelectedNodeIds: ['stale-id'],
    })
    ctx.showSaveAsDropdown.value = true
    ctx.saveAsError.value = 'old save error'

    ctx.actions.openSaveAsComposite()

    expect(ctx.showSaveAsDropdown.value).toBe(false)
    expect(ctx.saveAsName.value).toBe('')
    expect(ctx.saveAsDescription.value).toBe('')
    expect(ctx.saveAsSelectedNodeIds.value).toStrictEqual(['node-1', 'node-2'])
    expect(ctx.saveAsError.value).toBeNull()
    expect(ctx.showSaveAsComposite.value).toBe(true)
  })
})

describe('usePipelineEditorNodeActions — handleSaveAsComposite', () => {
  it('returns early while a historic version is shown', async () => {
    const ctx = setup({
      saveAsName: 'My Composite',
      saveAsSelectedNodeIds: ['node-1'],
    })
    ctx.isViewingFlag.value = true

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).not.toHaveBeenCalled()
    expect(ctx.pushSpy).not.toHaveBeenCalled()
    expect(ctx.saving.value).toBe(false)
  })

  it('returns early without the create permission', async () => {
    const ctx = setup({
      saveAsName: 'My Composite',
      saveAsSelectedNodeIds: ['node-1'],
    })
    ctx.canCreatePipelineFlag.value = false

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).not.toHaveBeenCalled()
    expect(ctx.saving.value).toBe(false)
  })

  it('returns early when the name is empty', async () => {
    const ctx = setup({ saveAsSelectedNodeIds: ['node-1'] })

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('returns early when no nodes are selected', async () => {
    const ctx = setup({ saveAsName: 'My Composite' })

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('POSTs the selected nodes, closes the dialog and routes to the library', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const ctx = setup({
      saveAsName: 'My Composite',
      saveAsDescription: 'Reusable steps',
      saveAsSelectedNodeIds: ['node-1'],
    })
    ctx.showSaveAsComposite.value = true
    ctx.saveAsError.value = 'old save error'

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/save-as-composite',
      expect.objectContaining({
        params: { path: { pipeline_id: PIPELINE_ID } },
        body: { name: 'My Composite', description: 'Reusable steps', selected_node_ids: ['node-1'] },
      }),
    )
    expect(ctx.showSaveAsComposite.value).toBe(false)
    expect(ctx.saveAsError.value).toBeNull()
    expect(ctx.pushSpy).toHaveBeenCalledWith({ name: 'library' })
    expect(ctx.saving.value).toBe(false)
  })

  it('sends a null description when the description is blank', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const ctx = setup({ saveAsName: 'My Composite', saveAsSelectedNodeIds: ['node-1'] })

    await ctx.actions.handleSaveAsComposite()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/save-as-composite',
      expect.objectContaining({
        body: { name: 'My Composite', description: null, selected_node_ids: ['node-1'] },
      }),
    )
  })

  it('toggles saving while the POST is in flight', async () => {
    let resolvePost!: (value: { data: unknown; error: undefined }) => void
    postMock.mockReturnValue(new Promise((resolve) => { resolvePost = resolve }))
    const ctx = setup({ saveAsName: 'My Composite', saveAsSelectedNodeIds: ['node-1'] })

    const pending = ctx.actions.handleSaveAsComposite()
    expect(ctx.saving.value).toBe(true)
    resolvePost({ data: {}, error: undefined })
    await pending
    expect(ctx.saving.value).toBe(false)
  })

  it('sets saveAsError from a thrown failure and keeps the dialog open', async () => {
    postMock.mockRejectedValue(new Error('composite_denied'))
    const ctx = setup({ saveAsName: 'My Composite', saveAsSelectedNodeIds: ['node-1'] })
    ctx.showSaveAsComposite.value = true

    await ctx.actions.handleSaveAsComposite()

    expect(ctx.saveAsError.value).toBe('composite_denied')
    expect(ctx.showSaveAsComposite.value).toBe(true)
    expect(ctx.pushSpy).not.toHaveBeenCalled()
    expect(ctx.saving.value).toBe(false)
  })

  it('surfaces a resolved error envelope and does not route', async () => {
    postMock.mockResolvedValue({
      data: undefined,
      error: { detail: 'composite_conflict', status: 409 },
    })
    const ctx = setup({ saveAsName: 'My Composite', saveAsSelectedNodeIds: ['node-1'] })
    ctx.showSaveAsComposite.value = true

    await ctx.actions.handleSaveAsComposite()

    expect(ctx.saveAsError.value).toBe('composite_conflict')
    expect(ctx.showSaveAsComposite.value).toBe(true)
    expect(ctx.pushSpy).not.toHaveBeenCalled()
  })
})

describe('usePipelineEditorNodeActions — convertToAgent', () => {
  function convertibleSetup(overrides: SetupOptions = {}) {
    return setup({
      agents: [makeAgent()],
      connectors: [makeConnector()],
      pickerAgentId: 'agent-1',
      pickerConnectorId: 'conn-1',
      selectedNode: makeNode({ id: 'node-manual', node_type: 'manual' }),
      ...overrides,
    })
  }

  it('does nothing while the graph is read-only', async () => {
    const ctx = convertibleSetup({ graphReadOnly: true })

    await ctx.actions.convertToAgent()

    expect(postMock).not.toHaveBeenCalled()
    expect(ctx.loadGraph).not.toHaveBeenCalled()
  })

  it('does nothing when the picker is incomplete', async () => {
    const ctx = convertibleSetup({ pickerConnectorId: '__all__' })

    await ctx.actions.convertToAgent()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('does nothing without a selected node', async () => {
    const ctx = convertibleSetup({ selectedNode: null })

    await ctx.actions.convertToAgent()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('POSTs the conversion payload, closes the picker, reloads and reselects the node', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const converted = makeNode({ id: 'node-manual', node_type: 'agent', agent_id: 'agent-1' })
    const ctx = convertibleSetup()
    ctx.showAgentPicker.value = true
    ctx.convertError.value = 'old conversion error'
    ctx.loadGraph.mockImplementation(async () => {
      ctx.rawNodes.value = [converted]
      return true
    })

    await ctx.actions.convertToAgent()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent',
      expect.objectContaining({
        params: { path: { pipeline_id: PIPELINE_ID, node_id: 'node-manual' } },
        body: {
          agent_id: 'agent-1',
          connector_binding: {
            type: 'slack',
            instance_id: 'conn-1',
            operation: 'query',
            dispatch_action: 'trigger_run',
          },
          model_backend_id: 'mb-1',
        },
      }),
    )
    expect(ctx.showAgentPicker.value).toBe(false)
    expect(ctx.convertError.value).toBeNull()
    expect(ctx.loadGraph).toHaveBeenCalledTimes(1)
    expect(ctx.selectedNodeData.value).toStrictEqual(converted)
  })

  it('falls back to an empty binding type and model backend when neither resolves', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const ctx = convertibleSetup({ agents: [], connectors: [] })

    await ctx.actions.convertToAgent()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent',
      expect.objectContaining({
        body: {
          agent_id: 'agent-1',
          connector_binding: {
            type: '',
            instance_id: 'conn-1',
            operation: 'query',
            dispatch_action: 'trigger_run',
          },
          model_backend_id: '',
        },
      }),
    )
  })

  it('clears the selection when the refreshed graph no longer contains the node', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const ctx = convertibleSetup()
    ctx.loadGraph.mockImplementation(async () => {
      ctx.rawNodes.value = []
      return true
    })

    await ctx.actions.convertToAgent()

    expect(ctx.selectedNodeData.value).toBeNull()
  })

  it('sets convertError on failure and keeps the picker open', async () => {
    postMock.mockRejectedValue(new Error('agent_missing'))
    const ctx = convertibleSetup()
    ctx.showAgentPicker.value = true

    await ctx.actions.convertToAgent()

    expect(ctx.convertError.value).toBe('agent_missing')
    expect(ctx.showAgentPicker.value).toBe(true)
    expect(ctx.loadGraph).not.toHaveBeenCalled()
  })
})

describe('usePipelineEditorNodeActions — revertToManual', () => {
  function revertSetup(overrides: SetupOptions = {}) {
    return setup({
      selectedNode: makeNode({ id: 'node-agent', node_type: 'agent', agent_id: 'agent-1' }),
      revertSnapshotId: 'snap-1',
      ...overrides,
    })
  }

  it('does nothing while the graph is read-only', async () => {
    const ctx = revertSetup({ graphReadOnly: true })

    await ctx.actions.revertToManual()

    expect(postMock).not.toHaveBeenCalled()
    expect(ctx.revertLoading.value).toBe(false)
  })

  it('does nothing when no snapshot is chosen', async () => {
    const ctx = revertSetup({ revertSnapshotId: '__all__' })

    await ctx.actions.revertToManual()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('does nothing without a selected node', async () => {
    const ctx = revertSetup({ selectedNode: null })

    await ctx.actions.revertToManual()

    expect(postMock).not.toHaveBeenCalled()
  })

  it('POSTs the revert with the snapshot query, closes the dialog, reloads and reselects', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const reverted = makeNode({ id: 'node-agent', node_type: 'manual' })
    const ctx = revertSetup()
    ctx.showRevertDialog.value = true
    ctx.revertError.value = 'old revert error'
    ctx.loadGraph.mockImplementation(async () => {
      ctx.rawNodes.value = [reverted]
      return true
    })

    await ctx.actions.revertToManual()

    expect(postMock).toHaveBeenCalledWith(
      '/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/revert-to-manual',
      expect.objectContaining({
        params: { path: { pipeline_id: PIPELINE_ID, node_id: 'node-agent' }, query: { snapshot_id: 'snap-1' } },
      }),
    )
    expect(ctx.showRevertDialog.value).toBe(false)
    expect(ctx.revertError.value).toBeNull()
    expect(ctx.loadGraph).toHaveBeenCalledTimes(1)
    expect(ctx.selectedNodeData.value).toStrictEqual(reverted)
    expect(ctx.revertLoading.value).toBe(false)
  })

  it('toggles revertLoading while the POST is in flight', async () => {
    let resolvePost!: (value: { data: unknown; error: undefined }) => void
    postMock.mockReturnValue(new Promise((resolve) => { resolvePost = resolve }))
    const ctx = revertSetup()

    const pending = ctx.actions.revertToManual()
    expect(ctx.revertLoading.value).toBe(true)
    resolvePost({ data: {}, error: undefined })
    await pending
    expect(ctx.revertLoading.value).toBe(false)
  })

  it('clears the selection when the refreshed graph no longer contains the node', async () => {
    postMock.mockResolvedValue({ data: {}, error: undefined })
    const ctx = revertSetup()
    ctx.loadGraph.mockImplementation(async () => {
      ctx.rawNodes.value = []
      return true
    })

    await ctx.actions.revertToManual()

    expect(ctx.selectedNodeData.value).toBeNull()
  })

  it('sets revertError on failure, keeps the dialog open and resets revertLoading', async () => {
    postMock.mockResolvedValue({
      data: undefined,
      error: { detail: 'revert_denied', status: 409 },
    })
    const ctx = revertSetup()
    ctx.showRevertDialog.value = true

    await ctx.actions.revertToManual()

    expect(ctx.revertError.value).toBe('revert_denied')
    expect(ctx.showRevertDialog.value).toBe(true)
    expect(ctx.loadGraph).not.toHaveBeenCalled()
    expect(ctx.revertLoading.value).toBe(false)
  })

  it('sets revertError from a thrown failure and resets revertLoading', async () => {
    postMock.mockRejectedValue(new Error('revert_network_failure'))
    const ctx = revertSetup()
    ctx.showRevertDialog.value = true

    await ctx.actions.revertToManual()

    expect(ctx.revertError.value).toBe('revert_network_failure')
    expect(ctx.showRevertDialog.value).toBe(true)
    expect(ctx.loadGraph).not.toHaveBeenCalled()
    expect(ctx.revertLoading.value).toBe(false)
  })
})

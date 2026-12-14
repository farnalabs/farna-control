import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

// FAR-3175: the editor's graph payloads are typed from the generated OpenAPI
// contract, and a payload that omits an optional field must still project onto
// the canvas with the same fallbacks it always used. These cases pin the
// payload EDGES - a node with no type/position/label, a connector binding that
// has not chosen a dispatch action yet, a recorded snapshot entry missing its
// identifiers, and the parameter-set list arriving as an envelope - so the
// typing cannot quietly turn a fallback into a crash.

const apiGetMock = vi.hoisted(() => vi.fn())
const apiPostMock = vi.hoisted(() => vi.fn())
const apiPatchMock = vi.hoisted(() => vi.fn())
const apiPutMock = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', async () =>
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    GET: apiGetMock,
    POST: apiPostMock,
    PATCH: apiPatchMock,
    PUT: apiPutMock.mockResolvedValue({ data: {}, error: undefined }),
  }),
)

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

import { mountPipelineEditor, pipelineEditorRouter, setPipelineEditorRoute } from './helpers/pipelineEditorViewHarness'

const SNAPSHOT_ID = 'snap-1'

const SNAPSHOT_ROW = {
  id: SNAPSHOT_ID,
  pipeline_id: 'test-pipeline-id',
  snapshot_version: 3,
  tag: null,
  notes: null,
  created_at: '2026-08-02T12:00:00Z',
  created_by: 'acct-0123456789abcdef',
  version_kind: 'edit',
  created_kind: 'edit',
  draft: false,
  channel: 'none',
}

/** Serve a live graph, a snapshot list and (optionally) a frozen graph. */
function seedApi(options: {
  graph?: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> }
  frozenGraph?: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> }
  parameterSets?: unknown
} = {}) {
  apiGetMock.mockImplementation((url: string) => {
    if (url.includes('/snapshots/{snapshot_id}')) {
      return Promise.resolve({
        data: { ...SNAPSHOT_ROW, graph_json: structuredClone(options.frozenGraph ?? { nodes: [], edges: [] }) },
        error: undefined,
        response: { status: 200 },
      })
    }
    if (url.endsWith('/snapshots')) {
      return Promise.resolve({ data: { items: [SNAPSHOT_ROW], total: 1 }, error: undefined })
    }
    if (url.includes('/pipelines/{pipeline_id}/graph')) {
      return Promise.resolve({ data: structuredClone(options.graph ?? { nodes: [], edges: [] }), error: undefined })
    }
    if (url.includes('/parameter-schemas/{schema_id}/sets')) {
      return Promise.resolve({ data: structuredClone(options.parameterSets ?? []), error: undefined })
    }
    if (url.includes('/pipelines/{pipeline_id}')) {
      return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
    }
    return Promise.resolve({ data: { items: [] }, error: undefined })
  })
  apiPostMock.mockResolvedValue({ data: {}, error: undefined })
  apiPatchMock.mockResolvedValue({ data: {}, error: undefined })
}

async function mountEditor(query: Record<string, string> = {}) {
  pipelineEditorRouter.push('/pipelines/test-pipeline-id/editor')
  await pipelineEditorRouter.isReady()
  setPipelineEditorRoute({ query })
  const wrapper = mountPipelineEditor()
  await flushPromises()
  return wrapper
}

/** One projected canvas node, as far as these assertions read it. */
interface ProjectedNode {
  type: string
  position: { x: number; y: number }
  data: { label: string; description: string; node_type: string; connector_binding: unknown }
}

/** One layout input, as far as these assertions read it. */
interface LayoutInput {
  id: string
  node_type?: string
  label?: string
  position?: { x: number; y: number }
}

/** The editor's script-setup bindings this spec drives directly.
 *
 * `<script setup>` bindings exist on the mounted instance at runtime but are
 * not part of the component's declared type, so the wrapper's own type is
 * intersected with the bindings under test instead of casting the instance to
 * `any`.
 */
interface PipelineEditorBindings {
  convertBackendNode(node: Record<string, unknown>): ProjectedNode
  layoutNodeInputs(nodes: Array<Record<string, unknown>>): LayoutInput[]
  unboundAgentNodeLabels(): string[]
  syncNodeToFlow(): void
  loadParamSets(): Promise<void>
  convertToAgent(): Promise<void>
  paramDefByKey(key: string): { label?: string | null } | undefined
  viewRawNodes: Array<Record<string, unknown>>
  viewRawEdges: Array<Record<string, unknown>>
  agents: Array<Record<string, unknown>>
  paramSchemas: Array<Record<string, unknown>>
  paramSets: Array<{ id: string }>
  selectedNodeData: Record<string, unknown> | null
  pickerAgentId: string
  pickerConnectorId: string
  rawNodes: Array<Record<string, unknown>>
  connectors: Array<Record<string, unknown>>
  flowNodes: Array<{
    id?: string
    type?: string
    position?: { x: number; y: number }
    data: Record<string, unknown>
  }>
  eligibleConnectors: Array<Record<string, unknown>>
  modelBackendName: string
}

function editorVm(wrapper: ReturnType<typeof mountPipelineEditor>): typeof wrapper.vm & PipelineEditorBindings {
  return wrapper.vm as typeof wrapper.vm & PipelineEditorBindings
}

describe('PipelineEditorView — typed graph payload edges', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setPipelineEditorRoute({ query: {} })
  })

  it('projects a node with no type, position or label onto the canvas defaults', async () => {
    seedApi({ graph: { nodes: [{ id: 'bare-node' }], edges: [] } })
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    const projection = vm.convertBackendNode({ id: 'bare-node' })
    expect(projection.type).toBe('agent')
    expect(projection.position).toEqual({ x: 0, y: 0 })
    expect(projection.data.node_type).toBe('agent')
    expect(projection.data.label).toBe('Node #bare-nod')
    expect(projection.data.description).toBe('')

    // The layout input keeps an absent label/position absent rather than
    // inventing values for them.
    const layoutInput = vm.layoutNodeInputs([{ id: 'bare-node' }])
    expect(layoutInput[0].label).toBeUndefined()
    expect(layoutInput[0].position).toBeUndefined()
    expect(layoutInput[0].node_type).toBeUndefined()

    wrapper.unmount()
  })

  it('carries a connector binding into the projection and defaults an unchosen dispatch action', async () => {
    seedApi()
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    // A draft binding: the inspector can create one before a dispatch action is
    // chosen, and the schema default is what the server would store.
    const draft = { type: 'github', instance_id: 'conn-1', operation: 'query' as const }
    const draftProjection = vm.convertBackendNode({ id: 'connector-draft', node_type: 'connector', connector_binding: draft })
    expect(draftProjection.data.connector_binding).toEqual({
      type: 'github',
      instance_id: 'conn-1',
      operation: 'query',
      dispatch_action: 'trigger_run',
      resource: null,
      filters: undefined,
      data: undefined,
    })
    // Projection is a read: the draft itself keeps no dispatch action.
    expect('dispatch_action' in draft).toBe(false)

    // A complete binding round-trips everything it carries.
    const completeProjection = vm.convertBackendNode({
      id: 'connector-complete',
      node_type: 'connector',
      connector_binding: {
        type: 'github',
        instance_id: 'conn-1',
        operation: 'write',
        dispatch_action: 'list_runs',
        resource: 'pr_files',
        filters: { owner_repo: 'x/y' },
        data: { ok: true },
      },
    })
    expect(completeProjection.data.connector_binding).toEqual({
      type: 'github',
      instance_id: 'conn-1',
      operation: 'write',
      dispatch_action: 'list_runs',
      resource: 'pr_files',
      filters: { owner_repo: 'x/y' },
      data: { ok: true },
    })

    // A node with no binding projects a null one.
    expect(vm.convertBackendNode({ id: 'plain', node_type: 'agent' }).data.connector_binding).toBeNull()

    wrapper.unmount()
  })

  it('hands a recorded snapshot entry over as recorded, identity omitted included', async () => {
    seedApi({
      frozenGraph: {
        nodes: [{ label: 'Recorded node without an id' }],
        edges: [
          { max_iterations: 2 },
          {
            id: 'edge-complete',
            source_node_id: 'node-a',
            target_node_id: 'node-b',
            edge_type: 'loop',
            source_port: 'loop',
            target_port: 'in',
          },
        ],
      },
    })
    const wrapper = await mountEditor({ snapshot: SNAPSHOT_ID })
    await flushPromises()
    const vm = editorVm(wrapper)

    // The recorder writes the graph contract `GET /graph` returns, so an entry
    // reaches the frozen inspector refs exactly as recorded: no field is
    // invented for one that omitted it.
    expect(vm.viewRawNodes).toHaveLength(1)
    expect(vm.viewRawNodes[0]).toEqual({ label: 'Recorded node without an id' })

    expect(vm.viewRawEdges).toHaveLength(2)
    expect(vm.viewRawEdges[0]).toEqual({ max_iterations: 2 })
    expect(vm.viewRawEdges[1]).toMatchObject({
      id: 'edge-complete',
      source_node_id: 'node-a',
      target_node_id: 'node-b',
      edge_type: 'loop',
      source_port: 'loop',
      target_port: 'in',
    })

    wrapper.unmount()
  })

  it('loads parameter sets from an items envelope as well as a bare list', async () => {
    seedApi({ parameterSets: [{ id: 'set-1', parameter_schema_id: 'ps-1', name: 'Set One' }] })
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    vm.agents = [{ id: 'agent-1', name: 'Agent One', parameter_schema_id: 'ps-1' }]
    vm.paramSchemas = [{ id: 'ps-1', name: 'Param Schema', parameters: [{ name: 'temperature', label: 'Temperature' }] }]
    vm.selectedNodeData = { id: 'node-1', node_type: 'agent', agent_id: 'agent-1' }

    // Bare list (the contract's shape).
    await vm.loadParamSets()
    expect(vm.paramSets.map((set) => set.id)).toEqual(['set-1'])

    // `{ items }` envelope (tolerated historically, and still honoured).
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/parameter-schemas/{schema_id}/sets')) {
        return Promise.resolve({ data: { items: [{ id: 'set-2', parameter_schema_id: 'ps-1', name: 'Set Two' }] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    await vm.loadParamSets()
    expect(vm.paramSets.map((set) => set.id)).toEqual(['set-2'])

    // An envelope that carries no `items` key leaves the list empty rather than
    // undefined.
    apiGetMock.mockImplementation((url: string) => {
      if (url.includes('/parameter-schemas/{schema_id}/sets')) {
        return Promise.resolve({ data: {}, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    await vm.loadParamSets()
    expect(vm.paramSets).toEqual([])

    // A definition resolves off the schema, and an unknown key resolves to
    // nothing without a schema at all.
    expect(vm.paramDefByKey('temperature')?.label).toBe('Temperature')
    vm.selectedNodeData = null
    expect(vm.paramDefByKey('temperature')).toBeUndefined()

    wrapper.unmount()
  })

  it('keeps the agent picker empty while no agent is chosen', async () => {
    seedApi()
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    vm.agents = [{ id: 'agent-1', name: 'Agent One', model_backend_id: 'mb-1', connector_type_refs: [] }]
    vm.pickerAgentId = '__all__'
    expect(vm.eligibleConnectors).toEqual([])
    expect(vm.modelBackendName).toBe('')

    wrapper.unmount()
  })

  it('names an unbound agent node by its id when it has no label', async () => {
    seedApi()
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    vm.rawNodes = [
      { id: 'unlabelled-agent', node_type: 'agent' },
      { id: 'labelled-agent', node_type: 'agent', label: 'Needs an agent' },
      { id: 'sandbox', node_type: 'sandbox_agent' },
      { id: 'bound-agent', node_type: 'agent', agent_id: 'agent-1' },
    ]
    expect(vm.unboundAgentNodeLabels()).toEqual(['unlabelled-agent', 'Needs an agent'])

    wrapper.unmount()
  })

  it('mirrors a cleared node label onto its canvas node', async () => {
    seedApi()
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    vm.rawNodes = [{ id: 'node-1', node_type: 'manual', label: null, description: 'kept', position: { x: 0, y: 0 } }]
    vm.flowNodes = [
      {
        id: 'node-1',
        type: 'manual',
        position: { x: 0, y: 0 },
        data: {
          label: 'Old label',
          description: '',
          node_type: 'manual',
          hitl_config: null,
          policy_gate: null,
          parameter_set_id: null,
          parameter_overrides: null,
          hasCapabilityScope: false,
          connector_binding: null,
          router_config: null,
        },
      },
    ]
    vm.selectedNodeData = vm.rawNodes[0]

    vm.syncNodeToFlow()
    await nextTick()

    expect(vm.flowNodes[0].data.label).toBe('')
    expect(vm.flowNodes[0].data.description).toBe('kept')

    wrapper.unmount()
  })

  it('sends an empty model backend id when the picked agent has none', async () => {
    seedApi()
    const wrapper = await mountEditor()
    const vm = editorVm(wrapper)

    vm.agents = [{ id: 'agent-1', name: 'Agent One', model_backend_id: null, connector_type_refs: [] }]
    vm.connectors = [{ id: 'conn-1', name: 'GitHub', connector_type_id: 'github' }]
    vm.rawNodes = [{ id: 'node-manual', node_type: 'manual', label: 'Manual', position: { x: 0, y: 0 } }]
    vm.selectedNodeData = vm.rawNodes[0]
    vm.pickerAgentId = 'agent-1'
    vm.pickerConnectorId = 'conn-1'

    await vm.convertToAgent()
    await flushPromises()

    const post = apiPostMock.mock.calls[0]
    expect(post[0]).toBe('/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent')
    // The conversion contract requires a model backend id; an agent without one
    // cannot convert, and the request states that rather than omitting the key.
    expect(post[1].body.model_backend_id).toBe('')

    wrapper.unmount()
  })
})

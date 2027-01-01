import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { MarkerType } from '@vue-flow/core'

// useDataFetch is mocked here so tests can deterministically flip the loading
// branch (the loading ref is exported as __loadingRef); the mount-time loader
// chain with the REAL fetcher is covered in PipelineEditorViewLoad.spec.ts
// (FAR-629 fixed the pageErrorRef TDZ there).
const useDataLoading = vi.hoisted(() => ({ value: false }))

// FAR-1287: mutable fixture behind the snapshot-lock GET/POST mocks so each
// case (not-held / held / load-error / release-ok / typed-403) seeds its own
// server response without re-declaring the whole mock factory.
const snapshotLockState = vi.hoisted(() => ({
  status: { held: false, holders: [] } as unknown,
  loadError: undefined as unknown,
  releaseResult: { released: 0, pids: [] as number[] } as unknown,
  releaseError: undefined as unknown,
  // Transport arm of the release refusal: openapi-fetch reports HTTP status on
  // `response`, which is independent of whether the body is a problem detail.
  releaseTransportStatus: undefined as number | undefined,
  reset() {
    this.status = { held: false, holders: [] }
    this.loadError = undefined
    this.releaseResult = { released: 0, pids: [] }
    this.releaseError = undefined
    this.releaseTransportStatus = undefined
  },
}))

// Hoisted: the `vi.mock` factory below is hoisted over plain consts, and the
// snapshot-lock describe re-installs these in its own beforeEach because
// earlier tests in this file replace `api.GET`/`api.POST` with one-off
// implementations — its results must never depend on test order.
const routeGet = vi.hoisted(() => (url: string): Promise<{ data?: unknown; error?: unknown; response?: { ok?: boolean; status?: number } }> => {
  // The snapshot-lock URL also contains `/pipelines/{pipeline_id}`, so this
  // branch must come first or it would be answered as pipeline detail.
  if (url.includes('/snapshot-lock')) {
    if (snapshotLockState.loadError) {
      return Promise.resolve({ data: undefined, error: snapshotLockState.loadError })
    }
    return Promise.resolve({ data: snapshotLockState.status, error: undefined })
  }
  if (url.includes('/pipelines/{pipeline_id}/graph')) {
    return Promise.resolve({
      data: {
        nodes: [
          {
            id: 'node-1',
            node_type: 'agent',
            agent_id: 'agent-1',
            label: 'Agent Node',
            description: '',
            position: { x: 0, y: 0 },
            capability_scope: { allowed_connectors: ['conn-1'], allowed_tools: ['tool-a'], context_scope: ['ctx'] },
          },
        ],
        edges: [],
      },
      error: undefined,
    })
  }
  if (url.includes('/api/v1/plan')) {
    return Promise.resolve({
      data: {
        license: { tier: 'team', expires_at: null, org_id: 'org-1' },
        dev_mode: false,
        flags: [],
        entitlements: [],
      },
      error: undefined,
      response: { ok: true, status: 200 },
    })
  }
  if (url.includes('/api/v1/agents')) {
    return Promise.resolve({
      data: { items: [{ id: 'agent-1', name: 'Agent One', connector_type_refs: [{ connector_type: 'slack' }] }] },
      error: undefined,
    })
  }
  if (url.includes('/api/v1/connectors')) {
    return Promise.resolve({ data: { items: [{ id: 'conn-1', name: 'Slack Dev', connector_type_id: 'slack' }] }, error: undefined })
  }
  if (url.includes('/api/v1/model-backends')) {
    return Promise.resolve({ data: { items: [] }, error: undefined, response: { ok: true, status: 200 } })
  }
  if (url.includes('/pipelines/{pipeline_id}')) {
    return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
  }
  if (url.includes('/parameter-schemas') && url.includes('/sets')) {
    return Promise.resolve({ data: [], error: undefined })
  }
  return Promise.resolve({ data: { items: [] }, error: undefined })
})

// FAR-1287: routes the release endpoint through the shared fixture. A
// successful release also flips the status fixture to "not held", mirroring
// what the follow-up GET in SnapshotLockCard observes.
const routePost = vi.hoisted(() => (
  url: string,
): Promise<{ data?: unknown; error?: unknown; response?: { status: number } }> => {
  if (String(url).includes('/api/v1/runs')) {
    return Promise.resolve({
      data: { run_id: 'run-default-0001', status: 'queued', pipeline_id: 'test-pipeline-id' },
      error: undefined,
    })
  }
  if (String(url).includes('/snapshot-lock/release')) {
    if (snapshotLockState.releaseError) {
      const status = snapshotLockState.releaseTransportStatus
      return Promise.resolve({
        data: undefined,
        error: snapshotLockState.releaseError,
        // Only present when a test seeds the transport arm; the problem-detail
        // arm must keep `response` absent so it is the body doing the work.
        ...(status === undefined ? {} : { response: { status } }),
      })
    }
    const result = snapshotLockState.releaseResult
    snapshotLockState.status = { held: false, holders: [] }
    return Promise.resolve({ data: result, error: undefined })
  }
  return Promise.resolve({ data: {}, error: undefined })
})

vi.mock('../composables/useDataFetch', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useDataFetchMock({ loading: useDataLoading.value }),
)

vi.mock('../composables/useApi', async () =>
  (await import('./helpers/pipelineEditorViewApi')).useApiMock(),
)

vi.mock('../lib/api/client', async () =>
  // The api client substitutes path params internally, so the mock sees the
  // templated route (e.g. `/api/v1/pipelines/{pipeline_id}/graph`).
  (await import('./helpers/pipelineEditorViewApi')).apiClientMock({
    GET: vi.fn(routeGet),
    POST: vi.fn(routePost),
  }),
)

import { api, getAccessToken } from '../lib/api/client'

import { useApiFns } from './helpers/pipelineEditorViewApi'
import { mountPipelineEditor, pipelineEditorRouter as router } from './helpers/pipelineEditorViewHarness'
import { spotlight } from '../composables/useSpotlight'
import { usePlanStore } from '../stores/planStore'
import { defaultEdgeForm } from '../views/pipelineEditorConstants'
import type { FolderItem } from '../lib/api/folders'
import type { CanvasFlowEdge, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { ProvenanceMap } from '../utils/graph-layout'
import type { RetryPolicy } from '../composables/pipelineRetryPolicy'
import {
  isPlainRecord,
  type CanvasEdgeClickEvent,
  type CanvasNodeClickEvent,
  type ModelBackendRecord,
  type SchemaRecord,
  type SnapshotRecord,
} from '../views/pipelineEditorTypes'
import type { ParameterValueMap } from '../views/parameterValues'
import {
  makeEditorVmGuard,
  requireEditorVm,
  type AgentFixture,
  type ConnectorFixture,
  type FlowEdgeFixture,
  type FlowNodeFixture,
  type ParameterSchemaFixture,
  type ParameterSetFixture,
  type PipelineFixture,
  type RawEdgeFixture,
  type RawNodeFixture,
} from './helpers/pipelineEditorFixtures'

// FAR-1588: archive/unarchive moved off the legacy untyped `useApi().post`
// helper onto the typed client, so the spy lives on api.POST.
const postMock = api.POST as unknown as ReturnType<typeof vi.fn>

// ---------------------------------------------------------------------------
// The view's setup bindings, declared for the specs.
//
// `PipelineEditorView` is a `<script setup>` component that calls
// `defineExpose`, so the generated instance type carries only the exposed
// helpers while `wrapper.vm` really is the whole setup proxy. These specs drive
// that proxy directly, so the bindings they touch are declared here and
// `editorVm` checks the instance carries them before handing it back.
// ---------------------------------------------------------------------------

/** localStorage layout-ownership vocabulary (view-local, hence repeated). */
type LayoutOwnership = 'user' | 'generated'
interface PositionSnapshot {
  x: number
  y: number
}
interface PositionedItem {
  id: string
  position?: { x: number; y: number } | null
}
interface ArrangeUndoSnapshot {
  raw: Record<string, PositionSnapshot>
  flow: Record<string, PositionSnapshot>
  userOwned: boolean
  ownership: LayoutOwnership | undefined
  generatedLayout: Record<string, PositionSnapshot>
  provenance: ProvenanceMap
}

type ModelBackendFixture = Partial<ModelBackendRecord>
type SchemaFixture = Partial<SchemaRecord>
type SnapshotFixture = Partial<SnapshotRecord>

interface PipelineEditorVm {
  // graph state
  rawNodes: RawNodeFixture[]
  rawEdges: RawEdgeFixture[]
  flowNodes: FlowNodeFixture[]
  flowEdges: FlowEdgeFixture[]
  selectedNodeData: RawNodeFixture | null
  selectedEdgeData: RawEdgeFixture | null
  selectedNodeOverrides: ParameterValueMap
  selectedNodeParamSetId: string | undefined
  nodeProvenance: ProvenanceMap
  nodeCapabilityScope: {
    allowed_connectors: string[]
    allowed_tools: string[]
    context_scope: string[]
  }
  graphBaseline: string | null
  isGraphDirty: boolean
  singlePrPerRun: boolean
  edgeForm: typeof defaultEdgeForm
  // layout ownership
  layoutUserOwned: boolean
  draftLayoutOwnership: LayoutOwnership | undefined
  arrangeUndo: ArrangeUndoSnapshot | null
  lastGeneratedLayout: Record<string, PositionSnapshot>
  layoutOwnershipPipelines: Map<string, LayoutOwnership>
  userOwnedLayoutPipelines: Map<string, boolean>
  connectionAnnouncement: string
  // catalogs
  agents: AgentFixture[]
  agentCatalogLoaded: boolean
  connectors: ConnectorFixture[]
  modelBackends: ModelBackendFixture[]
  modelBackendsLoaded: boolean
  schemas: SchemaFixture[]
  snapshots: SnapshotFixture[]
  folders: FolderItem[]
  paramSchemas: ParameterSchemaFixture[]
  paramSets: ParameterSetFixture[]
  // pipeline + editor state
  pipeline: PipelineFixture | null | undefined
  pageError: string | null
  runPrompt: string
  runError: string | null
  runErrorNeedsModelBackend: boolean
  saveGraphError: string | null
  edgeSaveError: string | null
  savingEdge: boolean
  maxAutonomyInput: string | null
  showAgentPicker: boolean
  showRenameDialog: boolean
  showRevertDialog: boolean
  showRunDialog: boolean
  showSaveAsComposite: boolean
  showSaveAsDropdown: boolean
  showVersionTimeline: boolean
  // pickers / dialogs
  pickerAgentId: string
  pickerConnectorId: string
  revertSnapshotId: string
  saveAsName: string
  saveAsSelectedNodeIds: string[]
  canConvert: boolean
  // retry policy panel
  retryPolicyMode: 'all' | 'specific'
  retryPolicyEvents: string[]
  retryPolicyMaxRetries: number
  retryPolicyDelaySeconds: number
  retryPolicyMultiplier: number
  retryPolicyError: string | null
  retryPolicyScheduleWarning: string | null
  retryPolicyNoRetriesWarning: string | null
  retryPolicySaveBlocked: boolean
  // lifecycle maps are deliberately NOT exposed any more (regression guard)
  linkedLifecycleMaps?: unknown
  // loaders
  loadCatalog: () => Promise<void>
  loadFolders: () => Promise<void>
  loadGraph: (preserveDraftOwnership?: boolean) => Promise<boolean>
  loadPipeline: () => Promise<void>
  // graph editing
  addNode: (nodeType?: 'agent' | 'router' | 'hitl' | 'connector') => void
  onNodeClick: (event: CanvasNodeClickEvent) => void
  onEdgeClick: (event: CanvasEdgeClickEvent) => void
  onNodeDragStop: () => void
  onPaneClick: () => void
  onAgentChange: () => void
  onParamSetChange: (value?: unknown) => void
  bindAgentToSelectedNode: (agentId: unknown) => void
  convertBackendNode: (node: RawNodeFixture) => CanvasNodeProjection
  convertBackendEdge: (edge: RawEdgeFixture, index: number) => CanvasFlowEdge
  syncNodeToFlow: () => void
  syncNodePositionsFromFlow: () => void
  nodeCommandFields: (node: Partial<RawNodeFixture>) => {
    agent_commands?: string[] | null
    commands_concatenation_string?: string | null
  }
  // saving
  saveGraph: () => Promise<void>
  saveEdgeConfig: () => Promise<void>
  saveRetryPolicy: () => Promise<void>
  syncRetryPolicyFromPipeline: () => void
  saveAsNewParamSet: () => Promise<void>
  handleSaveAsComposite: () => Promise<void>
  handleUnarchive: () => Promise<void>
  openRunDialog: () => void
  triggerRun: () => Promise<void>
  convertToAgent: () => Promise<void>
  revertToManual: () => Promise<void>
  updateMaxAutonomyLevel: (selected: unknown) => Promise<void>
  updateEnvironmentProfile: (selected: unknown) => Promise<void>
  updateOwnerTeam: (selected: unknown) => Promise<void>
  // layout ownership helpers
  readLayoutOwnership: () => Record<string, LayoutOwnership>
  getLayoutOwnership: () => LayoutOwnership | undefined
  setDraftLayoutOwnership: (ownership: LayoutOwnership | undefined) => void
  commitLayoutOwnership: (ownershipOverride?: LayoutOwnership) => void
  arrangeGraph: () => void
  undoArrangeGraph: () => void
  applyGeneratedLayoutIfUnplaced: () => void
  hasPlacedPositions: (nodes: PositionedItem[]) => boolean
  snapshotPositions: <T extends PositionedItem>(nodes: T[]) => Record<string, PositionSnapshot>
  restorePositions: <T extends PositionedItem>(
    nodes: T[],
    snapshot: Record<string, PositionSnapshot>,
  ) => T[]
  unboundAgentNodeLabels: () => string[]
}

const isPipelineEditorVm = makeEditorVmGuard<PipelineEditorVm>({
  keys: ['flowNodes', 'rawNodes', 'pipeline'],
  functions: ['saveGraph'],
})

function editorVm(wrapper: { vm: unknown }): PipelineEditorVm {
  return requireEditorVm(wrapper, isPipelineEditorVm)
}

/** The JSON body of a recorded request; throws when the call carried none. */
function bodyOf(init: unknown): Record<string, unknown> {
  const body = isPlainRecord(init) ? init.body : undefined
  if (!isPlainRecord(body)) throw new Error('recorded request carried no JSON body')
  return body
}

/** True when the recorded request body carries `field` (no body: false). */
function bodyHas(init: unknown, field: string): boolean {
  const body = isPlainRecord(init) ? init.body : undefined
  return isPlainRecord(body) && field in body
}

/** The recorded request body's `field` (no body: undefined). */
function bodyField(init: unknown, field: string): unknown {
  const body = isPlainRecord(init) ? init.body : undefined
  return isPlainRecord(body) ? body[field] : undefined
}

/** The recorded request's query params; throws when the call carried none. */
function queryOf(init: unknown): Record<string, unknown> {
  const params = isPlainRecord(init) ? init.params : undefined
  const query = isPlainRecord(params) ? params.query : undefined
  if (!isPlainRecord(query)) throw new Error('recorded request carried no query params')
  return query
}

/** A saved graph payload: the PUT/PATCH body the editor writes. */
interface GraphRequestBody {
  nodes: RawNodeFixture[]
  edges: RawEdgeFixture[]
}

function isGraphRequestBody(value: unknown): value is GraphRequestBody {
  return isPlainRecord(value) && Array.isArray(value.nodes) && Array.isArray(value.edges)
}

/** The saved graph payload of a recorded request; throws when absent. */
function graphBody(init: unknown): GraphRequestBody {
  const body = isPlainRecord(init) ? init.body : undefined
  if (!isGraphRequestBody(body)) throw new Error('recorded request carried no graph body')
  return body
}

/** A PATCH body carrying a pipeline retry-policy block. */
interface RetryPolicyPatchBody {
  retry_policy: RetryPolicy
}

function isRetryPolicyPatchBody(value: unknown): value is RetryPolicyPatchBody {
  return isPlainRecord(value) && 'retry_policy' in value
}

/** Mirrors raw graph nodes into the canvas fixtures the layout specs seed. */
function asFlowFixture(nodes: RawNodeFixture[]): FlowNodeFixture[] {
  return nodes.map((node) => ({
    id: node.id,
    position: node.position ?? undefined,
    data: { label: node.label ?? '' },
  }))
}

// `attachTo` is only needed by the focus-trap specs: jsdom cannot move
// `document.activeElement` to an element that is not in the document, so the
// Tab-cycle assertions mount into `document.body` while every other spec keeps
// the default detached mount.
function mountEditor(attachTo?: HTMLElement) {
  return mountPipelineEditor({ attachTo })
}

// The autonomy-ceiling control is the design-system AppSelect (PrimeVue
// Select), not a native <select>: read its declared model value and choose a
// value by emitting `update:modelValue` on the inner Select.
function ceilingSelect(wrapper: ReturnType<typeof mountEditor>) {
  const found = wrapper
    .findAllComponents({ name: 'Select' })
    .find((component) => component.props('inputId') === 'pipeline-max-autonomy')
  expect(found, 'expected the autonomy-ceiling AppSelect').toBeDefined()
  return found!
}

async function chooseCeiling(wrapper: ReturnType<typeof mountEditor>, value: string): Promise<void> {
  ceilingSelect(wrapper).vm.$emit('update:modelValue', value)
  await nextTick()
}

async function mountEditorLoaded() {
  const wrapper = mountEditor()
  await flushPromises()
  await nextTick()
  return wrapper
}

// The global test setup mocks vue-router with a static route (params {}). The
// view captures `route.params.id` at setup, so seed it before every mount so
// pipeline-scoped calls carry the real id.
beforeEach(async () => {
  localStorage.removeItem('modulo.pipeline.layoutOwnership')
  const { useRoute } = await import('vue-router')
  const route = (useRoute as unknown as () => { params: Record<string, string> })()
  route.params = { id: 'test-pipeline-id' }
})

describe('PipelineEditorView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  it('renders without crashing', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await nextTick()
    expect(wrapper.exists()).toBe(true)
  })

  it('closes the run dialog on Escape for keyboard accessibility', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    await nextTick()

    // Seed a node so the Run button is enabled (it is disabled when the
    // canvas has no nodes).
    const vm = wrapper.vm as unknown as { flowNodes: unknown[] }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent' } }]
    await nextTick()

    const runBtn = wrapper.find('[data-testid="pipeline-editor-run"]')
    expect(runBtn.attributes('disabled')).toBeUndefined()

    await runBtn.trigger('click')
    await nextTick()

    const backdrop = wrapper.find('[data-testid="pipeline-editor-run-dialog-backdrop"]')
    expect(backdrop.exists()).toBe(true)

    // Escape on the backdrop closes the dialog (the new keyboard handler).
    // Dispatch a native, bubbling event so the element-level @keydown.escape
    // binding (and the document-level onRunDialogKeydown listener) fire.
    backdrop.element.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-dialog-backdrop"]').exists()).toBe(false)
  })

  it('renders the capability scope panel for an agent node and persists edits', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    // useDataFetch is mocked out; seed the loader state directly so the panel
    // can be driven deterministically without relying on async graph loading.
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        agent_id: 'agent-1',
        label: 'Agent Node',
        description: '',
        position: { x: 0, y: 0 },
        capability_scope: { allowed_connectors: ['conn-1'], allowed_tools: ['tool-a'], context_scope: ['ctx'] },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', connector_type_refs: [{ connector_type: 'slack' }] }]
    vm.connectors = [{ id: 'conn-1', name: 'Slack Dev', connector_type_id: 'slack' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()
    expect(editorVm(wrapper).selectedNodeData).toBeTruthy()

    const panel = wrapper.find('[data-testid="pipeline-editor-capability-scope"]')
    expect(panel.exists()).toBe(true)

    // connector checkbox is present and pre-selected from the saved scope
    const connCheckbox = wrapper.find('[data-testid="pipeline-editor-scope-connector-conn-1"]')
    expect(connCheckbox.exists()).toBe(true)
    expect((connCheckbox.element as HTMLInputElement).checked).toBe(true)

    // displayed connector label
    expect(panel.text()).toContain('Slack Dev (slack)')

    // add a free-form tool
    await wrapper.find('[data-testid="pipeline-editor-scope-tool-input"]').setValue('tool-b')
    await wrapper.find('[data-testid="pipeline-editor-scope-tool-add"]').trigger('click')
    await nextTick()
    expect(vm.selectedNodeData?.capability_scope?.allowed_tools).toContain('tool-b')

    // reset to unrestricted clears scope
    await wrapper.find('[data-testid="pipeline-editor-scope-reset"]').trigger('click')
    await nextTick()
    expect(vm.selectedNodeData?.capability_scope).toBeNull()
  })

  it('offers an agent picker for an unbound agent node and binds via the rendered Select (FAR-2872)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    // A node created from a library workflow whose sibling-agent slug did not
    // resolve arrives with no agent bound.
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } }]
    vm.agents = [{ id: 'agent-9', name: 'Spec Implementer' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // The visible binding control replaces the silent "no agent" dead end.
    const bindContainer = wrapper.find('#pipeline-editor-bind-agent')
    expect(bindContainer.exists()).toBe(true)

    // Drive the RENDERED control exactly as a user does: locate the shipped
    // Select by its registered product-map test id, then emit its update event
    // rather than calling the handler directly, so the template wiring is
    // exercised too.
    const bindSelect = wrapper
      .findAllComponents({ name: 'Select' })
      .find(component => component.attributes('data-testid') === 'pipeline-editor-bind-agent-select')
    expect(bindSelect, 'expected the agent picker Select').toBeDefined()
    expect(bindSelect!.props('disabled')).toBe(false)
    bindSelect!.vm.$emit('update:modelValue', 'agent-9')
    await nextTick()

    expect(vm.rawNodes[0].agent_id).toBe('agent-9')
    // Once bound, the picker is replaced by the agent detail block.
    expect(wrapper.find('#pipeline-editor-bind-agent').exists()).toBe(false)

    // The binding flows into the graph SAVE payload, not only local state.
    await vm.saveGraph()
    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    expect(savedNode.agent_id).toBe('agent-9')
  })

  it('does not let a run-only role fake a local agent binding (FAR-2872)', async () => {
    // `runner` holds run.trigger but not pipeline.graph.update, so the editor's
    // graph-write switch is read-only: the picker is disabled and a bind is a
    // no-op that could never persist.
    const operatorToken = getAccessToken()
    vi.mocked(getAccessToken).mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'runner' }))}.s`)
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = mountEditor()
      await flushPromises()

      const vm = editorVm(wrapper)
      vm.rawNodes = [
        { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
      ]
      vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } }]
      vm.agents = [{ id: 'agent-9', name: 'Spec Implementer' }]
      vm.onNodeClick({ node: { id: 'node-1' } })
      await nextTick()

      const bindSelect = wrapper
        .findAllComponents({ name: 'Select' })
        .find(component => component.attributes('data-testid') === 'pipeline-editor-bind-agent-select')
      expect(bindSelect, 'expected the agent picker Select').toBeDefined()
      expect(bindSelect!.props('disabled')).toBe(true)

      vm.bindAgentToSelectedNode('agent-9')
      await nextTick()
      expect(vm.rawNodes[0].agent_id).toBeUndefined()
    } finally {
      // Hand the operator token back to `getAccessToken` for the tests that
      // follow in this file (clearAllMocks keeps the implementation).
      vi.mocked(getAccessToken).mockReturnValue(operatorToken)
    }
  })

  it('does not require an agent for a sandbox_agent node (FAR-2872)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    // A sandbox node is valid without an agent: it requires a template_id.
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // The agent picker is for `agent` nodes only.
    expect(wrapper.find('#pipeline-editor-bind-agent').exists()).toBe(false)
    // And the run refusal never names a valid sandbox node as missing an agent.
    expect(vm.unboundAgentNodeLabels()).toEqual([])
  })

  it('ignores a bind when no agent node is selected (FAR-2872)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    // No node selected: the optional chain short-circuits and the bind is a no-op.
    vm.selectedNodeData = null
    vm.bindAgentToSelectedNode('agent-9')
    await nextTick()
    expect(vm.selectedNodeData).toBeNull()

    // A non-agent node is selected: the bind is refused, not written.
    vm.selectedNodeData = { id: 'node-1', node_type: 'manual', label: 'Manual', description: '' }
    vm.bindAgentToSelectedNode('agent-9')
    await nextTick()
    expect(vm.selectedNodeData.agent_id).toBeUndefined()
  })

  it('translates the missing-agent save failure into plain language, never a raw schema string (FAR-2872)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } }]
    vm.pipeline = { id: 'test-pipeline-id', name: 'Simplest Workflow' }
    vm.runPrompt = 'implement the spec'
    // A normal org HAS a model backend; the prerequisite guidance is the
    // no-backend branch, covered by its own spec.
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Test Backend', provider: 'openai' }]
    // The graph write is refused exactly as the backend refuses an unbound
    // agent node.
    ;(api.PUT as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'body.nodes.0: Value error, Agent nodes require an agent' },
    })

    await vm.triggerRun()
    await nextTick()

    expect(vm.runError).toBeTruthy()
    // Names the offending node and explains the fix.
    expect(vm.runError).toContain('spec-implementer')
    // One node selects the singular branch: singular verb AND singular noun.
    expect(vm.runError).toContain('has no agent')
    expect(vm.runError).toContain('on the node, then run again')
    // Never the raw backend schema message.
    expect(vm.runError).not.toContain('body.nodes.0')
    expect(vm.runError).not.toContain('require an agent')
    // The model-backend link is not offered: one is configured.
    expect(vm.runErrorNeedsModelBackend).toBe(false)
    expect(wrapper.find('#pipeline-editor-run-model-backends-link').exists()).toBe(false)
  })

  it('pluralises the missing-agent refusal when several nodes are unbound (FAR-2872)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    // Two unbound `agent` nodes: the count argument must select the plural
    // branch, so both the verb ("have") and the noun ("nodes") change.
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'agent', label: 'spec-reviewer', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } },
      { id: 'node-2', type: 'agent', data: { label: 'spec-reviewer', description: '' } },
    ]
    vm.pipeline = { id: 'test-pipeline-id', name: 'Simplest Workflow' }
    vm.runPrompt = 'implement the spec'
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Test Backend', provider: 'openai' }]
    ;(api.PUT as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'body.nodes.0: Value error, Agent nodes require an agent' },
    })

    await vm.triggerRun()
    await nextTick()

    expect(vm.runError).toBeTruthy()
    // Both offending nodes are named.
    expect(vm.runError).toContain('spec-implementer')
    expect(vm.runError).toContain('spec-reviewer')
    // Multiple nodes select the plural branch: plural verb AND plural noun.
    expect(vm.runError).toContain('have no agent')
    expect(vm.runError).toContain('on the nodes, then run again')
    // The singular phrasing must NOT be used. Which assertion catches which
    // regression matters: vue-i18n 11 falls back to the SINGULAR branch when
    // `count` is omitted (no pipe is left in the output), so it is the plural
    // `toContain('have no agent')` above that fails if `count` regresses. The
    // pipe guard below only catches a raw, unformatted message (both branches
    // still joined); it cannot catch a missing `count`.
    expect(vm.runError).not.toContain('has no agent')
    expect(vm.runError).not.toContain(' | ')
    // Never the raw backend schema message.
    expect(vm.runError).not.toContain('body.nodes.0')
    expect(vm.runError).not.toContain('require an agent')
  })

  it('claims the model-backend prerequisite on an empty picker only when a backend was observed absent (FAR-2891)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } }]
    vm.agents = []
    const apiGet = api.GET as ReturnType<typeof vi.fn>
    const defaultGet = apiGet.getMockImplementation() as (url: string) => Promise<unknown>

    // 1. A FAILED model-backend read leaves the list empty but must not claim
    // the prerequisite. openapi-fetch resolves 4xx/5xx with `{ error }` (it does
    // NOT throw), so this drives the real loader with an error response rather
    // than flipping the flag by hand: an empty list from a failed request is
    // not an observation that the org has none.
    apiGet.mockImplementation((url: string) => {
      if (String(url).includes('/api/v1/model-backends')) {
        return Promise.resolve({ data: undefined, error: { detail: 'boom' }, response: { ok: false, status: 500 } })
      }
      return defaultGet(String(url))
    })
    await vm.loadCatalog()
    await nextTick()
    expect(vm.modelBackendsLoaded).toBe(false)
    expect(vm.modelBackends).toEqual([])
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()
    expect(wrapper.find('#pipeline-editor-bind-agent-no-model-backend').exists()).toBe(false)

    // 1b. A 401 teardown resolves with neither `error` nor `response`; that is
    // still not an observation, so the flag must stay false.
    apiGet.mockImplementation((url: string) => {
      if (String(url).includes('/api/v1/model-backends')) {
        return Promise.resolve({ data: undefined, error: undefined, response: undefined })
      }
      return defaultGet(String(url))
    })
    await vm.loadCatalog()
    await nextTick()
    expect(vm.modelBackendsLoaded).toBe(false)
    expect(vm.modelBackends).toEqual([])

    // 2. The model-backend read SUCCEEDS and returns nothing: a fresh org.
    apiGet.mockImplementation(defaultGet)
    await vm.loadCatalog()
    await nextTick()
    expect(vm.modelBackendsLoaded).toBe(true)
    expect(vm.modelBackends).toEqual([])
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    const notice = wrapper.find('#pipeline-editor-bind-agent-no-model-backend')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('No model backend is configured')
    // The notice points at the page that fixes it.
    const link = wrapper.find('#pipeline-editor-bind-agent-model-backends-link')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/admin/model-backends')
    // The link carries a data-testid registered in the product map.
    expect(link.attributes('data-testid')).toBe('pipeline-editor-bind-agent-model-backends-link')
    // The picker stays available: an org may have agents without a backend.
    expect(
      wrapper
        .findAllComponents({ name: 'Select' })
        .find(component => component.attributes('data-testid') === 'pipeline-editor-bind-agent-select'),
    ).toBeDefined()

    // 3. A backend present means a normal org: no prerequisite claim.
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Test Backend', provider: 'openai' }]
    await nextTick()
    expect(wrapper.find('#pipeline-editor-bind-agent-no-model-backend').exists()).toBe(false)
    wrapper.unmount()
  })

  // FAR-3797: the best-effort catalogue legs log a resolved `{ error }`
  // envelope and degrade to an empty picker (fail-open with a log) instead of
  // silently dropping the error.
  it('loadCatalog logs each failed catalogue leg on an error envelope and keeps loading (FAR-3797)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const apiGet = api.GET as ReturnType<typeof vi.fn>
    const defaultGet = apiGet.getMockImplementation() as (url: string) => Promise<unknown>
    const failedLeg = (label: string) => Promise.resolve({
      data: undefined,
      error: { detail: `${label} unavailable` },
      response: { ok: false, status: 500 },
    })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      apiGet.mockImplementation((url: string) => {
        const target = String(url)
        if (target.includes('/api/v1/parameter-schemas')) return failedLeg('parameter schemas')
        if (target.includes('/api/v1/schemas')) return failedLeg('schemas')
        if (target.includes('/api/v1/connectors')) return failedLeg('connectors')
        if (target.includes('/snapshots')) return failedLeg('snapshots')
        return defaultGet(target)
      })
      await vm.loadCatalog()
      await nextTick()
      expect(vm.connectors).toEqual([])
      expect(vm.schemas).toEqual([])
      expect(vm.snapshots).toEqual([])
      expect(vm.paramSchemas).toEqual([])
      // The healthy leg still loads: one failed catalogue never blanks the rest.
      expect(vm.agents.length).toBeGreaterThan(0)
      const messages = warn.mock.calls.map((call) => String(call[0]))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load connector options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load schema options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load snapshot options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load parameter schema options'))
    } finally {
      warn.mockRestore()
      apiGet.mockImplementation(defaultGet)
    }
    wrapper.unmount()
  })

  // FAR-3797: transport/timeout rejections on the best-effort catalogue legs
  // also log and degrade to empty pickers rather than being swallowed by a
  // bare `.catch(() => [])`.
  it('loadCatalog logs each catalogue leg that rejects and keeps loading (FAR-3797)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const apiGet = api.GET as ReturnType<typeof vi.fn>
    const defaultGet = apiGet.getMockImplementation() as (url: string) => Promise<unknown>
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      apiGet.mockImplementation((url: string) => {
        const target = String(url)
        if (target.includes('/api/v1/parameter-schemas')) return Promise.reject(new Error('parameter schemas timeout'))
        if (target.includes('/api/v1/schemas')) return Promise.reject(new Error('schemas timeout'))
        if (target.includes('/api/v1/connectors')) return Promise.reject(new Error('connectors timeout'))
        if (target.includes('/api/v1/model-backends')) return Promise.reject(new Error('model backends timeout'))
        if (target.includes('/snapshots')) return Promise.reject(new Error('snapshots timeout'))
        return defaultGet(target)
      })
      await vm.loadCatalog()
      await nextTick()
      expect(vm.connectors).toEqual([])
      expect(vm.schemas).toEqual([])
      expect(vm.snapshots).toEqual([])
      expect(vm.paramSchemas).toEqual([])
      expect(vm.modelBackends).toEqual([])
      expect(vm.modelBackendsLoaded).toBe(false)
      // The healthy leg still loads: one failed catalogue never blanks the rest.
      expect(vm.agents.length).toBeGreaterThan(0)
      const messages = warn.mock.calls.map((call) => String(call[0]))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load connector options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load model backends'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load schema options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load snapshot options'))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load parameter schema options'))
    } finally {
      warn.mockRestore()
      apiGet.mockImplementation(defaultGet)
    }
    wrapper.unmount()
  })

  // FAR-3797: a resolved agents leg with no `items` field degrades to an empty
  // picker while still recording the catalogue as loaded.
  it('loadCatalog treats an agents response without items as an empty loaded catalogue', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const apiGet = api.GET as ReturnType<typeof vi.fn>
    const defaultGet = apiGet.getMockImplementation() as (url: string) => Promise<unknown>
    try {
      apiGet.mockImplementation((url: string) => {
        if (String(url).includes('/api/v1/agents')) return Promise.resolve({ data: undefined, error: undefined })
        return defaultGet(String(url))
      })
      await vm.loadCatalog()
      await nextTick()
      expect(vm.agents).toEqual([])
      expect(vm.agentCatalogLoaded).toBe(true)
    } finally {
      apiGet.mockImplementation(defaultGet)
    }
    wrapper.unmount()
  })

  // FAR-3797: a malformed catalogue payload that breaks post-processing still
  // lands in loadCatalog's outer catch and warns instead of rejecting the load.
  it('loadCatalog logs when a catalogue payload breaks post-processing', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const apiGet = api.GET as ReturnType<typeof vi.fn>
    const defaultGet = apiGet.getMockImplementation() as (url: string) => Promise<unknown>
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      apiGet.mockImplementation((url: string) => {
        if (String(url).includes('/snapshots')) {
          return Promise.resolve({ data: { items: [null] }, error: undefined })
        }
        return defaultGet(String(url))
      })
      await vm.loadCatalog()
      await nextTick()
      const messages = warn.mock.calls.map((call) => String(call[0]))
      expect(messages).toContainEqual(expect.stringContaining('Failed to load pipeline data'))
    } finally {
      warn.mockRestore()
      apiGet.mockImplementation(defaultGet)
    }
    wrapper.unmount()
  })

  it('names the model-backend prerequisite and links to the page when a run is refused with none configured (FAR-2891)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'spec-implementer', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'spec-implementer', description: '' } }]
    vm.pipeline = { id: 'test-pipeline-id', name: 'Simplest Workflow' }
    vm.modelBackendsLoaded = true
    vm.modelBackends = []
    ;(api.PUT as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'body.nodes.0: Value error, Agent nodes require an agent' },
    })

    // The refusal renders inside the run dialog, so open it first (a direct
    // triggerRun call does not mount the dialog by itself). Open BEFORE seeding
    // the prompt: opening resets the prompt field.
    vm.openRunDialog()
    await nextTick()
    vm.runPrompt = 'implement the spec'
    await vm.triggerRun()
    await nextTick()

    expect(vm.runError).toBeTruthy()
    // The refusal names both the missing agent and the missing prerequisite.
    expect(vm.runError).toContain('spec-implementer')
    expect(vm.runError).toContain('no model backend is configured')
    expect(vm.runErrorNeedsModelBackend).toBe(true)
    // And the rendered alert offers the page that fixes it.
    const link = wrapper.find('#pipeline-editor-run-model-backends-link')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/admin/model-backends')
    expect(link.attributes('data-testid')).toBe('pipeline-editor-run-model-backends-link')
    // Never the raw backend schema message.
    expect(vm.runError).not.toContain('body.nodes.0')
    expect(vm.runError).not.toContain('require an agent')

    // Binding a different agent clears the refusal AND its prerequisite link.
    vm.agents = [{ id: 'agent-9', name: 'Spec Implementer' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()
    vm.bindAgentToSelectedNode('agent-9')
    await nextTick()
    expect(vm.runError).toBeNull()
    expect(vm.runErrorNeedsModelBackend).toBe(false)
  })

  it('offers only the backend-supported retry policy events and filters unknown values', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
    await nextTick()

    const panel = wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]')
    expect(panel.exists()).toBe(true)

    // FAR-649: the panel defaults to All-errors mode — the granular event
    // checkboxes are hidden until "Choose specific errors" is selected.
    const allRadio = wrapper.find('[data-testid="pipeline-editor-retry-mode-all"]')
    expect(allRadio.exists()).toBe(true)
    expect((allRadio.element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-retry-event-stall"]').exists()).toBe(false)

    await wrapper.find('[data-testid="pipeline-editor-retry-mode-specific"]').setValue('specific')
    await nextTick()

    // Only the events the backend allowlist accepts are offered in the UI.
    // check_failed became backend-supported in FAR-503: the API allowlist
    // (_RETRY_POLICY_EVENTS in api/routes/pipelines.py), the graph validator and
    // the executor's retry matching all accept it in lockstep, so the editor
    // offers it as a selectable event.
    const supportedEvents = ['stall', 'timeout', 'failure', 'check_failed']
    for (const event of supportedEvents) {
      const checkbox = wrapper.find(`[data-testid="pipeline-editor-retry-event-${event}"]`)
      expect(checkbox.exists(), `retry event checkbox for ${event}`).toBe(true)
    }

    // round-trip: a persisted policy is loaded safely — the allowlist is derived
    // from retryPolicyOptions, so every backend-supported event (including
    // check_failed) survives a reload while genuinely unknown values are dropped
    // and the editor never crashes on stale payloads.
    ;editorVm(wrapper).pipeline = {
      retry_policy: { on: ['check_failed', 'stall', 'bogus_event'], max_retries: 2 },
    }
    ;editorVm(wrapper).syncRetryPolicyFromPipeline()
    await nextTick()
    expect(editorVm(wrapper).retryPolicyEvents).toEqual(['check_failed', 'stall'])
    expect(editorVm(wrapper).retryPolicyMode).toBe('specific')
    const stallCheckbox = wrapper.find('[data-testid="pipeline-editor-retry-event-stall"]')
    expect((stallCheckbox.element as HTMLInputElement).checked).toBe(true)
  })

  describe('FAR-525 retry backoff schedule round-trip', () => {
    async function mountWithPolicy(retryPolicy: Record<string, unknown>) {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = mountEditor()
      await flushPromises()
      ;editorVm(wrapper).pipeline = { retry_policy: retryPolicy }
      ;editorVm(wrapper).syncRetryPolicyFromPipeline()
      await nextTick()
      return wrapper
    }

    function lastPatchBody(): RetryPolicyPatchBody {
      const calls = vi.mocked(api.PATCH).mock.calls
      expect(calls.length).toBeGreaterThan(0)
      // PATCH(url, { params, body, signal }) — the request body lives on the
      // second argument.
      const body = bodyOf(calls[calls.length - 1][1])
      if (!isRetryPolicyPatchBody(body)) {
        throw new Error('the last PATCH carried no retry_policy block')
      }
      return body
    }

    it('loads backoff_schedule delay/multiplier into the panel and preserves the legacy backoff on save', async () => {
      const wrapper = await mountWithPolicy({
        on: ['failure'],
        max_retries: 2,
        backoff: 12,
        backoff_schedule: { delay_seconds: 30, multiplier: 1.5 },
      })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyDelaySeconds).toBe(30)
      expect(vm.retryPolicyMultiplier).toBe(1.5)

      // change only max_retries, then save: schedule AND legacy backoff survive
      vm.retryPolicyMaxRetries = 3
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy).toEqual({
        on: ['failure'],
        max_retries: 3,
        backoff: 12,
        backoff_schedule: { delay_seconds: 30, multiplier: 1.5 },
      })
    })

    it('blocks save in granular mode with zero events selected (no silent inert policy)', async () => {
      // FAR-649: the FAR-525-era "disable direction" save (`{on: [], ...}`) is
      // gone — granular with zero selected events DISABLES save and warns.
      // The `{on: []}` shape remains valid API-wise, but the editor never
      // produces it.
      const wrapper = await mountWithPolicy({
        on: ['failure', 'stall'],
        max_retries: 2,
        backoff: 7,
        backoff_schedule: { delay_seconds: 90, multiplier: 2 },
      })
      const vm = editorVm(wrapper)
      vm.retryPolicyEvents = []
      expect(vm.retryPolicySaveBlocked).toBe(true)
      expect(vm.retryPolicyNoRetriesWarning).toContain('No events selected')

      const callsBefore = vi.mocked(api.PATCH).mock.calls.length
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(vi.mocked(api.PATCH).mock.calls.length).toBe(callsBefore)
      expect(vm.retryPolicyError).toContain('No events selected')
    })

    it('rebuilds backoff_schedule from panel state, dropping junk inner keys (enable direction)', async () => {
      const wrapper = await mountWithPolicy({
        on: ['failure'],
        max_retries: 2,
        backoff_schedule: { delay_seconds: 45, multiplier: 2, junk_key: 'hand-edited' },
      })
      const vm = editorVm(wrapper)
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy.backoff_schedule).toEqual({
        delay_seconds: 45,
        multiplier: 2,
      })
    })

    it('rebuilds backoff_schedule from panel state, dropping junk inner keys (All-errors mode, no on key)', async () => {
      const wrapper = await mountWithPolicy({
        on: ['timeout'],
        max_retries: 1,
        backoff_schedule: { delay_seconds: 20, multiplier: 3, junk_key: 'hand-edited' },
      })
      const vm = editorVm(wrapper)
      vm.retryPolicyMode = 'all'
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy).toEqual({
        max_retries: 1,
        backoff_schedule: { delay_seconds: 20, multiplier: 3 },
      })
      expect(lastPatchBody().retry_policy.on).toBeUndefined()
    })

    it('sends the default 45s x 2.0 schedule when no schedule is stored, without a legacy backoff key', async () => {
      const wrapper = await mountWithPolicy({ on: ['failure'], max_retries: 2 })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyDelaySeconds).toBe(45)
      expect(vm.retryPolicyMultiplier).toBe(2)
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy).toEqual({
        on: ['failure'],
        max_retries: 2,
        backoff_schedule: { delay_seconds: 45, multiplier: 2 },
      })
    })

    it('clamps out-of-range stored schedule values and surfaces the runtime fail-open warning', async () => {
      const wrapper = await mountWithPolicy({
        on: ['failure'],
        max_retries: 1,
        backoff_schedule: { delay_seconds: 1000, multiplier: 25 },
      })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyDelaySeconds).toBe(300)
      expect(vm.retryPolicyMultiplier).toBe(10)

      // open the panel (toggle re-syncs from the same stored policy) and check
      // the warning states the ACTUAL runtime behaviour: fail-open to default.
      await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
      await nextTick()
      const warning = wrapper.find('[data-testid="pipeline-editor-retry-policy-schedule-warning"]')
      expect(warning.exists()).toBe(true)
      expect(warning.text()).toContain('fails open')
    })

    it('does not warn for in-range or absent schedules', async () => {
      const wrapper = await mountWithPolicy({
        on: ['failure'],
        max_retries: 1,
        backoff_schedule: { delay_seconds: 60 },
      })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyDelaySeconds).toBe(60)
      expect(vm.retryPolicyMultiplier).toBe(2)
      expect(vm.retryPolicyScheduleWarning).toBeNull()

      await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-schedule-warning"]').exists()).toBe(false)
    })
  })

  describe('FAR-649 retry coverage mode (absent on = all errors)', () => {
    async function mountWithPolicy(retryPolicy: Record<string, unknown> | null) {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = mountEditor()
      await flushPromises()
      ;editorVm(wrapper).pipeline = { retry_policy: retryPolicy }
      ;editorVm(wrapper).syncRetryPolicyFromPipeline()
      await nextTick()
      return wrapper
    }

    function lastPatchBody(): RetryPolicyPatchBody {
      const calls = vi.mocked(api.PATCH).mock.calls
      expect(calls.length).toBeGreaterThan(0)
      const body = bodyOf(calls[calls.length - 1][1])
      if (!isRetryPolicyPatchBody(body)) {
        throw new Error('the last PATCH carried no retry_policy block')
      }
      return body
    }

    it('renders the mode radios with All-errors pre-selected for a no-on policy', async () => {
      const wrapper = await mountWithPolicy({ max_retries: 2 })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyMode).toBe('all')

      await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
      await nextTick()
      const allRadio = wrapper.find('[data-testid="pipeline-editor-retry-mode-all"]')
      expect((allRadio.element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.find('[data-testid="pipeline-editor-retry-mode-specific"]').element as HTMLInputElement).checked).toBe(
        false,
      )
      // granular checkboxes stay hidden until "Choose specific errors"
      expect(wrapper.find('[data-testid="pipeline-editor-retry-event-stall"]').exists()).toBe(false)

      await wrapper.find('[data-testid="pipeline-editor-retry-mode-specific"]').setValue('specific')
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-editor-retry-event-stall"]').exists()).toBe(true)
    })

    it('saves All-errors mode WITHOUT the on key, preserving schedule and legacy backoff', async () => {
      const wrapper = await mountWithPolicy({
        max_retries: 2,
        backoff: 9,
        backoff_schedule: { delay_seconds: 30, multiplier: 1.5 },
      })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyMode).toBe('all')
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy).toEqual({
        max_retries: 2,
        backoff: 9,
        backoff_schedule: { delay_seconds: 30, multiplier: 1.5 },
      })
      expect(lastPatchBody().retry_policy.on).toBeUndefined()
    })

    it('switching to Choose-specific saves the explicit event list', async () => {
      const wrapper = await mountWithPolicy({ max_retries: 2 })
      const vm = editorVm(wrapper)
      vm.retryPolicyMode = 'specific'
      vm.retryPolicyEvents = ['stall', 'timeout']
      await vm.saveRetryPolicy()
      await flushPromises()

      expect(lastPatchBody().retry_policy).toEqual({
        on: ['stall', 'timeout'],
        max_retries: 2,
        backoff_schedule: { delay_seconds: 45, multiplier: 2 },
      })
    })

    it('loads a stored on: [] as granular with none selected and the no-events warning', async () => {
      const wrapper = await mountWithPolicy({ on: [], max_retries: 2 })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyMode).toBe('specific')
      expect(vm.retryPolicyEvents).toEqual([])
      expect(vm.retryPolicyNoRetriesWarning).toContain('No events selected')
      expect(vm.retryPolicySaveBlocked).toBe(true)

      await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
      await nextTick()
      const warning = wrapper.find('[data-testid="pipeline-editor-retry-policy-warning"]')
      expect(warning.exists()).toBe(true)
      expect(warning.text()).toContain('No events selected')
    })

    it('renders an explicit null on as All-errors (the runtime all-events shape)', async () => {
      const wrapper = await mountWithPolicy({ on: null, max_retries: 2 })
      const vm = editorVm(wrapper)
      expect(vm.retryPolicyMode).toBe('all')
      expect(vm.retryPolicyEvents).toEqual([])
    })
  })

  it('shows the sandbox commands editor for a node with a pre-existing command list', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        agent_prompt: 'do the thing',
        agent_command: null,
        agent_commands: ['opencode run', '--model oxf'],
        commands_concatenation_string: ' ; ',
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // pre-existing rows are legible in the editor (one input per command)
    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-editor"]').exists()).toBe(true)
    const row0 = wrapper.find('[data-testid="pipeline-editor-node-command-row-0"]')
    expect((row0.element as HTMLInputElement).value).toBe('opencode run')
    const row1 = wrapper.find('[data-testid="pipeline-editor-node-command-row-1"]')
    expect((row1.element as HTMLInputElement).value).toBe('--model oxf')
  })

  it('saves the authored command list + join operator on the node config', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    const rawNode = {
      id: 'node-1',
      node_type: 'sandbox_agent',
      template_id: 'opencode',
      agent_prompt: 'do the thing',
      agent_command: 'legacy-scalar',
      agent_commands: ['opencode run', '--model oxf'],
      commands_concatenation_string: ' ; ',
      label: 'Sandbox',
      description: '',
      position: { x: 0, y: 0 },
    }
    vm.rawNodes = [rawNode]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()

    const patchMock = vi.mocked(api.PUT)
    expect(patchMock).toHaveBeenCalled()
    const savedNode = graphBody(patchMock.mock.calls[0][1]).nodes[0]
    // list + custom joiner survive the save payload (round-trip)
    expect(savedNode.agent_commands).toEqual(['opencode run', '--model oxf'])
    expect(savedNode.commands_concatenation_string).toBe(' ; ')
    // the removed scalar field is never persisted (FAR-820)
    expect(savedNode).not.toHaveProperty('agent_command')
  })

  it('saves a commandless sandbox node as a null list (no scalar invented)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        agent_prompt: 'do the thing',
        // legacy scalar field carried on the node — must be dropped, not persisted
        agent_command: 'opencode run --auto',
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()

    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // FAR-820: only the agent_commands list is persisted; a commandless node
    // saves a null list + null joiner, and the dead scalar is never sent.
    expect(savedNode.agent_commands).toBeNull()
    expect(savedNode.commands_concatenation_string).toBeNull()
    expect(savedNode).not.toHaveProperty('agent_command')
  })

  it('falls back the join operator to the default when a list is saved without one', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        agent_prompt: 'do the thing',
        agent_command: 'legacy-scalar',
        agent_commands: ['opencode run', '--model oxf'],
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()

    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // unset joiner saves as the runtime default
    expect(savedNode.commands_concatenation_string).toBe(' && ')
    expect(savedNode.agent_commands).toEqual(['opencode run', '--model oxf'])
    expect(savedNode).not.toHaveProperty('agent_command')
  })

  it('filters empty command rows and keeps a scalar-only node intact on save', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        agent_prompt: 'do the thing',
        agent_command: 'opencode run --auto',
        agent_commands: ['cmd-a', '   ', ''],
        commands_concatenation_string: ' ; ',
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()
    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // empty/whitespace rows are dropped; the remaining list wins
    expect(savedNode.agent_commands).toEqual(['cmd-a'])
    expect(savedNode).not.toHaveProperty('agent_command')
    expect(savedNode.commands_concatenation_string).toBe(' ; ')
  })

  it('spread-preserves the sandbox node model fields in the save payload (template_id + sandbox config)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        template_id: 'opencode',
        mode: 'llm',
        agent_command: 'opencode run --auto',
        agent_commands: null,
        commands_concatenation_string: ' && ',
        agent_prompt: 'do the thing',
        egress_policy: 'selected',
        egress_allowlist: [{ host: 'github.com', port: 443 }],
        resource_limits: { cpu: 2 },
        wallclock_budget_seconds: 600,
        delivery_sentinel: 'DELIVERY_DONE',
        env_vars: { FOO: 'bar' },
        context_files: { '/home/user/notes.txt': 'notes' },
        output_schema_json: { type: 'object' },
        autonomy_recommendation: 'autonomy_low',
        input_schema_pin: { schema_id: 'schema-1', schema_version: 'v1' },
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()

    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // the critical regression: _validate_sandbox_agent_node 422s without a
    // template_id, so a save that drops it bricks every sandbox pipeline edit
    expect(savedNode.template_id).toBe('opencode')
    // the hand-maintained payload map silently dropped the sandbox config
    // surface — every one of these fields must survive the round-trip
    expect(savedNode.egress_policy).toBe('selected')
    expect(savedNode.egress_allowlist).toEqual([{ host: 'github.com', port: 443 }])
    expect(savedNode.resource_limits).toEqual({ cpu: 2 })
    expect(savedNode.wallclock_budget_seconds).toBe(600)
    expect(savedNode.delivery_sentinel).toBe('DELIVERY_DONE')
    expect(savedNode.env_vars).toEqual({ FOO: 'bar' })
    expect(savedNode.context_files).toEqual({ '/home/user/notes.txt': 'notes' })
    expect(savedNode.output_schema_json).toEqual({ type: 'object' })
    expect(savedNode.autonomy_recommendation).toBe('autonomy_low')
    expect(savedNode.input_schema_pin).toEqual({ schema_id: 'schema-1', schema_version: 'v1' })
    // command normalisation still layers on top of the spread; the removed
    // scalar field is never persisted (FAR-820)
    expect(savedNode).not.toHaveProperty('agent_command')
    expect(savedNode.agent_commands).toBeNull()
  })

  it('keeps composite node identity + schema pins in the save payload and omits UI-only keys', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'composite',
        composite_ref: 'composite-1',
        composite_parameter_values: { region: 'eu' },
        composite_input_mapping: { in: 'a' },
        composite_output_mapping: { out: 'b' },
        input_schema_pin: { schema_id: 'schema-1', schema_version: 'v2' },
        label: 'Composite',
        description: '',
        position: { x: 0, y: 0 },
        // UI-state markers that must never leak into the payload
        type: 'agent',
        data: { label: 'Composite' },
        selected: true,
        model_backend_id: 'mb-1',
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Composite', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await vm.saveGraph()

    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // "Composite nodes require a composite_ref" — dropping it hard-422s the save
    expect(savedNode.composite_ref).toBe('composite-1')
    expect(savedNode.composite_parameter_values).toEqual({ region: 'eu' })
    expect(savedNode.composite_input_mapping).toEqual({ in: 'a' })
    expect(savedNode.composite_output_mapping).toEqual({ out: 'b' })
    expect(savedNode.input_schema_pin).toEqual({ schema_id: 'schema-1', schema_version: 'v2' })
    // view-only keys are stripped, not persisted
    expect(savedNode).not.toHaveProperty('type')
    expect(savedNode).not.toHaveProperty('data')
    expect(savedNode).not.toHaveProperty('selected')
    expect(savedNode).not.toHaveProperty('model_backend_id')
  })

  it('shows no command editor or read-only block for an agent node and never fabricates commands', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        agent_id: 'agent-1',
        agent_commands: null,
        commands_concatenation_string: ' && ',
        label: 'Agent Node',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', connector_type_refs: [{ connector_type: 'slack' }] }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // the authoring editor is sandbox-only; an agent node with no agent_commands
    // list shows neither the editor nor a read-only command block
    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-editor"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-readonly"]').exists()).toBe(false)

    await vm.saveGraph()

    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    // the editor never fabricates or rewrites commands on a non-sandbox node
    // (FAR-488a syncs a bound Agent's row); the removed scalar is never sent
    expect(savedNode).not.toHaveProperty('agent_command')
    expect(savedNode.agent_commands).toBeNull()
    expect(savedNode.commands_concatenation_string).toBe(' && ')
  })

  it('renders no commands editor for a manual node', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'manual',
        output_schema_id: 'schema-1',
        agent_command: null,
        agent_commands: null,
        label: 'Manual Step',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'manual', data: { label: 'Manual Step', description: '' } }]
    vm.schemas = [{ id: 'schema-1', name: 'Output Schema' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-editor"]').exists()).toBe(false)
    // no command data on the node → no read-only block either
    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-readonly"]').exists()).toBe(false)
  })

  it('labels a sandbox_agent node "Runner" in the node properties panel (ADR 029 vocabulary)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        agent_id: 'agent-1',
        agent_commands: [],
        label: 'My Runner Node',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'My Runner Node', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    expect(wrapper.text()).toContain('Runner')
  })

  it('labels an agent node "Inline Prompt" in the node properties panel (ADR 029 vocabulary)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        agent_id: 'agent-1',
        label: 'My Prompt Node',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'My Prompt Node', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    expect(wrapper.text()).toContain('Inline Prompt')
  })
})

describe('PipelineEditorView — toolbar rendering', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  it('shows the loading spinner state while the loaders run', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const mod = (await import('../composables/useDataFetch')) as unknown as { __loadingRef: { value: boolean } }
    mod.__loadingRef.value = true
    await nextTick()
    expect(wrapper.find('.animate-spin').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(false)
    mod.__loadingRef.value = false
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
    wrapper.unmount()
  }, 45_000)

  it('announces the loading status without burying the live region under aria-busy', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const mod = (await import('../composables/useDataFetch')) as unknown as {
      __loadingRef: { value: boolean }
    }
    mod.__loadingRef.value = true
    await nextTick()

    // The loading placeholder owns the busy state; the live region must be a
    // SIBLING of it. A busy ancestor defers the announcement until it clears,
    // and this region unmounts instead of clearing - so a busy ancestor would
    // silence "Loading pipeline editor..." forever (same rule as
    // TableSkeleton.spec.ts).
    const spinner = wrapper.get('.animate-spin')
    const region = spinner.element.parentElement as HTMLElement
    const live = region.querySelector('output[aria-live="polite"]')
    expect(live).not.toBeNull()
    expect(live!.textContent?.trim()).toBe('Loading pipeline editor...')
    expect((live as HTMLElement).closest('[aria-busy="true"]')).toBeNull()
    expect(spinner.attributes('aria-busy')).toBe('true')
    // FAR-1812: an explicit status role is never combined with aria-live.
    expect((live as HTMLElement).getAttribute('role')).toBeNull()

    mod.__loadingRef.value = false
    await nextTick()
    wrapper.unmount()
  }, 45_000)

  it('renders the archived badge with an unarchive button and feature-gated actions', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'My Pipeline', archived_at: '2026-01-01T00:00:00Z' }
    await nextTick()

    const toolbar = wrapper.find('[data-testid="pipeline-editor-toolbar"]')
    expect(toolbar.exists()).toBe(true)
    expect(toolbar.text()).toContain('My Pipeline')
    expect(toolbar.text()).toContain('Archived')
    // archived pipeline shows Unarchive, not Archive
    expect(wrapper.find('[data-testid="pipeline-editor-unarchive"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-archive"]').exists()).toBe(false)
    // The Versions button is always available (FAR-1819: tier gate retired);
    // Delete is too (FAR-2663: the pipeline_delete flag was retired — deletion
    // is guarded by the pipeline.delete RBAC permission, not a plan feature).
    expect(wrapper.find('[data-testid="pipeline-editor-version-timeline"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-delete"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the ungated Versions and Delete buttons when the plan lacks features', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const store = usePlanStore()
    store.features = {}
    await nextTick()
    // FAR-1819: the version timeline is no longer plan-feature-gated.
    expect(wrapper.find('[data-testid="pipeline-editor-version-timeline"]').exists()).toBe(true)
    // FAR-2663: neither is Delete — an empty feature map must not hide it.
    expect(wrapper.find('[data-testid="pipeline-editor-delete"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders the folder breadcrumb for a filed pipeline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.folders = [{ id: 'f-root', name: 'Root', parent_id: null }, { id: 'f1', name: 'Production', parent_id: 'f-root' }]
    vm.pipeline = { id: 'test-pipeline-id', name: 'My Pipeline', folder_id: 'f1' }
    await nextTick()

    const identity = wrapper.find('[data-testid="pipeline-editor-toolbar-group-identity"]')
    expect(identity.text()).toContain('Root')
    expect(identity.text()).toContain('Production')
    const links = identity.findAll('a').map((a) => a.attributes('href'))
    expect(links.some((h) => h?.includes('folder_id=f1'))).toBe(true)
    wrapper.unmount()
  })

  it('does not render lifecycle-map links in the pipeline editor toolbar', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    await nextTick()

    expect(wrapper.text()).not.toContain('Lifecycle Maps')
    expect(wrapper.find('a[href*="/lifecycle-maps/"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows progressive onboarding actions for a graph-less pipeline', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    ;editorVm(wrapper).pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    expect(wrapper.text()).toContain('Pipelines are made of nodes')
    expect(wrapper.find('[data-testid="pipeline-editor-empty-show-me"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-empty-template"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-empty-add-node"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders the migrated empty-state action buttons through the shared design-system Button', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    ;editorVm(wrapper).pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    // FAR-2818: these empty-state actions were raw <button> elements; they now
    // render through the shared design-system Button (a PrimeVue wrapper whose
    // root carries `p-button`). A raw <button> carries none of these classes, so
    // this assertion fails without the migration.
    for (const testId of [
      'pipeline-editor-empty-delete',
      'pipeline-editor-empty-archive',
      'pipeline-editor-empty-show-me',
      'pipeline-editor-empty-template',
    ]) {
      const control = wrapper.get(`[data-testid="${testId}"]`)
      expect(control.element.tagName).toBe('BUTTON')
      expect(control.classes(), testId).toContain('p-button')
    }
    wrapper.unmount()
  })

  it('routes Start from template to the pipeline-template library filter', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const pushSpy = vi.spyOn(router, 'push')
    await wrapper.find('[data-testid="pipeline-editor-empty-template"]').trigger('click')

    expect(pushSpy).toHaveBeenCalledWith({ name: 'library', query: { type: 'pipeline_template' } })
    wrapper.unmount()
  })

  it('starts the three-step walkthrough from the empty state', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    await wrapper.find('[data-testid="pipeline-editor-empty-show-me"]').trigger('click')

    expect(spotlight.active.value).toBe(true)
    expect(spotlight.target.value).toBe('pipeline-editor-empty-add-node')
    expect(spotlight.hasNext.value).toBe(true)
    spotlight.next()
    expect(spotlight.target.value).toBe('pipeline-editor-canvas')
    spotlight.next()
    expect(spotlight.target.value).toBe('pipeline-editor-arrange-graph')
    spotlight.next()
    expect(spotlight.active.value).toBe(false)
    wrapper.unmount()
  })

  it('adds a node from the empty-state action', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    await wrapper.find('[data-testid="pipeline-editor-empty-add-node"]').trigger('click')
    await nextTick()
    const vm = editorVm(wrapper)
    expect(vm.flowNodes.length).toBe(1)
    expect(vm.rawNodes.length).toBe(1)
    expect(vm.rawNodes[0].node_type).toBe('agent')
    wrapper.unmount()
  })

  it('surfaces a save-graph failure in the toolbar', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    ;(api.PUT as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('422 validation')))
    await editorVm(wrapper).saveGraph()
    await flushPromises()
    const err = wrapper.find('[data-testid="pipeline-editor-save-error"]')
    expect(err.exists()).toBe(true)
    expect(err.text()).toContain('422 validation')
    wrapper.unmount()
  })
})

describe('PipelineEditorView — run dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  it('opens the run dialog, warns once on an empty prompt, then runs with the prompt', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    // triggerRun guards on the loaded pipeline
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    // the Run button is disabled until the graph has nodes
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent Node', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)

    // empty prompt → first click warns, second click proceeds
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('No input provided')
    // typing clears the confirm state
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('do the thing')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    const post = vi.mocked(api.POST).mock.calls.find((c) => c[0] === '/api/v1/runs')
    expect(post).toBeTruthy()
    expect((post as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { pipeline_id: 'test-pipeline-id', input_payload: { prompt: 'do the thing' } },
    }))
    // dialog closed after the run started
    expect(vm.showRunDialog).toBe(false)
    wrapper.unmount()
  })

  it('navigates to the created run via the RunResponse run_id, not an id field (FAR-1246)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent Node', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    // Real POST /api/v1/runs wire shape: RunResponse's id field is run_id
    // (schema.ts RunResponse), never `id`. Shaping the mock as `{ id }` would
    // mask exactly the bug this test regresses on.
    const runId = '01994f6c-1f4a-7c1b-9a1e-3d5f7a9b2c41'
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() =>
      Promise.resolve({
        data: { run_id: runId, status: 'queued', pipeline_id: 'test-pipeline-id' },
        error: undefined,
      }),
    )

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('do the thing')
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    const nav = vi.mocked(router.push).mock.calls.find(
      (c) => typeof c[0] === 'object' && (c[0] as { name?: string }).name === 'run-detail',
    )
    expect(nav, 'triggerRun must push the run-detail route').toBeTruthy()
    expect(nav![0]).toEqual({ name: 'run-detail', params: { id: runId } })
    wrapper.unmount()
  })

  it('renders the webhook info instead of the prompt for webhook-triggered pipelines', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Webhook Pipe', trigger_type: 'webhook' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    expect(wrapper.text()).toContain('webhook')
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-run-submit"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows an inline error when the run POST fails', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent Node', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('go')
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('budget_exceeded')))
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('budget_exceeded')
    // dialog stays open
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the run dialog open and shows the server detail when the run POST returns an error response', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent Node', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    const detail = 'Execution environment binding refused at run creation: profile not visible'
    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('go')
    const pushSpy = vi.spyOn(router, 'push')
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.resolve({
      data: undefined,
      error: {
        type: 'about:blank',
        title: 'Conflict',
        status: 409,
        detail,
      },
      response: { status: 409 },
    }))
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(vm.showRunDialog).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)
    expect(vm.runError).toBe(detail)
    expect(wrapper.text()).toContain(detail)
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).exists()).toBe(true)
    expect(pushSpy).not.toHaveBeenCalledWith(expect.objectContaining({ name: 'run-detail' }))
    pushSpy.mockRestore()
    wrapper.unmount()
  })

  it('falls back to the problem title when the run error detail is not a string', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent Node', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('go')
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.resolve({
      data: undefined,
      error: {
        type: 'about:blank',
        title: 'Validation Error',
        status: 422,
        detail: { field: 'not a string' },
      },
      response: { status: 422 },
    }))
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(vm.showRunDialog).toBe(true)
    expect(vm.runError).toBe('Validation Error')
    expect(wrapper.text()).toContain('Validation Error')
    wrapper.unmount()
  })

  it('closes the run dialog on Escape', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('closes the run dialog when Escape is fired on the backdrop element (FAR-821 a11y)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)

    const backdrop = wrapper.find('[data-testid="pipeline-editor-run-dialog-backdrop"]')
    expect(backdrop.exists()).toBe(true)
    await backdrop.trigger('keydown', { key: 'Escape' })
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(false)
    wrapper.unmount()
  })

  // The focus-trap wiring for the run dialog: Tab from the last control wraps
  // to the first, Shift+Tab from the first wraps to the last. `trapTabInElement`
  // itself is unit-tested; these pin that the dialog handler actually routes
  // Tab through it with the dialog as the root.
  const FOCUSABLE_SELECTOR =
    'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

  function focusablesIn(root: Element): HTMLElement[] {
    return Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR))
  }

  it('traps Tab inside the run dialog', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor(document.body)
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.showRunDialog = true
    await nextTick()

    const dialog = wrapper.get('[data-testid="pipeline-editor-run-dialog-backdrop"]').get('dialog')
    const focusable = focusablesIn(dialog.element)
    expect(focusable.length).toBeGreaterThan(1)
    const first = focusable[0]
    const last = focusable[focusable.length - 1]

    last.focus()
    const forward = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    last.dispatchEvent(forward)
    await nextTick()
    expect(forward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(first)

    first.focus()
    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    first.dispatchEvent(backward)
    await nextTick()
    expect(backward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(last)
    wrapper.unmount()
  })

  it('traps Tab inside the retry-policy panel', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor(document.body)
    await flushPromises()

    await wrapper.get('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
    await nextTick()
    const panel = wrapper.get('[data-testid="pipeline-editor-retry-policy-panel"]')
    const focusable = focusablesIn(panel.element)
    expect(focusable.length).toBeGreaterThan(1)
    const first = focusable[0]
    const last = focusable[focusable.length - 1]

    last.focus()
    const forward = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    last.dispatchEvent(forward)
    await nextTick()
    expect(forward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(first)

    first.focus()
    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    first.dispatchEvent(backward)
    await nextTick()
    expect(backward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(last)
    wrapper.unmount()
  })

  it('exposes keyboard handlers on the version-timeline toolbar without side effects (FAR-821 a11y)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    const button = wrapper.find('[data-testid="pipeline-editor-version-timeline"]')
    // The toolbar <div> wraps the button with @keydown.enter.stop /
    // @keydown.space.prevent.stop; key events on the button bubble up to it.
    await button.trigger('keydown', { key: 'Enter' })
    await nextTick()
    await button.trigger('keydown', { key: ' ', code: 'Space' })
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-version-timeline"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('toggles the version timeline when the always-available Versions button is clicked (FAR-1819)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    // FAR-1819: the Versions button lost its plan-feature gate, so it is always
    // present and its click handler must actually open and close the timeline.
    const button = wrapper.find('[data-testid="pipeline-editor-version-timeline"]')
    expect(button.exists()).toBe(true)

    await button.trigger('click')
    await nextTick()
    expect(vm.showVersionTimeline).toBe(true)

    await button.trigger('click')
    await nextTick()
    expect(vm.showVersionTimeline).toBe(false)
    wrapper.unmount()
  })

  it('renames the pipeline and reflects the new name', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() =>
      Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Renamed Pipeline' }, error: undefined }))

    await wrapper.find('[data-testid="pipeline-editor-rename"]').trigger('click')
    await nextTick()
    // the FormDialog teleports its content to document.body
    const input = document.querySelector<HTMLInputElement>('#pipelineeditorview-field-1')!
    expect(input.value).toBe('Test Pipeline')
    input.value = 'Renamed Pipeline'
    input.dispatchEvent(new Event('input'))
    await nextTick()
    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Save')!
    confirm.click()
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PATCH).mock.calls.find((c) => bodyField(c[1], 'name') === 'Renamed Pipeline')
    expect(patch).toBeTruthy()
    expect(vm.pipeline.name).toBe('Renamed Pipeline')
    expect(vm.showRenameDialog).toBe(false)
    wrapper.unmount()
  })

  it('shows a rename failure inline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-rename"]').trigger('click')
    await nextTick()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('name_taken')))
    const input = document.querySelector<HTMLInputElement>('#pipelineeditorview-field-1')!
    input.value = 'Bad Name'
    input.dispatchEvent(new Event('input'))
    await nextTick()
    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Save')!
    confirm.click()
    await flushPromises()
    await nextTick()

    // the rename error renders inside the teleported dialog
    expect(document.body.textContent).toContain('name_taken')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('archives and unarchives the pipeline through the typed API client', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    postMock.mockResolvedValueOnce({ data: { id: 'test-pipeline-id', name: 'Test Pipeline', archived_at: '2026-01-01T00:00:00Z' }, error: undefined })
    await wrapper.find('[data-testid="pipeline-editor-archive"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(postMock).toHaveBeenCalledWith('/api/v1/pipelines/{pipeline_id}/archive', expect.objectContaining({ params: { path: { pipeline_id: 'test-pipeline-id' } } }))
    expect(wrapper.find('[data-testid="pipeline-editor-unarchive"]').exists()).toBe(true)

    postMock.mockResolvedValueOnce({ data: { id: 'test-pipeline-id', name: 'Test Pipeline', archived_at: null }, error: undefined })
    await wrapper.find('[data-testid="pipeline-editor-unarchive"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-archive"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a page error when archiving fails', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'archive_denied' } })
    await wrapper.find('[data-testid="pipeline-editor-archive"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('Failed to archive pipeline')
    expect(wrapper.text()).toContain('archive_denied')
    wrapper.unmount()
  })

  it('deletes the pipeline after confirmation and navigates to the library', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    await wrapper.find('[data-testid="pipeline-editor-delete"]').trigger('click')
    await nextTick()
    // delete dialog teleports to body
    expect(document.body.textContent).toContain('Delete Pipeline')

    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Delete')!
    confirm.click()
    await flushPromises()
    await nextTick()

    const del = vi.mocked(api.DELETE).mock.calls[0]
    expect(del[0]).toBe('/api/v1/pipelines/{pipeline_id}')
    wrapper.unmount()
  })

  it('shows a delete failure inline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    ;(api.DELETE as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('delete_denied')))
    await wrapper.find('[data-testid="pipeline-editor-delete"]').trigger('click')
    await nextTick()
    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Delete')!
    confirm.click()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('delete_denied')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('persists the max duration setting on change', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    await wrapper.find('[data-testid="pipeline-editor-max-duration"]').setValue('120')
    await wrapper.find('[data-testid="pipeline-editor-max-duration"]').trigger('change')
    await flushPromises()

    const patch = vi.mocked(api.PATCH).mock.calls.find(
      (c) => bodyField(c[1], 'max_duration_seconds') !== undefined,
    )
    expect(patch).toBeTruthy()
    expect((patch as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { max_duration_seconds: 120 },
    }))
    wrapper.unmount()
  })

  it('sends undefined max duration when the input is cleared or non-positive', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    await wrapper.find('[data-testid="pipeline-editor-max-duration"]').setValue('0')
    await wrapper.find('[data-testid="pipeline-editor-max-duration"]').trigger('change')
    await flushPromises()

    const patch = vi.mocked(api.PATCH).mock.calls.find((c) => bodyHas(c[1], 'max_duration_seconds'))
    expect(patch).toBeTruthy()
    expect((patch as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { max_duration_seconds: undefined },
    }))
    wrapper.unmount()
  })

  it('surfaces a max-duration update failure in the toolbar', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    // Reset first: earlier tests in this describe queue once-implementations
    // on api.PATCH that would otherwise consume this reject.
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('duration_rejected')))
    // setValue already dispatches a change event — the handler runs here.
    await wrapper.find('[data-testid="pipeline-editor-max-duration"]').setValue('99999')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain('Failed to update max duration')
    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain('duration_rejected')
    wrapper.unmount()
  })

  it('renders the autonomy ceiling control with the current value and PATCHes on change', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    // Seed the loaded pipeline with an explicit ceiling so the control has a
    // non-inherit value to render (the default GET mock omits the field).
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementationOnce((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}') && !url.includes('/graph') && !url.includes('/snapshots')) {
        return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline', max_autonomy_level: 'notify_on_complete' }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    await vm.loadPipeline()
    await flushPromises()
    await nextTick()

    const select = ceilingSelect(wrapper)
    expect(select.exists()).toBe(true)
    expect(select.props('modelValue')).toBe('notify_on_complete')

    // setValue on a SELECT sets the value and dispatches change — the handler runs here.
    await chooseCeiling(wrapper, 'fully_autonomous')
    await flushPromises()

    const patch = vi.mocked(api.PATCH).mock.calls.find((c) => bodyHas(c[1], 'max_autonomy_level'))
    expect(patch).toBeTruthy()
    expect((patch as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { max_autonomy_level: 'fully_autonomous' },
    }))
    wrapper.unmount()
  })

  it('reverts the autonomy ceiling select to the persisted value when the PATCH fails', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    // Seed the pipeline with an explicit persisted ceiling and the control at
    // the same value (FAR-1163: a failed PATCH must not leave the rejected
    // value displayed while pipeline.max_autonomy_level stays unchanged).
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline', max_autonomy_level: 'manual_approval' }
    vm.maxAutonomyInput = 'manual_approval'
    await nextTick()

    const select = ceilingSelect(wrapper)
    expect(select.props('modelValue')).toBe('manual_approval')

    // Reset first: earlier tests in this describe queue once-implementations
    // on api.PATCH that would otherwise consume this one (same hygiene as the
    // max-duration failure test above).
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })
    // 422 — ceiling below the pipeline default: the error-return path.
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() =>
      Promise.resolve({ data: null, error: { detail: 'ceiling below default' }, response: { status: 422 } }))

    // setValue on a SELECT sets the value and dispatches change — the handler runs here.
    await chooseCeiling(wrapper, 'fully_autonomous')
    await flushPromises()
    await nextTick()

    expect(select.props('modelValue')).toBe('manual_approval')
    expect(vm.pipeline.max_autonomy_level).toBe('manual_approval')
    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain(
      'Autonomy ceiling cannot be below the pipeline default level',
    )

    // rejection — timeout / network failure: the catch path reverts too.
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('network_down')))
    await chooseCeiling(wrapper, 'notify_on_complete')
    await flushPromises()
    await nextTick()

    expect(select.props('modelValue')).toBe('manual_approval')
    expect(vm.pipeline.max_autonomy_level).toBe('manual_approval')
    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain('network_down')
    wrapper.unmount()
  })

  it('sends null when the autonomy ceiling is cleared (inherit option)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline', max_autonomy_level: 'notify_on_complete' }
    vm.maxAutonomyInput = 'notify_on_complete'
    await nextTick()

    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })

    // '' is the inherit option — it must send null, never the literal ''.
    await chooseCeiling(wrapper, '')
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PATCH).mock.calls.find((c) => bodyHas(c[1], 'max_autonomy_level'))
    expect(patch).toBeTruthy()
    expect((patch as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { max_autonomy_level: null },
    }))
    expect(vm.maxAutonomyInput).toBeNull()
    expect(vm.pipeline.max_autonomy_level).toBeNull()
    wrapper.unmount()
  })

  it('uses the non-422 failure message and reverts to null with no loaded pipeline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    vm.pipeline = null
    vm.maxAutonomyInput = null
    await nextTick()

    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() =>
      Promise.resolve({ data: null, error: { detail: 'server exploded' }, response: { status: 500 } }))

    await chooseCeiling(wrapper, 'fully_autonomous')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain('server exploded')
    expect(ceilingSelect(wrapper).props('modelValue')).toBe('')
    expect(vm.maxAutonomyInput).toBeNull()
    wrapper.unmount()
  })

  it('does not touch a null pipeline after a successful ceiling PATCH', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    vm.pipeline = null
    vm.maxAutonomyInput = null
    await nextTick()

    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })

    await chooseCeiling(wrapper, 'notify_on_complete')
    await flushPromises()
    await nextTick()

    expect(vm.maxAutonomyInput).toBe('notify_on_complete')
    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('reverts to null on a network failure with no loaded pipeline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    vm.pipeline = null
    vm.maxAutonomyInput = null
    await nextTick()

    ;(api.PATCH as ReturnType<typeof vi.fn>).mockReset()
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })
    ;(api.PATCH as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('network_down_2')))

    await chooseCeiling(wrapper, 'notify_on_complete')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="pipeline-editor-save-error"]').text()).toContain('network_down_2')
    expect(ceilingSelect(wrapper).props('modelValue')).toBe('')
    expect(vm.maxAutonomyInput).toBeNull()
    wrapper.unmount()
  })
})

describe('PipelineEditorView — edge properties panel', () => {
  function edgeFixture(overrides: Partial<RawEdgeFixture> = {}): RawEdgeFixture {
    return {
      id: 'edge-1',
      source_node_id: 'node-1',
      target_node_id: 'node-2',
      edge_type: 'normal',
      condition_expression: null,
      hitl_review_config: null,
      ...overrides,
    }
  }

  async function mountWithEdge(edge: RawEdgeFixture) {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawEdges = [edge]
    vm.flowEdges = [{
      id: edge.id,
      source: edge.source_node_id,
      target: edge.target_node_id,
      data: { hitl_review_config: edge.hitl_review_config, edge_type: edge.edge_type },
    }]
    vm.onEdgeClick({ edge: { id: edge.id } })
    await nextTick()
    return wrapper
  }

  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  it('opens the edge panel with source/target and the HITL gate block populated', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: {
        label: 'Review gate',
        description: 'Human review',
        claim_expiry_minutes: 30,
        human_only: true,
        condition: 'status == "ok"',
      },
    }))

    const panel = wrapper.findAll('aside').find((a) => a.text().includes('Edge Properties'))
    expect(panel).toBeTruthy()

    // HITL fields rendered from the stored gate config (values live on the
    // inputs, not in the text content)
    const labelInput = panel!.findAll('input').find((i) => (i.element as HTMLInputElement).value === 'Review gate')
    expect(labelInput).toBeTruthy()
    const conditionInput = panel!.findAll('input').find((i) => (i.element as HTMLInputElement).value === 'status == "ok"')
    expect(conditionInput).toBeTruthy()
    const claimExpiry = panel!.findAll('input[type="number"]').find((i) => Number((i.element as HTMLInputElement).value) === 30)
    expect(claimExpiry).toBeTruthy()
    wrapper.unmount()
  })

  it('shows the check condition fields for an check-condition gate', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: {
        check_condition: { check_name: 'quality', threshold: 0.9, operator: 'gte' },
      },
    }))

    const panel = wrapper.findAll('aside').find((a) => a.text().includes('Edge Properties'))
    const checkName = panel!.findAll('input').find((i) => (i.element as HTMLInputElement).value === 'quality')
    expect(checkName).toBeTruthy()
    const threshold = panel!.findAll('input[type="number"]').find((i) => Number((i.element as HTMLInputElement).value) === 0.9)
    expect(threshold).toBeTruthy()
    wrapper.unmount()
  })

  it('shows the max-iterations field for loop edges and the routing label for llm edges', async () => {
    // Gate-less edges keep their real form state too — the gate-less loop
    // variant is pinned explicitly by the adjacent test.
    const wrapper = await mountWithEdge(edgeFixture({ edge_type: 'loop', max_iterations: 4, hitl_review_config: { label: 'Gate' } }))
    let panel = wrapper.findAll('aside').find((a) => a.text().includes('Edge Properties'))
    const maxIter = panel!.findAll('input[type="number"]').find((i) => Number((i.element as HTMLInputElement).value) === 4)
    expect(maxIter).toBeTruthy()
    wrapper.unmount()

    const wrapper2 = await mountWithEdge(edgeFixture({ edge_type: 'llm', routing_label: 'escalate', hitl_review_config: { label: 'Gate' } }))
    panel = wrapper2.findAll('aside').find((a) => a.text().includes('Edge Properties'))
    const routing = panel!.findAll('input').find((i) => (i.element as HTMLInputElement).value === 'escalate')
    expect(routing).toBeTruthy()
    wrapper2.unmount()
  })

  it('keeps the canvas edge data and the inspector reads in agreement (selection round-trip)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    // The canvas edge comes from the shared projection adapter...
    const wireEdge = edgeFixture({
      edge_type: 'loop',
      condition_expression: '`true`',
      max_iterations: 3,
      hitl_review_config: { label: 'Gate', description: 'Human review' },
    })
    const flowEdge = vm.convertBackendEdge(wireEdge, 0)
    vm.rawEdges = [wireEdge]
    vm.flowEdges = [flowEdge]
    // ...and selecting it still reads the raw wire edge (FAR-2482 moved only
    // the canvas mapping; the inspector's source is unchanged).
    vm.onEdgeClick({ edge: { id: wireEdge.id } })
    await nextTick()

    expect(vm.selectedEdgeData).toStrictEqual(wireEdge)
    // The data wrapper the canvas/EdgeBadges render matches the form state the
    // inspector derived from the same wire edge - no drift between the two.
    expect(flowEdge.data.edge_type).toBe(vm.edgeForm.edge_type)
    expect(flowEdge.data.condition_expression).toBe(vm.edgeForm.condition_expression)
    expect(flowEdge.data.max_iterations).toBe(vm.edgeForm.max_iterations)
    expect(flowEdge.data.routing_label).toBe(vm.edgeForm.routing_label)
    expect(flowEdge.data.hitl_review_config).toBe(wireEdge.hitl_review_config)
    wrapper.unmount()
  })

  it('opens a gate-less loop edge with its real type and iterations (the defaults reset no longer wipes them)', async () => {
    // populateEdgeForm resets to defaults FIRST, then applies the edge's own
    // values — previously the gate-less branch reset after assignment, wiping
    // edge_type/max_iterations so a loop edge with no HITL gate opened as
    // "normal" with 0 iterations, and saving the panel would overwrite the
    // graph edge's type (FAR-631).
    const wrapper = await mountWithEdge(edgeFixture({ edge_type: 'loop', max_iterations: 4 }))
    const vm = editorVm(wrapper)
    expect(vm.selectedEdgeData!.edge_type).toBe('loop')
    // the form carries the edge's actual type and iterations
    expect(vm.edgeForm.edge_type).toBe('loop')
    expect(vm.edgeForm.max_iterations).toBe(4)
    const panel = wrapper.findAll('aside').find((a) => a.text().includes('Edge Properties'))!
    const maxIter = panel.findAll('input[type="number"]').find((i) => Number((i.element as HTMLInputElement).value) === 4)
    expect(maxIter).toBeTruthy()

    // saving keeps the loop type instead of overwriting the graph edge
    // (the save button only renders for gated edges — the gate-less save path
    // is driven at vm level here)
    await vm.saveEdgeConfig()
    await flushPromises()
    await nextTick()
    const patch = vi.mocked(api.PUT).mock.calls[0]
    expect(patch[0]).toBe('/api/v1/pipelines/{pipeline_id}/graph')
    expect(graphBody(patch[1]).edges[0].edge_type).toBe('loop')
    expect(graphBody(patch[1]).edges[0].max_iterations).toBe(4)
    wrapper.unmount()
  })

  it('applies edited loop max_iterations to the save payload (FAR-2457)', async () => {
    // buildEdgePayload spreads the persisted edge; the form values must win for
    // the edge being edited or a user's routing edit is silently reverted.
    const loopWrapper = await mountWithEdge(edgeFixture({
      edge_type: 'loop',
      max_iterations: 2,
      hitl_review_config: { label: 'Gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }))
    const loopVm = editorVm(loopWrapper)
    loopVm.edgeForm.max_iterations = 7
    await loopVm.saveEdgeConfig()
    await flushPromises()
    await nextTick()
    const loopPut = vi.mocked(api.PUT).mock.calls[0]
    expect(graphBody(loopPut[1]).edges[0].max_iterations).toBe(7)
    loopWrapper.unmount()
  })

  it('rejects an llm-typed edge before the wire call (the backend 422s it) (FAR-2457)', async () => {
    // The live endpoint only accepts normal|reject|conditional|loop. A legacy
    // fixture carrying edge_type 'llm' must fail canonical validation locally
    // instead of sending a payload the backend rejects with 422.
    const wrapper = await mountWithEdge(edgeFixture({
      edge_type: 'llm',
      routing_label: 'stale',
      hitl_review_config: { label: 'Gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }))
    const vm = editorVm(wrapper)
    vm.edgeForm.routing_label = 'escalate'
    await vm.saveEdgeConfig()
    await flushPromises()
    await nextTick()

    expect(api.PUT).not.toHaveBeenCalled()
    expect(vm.edgeSaveError).toContain('invalid edge_type')
    wrapper.unmount()
  })

  it('preserves routing metadata and HITL config on a normal edge through save (FAR-2457)', async () => {
    // buildEdgePayload must round-trip fields persisted on any edge kind, not
    // reconstruct them from edge_type — imported snapshots can carry routing
    // metadata on normal edges.
    const hitl = { label: 'Review gate', description: 'Approve the deploy only after a human reviews the plan.' }
    const wrapper = await mountWithEdge(edgeFixture({
      edge_type: 'normal',
      default_target: 'node-2',
      hitl_review_config: hitl,
    }))

    await wrapper.find('[data-testid="pipeline-editor-save-edge"]').trigger('click')
    await flushPromises()
    await nextTick()

    const put = vi.mocked(api.PUT).mock.calls[0]
    const savedEdge = graphBody(put[1]).edges[0]
    expect(savedEdge.edge_type).toBe('normal')
    expect(savedEdge.default_target).toBe('node-2')
    expect(savedEdge.hitl_review_config?.label).toBe('Review gate')
    wrapper.unmount()
  })

  it('normalises legacy source/target/type aliases and defaults edge_type on save (FAR-2457)', async () => {
    // buildEdgePayload's fallbacks keep imported/historical edges that carry
    // only the VueFlow-style `source`/`target`/`type` aliases savable.
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.rawEdges = [{ id: 'legacy-edge', source: 'a', target: 'b', type: 'normal' }]
    ;(api.PUT as ReturnType<typeof vi.fn>).mockClear()

    await vm.saveGraph()

    const savedEdge = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).edges[0]
    expect(savedEdge.source_node_id).toBe('a')
    expect(savedEdge.target_node_id).toBe('b')
    expect(savedEdge.edge_type).toBe('normal')
    expect(savedEdge.source_port).toBe('out')
    expect(savedEdge.target_port).toBe('in')
    wrapper.unmount()
  })

  it('saves the edge config and reloads the graph', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Review gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }))

    const saveEdge = wrapper.find('[data-testid="pipeline-editor-save-edge"]')
    await saveEdge.trigger('click')
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    expect(patch[0]).toBe('/api/v1/pipelines/{pipeline_id}/graph')
    const savedEdge = graphBody(patch[1]).edges[0]
    expect(savedEdge.hitl_review_config?.label).toBe('Review gate')
    expect(savedEdge.edge_type).toBe('normal')
    wrapper.unmount()
  })

  it('blocks the edge save when the HITL gate has no description (FAR-613)', async () => {
    const wrapper = await mountWithEdge(edgeFixture({ hitl_review_config: { label: 'Review gate' } }))
    ;(api.PUT as ReturnType<typeof vi.fn>).mockClear()

    await wrapper.find('[data-testid="pipeline-editor-save-edge"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('HITL gate requires a description')
    expect(vi.mocked(api.PUT).mock.calls.length).toBe(0)
    wrapper.unmount()
  })

  it('blocks the edge save when the HITL gate description is shorter than 20 chars (FAR-613)', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Review gate', description: 'too short' },
    }))
    ;(api.PUT as ReturnType<typeof vi.fn>).mockClear()

    await wrapper.find('[data-testid="pipeline-editor-save-edge"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('HITL gate requires a description')
    expect(vi.mocked(api.PUT).mock.calls.length).toBe(0)
    wrapper.unmount()
  })

  it('shows an edge save failure inline', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Review gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }))
    ;(api.PUT as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('edge_rejected')))
    await wrapper.find('[data-testid="pipeline-editor-save-edge"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('edge_rejected')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  it('clears the selection on a pane click', async () => {
    const wrapper = await mountWithEdge(edgeFixture({ hitl_review_config: { label: 'Review gate' } }))
    ;editorVm(wrapper).onPaneClick()
    await nextTick()
    expect(wrapper.findAll('aside').find((a) => a.text().includes('Edge Properties'))).toBeUndefined()
    wrapper.unmount()
  })

  it('surfaces legacy HITL gates missing descriptions in a dismissible banner (FAR-688)', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Legacy gate', description: 'too short' },
    }))
    const banner = wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('HITL gates are missing descriptions')
    expect(banner.text()).toContain('Gate on edge')

    // Per-kind hint (FAR-688 review fix): an edge violation carries the
    // actionable "open the edge" hint; the node-level API/MCP hint is absent.
    expect(banner.text()).toContain('Open each gate and add one')
    expect(banner.text()).not.toContain('Node-level gates cannot be edited')

    // A FAR-402 HITL node with an empty description is listed as a node issue
    // AND swaps in the node-specific hint (the edge hint stays — the edge
    // violation is still listed).
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'node-9', node_type: 'hitl', hitl_config: {}, label: 'Escalation' }]
    await nextTick()
    const mixedBanner = wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]')
    expect(mixedBanner.text()).toContain('HITL node Escalation')
    expect(mixedBanner.text()).toContain('Node-level gates cannot be edited')
    expect(mixedBanner.text()).toContain('Open each gate and add one')

    // Dismissible — the operator can hide it without leaving the editor.
    await wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner-dismiss"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows only the node-level API/MCP hint when just HITL nodes violate the minimum', async () => {
    // The editor has no hitl_config panel for FAR-402 HITL nodes (documented
    // deferral), so the edge hint ("Open each gate and add one") would be
    // unactionable — a node-only violation must NOT render it.
    const wrapper = await mountWithEdge(edgeFixture())
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'node-9', node_type: 'hitl', hitl_config: {}, label: 'Escalation' }]
    await nextTick()
    const banner = wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('HITL node Escalation')
    expect(banner.text()).toContain('Node-level gates cannot be edited')
    expect(banner.text()).not.toContain('Open each gate and add one')
    wrapper.unmount()
  })

  it('never double-lists a node-level gate whose config is injected onto its outgoing edges', async () => {
    const wrapper = await mountWithEdge(edgeFixture({ id: 'edge-hitl', source_node_id: 'node-9', target_node_id: 'node-2' }))
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'node-9', node_type: 'hitl', hitl_config: { label: 'Gate' }, label: 'Escalation' }]
    vm.rawEdges = [
      { id: 'edge-hitl', source_node_id: 'node-9', target_node_id: 'node-2', hitl_review_config: { label: 'Gate' } },
    ]
    await nextTick()
    const banner = wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('HITL node Escalation')
    expect(banner.text()).not.toContain('Gate on edge')
    wrapper.unmount()
  })

  it('hides the legacy banner when every gate description meets the minimum', async () => {
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Review gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }))
    expect(wrapper.find('[data-testid="pipeline-editor-legacy-hitl-banner"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('accepts a description padded to 20 code points with emoji (code-point length matches the backend)', async () => {
    // 20 emoji are 40 UTF-16 units — a .length check would reject what the
    // backend's Python len() (code points) accepts. FAR-688 unifies the
    // counting on code points.
    const description = '🚀'.repeat(20)
    const wrapper = await mountWithEdge(edgeFixture({
      hitl_review_config: { label: 'Review gate', description },
    }))
    ;(api.PUT as ReturnType<typeof vi.fn>).mockClear()
    await wrapper.find('[data-testid="pipeline-editor-save-edge"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).not.toContain('HITL gate requires a description')
    expect(vi.mocked(api.PUT).mock.calls.length).toBe(1)
    wrapper.unmount()
  })
})

describe('PipelineEditorView — dialogs', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  async function mountWithManualNode() {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-manual',
        node_type: 'manual',
        label: 'Manual Step',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-manual', type: 'manual', data: { label: 'Manual Step', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', model_backend_id: 'mb-1', connector_type_refs: [{ connector_type: 'slack' }], input_schema_id: 's-in', output_schema_id: 's-out' }]
    vm.connectors = [{ id: 'conn-1', name: 'Slack Dev', connector_type_id: 'slack' }]
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Claude', provider: 'anthropic' }]
    vm.schemas = [{ id: 's-in', name: 'Input Schema' }, { id: 's-out', name: 'Output Schema' }]
    vm.onNodeClick({ node: { id: 'node-manual' } })
    await nextTick()
    return wrapper
  }

  it('converts a manual node to an agent through the picker', async () => {
    const wrapper = await mountWithManualNode()
    const vm = editorVm(wrapper)

    await wrapper.find('[data-testid="pipeline-editor-convert-to-agent"]').trigger('click')
    await nextTick()
    expect(vm.showAgentPicker).toBe(true)

    // pick agent + connector via the picker state
    vm.pickerAgentId = 'agent-1'
    vm.pickerConnectorId = 'conn-1'
    await nextTick()
    expect(vm.canConvert).toBe(true)

    await vm.convertToAgent()
    await flushPromises()
    await nextTick()

    const post = vi.mocked(api.POST).mock.calls[0]
    expect(post[0]).toBe('/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent')
    expect(bodyField(post[1], 'agent_id')).toBe('agent-1')
    // FAR-1141: ConnectorBinding now carries `operation` / `dispatch_action`
    // on the wire (previously silently dropped); a converted agent node sends
    // the API defaults explicitly rather than relying on them.
    expect(bodyField(post[1], 'connector_binding')).toEqual({
      type: 'slack',
      instance_id: 'conn-1',
      operation: 'query',
      dispatch_action: 'trigger_run',
    })
    expect(bodyField(post[1], 'model_backend_id')).toBe('mb-1')
    expect(vm.showAgentPicker).toBe(false)
    wrapper.unmount()
  })

  it('shows a conversion failure inline', async () => {
    const wrapper = await mountWithManualNode()
    const vm = editorVm(wrapper)
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('agent_missing')))
    await wrapper.find('[data-testid="pipeline-editor-convert-to-agent"]').trigger('click')
    await nextTick()
    vm.pickerAgentId = 'agent-1'
    vm.pickerConnectorId = 'conn-1'
    await nextTick()
    await vm.convertToAgent()
    await flushPromises()
    await nextTick()
    // the conversion error renders inside the teleported picker dialog
    expect(document.body.textContent).toContain('agent_missing')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  // FAR-3797: openapi-fetch RESOLVES 4xx/5xx as `{ error }`; the conversion
  // must reject that envelope into the picker's error state instead of
  // closing the picker as if the node had been converted.
  it('shows a conversion failure inline when the POST resolves an error envelope', async () => {
    const wrapper = await mountWithManualNode()
    const vm = editorVm(wrapper)
    ;(api.POST as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { type: 'about:blank', title: 'Conflict', status: 409, detail: 'agent_missing' },
      response: { status: 409 },
    })
    await wrapper.find('[data-testid="pipeline-editor-convert-to-agent"]').trigger('click')
    await nextTick()
    vm.pickerAgentId = 'agent-1'
    vm.pickerConnectorId = 'conn-1'
    await nextTick()
    await vm.convertToAgent()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('agent_missing')
    expect(vm.showAgentPicker).toBe(true)
    wrapper.unmount()
  })

  it('reverts an agent node to manual via a snapshot', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        agent_id: 'agent-1',
        label: 'Agent Node',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.snapshots = [{ id: 'snap-1', snapshot_version: 2, tag: 'pre-agent' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-revert-to-manual"]').trigger('click')
    await nextTick()
    expect(vm.showRevertDialog).toBe(true)

    vm.revertSnapshotId = 'snap-1'
    await nextTick()
    await vm.revertToManual()
    await flushPromises()
    await nextTick()

    const post = vi.mocked(api.POST).mock.calls[0]
    expect(post[0]).toBe('/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/revert-to-manual')
    expect(queryOf(post[1])).toEqual({ snapshot_id: 'snap-1' })
    expect(vm.showRevertDialog).toBe(false)
    wrapper.unmount()
  })

  it('shows a revert failure inline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent Node', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('revert_denied')))
    await wrapper.find('[data-testid="pipeline-editor-revert-to-manual"]').trigger('click')
    await nextTick()
    vm.revertSnapshotId = 'snap-1'
    await nextTick()
    await vm.revertToManual()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('revert_denied')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  // FAR-3797: a resolved `{ error }` envelope must keep the revert dialog open
  // and surface the failure instead of closing as if the revert succeeded.
  it('shows a revert failure inline when the POST resolves an error envelope', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent Node', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    ;(api.POST as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { type: 'about:blank', title: 'Conflict', status: 409, detail: 'revert_denied' },
      response: { status: 409 },
    })
    await wrapper.find('[data-testid="pipeline-editor-revert-to-manual"]').trigger('click')
    await nextTick()
    vm.revertSnapshotId = 'snap-1'
    await nextTick()
    await vm.revertToManual()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('revert_denied')
    expect(vm.showRevertDialog).toBe(true)
    wrapper.unmount()
  })

  it('saves a composite from the selected nodes and navigates to the library', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    // with useDataFetch mocked, the graph loaders never run — seed the graph
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent Node', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    await nextTick()
    expect(vm.rawNodes.length).toBeGreaterThan(0)

    // open the Save-as dropdown and pick Composite
    await wrapper.find('[data-testid="pipeline-editor-save-as-template"]').trigger('click')
    await nextTick()
    const compositeItem = wrapper.findAll('button').find((b) => b.text().includes('Composite'))
    await compositeItem!.trigger('click')
    await nextTick()
    expect(vm.showSaveAsComposite).toBe(true)
    // all nodes preselected
    expect(vm.saveAsSelectedNodeIds).toEqual(['node-1'])

    vm.saveAsName = 'My Composite'
    await nextTick()
    await vm.handleSaveAsComposite()
    await flushPromises()
    await nextTick()

    const post = vi.mocked(api.POST).mock.calls[0]
    expect(post[0]).toBe('/api/v1/pipelines/{pipeline_id}/save-as-composite')
    expect(bodyOf(post[1])).toEqual({
      name: 'My Composite',
      description: null,
      selected_node_ids: ['node-1'],
    })
    expect(vm.showSaveAsComposite).toBe(false)
    wrapper.unmount()
  })

  it('shows a save-as-composite failure inline', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    // seed the graph — openSaveAsComposite preselects from rawNodes
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent Node', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    ;(api.POST as ReturnType<typeof vi.fn>).mockReset()
    ;(api.POST as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {}, error: undefined })
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new Error('composite_denied')))

    await wrapper.find('[data-testid="pipeline-editor-save-as-template"]').trigger('click')
    await nextTick()
    const compositeItem = wrapper.findAll('button').find((b) => b.text().includes('Composite'))
    await compositeItem!.trigger('click')
    await nextTick()
    vm.saveAsName = 'My Composite'
    await nextTick()
    await vm.handleSaveAsComposite()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('composite_denied')
    // Dense dialog/panel context: the shared alert renders in its compact density.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(true)
    wrapper.unmount()
  })

  // FAR-3797: a resolved `{ error }` envelope must surface the failure and
  // keep the wizard open instead of navigating to the library as if it saved.
  it('shows a save-as-composite failure inline when the POST resolves an error envelope', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent Node', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.showSaveAsComposite = true
    vm.saveAsName = 'My Composite'
    vm.saveAsSelectedNodeIds = ['node-1']
    await nextTick()
    const pushSpy = vi.spyOn(router, 'push')
    ;(api.POST as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { type: 'about:blank', title: 'Conflict', status: 409, detail: 'composite_denied' },
      response: { status: 409 },
    })
    await vm.handleSaveAsComposite()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('composite_denied')
    expect(vm.showSaveAsComposite).toBe(true)
    expect(pushSpy).not.toHaveBeenCalledWith({ name: 'library' })
    pushSpy.mockRestore()
    wrapper.unmount()
  })
})

// ---------------------------------------------------------------------------
// Coverage-boost tests: target the largest uncovered branches in
// PipelineEditorView.vue (SonarCloud ~77% line coverage, 190 uncovered lines).
// ---------------------------------------------------------------------------

describe('PipelineEditorView — coverage: loading / error / edge cases', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
  })

  it('displays a page error when the graph load fails via pageError ref', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    // Simulate a loadGraph error by setting pageError directly (the mocked
    // useDataFetch never calls the real loaders, so we drive the ref directly).
    vm.pageError = 'graph_unavailable'
    await nextTick()
    expect(wrapper.text()).toContain('graph_unavailable')
    // The toolbar should not render while an error is shown
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(false)
    // The page-level ErrorAlert wires retry to the useDataFetch loader.
    const retryBtn = wrapper.findAll('button').find(b => b.text().trim() === 'Retry')
    expect(retryBtn).toBeTruthy()
    const { __loadMock } = (await import('../composables/useDataFetch')) as unknown as { __loadMock: ReturnType<typeof vi.fn> }
    __loadMock.mockClear()
    await retryBtn!.trigger('click')
    expect(__loadMock).toHaveBeenCalledTimes(1)
    // The full-page alert stays at the default density — compact is opt-in.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).props('compact')).toBe(false)
    wrapper.unmount()
  })

  it('clears nodes and edges when loadGraph returns null data', async () => {
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({ data: null, error: undefined })
      }
      if (url.includes('/api/v1/pipelines/{pipeline_id}')) {
        return Promise.resolve({ data: { id: 'test-pipeline-id', name: 'Test Pipeline' }, error: undefined })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    expect(vm.rawNodes).toEqual([])
    expect(vm.rawEdges).toEqual([])
    expect(vm.flowNodes).toEqual([])
    expect(vm.flowEdges).toEqual([])
    wrapper.unmount()
  })

  it('displays a page error when loadPipeline fails via pageError ref', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    // Simulate a loadPipeline error by setting pageError directly
    vm.pageError = 'pipeline_not_found'
    await nextTick()
    expect(wrapper.text()).toContain('pipeline_not_found')
    expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('triggerRun shows save-graph error in the run dialog when saveGraph fails', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    await wrapper.find('[data-testid="pipeline-editor-run-prompt"]').setValue('go')
    // make saveGraph fail
    ;(api.PUT as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('save_broken'))
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    // the run dialog should show the save failure, not close
    expect(wrapper.find('[data-testid="pipeline-editor-run-prompt"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('save_broken')
    // The run error renders via the shared ErrorAlert (FAR-1669), not a bespoke
    // destructive <div>. retryable=false: a failed run/save-graph action is
    // retried by the dialog's own Run button, so no in-place Retry is offered.
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).exists()).toBe(true)
    expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('triggerRun with empty prompt after confirm sends an empty input_payload', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.rawNodes = [{ id: 'node-1', node_type: 'agent', label: 'Agent', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-run"]').trigger('click')
    await nextTick()
    // first click: empty prompt warns
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('No input provided')
    // second click: proceeds with empty prompt
    await wrapper.find('[data-testid="pipeline-editor-run-submit"]').trigger('click')
    await flushPromises()
    await nextTick()

    const post = vi.mocked(api.POST).mock.calls.find((c) => c[0] === '/api/v1/runs')
    expect(post).toBeTruthy()
    expect((post as unknown[] | undefined)![1]).toEqual(expect.objectContaining({
      body: { pipeline_id: 'test-pipeline-id', input_payload: {} },
    }))
    wrapper.unmount()
  })

  it('addNode appends to both flowNodes and rawNodes with the selected node type', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = []
    vm.flowNodes = []
    await nextTick()

    expect(vm.flowNodes.length).toBe(0)
    // addNode defaults to the newNodeType which is 'agent'
    vm.addNode()
    await nextTick()
    expect(vm.flowNodes.length).toBe(1)
    expect(vm.rawNodes.length).toBe(1)
    expect(vm.rawNodes[0].node_type).toBe('agent')
    expect(vm.flowNodes[0].type).toBe('agent')
    expect(vm.flowNodes[0].data.label).toBeTruthy()
    wrapper.unmount()
  })

  it('syncNodeToFlow propagates label and description changes to the flow node', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'Old Label', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Old Label', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    vm.selectedNodeData!.label = 'New Label'
    vm.selectedNodeData!.description = 'Updated desc'
    vm.syncNodeToFlow()
    await nextTick()

    const fn = vm.flowNodes.find((n) => n.id === 'node-1')
    expect(fn!.data.label).toBe('New Label')
    expect(fn!.data.description).toBe('Updated desc')
    wrapper.unmount()
  })

  it('onPaneClick resets all selections and scope state', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'Agent', description: '', position: { x: 0, y: 0 }, capability_scope: { allowed_tools: ['tool-a'] } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()
    expect(vm.selectedNodeData).toBeTruthy()
    expect(vm.nodeCapabilityScope.allowed_tools).toEqual(['tool-a'])

    vm.onPaneClick()
    await nextTick()
    expect(vm.selectedNodeData).toBeNull()
    expect(vm.selectedEdgeData).toBeNull()
    expect(vm.showSaveAsDropdown).toBe(false)
    expect(vm.nodeCapabilityScope.allowed_connectors).toEqual([])
    expect(vm.nodeCapabilityScope.allowed_tools).toEqual([])
    expect(vm.nodeCapabilityScope.context_scope).toEqual([])
    wrapper.unmount()
  })

  it('warns with the warning-text token when the capability scope names an out-of-scope connector', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        label: 'Agent',
        description: '',
        position: { x: 0, y: 0 },
        agent_id: 'agent-1',
        capability_scope: { allowed_connectors: ['conn-out-of-scope'] },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    const warning = wrapper.find('[data-testid="pipeline-editor-scope-widen-warning"]')
    expect(warning.exists()).toBe(true)
    expect(warning.classes()).toContain('text-warning-text')
    wrapper.unmount()
  })

  it('convertBackendEdge applies loop style for loop edges and llm style for llm edges', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    const loopEdge = vm.convertBackendEdge({ id: 'e1', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'loop', max_iterations: 3 }, 0)
    expect(loopEdge.style.stroke).toBe('#3b82f6')
    expect(loopEdge.style.strokeDasharray).toBe('5,5')
    expect(loopEdge.animated).toBe(true)
    expect(loopEdge.data.max_iterations).toBe(3)

    const llmEdge = vm.convertBackendEdge({ id: 'e2', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'llm', routing_label: 'go' }, 1)
    expect(llmEdge.style.stroke).toBe('#8b5cf6')
    expect(llmEdge.data.routing_label).toBe('go')

    const normalEdge = vm.convertBackendEdge({ id: 'e3', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'normal' }, 2)
    expect(normalEdge.style.stroke).toBe('hsl(var(--muted-foreground)/0.6)')
    expect(normalEdge.animated).toBe(false)
    wrapper.unmount()
  })

  it('saveEdgeConfig with jmespath condition includes condition in the gate config', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'manual', label: 'B', description: '', position: { x: 100, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'A', description: '' } },
      { id: 'node-2', type: 'manual', data: { label: 'B', description: '' } },
    ]
    vm.rawEdges = [{
      id: 'edge-1', source_node_id: 'node-1', target_node_id: 'node-2',
      edge_type: 'normal', condition_expression: null,
      hitl_review_config: { label: 'Gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }]
    vm.flowEdges = [{
      id: 'edge-1', source: 'node-1', target: 'node-2',
      data: { hitl_review_config: { label: 'Gate' }, edge_type: 'normal' },
    }]
    vm.onEdgeClick({ edge: { id: 'edge-1' } })
    await nextTick()

    vm.edgeForm.condition_type = 'jmespath'
    vm.edgeForm.condition = 'status == "approved"'
    await vm.saveEdgeConfig()
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedEdge = graphBody(patch[1]).edges[0]
    expect(savedEdge.hitl_review_config?.condition).toBe('status == "approved"')
    expect(savedEdge.hitl_review_config?.check_condition).toBeUndefined()
    wrapper.unmount()
  })

  it('saveEdgeConfig with check condition type builds check_condition in gate config', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'manual', label: 'B', description: '', position: { x: 100, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'A', description: '' } },
      { id: 'node-2', type: 'manual', data: { label: 'B', description: '' } },
    ]
    vm.rawEdges = [{
      id: 'edge-1', source_node_id: 'node-1', target_node_id: 'node-2',
      edge_type: 'normal', condition_expression: null,
      hitl_review_config: { label: 'Gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }]
    vm.flowEdges = [{
      id: 'edge-1', source: 'node-1', target: 'node-2',
      data: { hitl_review_config: { label: 'Gate' }, edge_type: 'normal' },
    }]
    vm.onEdgeClick({ edge: { id: 'edge-1' } })
    await nextTick()

    vm.edgeForm.condition_type = 'check'
    vm.edgeForm.check_name = 'quality_check'
    vm.edgeForm.check_threshold = 0.9
    vm.edgeForm.check_operator = 'gte'
    await vm.saveEdgeConfig()
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedEdge = graphBody(patch[1]).edges[0]
    expect(savedEdge.hitl_review_config?.check_condition).toEqual({
      check_name: 'quality_check',
      threshold: 0.9,
      operator: 'gte',
    })
    expect(savedEdge.hitl_review_config?.condition).toBeUndefined()
    wrapper.unmount()
  })

  it('saveEdgeConfig with condition_type none omits condition and check_condition', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'manual', label: 'B', description: '', position: { x: 100, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'A', description: '' } },
      { id: 'node-2', type: 'manual', data: { label: 'B', description: '' } },
    ]
    vm.rawEdges = [{
      id: 'edge-1', source_node_id: 'node-1', target_node_id: 'node-2',
      edge_type: 'normal', condition_expression: null,
      hitl_review_config: { label: 'Gate', description: 'Approve the deploy only after a human reviews the plan.' },
    }]
    vm.flowEdges = [{
      id: 'edge-1', source: 'node-1', target: 'node-2',
      data: { hitl_review_config: { label: 'Gate' }, edge_type: 'normal' },
    }]
    vm.onEdgeClick({ edge: { id: 'edge-1' } })
    await nextTick()

    vm.edgeForm.condition_type = 'none'
    await vm.saveEdgeConfig()
    await flushPromises()
    await nextTick()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedEdge = graphBody(patch[1]).edges[0]
    expect(savedEdge.hitl_review_config?.condition).toBeUndefined()
    expect(savedEdge.hitl_review_config?.check_condition).toBeUndefined()
    wrapper.unmount()
  })

  it('retryPolicyError surfaces when granular mode has events but zero max retries', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    ;editorVm(wrapper).pipeline = { retry_policy: { on: ['failure'], max_retries: 2 } }
    ;editorVm(wrapper).syncRetryPolicyFromPipeline()
    await nextTick()
    const vm = editorVm(wrapper)

    vm.retryPolicyMode = 'specific'
    vm.retryPolicyEvents = ['failure']
    vm.retryPolicyMaxRetries = 0
    await vm.saveRetryPolicy()
    await flushPromises()
    await nextTick()

    expect(vm.retryPolicyError).toBeTruthy()
    // With zero max_retries and events selected, the error is about max retries
    expect(vm.retryPolicyError).toContain('Max retries')
    // should NOT have called the API
    expect(
      vi.mocked(api.PATCH).mock.calls.filter(
        (c) => (c[0] as string).includes('retry_policy') || bodyField(c[1], 'retry_policy') !== undefined,
      ).length,
    ).toBe(0)
    wrapper.unmount()
  })

  it('nodeCommandFields returns null fields for sandbox_agent with all-empty commands', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    const result = vm.nodeCommandFields({
      node_type: 'sandbox_agent',
      agent_commands: ['  ', ''],
      commands_concatenation_string: ' && ',
    })
    expect(result.agent_commands).toBeNull()
    expect(result.commands_concatenation_string).toBeNull()
    wrapper.unmount()
  })

  it('nodeCommandFields returns empty object for non-sandbox nodes', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    const result = vm.nodeCommandFields({
      node_type: 'agent',
      agent_commands: ['cmd-a'],
    })
    expect(result).toEqual({})
    wrapper.unmount()
  })

  it('saveGraph syncs parameter_set_id and overrides into the node payload', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    vm.selectedNodeParamSetId = 'ps-1'
    vm.selectedNodeOverrides = { temperature: 0.5 }
    await vm.saveGraph()
    await flushPromises()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedNode = graphBody(patch[1]).nodes[0]
    expect(savedNode.parameter_set_id).toBe('ps-1')
    expect(savedNode.parameter_overrides).toEqual({ temperature: 0.5 })
    wrapper.unmount()
  })

  it('saveGraph clears parameter_set_id when no set is selected', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'Agent', description: '', position: { x: 0, y: 0 }, parameter_set_id: 'old-set' },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // deselect param set
    vm.selectedNodeParamSetId = undefined
    vm.selectedNodeOverrides = {}
    await vm.saveGraph()
    await flushPromises()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedNode = graphBody(patch[1]).nodes[0]
    expect(savedNode.parameter_set_id).toBeNull()
    expect(savedNode.parameter_overrides).toBeNull()
    wrapper.unmount()
  })

  it('saveGraph includes loop max_iterations and conditional edges', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'manual', label: 'B', description: '', position: { x: 100, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'A', description: '' } },
      { id: 'node-2', type: 'manual', data: { label: 'B', description: '' } },
    ]
    vm.rawEdges = [
      { id: 'e1', source_node_id: 'node-1', target_node_id: 'node-2', edge_type: 'loop', max_iterations: 5, condition_expression: null, hitl_review_config: null },
      { id: 'e2', source_node_id: 'node-2', target_node_id: 'node-1', edge_type: 'conditional', condition_expression: 'status == "ok"', hitl_review_config: null },
    ]
    await vm.saveGraph()
    await flushPromises()

    const patch = vi.mocked(api.PUT).mock.calls[0]
    const savedEdges = graphBody(patch[1]).edges
    const loopEdge = savedEdges.find((e) => e.id === 'e1')
    expect(loopEdge!.edge_type).toBe('loop')
    expect(loopEdge!.max_iterations).toBe(5)
    const conditionalEdge = savedEdges.find((e) => e.id === 'e2')
    expect(conditionalEdge!.edge_type).toBe('conditional')
    expect(conditionalEdge!.condition_expression).toBe('status == "ok"')
    wrapper.unmount()
  })

  it('retry policy Escape key closes the panel', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()

    await wrapper.find('[data-testid="pipeline-editor-retry-policy-toggle"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]').exists()).toBe(true)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await nextTick()
    expect(wrapper.find('[data-testid="pipeline-editor-retry-policy-panel"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('saveAsNewParamSet returns early when no schema is found', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-no-schema', label: 'A', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'A', description: '' } }]
    vm.agents = [{ id: 'agent-no-schema', name: 'No Schema Agent' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // prompt is mocked to return null (user cancels)
    vi.stubGlobal('prompt', vi.fn().mockReturnValue(null))
    const callsBefore = vi.mocked(api.POST).mock.calls.length
    await vm.saveAsNewParamSet()
    vi.unstubAllGlobals()
    expect(vi.mocked(api.POST).mock.calls.length).toBe(callsBefore)
    wrapper.unmount()
  })

  it('onParamSetChange clears overrides when deselecting a set', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.selectedNodeParamSetId = 'ps-1'
    vm.selectedNodeOverrides = { temperature: 0.5 }
    vm.onParamSetChange()
    await nextTick()
    // selecting a set populates overrides from the paramSets array
    // but since paramSets is empty, overrides get spread from undefined
    expect(vm.selectedNodeOverrides).toEqual({})

    // now deselect
    vm.selectedNodeParamSetId = undefined
    vm.selectedNodeOverrides = { key: 'val' }
    vm.onParamSetChange()
    await nextTick()
    expect(vm.selectedNodeOverrides).toEqual({})
    wrapper.unmount()
  })

  it('renders every node-override AppSelect and maps the null/undefined sentinels', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    vm.agents = [{ id: 'agent-1', parameter_schema_id: 'pschema-1' }]
    vm.paramSchemas = [{
      id: 'pschema-1',
      name: 'Param Schema',
      parameters: [
        { name: 'flag', type: 'boolean', label: 'Flag' },
        { name: 'choice', type: 'select', options: ['a', 'b'] },
        { name: 'choice_empty', type: 'select' },
        { name: 'mb', type: 'model_backend_ref' },
        { name: 'out', type: 'schema_ref' },
        { name: 'text', type: 'string', label: 'Text' },
        { name: 'notes', type: 'string', label: 'Notes', multiline: true },
        { name: 'count', type: 'number', label: 'Count' },
      ],
    }]
    vm.paramSets = [{ id: 'set-1', name: 'Set One', parameter_schema_id: 'pschema-1', values: {} }]
    // Three backends cover display_name, name, and the shortId fallback.
    vm.modelBackends = [
      { id: 'mb-display', display_name: 'Display Name' },
      { id: 'mb-name', name: 'Named Backend' },
      { id: 'mb-shortid' },
    ]
    // Two schemas cover the name and shortId fallback.
    vm.schemas = [
      { id: 'schema-named', name: 'Named Schema' },
      { id: 'schema-shortonly' },
    ]

    vm.rawNodes = [{
      id: 'node-1',
      node_type: 'agent',
      agent_id: 'agent-1',
      label: 'Agent',
      description: '',
      position: { x: 0, y: 0 },
      parameter_set_id: 'set-1',
      parameter_overrides: {
        flag: true,
        choice: 'a',
        choice_empty: 'b',
        mb: 'mb-display',
        out: 'schema-named',
        text: 'seed',
        notes: 'seed notes',
        count: 5,
        // A non-storable wire entry must never reach the typed override map.
        dropped: { nested: true },
      },
    }]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent', description: '' } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    const overrideSelect = (key: string) => wrapper
      .findAllComponents({ name: 'Select' })
      .find((component) => component.props('inputId') === `pipelineeditorview-override-${key}`)

    for (const key of ['flag', 'choice', 'choice_empty', 'mb', 'out']) {
      expect(overrideSelect(key), `expected an override AppSelect for "${key}"`).toBeDefined()
    }

    // The option lists exercise the ref fallbacks: display_name, name, shortId;
    // schema name vs shortId; and select options present vs absent.
    const mbOptions = overrideSelect('mb')!.props('options') as Array<{ value: string; label: string }>
    expect(mbOptions.map((o) => o.label)).toEqual(expect.arrayContaining(['Display Name', 'Named Backend']))
    expect(mbOptions.find((o) => o.value === 'mb-shortid')!.label).toBeTruthy()
    const outOptions = overrideSelect('out')!.props('options') as Array<{ value: string; label: string }>
    expect(outOptions.map((o) => o.label)).toContain('Named Schema')
    expect(outOptions.find((o) => o.value === 'schema-shortonly')!.label).toBeTruthy()
    expect((overrideSelect('choice')!.props('options') as unknown[])).toHaveLength(3)
    expect((overrideSelect('choice_empty')!.props('options') as unknown[])).toHaveLength(1)

    // A null selection from the control is the "no override" sentinel: it maps
    // back to undefined in the node payload shape, and a real value passes through.
    overrideSelect('flag')!.vm.$emit('update:modelValue', null)
    await nextTick()
    expect(vm.selectedNodeOverrides.flag).toBeUndefined()
    overrideSelect('flag')!.vm.$emit('update:modelValue', true)
    await nextTick()
    expect(vm.selectedNodeOverrides.flag).toBe(true)

    // A real value from each remaining control type passes through unchanged
    // (this also executes each control's update handler).
    overrideSelect('choice')!.vm.$emit('update:modelValue', 'a')
    await nextTick()
    expect(vm.selectedNodeOverrides.choice).toBe('a')
    overrideSelect('mb')!.vm.$emit('update:modelValue', 'mb-name')
    await nextTick()
    expect(vm.selectedNodeOverrides.mb).toBe('mb-name')
    overrideSelect('out')!.vm.$emit('update:modelValue', 'schema-named')
    await nextTick()
    expect(vm.selectedNodeOverrides.out).toBe('schema-named')

    // A non-storable value emitted by a control is dropped, not stored.
    overrideSelect('choice')!.vm.$emit('update:modelValue', { not: 'storable' })
    await nextTick()
    expect(vm.selectedNodeOverrides.choice).toBe('a')

    // FAR-3175: the text and number controls write through typed accessors, so
    // each keeps its own runtime kind and reads back without coercion.
    await wrapper.find('#pipelineeditorview-override-text').setValue('typed text')
    await nextTick()
    expect(vm.selectedNodeOverrides.text).toBe('typed text')

    const notesTextarea = wrapper.find('#pipelineeditorview-override-notes')
    await notesTextarea.setValue('line one\nline two')
    await nextTick()
    expect(vm.selectedNodeOverrides.notes).toBe('line one\nline two')
    expect((notesTextarea.element as HTMLTextAreaElement).value).toBe('line one\nline two')

    const countInput = wrapper.find('#pipelineeditorview-override-count')
    await countInput.setValue('12')
    await nextTick()
    expect(vm.selectedNodeOverrides.count).toBe(12)
    expect((countInput.element as HTMLInputElement).value).toBe('12')

    // A boolean in a text slot and an unset slot both read back as empty.
    vm.selectedNodeOverrides = { ...vm.selectedNodeOverrides, text: true, count: undefined }
    await nextTick()
    expect((wrapper.find('#pipelineeditorview-override-text').element as HTMLInputElement).value).toBe('')
    expect((wrapper.find('#pipelineeditorview-override-count').element as HTMLInputElement).value).toBe('')
    vm.selectedNodeOverrides = { ...vm.selectedNodeOverrides, text: 'typed text', count: 5 }
    await nextTick()

    // The non-storable wire entry was dropped when the overrides were loaded.
    expect(vm.selectedNodeOverrides.dropped).toBeUndefined()

    // An input event whose target is not an element is ignored, never thrown.
    const foreignEvent = new Event('input')
    Object.defineProperty(foreignEvent, 'target', { value: document.createTextNode('x') })
    ;(notesTextarea.element as HTMLTextAreaElement).dispatchEvent(foreignEvent)
    await nextTick()
    expect(vm.selectedNodeOverrides.notes).toBe('line one\nline two')

    // Selecting a set id that no longer exists narrows an absent map to {}.
    vm.selectedNodeParamSetId = 'missing-set'
    vm.onParamSetChange()
    expect(vm.selectedNodeOverrides).toEqual({})

    // Re-render with nullish override values so each `?? null` binding takes its
    // right-hand arm as well as the non-null left arm exercised above.
    vm.selectedNodeOverrides = { flag: undefined, choice: undefined, choice_empty: undefined, mb: undefined, out: undefined }
    await nextTick()
    expect(overrideSelect('flag')!.props('modelValue')).toBeNull()

    // The editor-chrome controls also narrow a cleared (null) selection to ''.
    await vm.updateMaxAutonomyLevel(null)
    await vm.updateMaxAutonomyLevel('manual_approval')
    await vm.updateOwnerTeam(null)
    await vm.updateOwnerTeam('team-1')
    await vm.updateEnvironmentProfile(null)
    await vm.updateEnvironmentProfile('profile-1')

    // onParamSetChange: an omitted argument keeps the current selection, null
    // clears it, and a set id selects it.
    vm.selectedNodeParamSetId = 'set-1'
    vm.onParamSetChange(undefined)
    expect(vm.selectedNodeParamSetId).toBe('set-1')
    vm.onParamSetChange(null)
    expect(vm.selectedNodeParamSetId).toBeUndefined()
    vm.onParamSetChange('set-1')
    expect(vm.selectedNodeParamSetId).toBe('set-1')

    wrapper.unmount()
  })

  it('does not load lifecycle maps in Alpha', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    expect('loadLifecycleMaps' in editorVm(wrapper)).toBe(false)
    expect('linkedLifecycleMaps' in editorVm(wrapper)).toBe(false)
    expect(useApiFns.get).not.toHaveBeenCalledWith(expect.stringContaining('/lifecycle-maps'))
    wrapper.unmount()
  })

  it('handleDelete navigates to library after successful deletion', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const pushSpy = vi.spyOn(router, 'push')

    await wrapper.find('[data-testid="pipeline-editor-delete"]').trigger('click')
    await nextTick()
    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Delete')!
    confirm.click()
    await flushPromises()
    await nextTick()

    expect(vi.mocked(api.DELETE)).toHaveBeenCalled()
    expect(pushSpy).toHaveBeenCalledWith({ name: 'library' })
    wrapper.unmount()
  })

  it('handleRename fails silently when name is empty or whitespace', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test Pipeline' }
    await nextTick()

    await wrapper.find('[data-testid="pipeline-editor-rename"]').trigger('click')
    await nextTick()
    const input = document.querySelector<HTMLInputElement>('#pipelineeditorview-field-1')!
    input.value = '   '
    input.dispatchEvent(new Event('input'))
    await nextTick()
    const callsBefore = vi.mocked(api.PATCH).mock.calls.length
    const confirm = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Save')!
    confirm.click()
    await flushPromises()
    await nextTick()
    // no PATCH call because name is blank
    expect(vi.mocked(api.PATCH).mock.calls.length).toBe(callsBefore)
    wrapper.unmount()
  })

  it('showSaveAsDropdown toggles open and closed', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'n1', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } }]
    await nextTick()

    expect(vm.showSaveAsDropdown).toBe(false)
    await wrapper.find('[data-testid="pipeline-editor-save-as-template"]').trigger('click')
    await nextTick()
    expect(vm.showSaveAsDropdown).toBe(true)
    // clicking again closes it
    await wrapper.find('[data-testid="pipeline-editor-save-as-template"]').trigger('click')
    await nextTick()
    expect(vm.showSaveAsDropdown).toBe(false)
    wrapper.unmount()
  })

  it('convertBackendNode handles router and hitl node types', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    const routerNode = vm.convertBackendNode({ id: 'r1', node_type: 'router', label: 'Router', description: 'route', position: { x: 50, y: 50 } })
    expect(routerNode.type).toBe('router')
    expect(routerNode.data.label).toBe('Router')

    const hitlNode = vm.convertBackendNode({ id: 'h1', node_type: 'hitl', label: 'HITL', description: 'gate', position: { x: 100, y: 100 } })
    expect(hitlNode.type).toBe('hitl')
    expect(hitlNode.data.label).toBe('HITL')

    // prototype-key node types must NOT resolve to an inherited
    // Object.prototype member — they fall through to the generic agent node
    // exactly as the original ternary chain did.
    const ctorNode = vm.convertBackendNode({ id: 'c1', node_type: 'constructor', label: 'C', description: '', position: { x: 0, y: 0 } })
    expect(ctorNode.type).toBe('agent')
    const toStringNode = vm.convertBackendNode({ id: 't1', node_type: 'toString', label: 'T', description: '', position: { x: 0, y: 0 } })
    expect(toStringNode.type).toBe('agent')

    // fallback label when label is empty
    const unlabeled = vm.convertBackendNode({ id: 'u1', node_type: 'agent', label: '', description: '', position: { x: 0, y: 0 } })
    expect(unlabeled.data.label).toContain('u1')
    wrapper.unmount()
  })

  it('displays sandbox_agent node properties: stall_timeout, heartbeat, watch_log, env_vars, context_files, agent_prompt', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        agent_id: 'agent-1',
        template_id: 'opencode',
        agent_commands: [],
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
        stall_timeout_seconds: 120,
        enable_heartbeat: false,
        watch_log_path: '/tmp/output.log',
        stdout_percentage_delta: 15,
        watch_globs: ['*.log', 'output.txt'],
        env_vars: { API_KEY: 'sk-xxx', DEBUG: 'true' },
        context_files: { '/home/user/notes.txt': 'Some notes content', '/home/user/config.json': '{"key":"val"}' },
        agent_prompt: 'You are a helpful assistant that writes code. Please follow the instructions carefully and produce clean, well-structured output.',
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', model_backend_id: 'mb-1' }]
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Claude', provider: 'anthropic' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // stall timeout displayed
    expect(wrapper.find('[data-testid="pipeline-editor-stall-timeout-label"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-stall-timeout-value"]').text()).toContain('120')

    // heartbeat disabled
    expect(wrapper.find('[data-testid="pipeline-editor-heartbeat-label"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-heartbeat-value"]').text()).toContain('Disabled')

    // watch log path
    expect(wrapper.find('[data-testid="pipeline-editor-watch-log-path-label"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-watch-log-path-value"]').text()).toContain('/tmp/output.log')

    // stdout delta
    expect(wrapper.find('[data-testid="pipeline-editor-stdout-delta-label"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-stdout-delta-value"]').text()).toContain('15')

    // watch globs
    expect(wrapper.find('[data-testid="pipeline-editor-watch-globs-label"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-watch-globs-value"]').text()).toContain('*.log')

    // env vars keys displayed
    expect(wrapper.text()).toContain('API_KEY')
    expect(wrapper.text()).toContain('DEBUG')

    // context files displayed
    expect(wrapper.text()).toContain('/home/user/notes.txt')
    expect(wrapper.text()).toContain('bytes')

    // agent prompt (truncated at 300 chars)
    expect(wrapper.text()).toContain('You are a helpful assistant')
    wrapper.unmount()
  })

  it('exposes the single_pr_per_run flag on sandbox nodes and saves it in the payload (FAR-1273)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'sandbox_agent',
        agent_id: 'agent-1',
        template_id: 'opencode',
        agent_commands: [],
        label: 'Sandbox',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Sandbox', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', model_backend_id: 'mb-1' }]
    vm.modelBackends = [{ id: 'mb-1', display_name: 'Claude', provider: 'anthropic' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // the flag is surfaced with a label and help text (i18n, no hardcoded string)
    expect(wrapper.find('[data-testid="pipeline-editor-single-pr-per-run-label"]').exists()).toBe(true)
    const valueRegion = wrapper.find('[data-testid="pipeline-editor-single-pr-per-run-value"]')
    expect(valueRegion.exists()).toBe(true)
    expect(valueRegion.text()).toContain('gh pr create')

    const toggle = wrapper.find('[data-testid="pipeline-editor-single-pr-per-run-toggle"]')
    expect(toggle.exists()).toBe(true)
    // a legacy node with no stored flag reads as unchecked
    expect((toggle.element as HTMLInputElement).checked).toBe(false)

    await toggle.setValue(true)
    expect(vm.rawNodes[0].single_pr_per_run).toBe(true)

    await vm.saveGraph()
    const savedNode = graphBody(vi.mocked(api.PUT).mock.calls[0][1]).nodes[0]
    expect(savedNode.single_pr_per_run).toBe(true)
    wrapper.unmount()
  })

  it('single_pr_per_run getter/setter are safe with no node selected (FAR-1273)', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)

    // The toggle only renders for a selected sandbox node, but the computed
    // must not throw if read or written before a node is selected: a legacy
    // graph with no selection reads as unchecked, and the setter is a no-op.
    expect(vm.selectedNodeData).toBeNull()
    expect(vm.singlePrPerRun).toBe(false)
    vm.singlePrPerRun = true
    expect(vm.selectedNodeData).toBeNull()
    expect(vm.singlePrPerRun).toBe(false)
    wrapper.unmount()
  })

  it('displays read-only commands for a non-sandbox node that has agent_commands', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      {
        id: 'node-1',
        node_type: 'agent',
        agent_id: 'agent-1',
        agent_commands: ['echo hello', 'ls -la'],
        commands_concatenation_string: ' && ',
        label: 'Agent Node',
        description: '',
        position: { x: 0, y: 0 },
      },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'Agent Node', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // Read-only commands block should show
    expect(wrapper.find('[data-testid="pipeline-editor-node-commands-readonly"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('echo hello')
    expect(wrapper.text()).toContain('ls -la')
    expect(wrapper.text()).toContain('&&')
    wrapper.unmount()
  })

  it('does not expose lifecycle-map state for maps with no stages', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()

    expect(editorVm(wrapper).linkedLifecycleMaps).toBeUndefined()
    wrapper.unmount()
  })

  it('loadFolders assigns a bare array response (the real endpoint contract)', async () => {
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([{ id: 'f-1', name: 'Prod', parent_id: null }])
      return Promise.resolve({ items: [] })
    })
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    await vm.loadFolders()
    await flushPromises()
    expect(vm.folders).toEqual([{ id: 'f-1', name: 'Prod', parent_id: null }])
    wrapper.unmount()
  })

  it('loadFolders rejects a { items: [...] } envelope instead of coercing it', async () => {
    // /api/v1/pipeline-folders returns a BARE array (backend `list[FolderResponse]`,
    // generated contract `FolderResponse[]`). The { items } tolerance this view
    // carried was copy-paste from loadLifecycleMaps (which genuinely returns an
    // envelope). A non-array must not be coerced to [] and must surface.
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve({ items: [{ id: 'f-1', name: 'Prod', parent_id: null }] })
      return Promise.resolve({ items: [] })
    })
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)
      await vm.loadFolders()
      await flushPromises()
      expect(vm.folders).toEqual([])
      expect(consoleError).toHaveBeenCalled()
      wrapper.unmount()
    } finally {
      consoleError.mockRestore()
    }
  })

  it('loadFolders leaves the list intact and surfaces a [null] element instead of crashing the render', async () => {
    // Array.isArray([null]) is true, so the old `Array.isArray(response) ? response : ...`
    // stored [null]; the folderPath computed then did folders.find(f => f.id ...)
    // and threw "Cannot read properties of null (reading 'id')" on every render.
    // Seed a NON-EMPTY valid list first: an empty list is the view's initial
    // value, so asserting [] after a bad shape proves nothing about "leaves the
    // list intact" — those assertions would pass even if loadFolders blanked
    // `folders` on a bad response.
    const seededFolders = [{ id: 'f1', name: 'Root', parent_id: null }]
    let foldersResponse: unknown = seededFolders
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve(foldersResponse)
      return Promise.resolve({ items: [] })
    })
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)
      // A successful load of the non-empty list, so "intact" has something to
      // preserve.
      await vm.loadFolders()
      await flushPromises()
      expect(vm.folders).toEqual(seededFolders)
      // The NEXT fetch resolves a bad shape ([null]).
      foldersResponse = [null]
      await vm.loadFolders()
      await flushPromises()
      // The previously-loaded list SURVIVES a bad response (the literal claim
      // in this test's name).
      expect(vm.folders).toEqual(seededFolders)
      expect(consoleError).toHaveBeenCalled()
      // Re-render the toolbar (where folderPath is read) to prove no crash.
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-editor-toolbar"]').exists()).toBe(true)
      wrapper.unmount()
    } finally {
      consoleError.mockRestore()
    }
  })

  it('surfaces a bad folder-list shape as a retryable, non-dismissible alert with no breakpoint gate', async () => {
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve({ items: [{ id: 'f-1', name: 'Prod', parent_id: null }] })
      return Promise.resolve({ items: [] })
    })
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)
      // Seed a valid list first so "left intact" has something to preserve.
      const seededFolders = [{ id: 'f-0', name: 'Kept', parent_id: null }]
      vm.folders = seededFolders
      await vm.loadFolders()
      await flushPromises()
      await nextTick()

      const alert = wrapper.find('[data-testid="pipeline-editor-folder-error"]')
      expect(alert.exists()).toBe(true)
      expect(alert.attributes('role')).toBe('alert')
      expect(alert.text()).toContain('The server returned an invalid folder list.')
      // Recoverable: retry re-invokes the loader.
      expect(alert.find('[data-testid="error-alert-retry"]').exists()).toBe(true)
      // Not dismissible: dismissing would strand a degraded breadcrumb with no
      // retry until reload.
      expect(alert.find('[data-testid="error-alert-dismiss"]').exists()).toBe(false)
      // NO breakpoint gate. The sibling list views are md:hidden only because
      // they also render FolderTree, whose own alert owns >=md; this view
      // renders no FolderTree, so a gate here would hide the failure on
      // desktop — exactly where the bug occurs.
      expect(alert.classes()).not.toContain('md:hidden')
      // A bad shape is never coerced to [] — the previous list survives.
      expect(vm.folders).toEqual(seededFolders)
      wrapper.unmount()
    } finally {
      consoleError.mockRestore()
    }
  })

  it('surfaces a network folder-list failure with the API error text', async () => {
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.reject(new Error('folder backend down'))
      return Promise.resolve({ items: [] })
    })
    const consoleWarn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)
      await vm.loadFolders()
      await flushPromises()
      await nextTick()

      const alert = wrapper.find('[data-testid="pipeline-editor-folder-error"]')
      expect(alert.exists()).toBe(true)
      expect(alert.text()).toContain('folder backend down')
      expect(alert.find('[data-testid="error-alert-retry"]').exists()).toBe(true)
      expect(alert.find('[data-testid="error-alert-dismiss"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      consoleWarn.mockRestore()
    }
  })

  it('updates the folder-error message when a retry fails differently', async () => {
    let foldersResponse: () => Promise<unknown> = () =>
      Promise.resolve({ items: [{ id: 'f-1', name: 'Prod', parent_id: null }] })
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return foldersResponse()
      return Promise.resolve({ items: [] })
    })
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const consoleWarn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)
      const folderCalls = () =>
        useApiFns.get.mock.calls.filter(c => String(c[0]).includes('/pipeline-folders')).length

      // First attempt: a bad shape.
      await vm.loadFolders()
      await flushPromises()
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-editor-folder-error"]').text()).toContain(
        'The server returned an invalid folder list.',
      )

      // The retry fails DIFFERENTLY (the network path) — the message must
      // track the latest failure, not stay frozen at the first one.
      foldersResponse = () => Promise.reject(new Error('folder backend down'))
      const before = folderCalls()
      await wrapper
        .find('[data-testid="pipeline-editor-folder-error"] [data-testid="error-alert-retry"]')
        .trigger('click')
      await flushPromises()
      await nextTick()

      expect(folderCalls()).toBe(before + 1)
      const alertAfter = wrapper.find('[data-testid="pipeline-editor-folder-error"]')
      expect(alertAfter.exists()).toBe(true)
      expect(alertAfter.text()).toContain('folder backend down')
      expect(alertAfter.text()).not.toContain('The server returned an invalid folder list.')
      wrapper.unmount()
    } finally {
      consoleError.mockRestore()
      consoleWarn.mockRestore()
    }
  })

  it('clears the folder-error alert after a successful retry', async () => {
    // Recovery path for the editor's folder-error surface: the load fails (the
    // alert is visible), then Retry SUCCEEDS. loadFolders clears folderError on
    // entry, so the alert unmounts and the recovered list is stored.
    const recovered = [{ id: 'f-1', name: 'Prod', parent_id: null }]
    let foldersResponse: () => Promise<unknown> = () =>
      Promise.reject(new Error('folder backend down'))
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return foldersResponse()
      return Promise.resolve({ items: [] })
    })
    const consoleWarn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      router.push('/pipelines/test-pipeline-id/editor')
      await router.isReady()
      const wrapper = await mountEditorLoaded()
      const vm = editorVm(wrapper)

      // First attempt fails — the alert is visible.
      await vm.loadFolders()
      await flushPromises()
      await nextTick()
      expect(wrapper.find('[data-testid="pipeline-editor-folder-error"]').exists()).toBe(true)

      // The retry succeeds — the fetch is re-invoked, the alert clears.
      foldersResponse = () => Promise.resolve(recovered)
      await wrapper
        .find('[data-testid="pipeline-editor-folder-error"] [data-testid="error-alert-retry"]')
        .trigger('click')
      await flushPromises()
      await nextTick()

      expect(vm.folders).toEqual(recovered)
      expect(wrapper.find('[data-testid="pipeline-editor-folder-error"]').exists()).toBe(false)
      wrapper.unmount()
    } finally {
      consoleWarn.mockRestore()
    }
  })

  it('onParamSetChange selects a set and populates overrides', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'A', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'A', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', parameter_schema_id: 'ps-1' }]
    vm.paramSchemas = [{ id: 'ps-1', name: 'Temperature Schema', parameters: [{ name: 'temperature', label: 'Temperature', type: 'number' }] }]
    vm.paramSets = [{ id: 'set-1', parameter_schema_id: 'ps-1', name: 'Creative', values: { temperature: 0.9 } }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()

    // Select a param set
    vm.selectedNodeParamSetId = 'set-1'
    vm.onParamSetChange()
    await nextTick()

    expect(vm.selectedNodeOverrides).toEqual({ temperature: 0.9 })
    expect(vm.selectedNodeData?.parameter_set_id).toBe('set-1')
    expect(vm.selectedNodeData?.parameter_overrides).toEqual({ temperature: 0.9 })
    wrapper.unmount()
  })

  it('saveAsNewParamSet creates a new param set when prompt returns a name', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'A', description: '', position: { x: 0, y: 0 } },
    ]
    vm.flowNodes = [{ id: 'node-1', type: 'agent', data: { label: 'A', description: '' } }]
    vm.agents = [{ id: 'agent-1', name: 'Agent One', parameter_schema_id: 'ps-1' }]
    vm.paramSchemas = [{ id: 'ps-1', name: 'Temp Schema' }]
    vm.onNodeClick({ node: { id: 'node-1' } })
    await nextTick()
    vm.selectedNodeOverrides = { temperature: 0.7 }
    await nextTick()

    // Mock prompt to return a name
    vi.stubGlobal('prompt', vi.fn().mockReturnValue('Creative Preset'))
    await vm.saveAsNewParamSet()
    await flushPromises()
    vi.unstubAllGlobals()

    // POST was called to create the set
    const postCalls = vi.mocked(api.POST).mock.calls
    const createCall = postCalls.find((c) => String(c[0]).includes('/sets'))
    expect(createCall).toBeTruthy()
    expect(bodyField(createCall![1], 'name')).toBe('Creative Preset')
    wrapper.unmount()
  })

  it('onAgentChange resets pickerConnectorId to __all__', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.pickerConnectorId = 'some-connector'
    vm.onAgentChange()
    expect(vm.pickerConnectorId).toBe('__all__')
    wrapper.unmount()
  })

  it('handleUnarchive error sets pageError', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    vm.pipeline = { id: 'test-pipeline-id', name: 'Test', archived_at: '2026-01-01T00:00:00Z' }
    postMock.mockResolvedValueOnce({ data: undefined, error: { detail: 'unarchive_failed' } })
    await vm.handleUnarchive()
    await flushPromises()
    expect(vm.pageError).toBeTruthy()
    wrapper.unmount()
  })

  it('saveEdgeConfig success updates selectedEdgeData and repopulates form', async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
    const wrapper = mountEditor()
    await flushPromises()
    const vm = editorVm(wrapper)
    // Set up a pipeline with nodes and edges
    vm.rawNodes = [
      { id: 'node-1', node_type: 'agent', agent_id: 'agent-1', label: 'A', description: '', position: { x: 0, y: 0 } },
      { id: 'node-2', node_type: 'agent', agent_id: 'agent-1', label: 'B', description: '', position: { x: 200, y: 0 } },
    ]
    vm.flowNodes = [
      { id: 'node-1', type: 'agent', data: { label: 'A', description: '' } },
      { id: 'node-2', type: 'agent', data: { label: 'B', description: '' } },
    ]
    vm.rawEdges = [
      { id: 'edge-1', source_node_id: 'node-1', target_node_id: 'node-2', edge_type: 'normal', hitl_review_config: null, condition_expression: null },
    ]
    vm.flowEdges = [
      { id: 'edge-1', source: 'node-1', target: 'node-2', type: 'smoothstep', data: { edge_type: 'normal', hitl_review_config: null, condition_expression: null, max_iterations: 0, routing_label: '' } },
    ]
    vm.selectedEdgeData = vm.rawEdges[0]
    vm.edgeForm.edge_type = 'normal'

    // Override the graph GET to return the edge so loadGraph populates rawEdges
    const origGet = vi.mocked(api.GET)
    origGet.mockImplementation(((_url: string) => {
      if (String(_url).includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({
          data: {
            nodes: vm.rawNodes,
            edges: [{ id: 'edge-1', source_node_id: 'node-1', target_node_id: 'node-2', edge_type: 'normal', hitl_review_config: null, condition_expression: null }],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    }) as never)

    await vm.saveEdgeConfig()
    await flushPromises()
    expect(vm.savingEdge).toBe(false)
    // After saveEdgeConfig: loadGraph re-fetches, rawEdges is repopulated,
    // and selectedEdgeData is updated with the refreshed edge
    expect(vm.selectedEdgeData).toBeTruthy()
    wrapper.unmount()
  })
})

// ---------------------------------------------------------------------------
// FAR-1287 Part 3: system-admin snapshot-lock card (SnapshotLockCard.vue).
// System-admin detection goes through the REAL useCurrentUser composable - the
// JWT is faked by overriding getAccessToken, so the is_system_admin claim is
// decoded exactly as it is in production.
// ---------------------------------------------------------------------------
describe('PipelineEditorView - system-admin snapshot lock (FAR-1287)', () => {
  const HOLDER = {
    pid: 4321,
    application_name: 'modulo-api',
    state: 'idle',
    backend_start: '2026-10-01T10:00:00Z',
    query_start: '2026-10-01T10:05:00Z',
    granted: true,
  }

  function systemAdminJwt(): string {
    const claim = btoa(JSON.stringify({ sub: 'user-1', org_id: 'org-1', is_system_admin: true }))
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=+$/, '')
    return `x.${claim}.sig`
  }

  function snapshotLockGetCalls(): unknown[][] {
    return (api.GET as unknown as ReturnType<typeof vi.fn>).mock.calls.filter(
      (c: unknown[]) => String(c[0]).includes('/snapshot-lock'),
    )
  }

  function releasePostCalls() {
    return vi.mocked(api.POST).mock.calls.filter((c) => String(c[0]).includes('/snapshot-lock/release'))
  }

  async function mountEditorSettled() {
    const wrapper = await mountEditorLoaded()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  // The FormDialog teleports to document.body, so drive it from there.
  async function openReleaseDialog(wrapper: ReturnType<typeof mountEditor>) {
    await wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').trigger('click')
    await nextTick()
    await flushPromises()
    await nextTick()
    expect(document.body.textContent).toContain('Release the snapshot lock?')
  }

  function dialogButton(label: string): HTMLButtonElement {
    const dialog = Array.from(document.querySelectorAll('[role="dialog"]')).find((d) =>
      d.textContent?.includes('Release the snapshot lock?'),
    )
    expect(dialog).toBeTruthy()
    const button = Array.from(dialog!.querySelectorAll('button')).find(
      (b) => b.textContent?.trim() === label,
    )
    expect(button, `dialog button not found: ${label}`).toBeTruthy()
    return button as HTMLButtonElement
  }

  beforeEach(() => {
    vi.clearAllMocks()
    useDataLoading.value = false
    useApiFns.get.mockReset()
    useApiFns.post.mockReset()
    useApiFns.get.mockImplementation((url: string) => {
      if (url.includes('/lifecycle-maps')) return Promise.resolve([])
      if (url.includes('/pipeline-folders')) return Promise.resolve([])
      return Promise.resolve({ items: [] })
    })
    useApiFns.post.mockResolvedValue({})
    // Earlier tests in this file leave one-off implementations on the shared
    // client mocks; reinstall the shared routes so this block's results never
    // depend on test order.
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation(routeGet)
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementation(routePost)
    vi.mocked(getAccessToken).mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`)
    snapshotLockState.reset()
  })

  afterEach(() => {
    vi.mocked(getAccessToken).mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`)
  })

  it('renders nothing for the snapshot lock when the caller is not a system admin', async () => {
    const wrapper = await mountEditorSettled()

    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock"]').exists()).toBe(false)
    // No admin-only probe is issued for a non-admin.
    expect(snapshotLockGetCalls()).toHaveLength(0)
    wrapper.unmount()
  })

  it('fetches the status on view and renders the not-held state', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    const wrapper = await mountEditorSettled()

    const card = wrapper.find('[data-testid="pipeline-editor-snapshot-lock"]')
    expect(card.exists()).toBe(true)

    const calls = snapshotLockGetCalls()
    expect(calls).toHaveLength(1)
    expect(calls[0][0]).toBe('/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock')
    expect(calls[0][1]).toEqual({ params: { path: { pipeline_id: 'test-pipeline-id' } } })

    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]').text()).toContain('Not held')
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').exists()).toBe(false)
    wrapper.unmount()
  })

  // The manifest claims the card reads the GET into the live region across
  // loading / not-held / held-by-N. Every other case here settles before it
  // asserts, so only this one can observe the in-flight arm itself: a wrong
  // snapshot_lock_checking key, or a dropped v-if="loading", would otherwise
  // pass all of them.
  it('observes the loading arm while the status GET is in flight, then settles', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())

    let resolveGet!: (value: { data?: unknown; error?: unknown }) => void
    const pendingStatus = new Promise<{ data?: unknown; error?: unknown }>((resolve) => {
      resolveGet = resolve
    })
    // The card's probe is deferred by URL: the editor also issues the owner-team
    // list GET (FAR-2279) at mount, so a blind mockImplementationOnce would hit
    // that one instead. Every other URL falls through to the default impl.
    const defaultGet = (api.GET as ReturnType<typeof vi.fn>).getMockImplementation() as ((...a: unknown[]) => unknown) | undefined
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string, ...rest: unknown[]) =>
      url === '/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock'
        ? pendingStatus
        : defaultGet?.(url, ...rest),
    )

    const wrapper = await mountEditorLoaded()

    // Assert on the call while it is still pending, before it can settle.
    expect(snapshotLockGetCalls()).toHaveLength(1)
    expect(snapshotLockGetCalls()[0][0]).toBe('/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock')

    const status = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]')
    expect(status.text()).toContain('Checking snapshot lock...')
    const refresh = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-refresh"]')
    expect((refresh.element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').exists()).toBe(false)

    resolveGet({ data: { held: false, holders: [] }, error: undefined })
    await flushPromises()
    await nextTick()

    // The arm must actually flip - a v-if removed from the loading branch would
    // leave "Checking..." rendering after the response lands.
    expect(status.text()).not.toContain('Checking snapshot lock...')
    expect(status.text()).toContain('Not held')
    expect((refresh.element as HTMLButtonElement).disabled).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the holders with pid, application, state and since', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    const wrapper = await mountEditorSettled()

    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]').text()).toContain(
      'Held by 1 backend',
    )
    const holders = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]')
    expect(holders.exists()).toBe(true)
    expect(holders.text()).toContain('4321')
    expect(holders.text()).toContain('modulo-api')
    expect(holders.text()).toContain('idle')
    // backend_start / query_start go through the shared date formatter.
    expect(holders.text()).toContain('2026')
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the async status region a polite live region on a native <output>', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    const wrapper = await mountEditorSettled()

    const status = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]')
    // Web:S6819: the implicit status role comes from <output>, not an explicit role.
    expect(status.element.tagName).toBe('OUTPUT')
    expect(status.attributes('role')).toBeUndefined()
    expect(status.attributes('aria-live')).toBe('polite')
    wrapper.unmount()
  })

  it('gives the icon-only refresh control an accessible name', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    const wrapper = await mountEditorSettled()

    const refresh = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-refresh"]')
    expect(refresh.exists()).toBe(true)
    expect(refresh.attributes('aria-label')).toBeTruthy()
    wrapper.unmount()
  })

  it('surfaces a load failure in the assertive error region', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.loadError = {
      type: 'urn:problem:modulo:forbidden',
      title: 'Forbidden',
      status: 403,
      detail: 'system.config.manage required',
    }
    const wrapper = await mountEditorSettled()

    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('aria-live')).toBe('assertive')
    expect(error.text()).toContain('system.config.manage required')
    wrapper.unmount()
  })

  it('confirms before releasing, then POSTs and shows the result', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    snapshotLockState.releaseResult = { released: 1, pids: [4321] }
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    const posts = releasePostCalls()
    expect(posts).toHaveLength(1)
    expect(posts[0][0]).toBe('/api/v1/admin/pipelines/{pipeline_id}/snapshot-lock/release')
    expect(posts[0][1]).toEqual({ params: { path: { pipeline_id: 'test-pipeline-id' } } })

    const status = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]')
    expect(status.text()).toContain('Released 1 backend')
    expect(status.text()).toContain('4321')
    wrapper.unmount()
  })

  it('does not POST when the confirmation is cancelled', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Cancel').click()
    await flushPromises()
    await nextTick()

    expect(releasePostCalls()).toHaveLength(0)
    wrapper.unmount()
  })

  it('surfaces the typed 403 from the release endpoint in the error region', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    snapshotLockState.releaseError = {
      type: 'urn:problem:modulo:forbidden',
      title: 'Forbidden',
      status: 403,
      detail: 'GRANT pg_signal_backend TO "modulo";',
    }
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    expect(releasePostCalls()).toHaveLength(1)
    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('aria-live')).toBe('assertive')
    expect(error.text()).toContain('Release refused:')
    expect(error.text()).toContain('GRANT pg_signal_backend')
    wrapper.unmount()
  })

  // Second refusal arm: openapi-fetch reports the HTTP status on `response`,
  // and a bare HTTPException body is NOT a problem detail (no type/title/status
  // fields), so isProblemDetail() is false here - only response.status === 403
  // can select the refusal copy. Without this the transport branch is dead code.
  it('reads a transport-only 403 as refusal copy, not the generic failure copy', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    snapshotLockState.releaseError = {
      detail:
        'Snapshot-lock release requires an organisation context so the terminated backends can be recorded.',
    }
    snapshotLockState.releaseTransportStatus = 403
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    expect(releasePostCalls()).toHaveLength(1)
    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.attributes('aria-live')).toBe('assertive')
    expect(error.text()).toContain('Release refused:')
    expect(error.text()).toContain('organisation context')
    expect(error.text()).not.toContain('Failed to release the snapshot lock')
    wrapper.unmount()
  })

  // -------------------------------------------------------------------------
  // Branch-completion cases: the arms the "happy path" cases above cannot
  // reach. Without them the changed-lines coverage gate fails on the card's
  // error/fallback copy (observed 91.6% line / 86.0% branch at head 1d6efcad).
  // -------------------------------------------------------------------------

  it('surfaces a non-403 release failure with the generic copy', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    // A problem detail whose status is NOT 403: isProblemDetail() is true but
    // neither the typed-403 arm nor a transport 403 selects the refusal copy.
    snapshotLockState.releaseError = {
      type: 'urn:problem:modulo:internal_error',
      title: 'Internal Error',
      status: 500,
      detail: 'release exploded',
    }
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Failed to release the snapshot lock')
    expect(error.text()).toContain('release exploded')
    expect(error.text()).not.toContain('Release refused:')
    wrapper.unmount()
  })

  it('reports nothing-to-release when the server omits the release result', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    // A 2xx with no body: `data ?? { released: 0, pids: [] }` must manufacture
    // the empty result, and releaseResultText must take the `released === 0` arm.
    snapshotLockState.releaseResult = undefined
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    const status = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]')
    expect(status.text()).toContain('Nothing to release')
    wrapper.unmount()
  })

  it('renders neither held nor not-held when the status payload is absent', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    // A 200 with a null body: `status.value = data ?? null` must keep status
    // null, so the card knows nothing yet rather than asserting "Not held".
    snapshotLockState.status = null
    const wrapper = await mountEditorSettled()

    const status = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-status"]')
    expect(status.exists()).toBe(true)
    expect(status.text()).not.toContain('Not held')
    expect(status.text()).not.toContain('Held by')
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="pipeline-editor-snapshot-lock-release"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('falls back to the unknown label for a holder with no application or state', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = {
      held: true,
      holders: [{ ...HOLDER, application_name: null, state: null }],
    }
    const wrapper = await mountEditorSettled()

    const holders = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-holders"]')
    expect(holders.exists()).toBe(true)
    // Both `application_name || unknown` and `state || unknown` take their
    // fallback arm here.
    expect(holders.text()).toContain('unknown')
    wrapper.unmount()
  })

  it('surfaces a thrown load error (transport failure) in the error region', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (String(url).includes('/snapshot-lock')) return Promise.reject(new Error('network down'))
      return routeGet(url)
    })
    const wrapper = await mountEditorSettled()

    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('network down')
    wrapper.unmount()
  })

  it('surfaces a thrown release error (transport failure) in the error region', async () => {
    vi.mocked(getAccessToken).mockReturnValue(systemAdminJwt())
    snapshotLockState.status = { held: true, holders: [HOLDER] }
    const wrapper = await mountEditorSettled()

    await openReleaseDialog(wrapper)
    ;(api.POST as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (String(url).includes('/snapshot-lock/release')) {
        return Promise.reject(new Error('socket reset'))
      }
      return routePost(url)
    })
    dialogButton('Terminate holder(s)').click()
    await flushPromises()
    await nextTick()

    const error = wrapper.find('[data-testid="pipeline-editor-snapshot-lock-error"]')
    expect(error.exists()).toBe(true)
    expect(error.text()).toContain('Failed to release the snapshot lock')
    expect(error.text()).toContain('socket reset')
    wrapper.unmount()
  })
})

describe('PipelineEditorView — FAR-2410 canvas layout & edge direction', () => {
  beforeEach(async () => {
    router.push('/pipelines/test-pipeline-id/editor')
    await router.isReady()
  })

  it('converts every edge with a closed arrowhead that matches its stroke', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    const loopEdge = vm.convertBackendEdge({ id: 'e1', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'loop' }, 0)
    const llmEdge = vm.convertBackendEdge({ id: 'e2', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'llm' }, 1)
    const normalEdge = vm.convertBackendEdge({ id: 'e3', source_node_id: 'n1', target_node_id: 'n2', edge_type: 'reject' }, 2)

    for (const edge of [loopEdge, llmEdge, normalEdge]) {
      expect(edge.markerEnd.type).toBe(MarkerType.ArrowClosed)
      expect(edge.markerEnd.color).toBe(edge.style.stroke)
    }
    // Semantic metadata survives the presentation-only conversion.
    expect(loopEdge.data.edge_type).toBe('loop')
    expect(llmEdge.data.edge_type).toBe('llm')
    expect(normalEdge.data.edge_type).toBe('reject')
    wrapper.unmount()
  })

  it('lays an unplaced graph out on load but never silently replaces saved positions', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.userOwnedLayoutPipelines.delete('test-pipeline-id')

    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({
          data: {
            nodes: [
              { id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } },
              { id: 'b', node_type: 'agent', label: 'B', position: { x: 0, y: 0 } },
            ],
            edges: [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    await vm.loadGraph()
    const laidOut = Object.fromEntries(vm.rawNodes.map((node) => [node.id, node.position]))
    expect(laidOut.a).toEqual({ x: 0, y: 0 })
    expect(laidOut.b).toEqual({ x: 240, y: 0 })

    ;(api.GET as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url.includes('/pipelines/{pipeline_id}/graph')) {
        return Promise.resolve({
          data: {
            nodes: [
              { id: 'a', node_type: 'agent', label: 'A', position: { x: 50, y: 60 } },
              { id: 'b', node_type: 'agent', label: 'B', position: { x: 300, y: 70 } },
            ],
            edges: [],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: { items: [] }, error: undefined })
    })
    await vm.loadGraph()
    expect(vm.rawNodes[0].position).toEqual({ x: 50, y: 60 })
    expect(vm.rawNodes[1].position).toEqual({ x: 300, y: 70 })
    wrapper.unmount()
  })

  it('arranges locally, marks the graph dirty, preserves every non-position field, and can undo', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    const rawNodes = [
      {
        id: 'a', node_type: 'agent', label: 'A', position: { x: 9, y: 9 },
        env_vars: { SECRET_TOKEN: 'masked-value' }, agent_commands: ['run one'],
        idempotent: false, execution_metadata: { attempt: 2 },
      },
      {
        id: 'b', node_type: 'hitl', label: 'B', position: { x: 12, y: 12 },
        hitl_config: { approver_team: 'ops' },
      },
    ]
    vm.rawNodes = rawNodes
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.flowNodes = [
      ...asFlowFixture(rawNodes),
      // A Flow-only node that has no backend counterpart must be untouched.
      { id: 'flow-only', position: { x: 7, y: 8 }, data: { label: 'Flow only' } },
    ]
    vm.graphBaseline = JSON.stringify({ nodes: rawNodes, edges: vm.rawEdges })

    vm.selectedNodeData = rawNodes[0]
    vm.arrangeGraph()
    await nextTick()

    const byId = Object.fromEntries(vm.rawNodes.map((node) => [node.id, node]))
    // The inspector stays bound to the replacement raw node object.
    expect(vm.selectedNodeData).toBe(byId.a)
    expect(byId.a.position).toEqual({ x: 0, y: 0 })
    expect(byId.b.position).toEqual({ x: 240, y: 0 })
    expect(byId.a.env_vars).toEqual({ SECRET_TOKEN: 'masked-value' })
    expect(byId.a.agent_commands).toEqual(['run one'])
    expect(byId.a.idempotent).toBe(false)
    expect(byId.a.execution_metadata).toEqual({ attempt: 2 })
    expect(byId.b.hitl_config).toEqual({ approver_team: 'ops' })
    expect(vm.flowNodes.find((node) => node.id === 'flow-only')!.position).toEqual({ x: 7, y: 8 })
    expect(vm.isGraphDirty).toBe(true)
    expect(vm.layoutUserOwned).toBe(false)

    vm.undoArrangeGraph()
    await nextTick()
    expect(vm.rawNodes[0].position).toEqual({ x: 9, y: 9 })
    expect(vm.rawNodes[1].position).toEqual({ x: 12, y: 12 })
    expect(vm.arrangeUndo).toBeNull()
    wrapper.unmount()
  })

  it('persists generated ownership through Arrange, save, and reload while preserving all-zero positions', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } },
      { id: 'b', node_type: 'agent', label: 'B', position: { x: 0, y: 0 } },
    ]
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.flowNodes = asFlowFixture(vm.rawNodes)
    vm.arrangeGraph()
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBeUndefined()
    expect(vm.layoutUserOwned).toBe(false)

    const putMock = api.PUT as ReturnType<typeof vi.fn>
    putMock.mockClear()
    await vm.saveGraph()
    expect(graphBody(putMock.mock.calls[0][1]).nodes[0].position).toEqual({ x: 0, y: 0 })

    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } },
      { id: 'b', node_type: 'agent', label: 'B', position: { x: 0, y: 0 } },
    ]
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.applyGeneratedLayoutIfUnplaced()
    expect(vm.layoutUserOwned).toBe(false)
    // Explicit generated provenance makes all-zero coordinates authoritative.
    expect(vm.rawNodes[1].position).toEqual({ x: 0, y: 0 })
    wrapper.unmount()
  })

  it('syncs manual drag positions into rawNodes and the save payload, marking layout user-owned', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    const rawNode = { id: 'a', node_type: 'agent', label: 'A', description: '', position: { x: 0, y: 0 } }
    vm.rawNodes = [rawNode]
    vm.flowNodes = [{ id: 'a', type: 'agent', position: { x: 333, y: 444 }, data: { label: 'A' } }]
    vm.rawEdges = []
    vm.userOwnedLayoutPipelines.delete('test-pipeline-id')

    vm.onNodeDragStop()
    expect(vm.rawNodes[0].position).toEqual({ x: 333, y: 444 })
    expect(vm.layoutUserOwned).toBe(true)
    expect(vm.userOwnedLayoutPipelines.get('test-pipeline-id')).toBe(true)
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBeUndefined()

    const putMock = api.PUT as ReturnType<typeof vi.fn>
    putMock.mockClear()
    await vm.saveGraph()
    const body = graphBody(putMock.mock.calls[0][1])
    expect(body.nodes[0].position).toEqual({ x: 333, y: 444 })
    expect(body.nodes[0].description).toBe('')
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBe('user')
    wrapper.unmount()
  })

  it('records user provenance only for nodes whose position actually changed', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'x-changed', node_type: 'agent', label: 'X', position: { x: 0, y: 0 } },
      { id: 'y-only', node_type: 'agent', label: 'Y', position: { x: 10, y: 10 } },
      { id: 'no-move', node_type: 'agent', label: 'N', position: { x: 5, y: 5 } },
      { id: 'no-prev-pos', node_type: 'agent', label: 'P' },
    ]
    vm.flowNodes = [
      { id: 'x-changed', position: { x: 1, y: 1 }, data: {} },
      { id: 'y-only', position: { x: 10, y: 50 }, data: {} },
      { id: 'no-move', position: { x: 5, y: 5 }, data: {} },
      { id: 'no-prev-pos', position: { x: 9, y: 9 }, data: {} },
    ]
    vm.nodeProvenance = {}

    vm.onNodeDragStop()

    expect(vm.nodeProvenance).toEqual({ 'x-changed': 'user', 'y-only': 'user' })
    expect(vm.nodeProvenance['no-move']).toBeUndefined()
    expect(vm.nodeProvenance['no-prev-pos']).toBeUndefined()
    wrapper.unmount()
  })

  it('preserves user provenance through an incremental Arrange', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A', position: { x: 50, y: 25 } },
      { id: 'b', node_type: 'agent', label: 'B', position: { x: 240, y: 0 } },
    ]
    vm.flowNodes = asFlowFixture(vm.rawNodes)
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.lastGeneratedLayout = { a: { x: 0, y: 0 }, b: { x: 240, y: 0 } }
    vm.nodeProvenance = { a: 'user', b: 'generated' }

    await vm.arrangeGraph()

    const byId = Object.fromEntries(vm.rawNodes.map((node) => [node.id, node]))
    // The manual offset survives the fresh layout, so provenance stays 'user'.
    expect(byId.a.position).toEqual({ x: 50, y: 25 })
    expect(vm.nodeProvenance).toEqual({ a: 'user', b: 'generated' })
    wrapper.unmount()
  })

  it('preserves user offsets across two consecutive Arranges with no intervening drag', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A', position: { x: 50, y: 25 } },
      { id: 'b', node_type: 'agent', label: 'B', position: { x: 240, y: 0 } },
    ]
    vm.flowNodes = asFlowFixture(vm.rawNodes)
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.lastGeneratedLayout = { a: { x: 0, y: 0 }, b: { x: 240, y: 0 } }
    vm.nodeProvenance = { a: 'user', b: 'generated' }

    await vm.arrangeGraph()
    await vm.arrangeGraph()

    const byId = Object.fromEntries(vm.rawNodes.map((node) => [node.id, node]))
    // The user offset measured against the generated BASELINE survives the
    // second Arrange instead of collapsing to a zero delta.
    expect(byId.a.position).toEqual({ x: 50, y: 25 })
    expect(byId.b.position).toEqual({ x: 240, y: 0 })
    // The stored baseline stays pre-delta so the next Arrange can still measure.
    expect(vm.lastGeneratedLayout.a).toEqual({ x: 0, y: 0 })
    expect(vm.nodeProvenance).toEqual({ a: 'user', b: 'generated' })
    wrapper.unmount()
  })

  it('keeps a drag between Arranges while preserving the generated baseline', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A', position: { x: 50, y: 25 } },
      { id: 'b', node_type: 'agent', label: 'B', position: { x: 240, y: 0 } },
    ]
    vm.flowNodes = asFlowFixture(vm.rawNodes)
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'normal' }]
    vm.lastGeneratedLayout = { a: { x: 0, y: 0 }, b: { x: 240, y: 0 } }
    vm.nodeProvenance = { a: 'user', b: 'generated' }

    await vm.arrangeGraph()
    // Simulate a fresh manual drag of node-a after the first Arrange.
    vm.flowNodes = vm.flowNodes.map((node) =>
      node.id === 'a' ? { ...node, position: { x: 80, y: 40 } } : node,
    )
    vm.onNodeDragStop()
    await vm.arrangeGraph()

    const byId = Object.fromEntries(vm.rawNodes.map((node) => [node.id, node]))
    expect(byId.a.position).toEqual({ x: 80, y: 40 })
    expect(vm.nodeProvenance.a).toBe('user')
    expect(vm.lastGeneratedLayout.a).toEqual({ x: 0, y: 0 })
    wrapper.unmount()
  })

  it('does not persist draft ownership when the graph save fails', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.flowNodes = [{ id: 'a', type: 'agent', position: { x: 120, y: 80 }, data: { label: 'A' } }]
    vm.rawEdges = []
    ;(api.PUT as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error('save failed'))

    vm.onNodeDragStop()
    await vm.saveGraph()
    await flushPromises()

    expect(vm.saveGraphError).toContain('save failed')
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBeUndefined()
    wrapper.unmount()
  })

  it('does not persist draft ownership when the graph save returns an API error', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.flowNodes = [{ id: 'a', type: 'agent', position: { x: 120, y: 80 }, data: { label: 'A' } }]
    vm.rawEdges = []
    ;(api.PUT as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      data: undefined,
      error: { detail: 'save rejected' },
      response: { status: 422 },
    })

    vm.onNodeDragStop()
    await vm.saveGraph()
    await flushPromises()

    expect(vm.saveGraphError).toContain('save rejected')
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBeUndefined()
    expect(vm.draftLayoutOwnership).toBe('user')
    wrapper.unmount()
  })

  it('does not persist draft ownership when the editor is abandoned', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.flowNodes = [{ id: 'a', type: 'agent', position: { x: 120, y: 80 }, data: { label: 'A' } }]
    vm.onNodeDragStop()
    expect(JSON.parse(localStorage.getItem('modulo.pipeline.layoutOwnership') ?? '{}')['test-pipeline-id']).toBeUndefined()
    wrapper.unmount()
  })

  it('refreshes ownership from storage events when the graph is clean', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    localStorage.setItem('modulo.pipeline.layoutOwnership', JSON.stringify({ 'test-pipeline-id': 'user' }))
    window.dispatchEvent(new StorageEvent('storage', { key: 'modulo.pipeline.layoutOwnership', newValue: localStorage.getItem('modulo.pipeline.layoutOwnership') }))
    await nextTick()
    expect(vm.layoutUserOwned).toBe(true)
    wrapper.unmount()
  })

  it('does not let a storage event overwrite an unsaved layout draft', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.flowNodes = [{ id: 'a', type: 'agent', position: { x: 120, y: 80 }, data: { label: 'A' } }]
    vm.onNodeDragStop()
    localStorage.setItem('modulo.pipeline.layoutOwnership', JSON.stringify({ 'test-pipeline-id': 'generated' }))
    window.dispatchEvent(new StorageEvent('storage', { key: 'modulo.pipeline.layoutOwnership', newValue: localStorage.getItem('modulo.pipeline.layoutOwnership') }))
    await nextTick()
    expect(vm.layoutUserOwned).toBe(true)
    wrapper.unmount()
  })

  it('does not arrange in read-only or empty states', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = []
    vm.arrangeGraph()
    expect(vm.arrangeUndo).toBeNull()
    wrapper.unmount()
  })

  it('honours user-owned ownership and handles position-less graphs safely', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    const pipeline = 'test-pipeline-id'

    // Empty graph: generated layout is a no-op.
    vm.rawNodes = []
    vm.applyGeneratedLayoutIfUnplaced()
    expect(vm.rawNodes).toEqual([])

    // A session-owned pipeline is never re-laid out on load.
    vm.setDraftLayoutOwnership('user')
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'A' },
      { id: 'b', node_type: 'agent', label: 'B' },
    ]
    vm.applyGeneratedLayoutIfUnplaced()
    expect(vm.rawNodes[0].position).toBeUndefined()
    expect(vm.layoutUserOwned).toBe(true)
    vm.userOwnedLayoutPipelines.delete(pipeline)

    // Position-less nodes count as unplaced; only finite non-zero coordinates
    // count as a real saved arrangement.
    expect(vm.hasPlacedPositions([{ id: 'a' }])).toBe(false)
    expect(vm.hasPlacedPositions([{ id: 'a', position: { x: 0, y: 0 } }])).toBe(false)
    expect(vm.hasPlacedPositions([{ id: 'a', position: { x: Number.NaN, y: 0 } }])).toBe(false)
    expect(vm.hasPlacedPositions([{ id: 'a', position: { x: 1, y: 0 } }])).toBe(true)

    // Undo with no pending arrange and a flow node missing from rawNodes are
    // both safe no-ops.
    vm.arrangeUndo = null
    vm.undoArrangeGraph()
    vm.selectedNodeData = { id: 'ghost-node' }
    vm.rawNodes = [{ id: 'a', node_type: 'agent', label: 'A', position: { x: 0, y: 0 } }]
    vm.arrangeGraph()
    expect(vm.selectedNodeData).toEqual({ id: 'ghost-node' })
    vm.rawNodes = [
      { id: 'only-raw', node_type: 'agent', label: 'Only raw', position: { x: 1, y: 2 } },
    ]
    vm.flowNodes = []
    vm.syncNodePositionsFromFlow()
    expect(vm.rawNodes[0].position).toEqual({ x: 1, y: 2 })

    // Capturing/restoring positions skips nodes without coordinates and keeps
    // nodes absent from a snapshot untouched.
    expect(vm.snapshotPositions([{ id: 'no-position' }])).toEqual({})
    const restored = vm.restorePositions(
      [{ id: 'kept', position: { x: 3, y: 4 } }, { id: 'missing' }],
      { kept: { x: 0, y: 0 } },
    )
    expect(restored[0].position).toEqual({ x: 0, y: 0 })
    expect(restored[1].position).toBeUndefined()
    wrapper.unmount()
  })

  it('announces the selected connection for assistive technology', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vm.rawNodes = [
      { id: 'a', node_type: 'agent', label: 'Source Node', position: { x: 0, y: 0 } },
      { id: 'b', node_type: 'agent', label: 'Target Node', position: { x: 200, y: 0 } },
    ]
    vm.rawEdges = [{ id: 'e1', source_node_id: 'a', target_node_id: 'b', edge_type: 'loop' }]

    vm.onEdgeClick({ edge: { id: 'e1' } })
    await nextTick()
    expect(vm.connectionAnnouncement).toContain('Source Node')
    expect(vm.connectionAnnouncement).toContain('Target Node')
    expect(vm.connectionAnnouncement).toContain('loop')

    // An edge without an explicit type is announced as a normal edge.
    vm.rawEdges = [{ id: 'e2', source_node_id: 'a', target_node_id: 'b' }]
    vm.onEdgeClick({ edge: { id: 'e2' } })
    await nextTick()
    expect(vm.connectionAnnouncement).toContain('normal')

    const region = wrapper.find('[data-testid="pipeline-editor-connection-announcement"]')
    expect(region.attributes('aria-live')).toBe('polite')
    wrapper.unmount()
  })

  it('reads only valid persisted layout ownership and tolerates corrupt or missing storage', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    localStorage.setItem(
      'modulo.pipeline.layoutOwnership',
      JSON.stringify({ userPipeline: 'user', generatedPipeline: 'generated', invalid: 'bogus', numeric: 7 }),
    )
    expect(vm.readLayoutOwnership()).toEqual({ userPipeline: 'user', generatedPipeline: 'generated' })

    // Non-object payloads are rejected wholesale.
    for (const payload of ['null', '[]', '"string"']) {
      localStorage.setItem('modulo.pipeline.layoutOwnership', payload)
      expect(vm.readLayoutOwnership()).toEqual({})
    }

    // Corrupt JSON falls back to an empty map instead of throwing.
    localStorage.setItem('modulo.pipeline.layoutOwnership', '{not-json')
    expect(vm.readLayoutOwnership()).toEqual({})

    wrapper.unmount()
  })

  it('skips layout persistence when localStorage is unavailable', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    vi.stubGlobal('localStorage', undefined)
    try {
      expect(vm.readLayoutOwnership()).toEqual({})
      vm.setDraftLayoutOwnership('user')
      expect(() => vm.commitLayoutOwnership()).not.toThrow()
    } finally {
      vi.unstubAllGlobals()
    }
    wrapper.unmount()
  })

  it('commits layout ownership only when a draft or override exists', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)

    // Nothing to commit: no draft, no override.
    vm.setDraftLayoutOwnership(undefined)
    vm.commitLayoutOwnership()
    expect(vm.readLayoutOwnership()).toEqual({})

    // The draft is used when no explicit override is supplied.
    vm.setDraftLayoutOwnership('generated')
    vm.commitLayoutOwnership()
    expect(vm.readLayoutOwnership()).toEqual({ 'test-pipeline-id': 'generated' })

    // An explicit override wins over the draft.
    vm.setDraftLayoutOwnership('user')
    vm.commitLayoutOwnership('generated')
    expect(vm.readLayoutOwnership()).toEqual({ 'test-pipeline-id': 'generated' })
    expect(vm.layoutOwnershipPipelines.get('test-pipeline-id')).toBe('generated')

    // getLayoutOwnership prefers the draft, then falls back to storage.
    vm.setDraftLayoutOwnership('user')
    expect(vm.getLayoutOwnership()).toBe('user')
    vm.setDraftLayoutOwnership(undefined)
    expect(vm.getLayoutOwnership()).toBe('generated')

    wrapper.unmount()
  })

  it('ignores storage events for unrelated keys', async () => {
    const wrapper = await mountEditorLoaded()
    const vm = editorVm(wrapper)
    localStorage.setItem('modulo.pipeline.layoutOwnership', JSON.stringify({ 'test-pipeline-id': 'user' }))
    window.dispatchEvent(new StorageEvent('storage', { key: 'unrelated-key' }))
    await nextTick()
    expect(vm.layoutUserOwned).toBe(false)
    wrapper.unmount()
  })
})

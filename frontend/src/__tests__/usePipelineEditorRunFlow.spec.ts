import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { computed, defineComponent, h, nextTick, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { useRouter } from 'vue-router'
import { usePipelineEditorRunFlow } from '../composables/usePipelineEditorRunFlow'
import { ANALYTICS_EVENTS } from '../composables/productAnalyticsEvents'
import type { LayoutOwnership } from '../composables/usePipelineEditorLayout'
import type { components } from '../lib/api/schema'
import type { EditorEdge, EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'
import type { ParameterValueMap } from '../views/parameterValues'

const { putMock, postMock } = vi.hoisted(() => ({ putMock: vi.fn(), postMock: vi.fn() }))

vi.mock('../lib/api/client', () => ({
  api: { PUT: putMock, POST: postMock },
}))

vi.mock('vue-i18n', () => ({
  useI18n: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params ? `${key}:${JSON.stringify(params)}` : key,
  }),
}))

const PIPELINE_ID = 'test-pipeline-id'

type Flow = ReturnType<typeof usePipelineEditorRunFlow>

interface SetupOptions {
  graphReadOnly?: boolean
  canEditGraph?: boolean
  canRunPipeline?: boolean
  isViewing?: boolean
  pipeline?: PipelineRecord | null
  withTriggers?: boolean
}

function pipelineRecord(fields: Record<string, unknown> = {}): PipelineRecord {
  return { id: PIPELINE_ID, name: 'Test Pipeline', ...fields } as PipelineRecord
}

function makeNode(overrides: Partial<EditorNode> = {}): EditorNode {
  return {
    id: 'node-1',
    node_type: 'agent',
    label: 'Agent Node',
    description: '',
    position: { x: 0, y: 0 },
    ...overrides,
  }
}

function makeEdge(overrides: Partial<EditorEdge> = {}): EditorEdge {
  return {
    id: 'edge-1',
    source_node_id: 'node-1',
    target_node_id: 'node-2',
    edge_type: 'normal',
    ...overrides,
  } as EditorEdge
}

function issueFixture(overrides: Partial<components['schemas']['GraphValidationIssue']> = {}): components['schemas']['GraphValidationIssue'] {
  return { severity: 'error', code: 'invalid', message: 'bad graph', node_id: 'node-1', ...overrides }
}

interface Deferred<T> {
  promise: Promise<T>
  resolve: (value: T) => void
  reject: (reason?: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const mounted: Array<{ unmount: () => void }> = []

function setup(options: SetupOptions = {}) {
  const router = useRouter()
  const pushSpy = vi.mocked(router.push)
  const pipeline = ref<PipelineRecord | null | undefined>(
    options.pipeline === undefined ? pipelineRecord() : options.pipeline,
  )
  const canEditGraph = computed(() => options.canEditGraph ?? true)
  const canRunPipeline = computed(() => options.canRunPipeline ?? true)
  const graphReadOnly = computed(() => options.graphReadOnly ?? false)
  const isViewing = ref(options.isViewing ?? false)
  const rawNodes = ref<EditorNode[]>([])
  const rawEdges = ref<EditorEdge[]>([])
  const selectedNodeData = ref<EditorNode | null>(null)
  const selectedNodeParamSetId = ref<string | undefined>(undefined)
  const selectedNodeOverrides = ref<ParameterValueMap>({})
  const draftLayoutOwnership = ref<LayoutOwnership | undefined>(undefined)
  const commitLayoutOwnership = vi.fn()
  const loadGraph = vi.fn(async (_preserveDraftOwnership?: boolean) => true)
  const unboundAgentNodeLabels = vi.fn((): string[] => [])
  const needsModelBackend = ref(false)
  const showModelBackendPrerequisite = computed(() => needsModelBackend.value)
  const graphValidationIssues = ref<components['schemas']['GraphValidationIssue'][]>([])
  const track = vi.fn()

  let flow!: Flow
  const Host = defineComponent({
    setup() {
      flow = usePipelineEditorRunFlow({
        pipelineId: PIPELINE_ID,
        pipeline,
        router,
        track,
        canEditGraph,
        canRunPipeline,
        graphReadOnly,
        isViewing: () => isViewing.value,
        rawNodes,
        rawEdges,
        selectedNodeData,
        selectedNodeParamSetId: () => selectedNodeParamSetId.value,
        selectedNodeOverrides: () => selectedNodeOverrides.value,
        draftLayoutOwnership: () => draftLayoutOwnership.value,
        commitLayoutOwnership: (ownership) => commitLayoutOwnership(ownership),
        loadGraph,
        unboundAgentNodeLabels: () => unboundAgentNodeLabels(),
        showModelBackendPrerequisite,
        graphValidationIssues,
      })
      return { ...flow }
    },
    render() {
      if (!options.withTriggers) return h('div')
      return h('div', [
        h('button', { ref: 'runDialogTriggerRef', type: 'button' }, 'run'),
        h('dialog', { ref: 'runDialogRef', open: '', tabindex: '-1' }, [
          h('button', { type: 'button' }, 'first'),
          h('button', { type: 'button' }, 'last'),
        ]),
      ])
    },
  })

  const wrapper = mount(Host, { attachTo: document.body })
  mounted.push(wrapper)
  return {
    wrapper,
    flow,
    router,
    pushSpy,
    pipeline,
    canEditGraph,
    canRunPipeline,
    graphReadOnly,
    isViewing,
    rawNodes,
    rawEdges,
    selectedNodeData,
    selectedNodeParamSetId,
    selectedNodeOverrides,
    draftLayoutOwnership,
    commitLayoutOwnership,
    loadGraph,
    unboundAgentNodeLabels,
    needsModelBackend,
    graphValidationIssues,
    track,
  }
}

function putInit(): { params: { path: { pipeline_id: string } }; body: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> } } {
  const call = putMock.mock.calls[putMock.mock.calls.length - 1]
  return call[1] as { params: { path: { pipeline_id: string } }; body: { nodes: Array<Record<string, unknown>>; edges: Array<Record<string, unknown>> } }
}

function postInit(): { body: Record<string, unknown> } {
  const call = postMock.mock.calls[postMock.mock.calls.length - 1]
  return call[1] as { body: Record<string, unknown> }
}

beforeEach(() => {
  vi.clearAllMocks()
  putMock.mockResolvedValue({ data: { validation_issues: [] }, error: undefined })
  postMock.mockResolvedValue({ data: { run_id: 'run-1' }, error: undefined })
})

afterEach(() => {
  while (mounted.length > 0) mounted.pop()?.unmount()
  vi.restoreAllMocks()
  document.body.innerHTML = ''
})

describe('usePipelineEditorRunFlow — run dialog open and close', () => {
  it('openRunDialog resets the dialog state and focuses the dialog after a tick', async () => {
    const { flow } = setup({ withTriggers: true })
    flow.runPrompt.value = 'old prompt'
    flow.runError.value = 'old error'
    flow.runErrorNeedsModelBackend.value = true
    flow.confirmEmptyRun.value = true
    flow.emptyRunWarning.value = 'old warning'

    flow.openRunDialog()
    await nextTick()

    expect(flow.showRunDialog.value).toBe(true)
    expect(flow.runPrompt.value).toBe('')
    expect(flow.runError.value).toBeNull()
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
    expect(flow.confirmEmptyRun.value).toBe(false)
    expect(flow.emptyRunWarning.value).toBeNull()
    expect(document.activeElement).toBe(flow.runDialogRef.value)
  })

  it('openRunDialog skips the focus call when no dialog element is bound', () => {
    const { flow } = setup()
    flow.runDialogRef.value = null

    expect(() => flow.openRunDialog()).not.toThrow()
    expect(flow.showRunDialog.value).toBe(true)
  })

  it('closeRunDialog resets the dialog state and returns focus to the trigger', () => {
    const { flow } = setup({ withTriggers: true })
    flow.showRunDialog.value = true
    flow.runPrompt.value = 'prompt'
    flow.runError.value = 'error'
    flow.runErrorNeedsModelBackend.value = true
    flow.confirmEmptyRun.value = true
    flow.emptyRunWarning.value = 'warning'

    flow.closeRunDialog()

    expect(flow.showRunDialog.value).toBe(false)
    expect(flow.runPrompt.value).toBe('')
    expect(flow.runError.value).toBeNull()
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
    expect(flow.confirmEmptyRun.value).toBe(false)
    expect(flow.emptyRunWarning.value).toBeNull()
    expect(document.activeElement).toBe(flow.runDialogTriggerRef.value)
  })

  it('closeRunDialog tolerates a missing trigger ref', () => {
    const { flow } = setup()
    flow.runDialogTriggerRef.value = null
    flow.showRunDialog.value = true

    expect(() => flow.closeRunDialog()).not.toThrow()
    expect(flow.showRunDialog.value).toBe(false)
  })

  it('clears the empty-run confirmation when the prompt changes', async () => {
    const { flow } = setup()
    flow.confirmEmptyRun.value = true
    flow.emptyRunWarning.value = 'warning'

    flow.runPrompt.value = 'new text'
    await nextTick()

    expect(flow.confirmEmptyRun.value).toBe(false)
    expect(flow.emptyRunWarning.value).toBeNull()
  })

  it('leaves the warning untouched when no empty-run confirmation is pending', async () => {
    const { flow } = setup()
    flow.confirmEmptyRun.value = false
    flow.emptyRunWarning.value = 'kept'

    flow.runPrompt.value = 'new text'
    await nextTick()

    expect(flow.confirmEmptyRun.value).toBe(false)
    expect(flow.emptyRunWarning.value).toBe('kept')
  })
})

describe('usePipelineEditorRunFlow — onRunDialogKeydown and document listener', () => {
  it('closes the dialog on Escape and prevents the default while open', () => {
    const { flow } = setup({ withTriggers: true })
    flow.showRunDialog.value = true

    const event = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    flow.onRunDialogKeydown(event)

    expect(event.defaultPrevented).toBe(true)
    expect(flow.showRunDialog.value).toBe(false)
  })

  it('ignores Escape when the dialog is closed', () => {
    const { flow } = setup()
    flow.showRunDialog.value = false

    const event = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    flow.onRunDialogKeydown(event)

    expect(event.defaultPrevented).toBe(false)
    expect(flow.showRunDialog.value).toBe(false)
  })

  it('ignores a Tab keydown when the dialog is closed', () => {
    const { flow } = setup({ withTriggers: true })
    flow.showRunDialog.value = false

    const event = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    flow.onRunDialogKeydown(event)

    expect(event.defaultPrevented).toBe(false)
  })

  it('ignores non-Tab keys while the dialog is open', () => {
    const { flow } = setup({ withTriggers: true })
    flow.showRunDialog.value = true

    const event = new KeyboardEvent('keydown', { key: 'a', cancelable: true })
    flow.onRunDialogKeydown(event)

    expect(event.defaultPrevented).toBe(false)
    expect(flow.showRunDialog.value).toBe(true)
  })

  it('traps Tab inside the open dialog', () => {
    const { flow } = setup({ withTriggers: true })
    flow.showRunDialog.value = true
    const dialog = flow.runDialogRef.value
    if (!dialog) throw new Error('dialog element was not rendered')
    const buttons = dialog.querySelectorAll('button')
    const first = buttons[0]
    const last = buttons[1]
    last.focus()

    const forward = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    flow.onRunDialogKeydown(forward)
    expect(forward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(first)

    first.focus()
    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, cancelable: true })
    flow.onRunDialogKeydown(backward)
    expect(backward.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(last)
  })

  it('registers the document keydown listener while open and removes it when closed', async () => {
    const { flow } = setup({ withTriggers: true })
    const addSpy = vi.spyOn(document, 'addEventListener')
    const removeSpy = vi.spyOn(document, 'removeEventListener')

    flow.showRunDialog.value = true
    await nextTick()
    const added = addSpy.mock.calls.find((call) => call[0] === 'keydown')
    expect(added).toBeTruthy()
    const handler = added?.[1]

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    expect(flow.showRunDialog.value).toBe(false)

    await nextTick()
    expect(removeSpy).toHaveBeenCalledWith('keydown', handler)
  })

  it('removes the document keydown listener on unmount', async () => {
    const { flow, wrapper } = setup({ withTriggers: true })
    const addSpy = vi.spyOn(document, 'addEventListener')
    flow.showRunDialog.value = true
    await nextTick()
    const handler = addSpy.mock.calls.find((call) => call[0] === 'keydown')?.[1]
    const removeSpy = vi.spyOn(document, 'removeEventListener')

    wrapper.unmount()
    mounted.pop()

    expect(removeSpy).toHaveBeenCalledWith('keydown', handler)
  })
})

describe('usePipelineEditorRunFlow — saveGraph', () => {
  it('is a no-op when the graph is read-only', async () => {
    const { flow, rawNodes, draftLayoutOwnership } = setup({ graphReadOnly: true })
    rawNodes.value = [makeNode()]
    draftLayoutOwnership.value = 'user'

    await flow.saveGraph()

    expect(putMock).not.toHaveBeenCalled()
    expect(flow.savingGraph.value).toBe(false)
    expect(flow.saveGraphError.value).toBeNull()
  })

  it('syncs the parameter set and overrides then validates and PUTs the graph', async () => {
    const { flow, rawNodes, rawEdges, selectedNodeData, selectedNodeParamSetId, selectedNodeOverrides } = setup()
    rawNodes.value = [makeNode()]
    rawEdges.value = [makeEdge()]
    selectedNodeData.value = makeNode({ id: 'node-1' })
    selectedNodeParamSetId.value = 'ps-1'
    selectedNodeOverrides.value = { temperature: 0.5 }

    await flow.saveGraph()

    expect(selectedNodeData.value?.parameter_set_id).toBe('ps-1')
    expect(selectedNodeData.value?.parameter_overrides).toEqual({ temperature: 0.5 })
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(putMock.mock.calls[0][0]).toBe('/api/v1/pipelines/{pipeline_id}/graph')
    const init = putInit()
    expect(init.params.path.pipeline_id).toBe(PIPELINE_ID)
    expect(init.body.nodes).toHaveLength(1)
    expect(init.body.nodes[0].id).toBe('node-1')
    expect(init.body.edges).toHaveLength(1)
    expect(init.body.edges[0].id).toBe('edge-1')
    expect(flow.saveGraphError.value).toBeNull()
  })

  it('clears the parameter set and overrides when the selected node has none', async () => {
    const { flow, rawNodes, selectedNodeData, selectedNodeParamSetId, selectedNodeOverrides } = setup()
    rawNodes.value = [makeNode()]
    selectedNodeData.value = makeNode({ id: 'node-1', parameter_set_id: 'old', parameter_overrides: { old: 1 } })
    selectedNodeParamSetId.value = undefined
    selectedNodeOverrides.value = {}

    await flow.saveGraph()

    expect(selectedNodeData.value?.parameter_set_id).toBeNull()
    expect(selectedNodeData.value?.parameter_overrides).toBeNull()
  })

  it('skips the selected-node sync when no node is selected', async () => {
    const { flow, rawNodes, selectedNodeData } = setup()
    rawNodes.value = [makeNode()]
    selectedNodeData.value = null

    await flow.saveGraph()

    expect(putMock).toHaveBeenCalledTimes(1)
    expect(flow.saveGraphError.value).toBeNull()
  })

  it('commits draft ownership only after the PUT succeeds and reloads the graph', async () => {
    const { flow, rawNodes, draftLayoutOwnership, commitLayoutOwnership, loadGraph, graphValidationIssues } = setup()
    rawNodes.value = [makeNode()]
    draftLayoutOwnership.value = 'user'
    const issues = [issueFixture()]
    putMock.mockResolvedValueOnce({ data: { validation_issues: issues }, error: undefined })

    await flow.saveGraph()

    expect(commitLayoutOwnership).toHaveBeenCalledWith('user')
    expect(loadGraph).toHaveBeenCalledWith(true)
    expect(graphValidationIssues.value).toEqual(issues)
    expect(commitLayoutOwnership.mock.invocationCallOrder[0]).toBeGreaterThan(putMock.mock.invocationCallOrder[0])
  })

  it('does not commit ownership when no draft ownership is pending', async () => {
    const { flow, rawNodes, draftLayoutOwnership, commitLayoutOwnership, graphValidationIssues } = setup()
    rawNodes.value = [makeNode()]
    draftLayoutOwnership.value = undefined
    putMock.mockResolvedValueOnce({ data: {}, error: undefined })

    await flow.saveGraph()

    expect(commitLayoutOwnership).not.toHaveBeenCalled()
    expect(graphValidationIssues.value).toEqual([])
  })

  it('defaults validation issues to an empty list when the response carries none', async () => {
    const { flow, rawNodes, graphValidationIssues } = setup()
    rawNodes.value = [makeNode()]
    putMock.mockResolvedValueOnce({ data: undefined, error: undefined })

    await flow.saveGraph()

    expect(graphValidationIssues.value).toEqual([])
  })

  it('records saveGraphError and leaves ownership uncommitted when the PUT fails', async () => {
    const { flow, rawNodes, draftLayoutOwnership, commitLayoutOwnership, loadGraph, graphValidationIssues } = setup()
    rawNodes.value = [makeNode()]
    draftLayoutOwnership.value = 'user'
    graphValidationIssues.value = [issueFixture()]
    putMock.mockResolvedValueOnce({ error: { detail: 'save rejected' } })

    await flow.saveGraph()

    expect(flow.saveGraphError.value).toContain('save rejected')
    expect(commitLayoutOwnership).not.toHaveBeenCalled()
    expect(loadGraph).not.toHaveBeenCalled()
    expect(graphValidationIssues.value).toEqual([])
    expect(flow.savingGraph.value).toBe(false)
  })

  it('toggles savingGraph true during the PUT and false after it settles', async () => {
    const { flow, rawNodes } = setup()
    rawNodes.value = [makeNode()]
    const gate = deferred<{ data: Record<string, unknown>; error: undefined }>()
    putMock.mockReturnValueOnce(gate.promise)

    const run = flow.saveGraph()
    await flushPromises()
    expect(flow.savingGraph.value).toBe(true)

    gate.resolve({ data: { validation_issues: [] }, error: undefined })
    await run
    expect(flow.savingGraph.value).toBe(false)
  })
})

describe('usePipelineEditorRunFlow — presentRunSaveFailure', () => {
  it('names the unbound agent nodes when the schema message matches', () => {
    const { flow, unboundAgentNodeLabels } = setup()
    unboundAgentNodeLabels.mockReturnValue(['spec-implementer'])

    flow.presentRunSaveFailure('body.nodes.0: Value error, Agent nodes require an agent')

    expect(flow.runError.value).toBe(
      `views.PipelineEditorView.missing_agent_before_run:${JSON.stringify({ count: 1, nodes: 'spec-implementer' })}`,
    )
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
  })

  it('adds the model-backend prerequisite when no backend is configured', () => {
    const { flow, unboundAgentNodeLabels, needsModelBackend } = setup()
    unboundAgentNodeLabels.mockReturnValue(['spec-implementer', 'spec-reviewer'])
    needsModelBackend.value = true

    flow.presentRunSaveFailure('Agent nodes require an agent')

    expect(flow.runError.value).toBe(
      `views.PipelineEditorView.missing_agent_no_model_backend_before_run:${JSON.stringify({ count: 2, nodes: 'spec-implementer, spec-reviewer' })}`,
    )
    expect(flow.runErrorNeedsModelBackend.value).toBe(true)
  })

  it('falls back to the generic save failure when no agent nodes are unbound', () => {
    const { flow, unboundAgentNodeLabels } = setup()
    unboundAgentNodeLabels.mockReturnValue([])
    flow.runErrorNeedsModelBackend.value = true

    flow.presentRunSaveFailure('Agent nodes require an agent')

    expect(flow.runError.value).toBe(
      `views.PipelineEditorView.failed_to_save_graph:${JSON.stringify({ error: 'Agent nodes require an agent' })}`,
    )
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
  })

  it('falls back to the generic save failure for an unrelated message', () => {
    const { flow, unboundAgentNodeLabels } = setup()
    unboundAgentNodeLabels.mockReturnValue(['spec-implementer'])

    flow.presentRunSaveFailure('body.nodes: something else is wrong')

    expect(flow.runError.value).toBe(
      `views.PipelineEditorView.failed_to_save_graph:${JSON.stringify({ error: 'body.nodes: something else is wrong' })}`,
    )
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
  })
})

describe('usePipelineEditorRunFlow — triggerRun', () => {
  it('returns early while viewing a historic version', async () => {
    const { flow } = setup({ isViewing: true })
    flow.runPrompt.value = 'go'

    await flow.triggerRun()

    expect(putMock).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
    expect(flow.running.value).toBe(false)
  })

  it('returns early when the role cannot run pipelines', async () => {
    const { flow } = setup({ canRunPipeline: false })
    flow.runPrompt.value = 'go'

    await flow.triggerRun()

    expect(putMock).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('returns early when no pipeline is loaded', async () => {
    const { flow } = setup({ pipeline: null })
    flow.runPrompt.value = 'go'

    await flow.triggerRun()

    expect(putMock).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('asks for confirmation on the first empty-prompt submit', async () => {
    const { flow } = setup()
    flow.runPrompt.value = '   '
    await nextTick()

    await flow.triggerRun()

    expect(flow.confirmEmptyRun.value).toBe(true)
    expect(flow.emptyRunWarning.value).toBe('views.PipelineEditorView.empty_run_warning')
    expect(postMock).not.toHaveBeenCalled()
    expect(flow.running.value).toBe(false)
  })

  it('proceeds with an empty input_payload after the empty-prompt confirmation', async () => {
    const { flow } = setup({ canEditGraph: false })
    flow.runPrompt.value = ''
    flow.confirmEmptyRun.value = true
    flow.emptyRunWarning.value = 'warning'

    await flow.triggerRun()

    expect(flow.emptyRunWarning.value).toBeNull()
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postInit().body).toEqual({ pipeline_id: PIPELINE_ID, input_payload: {} })
  })

  it('saves the graph first when the caller can edit the graph', async () => {
    const { flow, rawNodes } = setup()
    flow.showRunDialog.value = true
    flow.runPrompt.value = '  implement the spec  '
    rawNodes.value = [makeNode()]

    await flow.triggerRun()

    expect(putMock).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postInit().body).toEqual({
      pipeline_id: PIPELINE_ID,
      input_payload: { prompt: 'implement the spec' },
    })
    expect(flow.showRunDialog.value).toBe(false)
  })

  it('skips the graph save for a caller who cannot edit the graph', async () => {
    const { flow } = setup({ canEditGraph: false })
    flow.runPrompt.value = 'go'

    await flow.triggerRun()

    expect(putMock).not.toHaveBeenCalled()
    expect(postMock).toHaveBeenCalledTimes(1)
  })

  it('maps a failed graph save through presentRunSaveFailure and does not start the run', async () => {
    const { flow, unboundAgentNodeLabels, rawNodes } = setup()
    unboundAgentNodeLabels.mockReturnValue(['spec-implementer'])
    flow.runPrompt.value = 'implement the spec'
    rawNodes.value = [makeNode()]
    putMock.mockResolvedValueOnce({ error: { detail: 'Agent nodes require an agent' } })
    const expectedMessage = `views.PipelineEditorView.missing_agent_before_run:${JSON.stringify({ count: 1, nodes: 'spec-implementer' })}`

    await flow.triggerRun()

    expect(postMock).not.toHaveBeenCalled()
    expect(flow.runError.value).toBe(expectedMessage)
    expect(flow.running.value).toBe(false)
    expect(flow.saveGraphError.value).toContain('Agent nodes require an agent')
  })

  it('tracks PIPELINE_RUN_STARTED and opens the run detail route on success', async () => {
    const { flow, track, pushSpy } = setup({ canEditGraph: false })
    flow.showRunDialog.value = true
    flow.runPrompt.value = 'go'

    await flow.triggerRun()

    expect(flow.showRunDialog.value).toBe(false)
    expect(track).toHaveBeenCalledWith(ANALYTICS_EVENTS.PIPELINE_RUN_STARTED, { run_id: 'run-1' })
    expect(pushSpy).toHaveBeenCalledWith({ name: 'run-detail', params: { id: 'run-1' } })
  })

  it('reports a missing run and keeps the dialog open when the run response carries no data', async () => {
    const { flow, track, pushSpy } = setup({ canEditGraph: false })
    flow.showRunDialog.value = true
    flow.runPrompt.value = 'go'
    postMock.mockResolvedValueOnce({ data: null, error: undefined })

    await flow.triggerRun()

    expect(track).not.toHaveBeenCalled()
    expect(pushSpy).not.toHaveBeenCalled()
    expect(flow.showRunDialog.value).toBe(true)
    expect(flow.runError.value).toBe('views.PipelineEditorView.failed_to_start_run')
  })

  it('reports the missing run when the response data has no run_id', async () => {
    const { flow, track, pushSpy } = setup({ canEditGraph: false })
    flow.showRunDialog.value = true
    flow.runPrompt.value = 'go'
    postMock.mockResolvedValueOnce({ data: {}, error: undefined })

    await flow.triggerRun()

    expect(track).not.toHaveBeenCalled()
    expect(pushSpy).not.toHaveBeenCalled()
    expect(flow.showRunDialog.value).toBe(true)
    expect(flow.runError.value).toBe('views.PipelineEditorView.failed_to_start_run')
  })

  it('keeps the dialog open and surfaces the problem detail when the run POST returns an error response', async () => {
    const { flow, track, pushSpy } = setup({ canEditGraph: false })
    flow.showRunDialog.value = true
    flow.runPrompt.value = 'go'
    postMock.mockResolvedValueOnce({
      data: undefined,
      error: { type: 'about:blank', title: 'Conflict', status: 409, detail: 'server detail' },
    })

    await flow.triggerRun()

    expect(track).not.toHaveBeenCalled()
    expect(pushSpy).not.toHaveBeenCalled()
    expect(flow.showRunDialog.value).toBe(true)
    expect(flow.runError.value).toBe('server detail')
  })

  it('sets runError and clears the model-backend flag when the run POST fails', async () => {
    const { flow } = setup({ canEditGraph: false })
    flow.runPrompt.value = 'go'
    flow.runErrorNeedsModelBackend.value = true
    postMock.mockRejectedValueOnce(new Error('run_api_fail'))

    await flow.triggerRun()

    expect(flow.runError.value).toBe('run_api_fail')
    expect(flow.runErrorNeedsModelBackend.value).toBe(false)
    expect(flow.running.value).toBe(false)
  })

  it('toggles running true during the run POST and false after it settles', async () => {
    const { flow } = setup({ canEditGraph: false })
    flow.runPrompt.value = 'go'
    const gate = deferred<{ data: { run_id: string }; error: undefined }>()
    postMock.mockReturnValueOnce(gate.promise)

    const run = flow.triggerRun()
    await flushPromises()
    expect(flow.running.value).toBe(true)

    gate.resolve({ data: { run_id: 'run-1' }, error: undefined })
    await run
    expect(flow.running.value).toBe(false)
  })
})

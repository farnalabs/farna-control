import { describe, it, expect, vi, afterEach } from 'vitest'
import { computed, nextTick, ref } from 'vue'
import { MarkerType, type FitViewParams } from '@vue-flow/core'
import { flushPromises } from '@vue/test-utils'
import { usePipelineEditorCanvasKeys } from '../composables/usePipelineEditorCanvasKeys'
import { defaultEdgeForm } from '../views/pipelineEditorConstants'
import type { EdgeFormState } from '../views/pipelineEditorEdgeForm'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'
import type {
  CanvasFlowEdge,
  CanvasNodeProjection,
} from '../types/pipeline-graph-projection'

vi.mock('vue-i18n', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))

function canvasNode(id: string, x: number, y: number): CanvasNodeProjection {
  return {
    id,
    type: 'agent',
    position: { x, y },
    data: {
      label: id,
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

function makeEdge(id: string, source = 'a', target = 'b'): EditorEdge {
  return {
    id,
    source_node_id: source,
    target_node_id: target,
    edge_type: 'normal',
    source_port: 'out',
    target_port: 'in',
  }
}

function flowEdge(id: string, source: string, target: string): CanvasFlowEdge {
  return {
    id,
    source,
    target,
    type: 'smoothstep',
    animated: false,
    style: {},
    markerEnd: { type: MarkerType.ArrowClosed, width: 16, height: 16, color: '#000' },
    data: {
      hitl_review_config: null,
      edge_type: 'normal',
      condition_expression: null,
      max_iterations: 0,
      routing_label: '',
    },
  }
}

function fireKey(
  target: HTMLElement,
  handler: (event: KeyboardEvent) => void,
  init: KeyboardEventInit,
): KeyboardEvent {
  const event = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })
  target.addEventListener('keydown', handler, { once: true })
  target.dispatchEvent(event)
  return event
}

function appendGraphNode(canvas: HTMLElement, id: string): HTMLElement {
  const element = document.createElement('div')
  element.className = 'vue-flow__node'
  element.dataset.id = id
  element.tabIndex = 0
  canvas.appendChild(element)
  return element
}

function makeHarness() {
  const canvas = document.createElement('div')
  document.body.appendChild(canvas)
  const canvasRef = ref<HTMLElement | null>(canvas)
  const canvasPaletteInputRef = ref<HTMLInputElement | null>(null)
  const canvasAnnouncement = ref('')
  const readOnlyFlag = ref(false)
  const selectedNodeData = ref<EditorNode | null>(null)
  const selectedEdgeData = ref<EditorEdge | null>(null)
  const rawNodes = ref<EditorNode[]>([])
  const rawEdges = ref<EditorEdge[]>([])
  const flowNodes = ref<CanvasNodeProjection[]>([])
  const flowEdges = ref<CanvasFlowEdge[]>([])
  const edgeForm: EdgeFormState = { ...defaultEdgeForm }
  const layoutUserOwned = ref(false)
  const setDraftLayoutOwnership = vi.fn()
  const rebindSelectedNode = vi.fn()
  const addNode = vi.fn()
  const arrangeGraph = vi.fn()
  const fitView = vi.fn(async (_options?: FitViewParams) => true)
  const openVersionTimeline = vi.fn()
  const onPaneClick = vi.fn()
  const onEdgeClick = vi.fn()
  const keys = usePipelineEditorCanvasKeys({
    canvasRef,
    canvasPaletteInputRef,
    canvasAnnouncement,
    displayNodes: computed(() => flowNodes.value),
    inspectSourceEdges: computed(() => rawEdges.value),
    graphReadOnly: computed(() => readOnlyFlag.value),
    selectedNodeData,
    selectedEdgeData,
    rawNodes,
    rawEdges,
    flowNodes,
    flowEdges,
    edgeForm,
    layoutUserOwned,
    setDraftLayoutOwnership,
    rebindSelectedNode,
    addNode,
    arrangeGraph,
    fitView,
    openVersionTimeline,
    onPaneClick,
    onEdgeClick,
  })
  return {
    canvas,
    canvasRef,
    canvasPaletteInputRef,
    canvasAnnouncement,
    readOnlyFlag,
    selectedNodeData,
    selectedEdgeData,
    rawNodes,
    rawEdges,
    flowNodes,
    flowEdges,
    edgeForm,
    layoutUserOwned,
    setDraftLayoutOwnership,
    rebindSelectedNode,
    addNode,
    arrangeGraph,
    fitView,
    openVersionTimeline,
    onPaneClick,
    onEdgeClick,
    keys,
  }
}

afterEach(() => {
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('usePipelineEditorCanvasKeys', () => {
  it('builds the command list, filters by query and resets the selection when the query changes', async () => {
    const { keys } = makeHarness()
    expect(keys.canvasCommands.value.map((command) => command.id)).toEqual([
      'add-node',
      'connect',
      'arrange',
      'toggle-hitl',
      'fit',
      'timeline',
    ])
    expect(keys.filteredCanvasCommands.value).toHaveLength(6)

    keys.canvasPaletteIndex.value = 3
    keys.canvasPaletteQuery.value = ' FIT '
    await nextTick()
    expect(keys.filteredCanvasCommands.value.map((command) => command.id)).toEqual(['fit'])
    expect(keys.canvasPaletteIndex.value).toBe(0)

    keys.canvasPaletteQuery.value = 'no-match'
    await nextTick()
    expect(keys.filteredCanvasCommands.value).toHaveLength(0)
  })

  it('offers only the read commands when the graph is read-only', () => {
    const { keys, readOnlyFlag } = makeHarness()
    readOnlyFlag.value = true
    expect(keys.canvasCommands.value.map((command) => command.id)).toEqual(['fit', 'timeline'])
    expect(keys.canvasCommands.value.every((command) => command.shortcut === '')).toBe(true)
  })

  it('opens the palette on Ctrl/Meta+K, focuses its input and ignores the shortcut while open or typing', async () => {
    const { keys, canvas, canvasPaletteInputRef } = makeHarness()
    const input = document.createElement('input')
    canvas.appendChild(input)
    canvasPaletteInputRef.value = input
    const focusSpy = vi.spyOn(input, 'focus')
    keys.canvasPaletteQuery.value = 'stale'
    keys.canvasPaletteIndex.value = 4

    const ctrlEvent = fireKey(canvas, keys.onCanvasKeydown, { key: 'K', ctrlKey: true })
    expect(keys.canvasPaletteOpen.value).toBe(true)
    expect(keys.canvasPaletteQuery.value).toBe('')
    expect(keys.canvasPaletteIndex.value).toBe(0)
    expect(ctrlEvent.defaultPrevented).toBe(true)
    await flushPromises()
    expect(focusSpy).toHaveBeenCalledTimes(1)

    keys.canvasPaletteOpen.value = false
    const metaEvent = fireKey(canvas, keys.onCanvasKeydown, { key: 'k', metaKey: true })
    expect(keys.canvasPaletteOpen.value).toBe(true)
    expect(metaEvent.defaultPrevented).toBe(true)

    keys.canvasPaletteQuery.value = 'kept'
    keys.canvasPaletteOpen.value = true
    fireKey(canvas, keys.onCanvasKeydown, { key: 'k', ctrlKey: true })
    expect(keys.canvasPaletteOpen.value).toBe(true)
    expect(keys.canvasPaletteQuery.value).toBe('kept')

    keys.canvasPaletteOpen.value = false
    const typingEvent = fireKey(input, keys.onCanvasKeydown, { key: 'k', ctrlKey: true })
    expect(keys.canvasPaletteOpen.value).toBe(false)
    expect(typingEvent.defaultPrevented).toBe(false)
  })

  it('adds an agent node with A or a and ignores modified letter presses', () => {
    const { keys, addNode } = makeHarness()
    const lower = new KeyboardEvent('keydown', { key: 'a', cancelable: true })
    keys.onCanvasKeydown(lower)
    expect(addNode).toHaveBeenCalledWith('agent')
    expect(lower.defaultPrevented).toBe(true)

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'A', cancelable: true }))
    expect(addNode).toHaveBeenCalledTimes(2)

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'a', ctrlKey: true, cancelable: true }))
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'e', metaKey: true, cancelable: true }))
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'a', altKey: true, cancelable: true }))
    expect(addNode).toHaveBeenCalledTimes(2)
    expect(keys.keyboardConnectSourceId.value).toBeNull()
  })

  it('starts a keyboard connection from the focused or selected node and cancels on Escape', () => {
    const { keys, canvas, canvasAnnouncement, selectedNodeData } = makeHarness()

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'e', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBeNull()
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_no_source')

    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'E', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBe('a')
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_started')

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBeNull()
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_cancelled')

    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    const focused = appendGraphNode(canvas, 'b')
    focused.focus()
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'e', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBe('b')
  })

  it('refuses keyboard writes when the graph is read-only', () => {
    const { keys, readOnlyFlag, selectedNodeData, selectedEdgeData, rawNodes, rawEdges, flowNodes, flowEdges, edgeForm, fitView, openVersionTimeline } =
      makeHarness()
    readOnlyFlag.value = true
    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    selectedEdgeData.value = makeEdge('e1')
    rawNodes.value = [{ id: 'a', node_type: 'agent', position: { x: 0, y: 0 } }]
    flowNodes.value = [canvasNode('a', 0, 0)]

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'e', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBeNull()

    keys.connectNodes('a', 'b')
    expect(rawEdges.value).toHaveLength(0)
    expect(flowEdges.value).toHaveLength(0)

    keys.nudgeFocusedNode('ArrowRight')
    expect(flowNodes.value[0].position).toEqual({ x: 0, y: 0 })

    keys.toggleSelectedEdgeHitl()
    expect(edgeForm.hitl_enabled).toBe(false)

    keys.runCanvasCommand('connect')
    expect(keys.keyboardConnectSourceId.value).toBeNull()

    keys.runCanvasCommand('fit')
    expect(fitView).toHaveBeenCalledWith({ padding: 0.1 })
    keys.runCanvasCommand('timeline')
    expect(openVersionTimeline).toHaveBeenCalledTimes(1)
  })

  it('completes a pending keyboard connection against the focused node', () => {
    const { keys, canvas, rawEdges, canvasAnnouncement } = makeHarness()
    keys.keyboardConnectSourceId.value = 'a'

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }))
    expect(keys.keyboardConnectSourceId.value).toBe('a')
    expect(rawEdges.value).toHaveLength(0)

    const target = appendGraphNode(canvas, 'b')
    target.focus()
    const event = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true })
    keys.onCanvasKeydown(event)
    expect(event.defaultPrevented).toBe(true)
    expect(rawEdges.value).toHaveLength(1)
    expect(rawEdges.value[0].source_node_id).toBe('a')
    expect(rawEdges.value[0].target_node_id).toBe('b')
    expect(keys.keyboardConnectSourceId.value).toBeNull()
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_done')

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }))
    expect(rawEdges.value).toHaveLength(1)
  })

  it('creates a projected edge once and refuses duplicates and self-connections', () => {
    const { keys, rawEdges, flowEdges, canvasAnnouncement } = makeHarness()

    keys.connectNodes('a', 'a')
    expect(rawEdges.value).toHaveLength(0)

    keys.connectNodes('a', 'b')
    expect(rawEdges.value).toHaveLength(1)
    expect(flowEdges.value).toHaveLength(1)
    expect(flowEdges.value[0].source).toBe('a')
    expect(flowEdges.value[0].target).toBe('b')
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_done')

    keys.connectNodes('a', 'b')
    expect(rawEdges.value).toHaveLength(1)
    expect(flowEdges.value).toHaveLength(1)
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_connect_duplicate')

    rawEdges.value = []
    flowEdges.value = [flowEdge('existing', 'a', 'b')]
    keys.connectNodes('a', 'b')
    expect(rawEdges.value).toHaveLength(1)
    expect(flowEdges.value).toHaveLength(1)
    expect(flowEdges.value[0].id).toBe('existing')
  })

  it('nudges the focused or selected node and records layout ownership', () => {
    const {
      keys,
      canvas,
      rawNodes,
      flowNodes,
      selectedNodeData,
      layoutUserOwned,
      setDraftLayoutOwnership,
      rebindSelectedNode,
      canvasAnnouncement,
    } = makeHarness()
    rawNodes.value = [
      { id: 'a', node_type: 'agent', position: { x: 100, y: 100 } },
      { id: 'no-position' },
      { id: 'other', node_type: 'agent', position: { x: 0, y: 0 } },
    ]
    flowNodes.value = [canvasNode('a', 100, 100), canvasNode('other', 0, 0)]
    const focused = appendGraphNode(canvas, 'a')
    focused.focus()

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowLeft', shiftKey: true, cancelable: true }))
    expect(rawNodes.value[0].position).toEqual({ x: 80, y: 100 })
    expect(flowNodes.value[0].position).toEqual({ x: 80, y: 100 })
    expect(layoutUserOwned.value).toBe(true)
    expect(setDraftLayoutOwnership).toHaveBeenCalledWith('user')
    expect(rebindSelectedNode).toHaveBeenCalledTimes(1)
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_node_nudged')

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowUp', shiftKey: true, cancelable: true }))
    expect(flowNodes.value[0].position).toEqual({ x: 80, y: 80 })

    focused.blur()
    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowRight', shiftKey: true, cancelable: true }))
    expect(flowNodes.value[0].position).toEqual({ x: 100, y: 80 })

    selectedNodeData.value = { id: 'ghost', node_type: 'agent' }
    keys.nudgeFocusedNode('ArrowRight')
    expect(flowNodes.value[0].position).toEqual({ x: 100, y: 80 })

    selectedNodeData.value = null
    expect(() => keys.nudgeFocusedNode('ArrowRight')).not.toThrow()
  })

  it('moves focus between nodes with arrow keys and tolerates an empty canvas', () => {
    const { keys, canvas, flowNodes, selectedNodeData, canvasRef } = makeHarness()
    selectedNodeData.value = null
    ;(document.activeElement as HTMLElement | null)?.blur()

    expect(() =>
      keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowRight', cancelable: true })),
    ).not.toThrow()

    flowNodes.value = [canvasNode('a', 0, 0), canvasNode('b', 200, 0)]
    const first = appendGraphNode(canvas, 'a')
    const second = appendGraphNode(canvas, 'b')

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowRight', cancelable: true }))
    expect(document.activeElement).toBe(first)

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowRight', cancelable: true }))
    expect(document.activeElement).toBe(second)

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowRight', cancelable: true }))
    expect(document.activeElement).toBe(second)

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'ArrowLeft', cancelable: true }))
    expect(document.activeElement).toBe(first)

    expect(keys.nodeIdInDirection('missing', 'ArrowRight')).toBeNull()
    expect(keys.canvasNodeElement('missing')).toBeNull()
    canvasRef.value = null
    expect(keys.canvasNodeElement('a')).toBeNull()
  })

  it('opens a focused canvas edge from Enter or Space and ignores unrelated presses', () => {
    const { keys, canvas, rawEdges, onEdgeClick } = makeHarness()
    rawEdges.value = [makeEdge('e1')]
    const edge = document.createElement('div')
    edge.className = 'vue-flow__edge'
    edge.dataset.id = 'e1'
    const label = document.createElement('span')
    edge.appendChild(label)
    canvas.appendChild(edge)

    const enterEvent = fireKey(label, keys.onCanvasKeydown, { key: 'Enter' })
    expect(enterEvent.defaultPrevented).toBe(true)
    expect(onEdgeClick).toHaveBeenCalledWith({ edge: { id: 'e1' } })

    fireKey(label, keys.onCanvasKeydown, { key: ' ' })
    fireKey(label, keys.onCanvasKeydown, { key: 'Spacebar' })
    expect(onEdgeClick).toHaveBeenCalledTimes(3)

    const orphan = document.createElement('div')
    orphan.className = 'vue-flow__edge'
    orphan.dataset.id = 'flow-only'
    canvas.appendChild(orphan)
    const orphanEvent = fireKey(orphan, keys.onCanvasKeydown, { key: 'Enter' })
    expect(orphanEvent.defaultPrevented).toBe(false)
    expect(onEdgeClick).toHaveBeenCalledTimes(3)

    const canvasEvent = fireKey(canvas, keys.onCanvasKeydown, { key: 'Enter' })
    expect(canvasEvent.defaultPrevented).toBe(false)

    const otherKey = fireKey(label, keys.onCanvasKeydown, { key: 'z' })
    expect(otherKey.defaultPrevented).toBe(false)
    expect(onEdgeClick).toHaveBeenCalledTimes(3)

    const nullTarget = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true })
    keys.onCanvasKeydown(nullTarget)
    expect(nullTarget.defaultPrevented).toBe(false)
  })

  it('navigates, closes and runs palette commands through the palette key handler', async () => {
    const { keys, canvas, addNode } = makeHarness()
    const input = document.createElement('input')
    canvas.appendChild(input)

    const prevented = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    prevented.preventDefault()
    keys.onCanvasPaletteKeydown(prevented)
    expect(keys.canvasPaletteOpen.value).toBe(false)

    keys.canvasPaletteOpen.value = true
    const focusSpy = vi.spyOn(canvas, 'focus')
    const escape = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    keys.onCanvasPaletteKeydown(escape)
    expect(keys.canvasPaletteOpen.value).toBe(false)
    expect(escape.defaultPrevented).toBe(true)
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true })

    keys.canvasPaletteOpen.value = true
    const count = keys.filteredCanvasCommands.value.length
    const down = new KeyboardEvent('keydown', { key: 'ArrowDown', cancelable: true })
    keys.onCanvasPaletteKeydown(down)
    expect(down.defaultPrevented).toBe(true)
    expect(keys.canvasPaletteIndex.value).toBe(1)

    const up = new KeyboardEvent('keydown', { key: 'ArrowUp', cancelable: true })
    keys.onCanvasPaletteKeydown(up)
    expect(up.defaultPrevented).toBe(true)
    expect(keys.canvasPaletteIndex.value).toBe(0)

    keys.onCanvasPaletteKeydown(new KeyboardEvent('keydown', { key: 'ArrowUp', cancelable: true }))
    expect(keys.canvasPaletteIndex.value).toBe(count - 1)

    keys.canvasPaletteQuery.value = 'no-match'
    await nextTick()
    keys.onCanvasPaletteKeydown(new KeyboardEvent('keydown', { key: 'ArrowDown', cancelable: true }))
    expect(keys.canvasPaletteIndex.value).toBe(0)
    keys.onCanvasPaletteKeydown(new KeyboardEvent('keydown', { key: 'ArrowUp', cancelable: true }))
    expect(keys.canvasPaletteIndex.value).toBe(0)

    keys.onCanvasPaletteKeydown(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }))
    expect(keys.canvasPaletteOpen.value).toBe(true)

    const neutral = new KeyboardEvent('keydown', { key: 'x', cancelable: true })
    keys.onCanvasPaletteKeydown(neutral)
    expect(neutral.defaultPrevented).toBe(false)
    expect(keys.canvasPaletteIndex.value).toBe(0)

    keys.canvasPaletteQuery.value = ''
    await nextTick()
    const button = document.createElement('button')
    canvas.appendChild(button)
    const buttonEvent = fireKey(button, keys.onCanvasPaletteKeydown, { key: 'Enter' })
    expect(buttonEvent.defaultPrevented).toBe(false)
    expect(addNode).not.toHaveBeenCalled()

    const inputEvent = fireKey(input, keys.onCanvasPaletteKeydown, { key: 'Enter' })
    expect(inputEvent.defaultPrevented).toBe(true)
    expect(addNode).toHaveBeenCalledWith('agent')
    expect(keys.canvasPaletteOpen.value).toBe(false)
  })

  it('runs every palette command and ignores unknown command ids', () => {
    const {
      keys,
      canvas,
      selectedNodeData,
      selectedEdgeData,
      edgeForm,
      addNode,
      arrangeGraph,
      fitView,
      openVersionTimeline,
      canvasAnnouncement,
    } = makeHarness()
    const focusSpy = vi.spyOn(canvas, 'focus')

    keys.runCanvasCommand('add-node')
    expect(addNode).toHaveBeenCalledWith('agent')

    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    keys.runCanvasCommand('connect')
    expect(keys.keyboardConnectSourceId.value).toBe('a')

    keys.runCanvasCommand('arrange')
    expect(arrangeGraph).toHaveBeenCalledTimes(1)
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_arranged')

    keys.runCanvasCommand('fit')
    expect(fitView).toHaveBeenCalledWith({ padding: 0.1 })
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_fit_done')

    keys.toggleSelectedEdgeHitl()
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_toggle_hitl_no_edge')

    selectedEdgeData.value = makeEdge('e1')
    keys.runCanvasCommand('toggle-hitl')
    expect(edgeForm.hitl_enabled).toBe(true)
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_toggle_hitl_on')
    keys.toggleSelectedEdgeHitl()
    expect(edgeForm.hitl_enabled).toBe(false)
    expect(canvasAnnouncement.value).toBe('views.PipelineEditorView.canvas_toggle_hitl_off')

    keys.runCanvasCommand('timeline')
    expect(openVersionTimeline).toHaveBeenCalledTimes(1)

    expect(() => keys.runCanvasCommand('unknown')).not.toThrow()
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true })
  })

  it('clears the selection on Escape when no keyboard connect is pending', () => {
    const { keys, canvas, selectedNodeData, selectedEdgeData, onPaneClick } = makeHarness()
    const focusSpy = vi.spyOn(canvas, 'focus')

    selectedNodeData.value = { id: 'a', node_type: 'agent' }
    const nodeEscape = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    keys.onCanvasKeydown(nodeEscape)
    expect(nodeEscape.defaultPrevented).toBe(true)
    expect(onPaneClick).toHaveBeenCalledTimes(1)
    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true })

    selectedNodeData.value = null
    selectedEdgeData.value = makeEdge('e1')
    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    expect(onPaneClick).toHaveBeenCalledTimes(2)

    selectedEdgeData.value = null
    const idleEscape = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true })
    keys.onCanvasKeydown(idleEscape)
    expect(idleEscape.defaultPrevented).toBe(false)
    expect(onPaneClick).toHaveBeenCalledTimes(2)
  })

  it('does not throw when the canvas element is absent', async () => {
    const { keys, canvasRef, canvasPaletteInputRef, fitView } = makeHarness()
    canvasRef.value = null
    canvasPaletteInputRef.value = null

    keys.onCanvasKeydown(new KeyboardEvent('keydown', { key: 'k', ctrlKey: true, cancelable: true }))
    await flushPromises()
    expect(keys.canvasPaletteOpen.value).toBe(true)

    keys.onCanvasPaletteKeydown(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    expect(keys.canvasPaletteOpen.value).toBe(false)

    keys.runCanvasCommand('fit')
    expect(fitView).toHaveBeenCalledWith({ padding: 0.1 })
  })
})

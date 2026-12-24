import { computed, nextTick, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { FitView } from '@vue-flow/core'
import type { CanvasFlowEdge, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import { randomUuid } from '../lib/randomId'
import { convertBackendEdge } from '../views/pipelineEditorGraph'
import type { EdgeFormState } from '../views/pipelineEditorEdgeForm'
import type { CanvasEdgeClickEvent, EditorEdge, EditorNode } from '../views/pipelineEditorTypes'
import {
  NODE_NUDGE_STEP,
  arrowAxisDelta,
  filterCanvasCommands,
  isTypingTarget,
  nearestNodeInDirection,
  type CanvasCommand,
  type PositionedCanvasNode,
} from '../views/pipelineEditorCanvasKeyboard'

/**
 * Canvas keyboard operation and command palette for
 * `views/PipelineEditorView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) so the editor
 * file stays within its line allowance. The view owns the graph state and the
 * element refs it hands in; this composable owns the palette state, keyboard
 * connection state and every canvas-scoped key handler.
 *
 * FAR-2464: keyboard equivalents for the canvas's mouse-only operations.
 * Everything is scoped to the canvas element (it is the focus owner), so a
 * global shortcut never fires while the user is typing in a toolbar input, the
 * inspector or a dialog. Historic (read-only) view keeps its existing
 * semantics: the palette only offers read actions (Fit view, Open version
 * timeline), arrow keys move focus only, and nudge/connect/add are
 * early-returned.
 */
export interface UsePipelineEditorCanvasKeysOptions {
  /** The canvas element the keyboard interactions are scoped to. */
  canvasRef: Ref<HTMLElement | null>
  /** The command-palette search input the palette focuses when it opens. */
  canvasPaletteInputRef: Ref<HTMLInputElement | null>
  /** The view's polite live-region ref that announces canvas mutations. */
  canvasAnnouncement: Ref<string>
  /** The graph currently shown on the canvas. */
  displayNodes: ComputedRef<CanvasNodeProjection[]>
  /** The backend edges behind the canvas, used to open a focused edge. */
  inspectSourceEdges: ComputedRef<EditorEdge[]>
  /** True when the graph is read-only (historic view or missing edit role). */
  graphReadOnly: ComputedRef<boolean>
  /** The inspector's selected node and edge, shared with keyboard commands. */
  selectedNodeData: Ref<EditorNode | null>
  selectedEdgeData: Ref<EditorEdge | null>
  /** The editable graph model the canvas writes through. */
  rawNodes: Ref<EditorNode[]>
  rawEdges: Ref<EditorEdge[]>
  flowNodes: Ref<CanvasNodeProjection[]>
  flowEdges: Ref<CanvasFlowEdge[]>
  /** The edge-inspector form the HITL palette command toggles. */
  edgeForm: EdgeFormState
  /** Layout provenance written by the nudge shortcut. */
  layoutUserOwned: Ref<boolean>
  setDraftLayoutOwnership: (ownership: 'user' | 'generated' | undefined) => void
  rebindSelectedNode: () => void
  /** Canvas operations the palette commands invoke. */
  addNode: (nodeType: 'agent' | 'router' | 'hitl' | 'connector') => void
  arrangeGraph: () => void
  fitView: FitView
  openVersionTimeline: () => void
  onPaneClick: () => void
  onEdgeClick: (event: CanvasEdgeClickEvent) => void
}

export function usePipelineEditorCanvasKeys({
  canvasRef,
  canvasPaletteInputRef,
  canvasAnnouncement,
  displayNodes,
  inspectSourceEdges,
  graphReadOnly,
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
}: UsePipelineEditorCanvasKeysOptions) {
  const { t } = useI18n()

  const canvasPaletteOpen = ref(false)
  const canvasPaletteQuery = ref('')
  const canvasPaletteIndex = ref(0)
  const keyboardConnectSourceId = ref<string | null>(null)
  // Only read actions survive when the graph is read-only (historic view, or a
  // role that cannot update it): every write command mutates the live graph.
  const canvasCommands = computed<CanvasCommand[]>(() => {
    const writeCommands: CanvasCommand[] = [
      { id: 'add-node', label: t('views.PipelineEditorView.canvas_command_add_node'), shortcut: 'A' },
      { id: 'connect', label: t('views.PipelineEditorView.canvas_command_connect'), shortcut: 'E' },
      { id: 'arrange', label: t('views.PipelineEditorView.canvas_command_arrange'), shortcut: '' },
      { id: 'toggle-hitl', label: t('views.PipelineEditorView.canvas_command_toggle_hitl'), shortcut: '' },
    ]
    const readCommands: CanvasCommand[] = [
      { id: 'fit', label: t('views.PipelineEditorView.canvas_command_fit'), shortcut: '' },
      { id: 'timeline', label: t('views.PipelineEditorView.canvas_command_timeline'), shortcut: '' },
    ]
    return graphReadOnly.value ? readCommands : [...writeCommands, ...readCommands]
  })
  const filteredCanvasCommands = computed(() =>
    filterCanvasCommands(canvasCommands.value, canvasPaletteQuery.value),
  )
  // Filtering shrinks the list, so a selection made before typing can point at a
  // command that no longer exists (or at a different one). Reset the selection
  // whenever the query changes so Enter always runs the highlighted command.
  watch(canvasPaletteQuery, () => {
    canvasPaletteIndex.value = 0
  })

  function canvasNodeElement(id: string): HTMLElement | null {
    const root = canvasRef.value
    if (!root) return null
    return Array.from(root.querySelectorAll<HTMLElement>('.vue-flow__node')).find(
      (el) => el.dataset.id === id,
    ) ?? null
  }

  function focusedGraphNodeId(): string | null {
    const active = document.activeElement as HTMLElement | null
    return active?.closest<HTMLElement>('.vue-flow__node')?.dataset.id ?? null
  }

  function focusGraphNode(id: string): void {
    canvasNodeElement(id)?.focus({ preventScroll: true })
  }

  /** Nearest node in the pressed direction, by flow position (geometry only). */
  function nodeIdInDirection(fromId: string, key: string): string | null {
    return nearestNodeInDirection(displayNodes.value, fromId, key)
  }

  function announceCanvas(message: string): void {
    canvasAnnouncement.value = message
  }

  function startKeyboardConnect(): void {
    if (graphReadOnly.value) return
    const sourceId = focusedGraphNodeId() ?? selectedNodeData.value?.id ?? null
    if (!sourceId) {
      announceCanvas(t('views.PipelineEditorView.canvas_connect_no_source'))
      return
    }
    keyboardConnectSourceId.value = sourceId
    announceCanvas(t('views.PipelineEditorView.canvas_connect_started'))
  }

  /** Create the edge through the same raw/flow model a mouse connection uses. */
  function connectNodes(sourceId: string, targetId: string): void {
    if (graphReadOnly.value || sourceId === targetId) return
    const duplicate = rawEdges.value.some(
      (edge) => edge.source_node_id === sourceId && edge.target_node_id === targetId,
    )
    if (duplicate) {
      announceCanvas(t('views.PipelineEditorView.canvas_connect_duplicate'))
      return
    }
    const id = randomUuid()
    const edge = {
      id,
      source_node_id: sourceId,
      target_node_id: targetId,
      edge_type: 'normal',
      condition_expression: null,
      max_iterations: 0,
      routing_label: '',
      hitl_review_config: null,
      source_port: 'out',
      target_port: 'in',
    }
    rawEdges.value = [...rawEdges.value, edge]
    // The canvas edge is projected from the backend edge so it carries the same
    // id and data; one created by Vue Flow's `addEdges` has neither, and its
    // properties panel then never opens (see FAR-2855).
    flowEdges.value = flowEdges.value.some((flowEdge) => flowEdge.source === sourceId && flowEdge.target === targetId)
      ? flowEdges.value
      : [...flowEdges.value, convertBackendEdge(edge, flowEdges.value.length)]
    announceCanvas(t('views.PipelineEditorView.canvas_connect_done'))
  }

  /** Shift+Arrow keyboard nudge; a normal arrow moves focus between nodes. */
  function nudgeFocusedNode(key: string): void {
    if (graphReadOnly.value) return
    const id = focusedGraphNodeId() ?? selectedNodeData.value?.id ?? null
    if (!id) return
    const dx = arrowAxisDelta(key, 'ArrowRight', 'ArrowLeft')
    const dy = arrowAxisDelta(key, 'ArrowDown', 'ArrowUp')
    let movedAny = false
    const nudge = <T extends PositionedCanvasNode>(nodes: T[]): T[] =>
      nodes.map((node) => {
        if (node.id !== id || !node.position) return node
        movedAny = true
        return {
          ...node,
          position: {
            x: node.position.x + dx * NODE_NUDGE_STEP,
            y: node.position.y + dy * NODE_NUDGE_STEP,
          },
        }
      })
    rawNodes.value = nudge(rawNodes.value)
    flowNodes.value = nudge(flowNodes.value)
    if (!movedAny) return
    layoutUserOwned.value = true
    setDraftLayoutOwnership('user')
    rebindSelectedNode()
    announceCanvas(t('views.PipelineEditorView.canvas_node_nudged'))
  }

  function toggleSelectedEdgeHitl(): void {
    if (graphReadOnly.value) return
    if (!selectedEdgeData.value) {
      announceCanvas(t('views.PipelineEditorView.canvas_toggle_hitl_no_edge'))
      return
    }
    edgeForm.hitl_enabled = !edgeForm.hitl_enabled
    announceCanvas(
      edgeForm.hitl_enabled
        ? t('views.PipelineEditorView.canvas_toggle_hitl_on')
        : t('views.PipelineEditorView.canvas_toggle_hitl_off'),
    )
  }

  function openCanvasPalette(): void {
    canvasPaletteOpen.value = true
    canvasPaletteQuery.value = ''
    canvasPaletteIndex.value = 0
    void nextTick(() => canvasPaletteInputRef.value?.focus())
  }

  function closeCanvasPalette(): void {
    canvasPaletteOpen.value = false
    canvasRef.value?.focus({ preventScroll: true })
  }

  function runCanvasCommand(commandId: string): void {
    canvasPaletteOpen.value = false
    switch (commandId) {
      case 'add-node':
        addNode('agent')
        break
      case 'connect':
        startKeyboardConnect()
        break
      case 'arrange':
        arrangeGraph()
        announceCanvas(t('views.PipelineEditorView.canvas_arranged'))
        break
      case 'fit':
        void fitView({ padding: 0.1 })
        announceCanvas(t('views.PipelineEditorView.canvas_fit_done'))
        break
      case 'toggle-hitl':
        toggleSelectedEdgeHitl()
        break
      case 'timeline':
        openVersionTimeline()
        break
    }
    canvasRef.value?.focus({ preventScroll: true })
  }

  function onCanvasPaletteKeydown(event: KeyboardEvent): void {
    if (event.defaultPrevented) return
    if (event.key === 'Escape') {
      event.preventDefault()
      closeCanvasPalette()
      return
    }
    const count = filteredCanvasCommands.value.length
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      canvasPaletteIndex.value = count === 0 ? 0 : (canvasPaletteIndex.value + 1) % count
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      canvasPaletteIndex.value = count === 0 ? 0 : (canvasPaletteIndex.value - 1 + count) % count
      return
    }
    if (event.key === 'Enter') {
      // A focused option button runs its command through its own click handler.
      if ((event.target as HTMLElement | null)?.tagName === 'BUTTON') return
      event.preventDefault()
      const command = filteredCanvasCommands.value[canvasPaletteIndex.value]
      if (command) runCanvasCommand(command.id)
    }
  }

  /** Escape: cancel an in-progress keyboard connect, else clear the selection. */
  function handleCanvasEscape(event: KeyboardEvent): void {
    if (keyboardConnectSourceId.value) {
      keyboardConnectSourceId.value = null
      announceCanvas(t('views.PipelineEditorView.canvas_connect_cancelled'))
      return
    }
    if (selectedNodeData.value || selectedEdgeData.value) {
      event.preventDefault()
      onPaneClick()
      canvasRef.value?.focus({ preventScroll: true })
    }
  }

  /** Enter: complete a pending keyboard connect against the focused node. */
  function handleCanvasConnectConfirm(event: KeyboardEvent): void {
    const sourceId = keyboardConnectSourceId.value
    if (!sourceId) return
    const targetId = focusedGraphNodeId()
    if (!targetId) return
    event.preventDefault()
    connectNodes(sourceId, targetId)
    keyboardConnectSourceId.value = null
  }

  /** Arrow keys: Shift nudges the focused node, otherwise move focus. */
  function handleCanvasArrow(event: KeyboardEvent): void {
    event.preventDefault()
    if (event.shiftKey) {
      nudgeFocusedNode(event.key)
      return
    }
    const currentId = focusedGraphNodeId() ?? selectedNodeData.value?.id ?? null
    if (!currentId) {
      const first = displayNodes.value[0]?.id
      if (first) focusGraphNode(first)
      return
    }
    const nextId = nodeIdInDirection(currentId, event.key)
    if (nextId) focusGraphNode(nextId)
  }

  /**
   * FAR-2816: Enter/Space on a focused canvas edge opens its properties.
   *
   * Vue Flow puts the edge in the tab order (see `defaultEdgeOptions`) but only a
   * pointer click emits `edge-click`, so a keyboard user could focus an edge and
   * get no further. The edge's <g> carries Vue Flow's `data-id`, which is enough
   * to route the key press through the same click path.
   */
  function activateFocusedCanvasEdge(event: KeyboardEvent): boolean {
    if (event.key !== 'Enter' && event.key !== ' ' && event.key !== 'Spacebar') return false
    const target = event.target instanceof Element ? event.target : null
    // Edges render as SVG <g class="vue-flow__edge" data-id="..."> (SVGElement
    // carries `.dataset` just like HTMLElement does).
    const edgeId = target?.closest<SVGElement>('.vue-flow__edge')?.dataset.id
    if (!edgeId) return false
    if (!inspectSourceEdges.value.some((edge) => edge.id === edgeId)) return false
    event.preventDefault()
    onEdgeClick({ edge: { id: edgeId } })
    return true
  }

  /**
   * Canvas-scoped key handling. Deliberately ignores events originating in an
   * editable control (the palette input has its own handler) so typing a node
   * label can never trigger a shortcut.
   */
  function onCanvasKeydown(event: KeyboardEvent): void {
    if (canvasPaletteOpen.value || isTypingTarget(event.target)) return
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault()
      event.stopPropagation()
      openCanvasPalette()
      return
    }
    // Modified key presses belong to the browser/OS (Ctrl+A, Cmd+E, ...), not the
    // canvas shortcuts below.
    if (event.ctrlKey || event.metaKey || event.altKey) return
    if (activateFocusedCanvasEdge(event)) return
    switch (event.key) {
      case 'Escape':
        handleCanvasEscape(event)
        return
      case 'a':
      case 'A':
        event.preventDefault()
        addNode('agent')
        return
      case 'e':
      case 'E':
        event.preventDefault()
        startKeyboardConnect()
        return
      case 'Enter':
        handleCanvasConnectConfirm(event)
        return
    }
    if (event.key.startsWith('Arrow')) handleCanvasArrow(event)
  }

  return {
    canvasPaletteOpen,
    canvasPaletteQuery,
    canvasPaletteIndex,
    keyboardConnectSourceId,
    canvasCommands,
    filteredCanvasCommands,
    isTypingTarget,
    canvasNodeElement,
    nodeIdInDirection,
    startKeyboardConnect,
    connectNodes,
    nudgeFocusedNode,
    toggleSelectedEdgeHitl,
    runCanvasCommand,
    onCanvasPaletteKeydown,
    onCanvasKeydown,
  }
}

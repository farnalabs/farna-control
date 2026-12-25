import { nextTick, ref, type ComputedRef, type Ref } from 'vue'
import type { FitView } from '@vue-flow/core'
import { validateCanonicalGraph } from '../types/pipeline-graph'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import { layoutNodes, layoutNodesIncrementalWithBaseline, type GraphNodeInput, type ProvenanceMap } from '../utils/graph-layout'
import { buildEdgePayload, buildNodePayload } from '../views/pipelineEditorPayloads'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

// Layout ownership is frontend provenance (see FAR-2420), not inferred from
// coordinates. The graph API still has no ownership field, so this small map is
// persisted in localStorage per pipeline: a manual drag records `user`, while
// Arrange records `generated`. The entry is deliberately absent for legacy
// graphs; those retain the FAR-2410 non-zero-position heuristic until the user
// or Arrange establishes explicit provenance. This keeps finite {x: 0, y: 0}
// positions authoritative once they have an ownership record without mutating
// historic snapshot data.
export type LayoutOwnership = 'user' | 'generated'
export const LAYOUT_OWNERSHIP_STORAGE_KEY = 'modulo.pipeline.layoutOwnership'
export function readLayoutOwnership(): Record<string, LayoutOwnership> {
  if (typeof localStorage === 'undefined') return {}
  try {
    const parsed = JSON.parse(localStorage.getItem(LAYOUT_OWNERSHIP_STORAGE_KEY) ?? '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    return Object.fromEntries(
      Object.entries(parsed).filter((entry): entry is [string, LayoutOwnership] =>
        entry[1] === 'user' || entry[1] === 'generated',
      ),
    )
  } catch {
    return {}
  }
}
export function persistLayoutOwnership(pipelineId: string, ownership: LayoutOwnership): void {
  if (typeof localStorage === 'undefined') return
  try {
    const stored = readLayoutOwnership()
    stored[pipelineId] = ownership
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, JSON.stringify(stored))
  } catch (error) {
    // Layout persistence is an enhancement; the in-memory map remains authoritative.
    console.warn('[PipelineEditorView] Failed to persist layout ownership', error)
  }
}

interface PositionSnapshot { x: number; y: number }
interface ArrangeUndoSnapshot {
  raw: Record<string, PositionSnapshot>
  flow: Record<string, PositionSnapshot>
  userOwned: boolean
  ownership: LayoutOwnership | undefined
  /** The generated layout BEFORE the Arrange action (for incremental undo). */
  generatedLayout: Record<string, PositionSnapshot>
  /** Provenance of each node before the Arrange action. */
  provenance: ProvenanceMap
}
/** Anything the editor snapshots or re-positions: a raw node or a canvas node. */
interface PositionedItem { id: string; position?: { x: number; y: number } | null }

/** True when the graph already carries a meaningful saved arrangement. */
function hasPlacedPositions(nodes: PositionedItem[]): boolean {
  return nodes.some((node) => {
    const x = Number(node?.position?.x)
    const y = Number(node?.position?.y)
    return Number.isFinite(x) && Number.isFinite(y) && (x !== 0 || y !== 0)
  })
}

export type LayoutFindNode = (id: string) => { dimensions?: { width?: number; height?: number } | null } | undefined

export interface UsePipelineEditorLayoutOptions {
  pipelineId: string
  rawNodes: Ref<EditorNode[]>
  rawEdges: Ref<EditorEdge[]>
  flowNodes: Ref<CanvasNodeProjection[]>
  selectedNodeData: Ref<EditorNode | null>
  graphReadOnly: ComputedRef<boolean>
  isGraphDirty: () => boolean
  findNode: LayoutFindNode
  fitView: FitView
}

export function usePipelineEditorLayout({
  pipelineId,
  rawNodes,
  rawEdges,
  flowNodes,
  selectedNodeData,
  graphReadOnly,
  isGraphDirty,
  findNode,
  fitView,
}: UsePipelineEditorLayoutOptions) {
  // These maps are component-local caches only. Never read ownership once at
  // module initialisation: two mounted editors (or two tabs) can otherwise keep
  // disagreeing about the persisted provenance.
  const layoutOwnershipPipelines = new Map<string, LayoutOwnership>()
  // Boolean projection of the map above (`ownership === 'user'`), kept so the
  // user-owned flag has one derivation instead of repeating the comparison.
  const userOwnedLayoutPipelines = new Map<string, boolean>()
  const layoutUserOwned = ref(false)
  const draftLayoutOwnership = ref<LayoutOwnership | undefined>(undefined)
  const arrangeUndo = ref<ArrangeUndoSnapshot | null>(null)
  /** The last computed generated layout (before user drags). */
  const lastGeneratedLayout = ref<Record<string, PositionSnapshot>>({})
  /** Provenance of each node's current position: 'user' for manual drags, 'generated' for layout. */
  const nodeProvenance = ref<ProvenanceMap>({})

  function cacheLayoutOwnership(ownership: LayoutOwnership | undefined): void {
    if (ownership) {
      layoutOwnershipPipelines.set(pipelineId, ownership)
      userOwnedLayoutPipelines.set(pipelineId, ownership === 'user')
    } else {
      layoutOwnershipPipelines.delete(pipelineId)
      userOwnedLayoutPipelines.delete(pipelineId)
    }
  }

  function refreshPersistedLayoutOwnership(): LayoutOwnership | undefined {
    const persisted = readLayoutOwnership()[pipelineId]
    cacheLayoutOwnership(persisted)
    return persisted
  }

  function setDraftLayoutOwnership(ownership: LayoutOwnership | undefined): void {
    draftLayoutOwnership.value = ownership
    cacheLayoutOwnership(ownership)
  }

  function commitLayoutOwnership(ownershipOverride?: LayoutOwnership): void {
    const ownership = ownershipOverride ?? draftLayoutOwnership.value
    if (!ownership) return
    persistLayoutOwnership(pipelineId, ownership)
    cacheLayoutOwnership(ownership)
  }

  function getLayoutOwnership(): LayoutOwnership | undefined {
    if (draftLayoutOwnership.value) return draftLayoutOwnership.value
    // A fresh storage read is authoritative: refreshPersistedLayoutOwnership
    // reads storage and syncs the provenance cache to it (setting or deleting
    // this pipeline's entry), so the cache is exactly the persisted value. The
    // old direct `readLayoutOwnership()` fallbacks were unreachable because the
    // refresh cleared them, so nothing but the persisted value could ever
    // surface here.
    refreshPersistedLayoutOwnership()
    return layoutOwnershipPipelines.get(pipelineId)
  }

  function handleLayoutOwnershipStorage(event: StorageEvent): void {
    if (event.key !== LAYOUT_OWNERSHIP_STORAGE_KEY) return
    // Do not overwrite an in-progress local draft. The existing dirty guard keeps
    // a second tab from silently replacing unsaved graph edits; the next reload
    // will read this newer persisted ownership deterministically.
    if (isGraphDirty() || draftLayoutOwnership.value !== undefined) return
    const persisted = refreshPersistedLayoutOwnership()
    draftLayoutOwnership.value = persisted
    // Derive the flag from the just-synced cache instead of re-comparing the
    // value: the cache is the single place that knows "this pipeline's layout is
    // user-owned" (it is set to boolean on every sync, so a cleared entry reads
    // as not-user-owned).
    layoutUserOwned.value = userOwnedLayoutPipelines.get(pipelineId) === true
  }

  function snapshotPositions<T extends PositionedItem>(nodes: T[]): Record<string, PositionSnapshot> {
    const snapshot: Record<string, PositionSnapshot> = {}
    for (const node of nodes) {
      if (node?.id && node.position) {
        snapshot[node.id] = { x: node.position.x, y: node.position.y }
      }
    }
    return snapshot
  }

  function restorePositions<T extends PositionedItem>(nodes: T[], snapshot: Record<string, PositionSnapshot>): T[] {
    return nodes.map((node) => {
      const position = snapshot[node.id]
      return position ? { ...node, position: { ...position } } : node
    })
  }

  /**
   * The size Vue Flow measured for a rendered node, if it has measured it yet.
   *
   * FAR-2815: the backend graph carries no pixel dimensions and the cards size to
   * their own content (bounded only by a maximum width), so a layout fed only the backend fields
   * falls back to graph-layout's 200x100 defaults. A wider or taller real card
   * then lands on top of its neighbour when the ranks are spaced for 200x100.
   * Vue Flow stores the measured box on the live node, which is the only truthful
   * source for the arrangement.
   */
  function measuredNodeSize(id: string): { width?: number; height?: number } {
    const dimensions = findNode(id)?.dimensions
    const width = dimensions?.width
    const height = dimensions?.height
    return {
      width: typeof width === 'number' && width > 0 ? width : undefined,
      height: typeof height === 'number' && height > 0 ? height : undefined,
    }
  }

  /**
   * Layout input for every node: measured canvas size when known, otherwise the
   * node's own (usually absent) dimensions so graph-layout applies its defaults.
   */
  function layoutNodeInputs(nodes: EditorNode[]): GraphNodeInput[] {
    return nodes.map((node) => {
      const measured = measuredNodeSize(node.id)
      return {
        id: node.id,
        node_type: node.node_type,
        label: node.label ?? undefined,
        width: measured.width ?? node.width,
        height: measured.height ?? node.height,
        position: node.position ?? undefined,
      }
    })
  }

  function computeGraphLayout(): Record<string, PositionSnapshot> {
    // Validate the source graph before layout so malformed/unknown fields cannot
    // be carried into a generated arrangement.
    validateCanonicalGraph({
      nodes: rawNodes.value.map(buildNodePayload),
      edges: rawEdges.value.map(buildEdgePayload),
    })
    const laidOut = layoutNodes(
      layoutNodeInputs(rawNodes.value),
      rawEdges.value.map((edge) => ({
        source: edge.source_node_id,
        target: edge.target_node_id,
        edge_type: edge.edge_type,
      })),
    )
    return Object.fromEntries(laidOut.map((node) => [node.id, { ...node.position }]))
  }

  /** Keep the inspector bound to the raw node after immutable position updates. */
  function rebindSelectedNode(): void {
    const selected = selectedNodeData.value
    if (!selected) return
    const replacement = rawNodes.value.find((node) => node.id === selected.id)
    if (replacement) selectedNodeData.value = replacement
  }

  /** Position-only update: every non-position node field is preserved. */
  function applyGraphPositions(positions: Record<string, PositionSnapshot>): void {
    const apply = <T extends PositionedItem>(nodes: T[]): T[] =>
      nodes.map((node) => {
        const position = positions[node.id]
        return position ? { ...node, position: { ...position } } : node
      })
    rawNodes.value = apply(rawNodes.value)
    flowNodes.value = apply(flowNodes.value)
    rebindSelectedNode()
  }

  /**
   * Generated layout is the default for a new/unplaced graph. Saved positions
   * are authoritative: an already-placed graph is never silently re-laid out.
   * `layoutOwnershipPipelines` carries explicit provenance across reloads. Legacy
   * graphs without an entry retain the non-zero-position fallback for compatibility.
   */
  function applyGeneratedLayoutIfUnplaced(): void {
    if (rawNodes.value.length === 0) return
    const ownership = getLayoutOwnership()
    if (ownership === 'user' || ownership === 'generated') {
      // An explicit provenance record makes even finite all-zero coordinates
      // authoritative. Never infer that a persisted generated graph is unplaced.
      layoutUserOwned.value = ownership === 'user'
      return
    }
    if (hasPlacedPositions(rawNodes.value)) {
      layoutUserOwned.value = true
      return
    }
    const generatedPositions = computeGraphLayout()
    applyGraphPositions(generatedPositions)
    // Store the generated layout and mark all nodes as generated provenance
    lastGeneratedLayout.value = generatedPositions
    nodeProvenance.value = Object.fromEntries(
      rawNodes.value.map((node) => [node.id, 'generated' as const]),
    )
    layoutUserOwned.value = false
    setDraftLayoutOwnership('generated')
  }

  /** Explicit Arrange graph: replace the arrangement and restore generated ownership. */
  function arrangeGraph(): void {
    if (graphReadOnly.value || rawNodes.value.length === 0) return
    // Capture the pre-Arrange generated layout and provenance for incremental undo
    const preArrangeGeneratedLayout = { ...lastGeneratedLayout.value }
    const preArrangeProvenance = { ...nodeProvenance.value }
    const undo: ArrangeUndoSnapshot = {
      raw: snapshotPositions(rawNodes.value),
      flow: snapshotPositions(flowNodes.value),
      userOwned: layoutUserOwned.value,
      ownership: getLayoutOwnership(),
      generatedLayout: preArrangeGeneratedLayout,
      provenance: preArrangeProvenance,
    }
    // Build nodes input for layoutNodesIncremental. Measured canvas sizes are
    // included (see FAR-2815): without them the layout spaces ranks and rows for its
    // 200x100 defaults and a real, wider card overlaps its neighbour.
    const nodesInput = layoutNodeInputs(rawNodes.value)
    const edgesInput = rawEdges.value.map((edge) => ({
      source: edge.source_node_id,
      target: edge.target_node_id,
      edge_type: edge.edge_type,
    }))
    const { nodes: laidOut, freshPositions } = layoutNodesIncrementalWithBaseline(
      nodesInput,
      edgesInput,
      preArrangeGeneratedLayout,
      preArrangeProvenance,
    )
    const newPositions = Object.fromEntries(laidOut.map((node) => [node.id, { ...node.position }]))
    applyGraphPositions(newPositions)
    // Store the PRE-delta generated baseline, not the positions with user offsets
    // baked in: a later Arrange measures its delta against this baseline, so
    // storing post-delta positions would collapse the delta to zero and snap
    // user-offset nodes back onto the generated layout.
    lastGeneratedLayout.value = freshPositions
    nodeProvenance.value = Object.fromEntries(
      laidOut.map((node) => [node.id, preArrangeProvenance[node.id] === 'user' ? 'user' as const : 'generated' as const]),
    )
    arrangeUndo.value = undo
    layoutUserOwned.value = false
    setDraftLayoutOwnership('generated')
    void nextTick().then(() =>
      fitView({ padding: 0.1 }).catch((error) => {
        console.warn('[PipelineEditorView] Arrange graph fitView failed', error)
      }),
    )
  }

  /** One-step local undo for the last Arrange graph action. */
  function undoArrangeGraph(): void {
    if (graphReadOnly.value || !arrangeUndo.value) return
    const undo = arrangeUndo.value
    rawNodes.value = restorePositions(rawNodes.value, undo.raw)
    flowNodes.value = restorePositions(flowNodes.value, undo.flow)
    rebindSelectedNode()
    layoutUserOwned.value = undo.userOwned
    setDraftLayoutOwnership(undo.ownership)
    // Restore the pre-Arrange generated layout and provenance
    lastGeneratedLayout.value = undo.generatedLayout
    nodeProvenance.value = undo.provenance
    arrangeUndo.value = null
  }

  /** Copy Vue Flow's live drag positions into the graph payload. */
  function syncNodePositionsFromFlow(): void {
    if (graphReadOnly.value) return
    const flowById = new Map(flowNodes.value.map((node) => [node.id, node]))
    rawNodes.value = rawNodes.value.map((node) => {
      const flowNode = flowById.get(node.id)
      if (!flowNode?.position) return node
      return { ...node, position: { x: flowNode.position.x, y: flowNode.position.y } }
    })
    rebindSelectedNode()
  }

  function onNodeDragStop(): void {
    if (graphReadOnly.value) return
    const beforeDrag = snapshotPositions(rawNodes.value)
    syncNodePositionsFromFlow()
    // Mark dragged nodes as user provenance
    for (const node of rawNodes.value) {
      const previous = beforeDrag[node.id]
      if (previous && node.position && (node.position.x !== previous.x || node.position.y !== previous.y)) {
        nodeProvenance.value = { ...nodeProvenance.value, [node.id]: 'user' }
      }
    }
    layoutUserOwned.value = true
    setDraftLayoutOwnership('user')
    arrangeUndo.value = null
  }

  return {
    layoutUserOwned,
    draftLayoutOwnership,
    arrangeUndo,
    lastGeneratedLayout,
    nodeProvenance,
    layoutOwnershipPipelines,
    userOwnedLayoutPipelines,
    readLayoutOwnership,
    refreshPersistedLayoutOwnership,
    setDraftLayoutOwnership,
    commitLayoutOwnership,
    getLayoutOwnership,
    handleLayoutOwnershipStorage,
    snapshotPositions,
    restorePositions,
    hasPlacedPositions,
    layoutNodeInputs,
    rebindSelectedNode,
    applyGeneratedLayoutIfUnplaced,
    arrangeGraph,
    undoArrangeGraph,
    syncNodePositionsFromFlow,
    onNodeDragStop,
  }
}

import { nextTick, ref, type ComputedRef, type Ref } from 'vue'
import type { FitView } from '@vue-flow/core'
import { validateCanonicalGraph } from '../types/pipeline-graph'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import { layoutNodes, layoutNodesIncrementalWithBaseline, type GraphNodeInput, type ProvenanceMap } from '../utils/graph-layout'
import { buildEdgePayload, buildNodePayload } from '../views/pipelineEditorPayloads'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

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
    console.warn('[PipelineEditorView] Failed to persist layout ownership', error)
  }
}

interface PositionSnapshot { x: number; y: number }
interface ArrangeUndoSnapshot {
  raw: Record<string, PositionSnapshot>
  flow: Record<string, PositionSnapshot>
  userOwned: boolean
  ownership: LayoutOwnership | undefined
  generatedLayout: Record<string, PositionSnapshot>
  provenance: ProvenanceMap
}
interface PositionedItem { id: string; position?: { x: number; y: number } | null }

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
  const layoutOwnershipPipelines = new Map<string, LayoutOwnership>()
  const userOwnedLayoutPipelines = new Map<string, boolean>()
  const layoutUserOwned = ref(false)
  const draftLayoutOwnership = ref<LayoutOwnership | undefined>(undefined)
  const arrangeUndo = ref<ArrangeUndoSnapshot | null>(null)
  const lastGeneratedLayout = ref<Record<string, PositionSnapshot>>({})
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
    refreshPersistedLayoutOwnership()
    return layoutOwnershipPipelines.get(pipelineId)
  }

  function handleLayoutOwnershipStorage(event: StorageEvent): void {
    if (event.key !== LAYOUT_OWNERSHIP_STORAGE_KEY) return
    if (isGraphDirty() || draftLayoutOwnership.value !== undefined) return
    const persisted = refreshPersistedLayoutOwnership()
    draftLayoutOwnership.value = persisted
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

  function measuredNodeSize(id: string): { width?: number; height?: number } {
    const dimensions = findNode(id)?.dimensions
    const width = dimensions?.width
    const height = dimensions?.height
    return {
      width: typeof width === 'number' && width > 0 ? width : undefined,
      height: typeof height === 'number' && height > 0 ? height : undefined,
    }
  }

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

  function rebindSelectedNode(): void {
    const selected = selectedNodeData.value
    if (!selected) return
    const replacement = rawNodes.value.find((node) => node.id === selected.id)
    if (replacement) selectedNodeData.value = replacement
  }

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

  function applyGeneratedLayoutIfUnplaced(): void {
    if (rawNodes.value.length === 0) return
    const ownership = getLayoutOwnership()
    if (ownership === 'user' || ownership === 'generated') {
      layoutUserOwned.value = ownership === 'user'
      return
    }
    if (hasPlacedPositions(rawNodes.value)) {
      layoutUserOwned.value = true
      return
    }
    const generatedPositions = computeGraphLayout()
    applyGraphPositions(generatedPositions)
    lastGeneratedLayout.value = generatedPositions
    nodeProvenance.value = Object.fromEntries(
      rawNodes.value.map((node) => [node.id, 'generated' as const]),
    )
    layoutUserOwned.value = false
    setDraftLayoutOwnership('generated')
  }

  function arrangeGraph(): void {
    if (graphReadOnly.value || rawNodes.value.length === 0) return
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

  function undoArrangeGraph(): void {
    if (graphReadOnly.value || !arrangeUndo.value) return
    const undo = arrangeUndo.value
    rawNodes.value = restorePositions(rawNodes.value, undo.raw)
    flowNodes.value = restorePositions(flowNodes.value, undo.flow)
    rebindSelectedNode()
    layoutUserOwned.value = undo.userOwned
    setDraftLayoutOwnership(undo.ownership)
    lastGeneratedLayout.value = undo.generatedLayout
    nodeProvenance.value = undo.provenance
    arrangeUndo.value = null
  }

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

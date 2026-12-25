import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { computed, ref } from 'vue'
import {
  LAYOUT_OWNERSHIP_STORAGE_KEY,
  persistLayoutOwnership,
  readLayoutOwnership,
  usePipelineEditorLayout,
  type UsePipelineEditorLayoutOptions,
} from '../composables/usePipelineEditorLayout'
import { convertBackendNode } from '../views/pipelineEditorGraph'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { EditorEdge, EditorNode } from '../views/pipelineEditorTypes'

const PIPELINE = 'test-pipeline-id'

function node(id: string, x?: number, y?: number): EditorNode {
  return {
    id,
    node_type: 'agent',
    label: id,
    description: '',
    ...(x !== undefined && y !== undefined ? { position: { x, y } } : {}),
  }
}

function edge(id: string, source: string, target: string, edgeType: EditorEdge['edge_type'] = 'normal'): EditorEdge {
  return {
    id,
    source_node_id: source,
    target_node_id: target,
    edge_type: edgeType,
    source_port: 'out',
    target_port: 'in',
  }
}

function flowOf(...nodes: EditorNode[]): CanvasNodeProjection[] {
  return nodes.map(convertBackendNode)
}

interface SetupOptions {
  pipelineId?: string
  rawNodes?: EditorNode[]
  rawEdges?: EditorEdge[]
  flowNodes?: CanvasNodeProjection[]
  selectedNodeData?: EditorNode | null
  graphReadOnly?: boolean
  dirty?: boolean
  findNode?: UsePipelineEditorLayoutOptions['findNode']
  fitView?: UsePipelineEditorLayoutOptions['fitView']
}

function setup(options: SetupOptions = {}) {
  const pipelineId = options.pipelineId ?? PIPELINE
  const rawNodes = ref<EditorNode[]>(options.rawNodes ?? [])
  const rawEdges = ref<EditorEdge[]>(options.rawEdges ?? [])
  const flowNodes = ref<CanvasNodeProjection[]>(options.flowNodes ?? [])
  const selectedNodeData = ref<EditorNode | null>(options.selectedNodeData ?? null)
  const readOnly = ref(options.graphReadOnly ?? false)
  const graphReadOnly = computed(() => readOnly.value)
  const dirty = { value: options.dirty ?? false }
  const layout = usePipelineEditorLayout({
    pipelineId,
    rawNodes,
    rawEdges,
    flowNodes,
    selectedNodeData,
    graphReadOnly,
    isGraphDirty: () => dirty.value,
    findNode: options.findNode ?? (() => undefined),
    fitView: options.fitView ?? (async () => true),
  })
  return { layout, rawNodes, rawEdges, flowNodes, selectedNodeData, readOnly, dirty }
}

beforeEach(() => {
  localStorage.clear()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('layout ownership storage helpers', () => {
  it('reads only user and generated ownership entries from storage', () => {
    localStorage.setItem(
      LAYOUT_OWNERSHIP_STORAGE_KEY,
      JSON.stringify({ a: 'user', b: 'generated', c: 'other', d: 7 }),
    )
    expect(readLayoutOwnership()).toEqual({ a: 'user', b: 'generated' })
  })

  it('returns an empty map for missing, non-object or invalid JSON storage', () => {
    expect(readLayoutOwnership()).toEqual({})
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, '[]')
    expect(readLayoutOwnership()).toEqual({})
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, 'null')
    expect(readLayoutOwnership()).toEqual({})
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, '7')
    expect(readLayoutOwnership()).toEqual({})
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, '{not-json')
    expect(readLayoutOwnership()).toEqual({})
  })

  it('persists ownership per pipeline while merging existing entries', () => {
    persistLayoutOwnership('p1', 'user')
    persistLayoutOwnership('p2', 'generated')
    expect(readLayoutOwnership()).toEqual({ p1: 'user', p2: 'generated' })
  })

  it('treats absent or throwing localStorage as non-fatal', () => {
    vi.stubGlobal('localStorage', undefined)
    expect(readLayoutOwnership()).toEqual({})
    expect(() => persistLayoutOwnership('p1', 'user')).not.toThrow()

    vi.stubGlobal('localStorage', {
      getItem: () => {
        throw new Error('denied')
      },
      setItem: () => {
        throw new Error('denied')
      },
    })
    expect(readLayoutOwnership()).toEqual({})
    expect(() => persistLayoutOwnership('p1', 'user')).not.toThrow()

    vi.stubGlobal('localStorage', {
      getItem: () => '{}',
      setItem: () => {
        throw new Error('quota exceeded')
      },
    })
    expect(() => persistLayoutOwnership('p1', 'user')).not.toThrow()
  })
})

describe('usePipelineEditorLayout ownership', () => {
  it('caches drafts, commits ownership and falls back to persisted storage', () => {
    const { layout } = setup()
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(layout.draftLayoutOwnership.value).toBeUndefined()
    expect(layout.arrangeUndo.value).toBeNull()

    layout.setDraftLayoutOwnership('user')
    expect(layout.draftLayoutOwnership.value).toBe('user')
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('user')
    expect(layout.userOwnedLayoutPipelines.get(PIPELINE)).toBe(true)
    expect(layout.getLayoutOwnership()).toBe('user')

    layout.setDraftLayoutOwnership(undefined)
    expect(layout.draftLayoutOwnership.value).toBeUndefined()
    expect(layout.layoutOwnershipPipelines.has(PIPELINE)).toBe(false)
    expect(layout.userOwnedLayoutPipelines.has(PIPELINE)).toBe(false)
    expect(layout.getLayoutOwnership()).toBeUndefined()

    layout.setDraftLayoutOwnership('generated')
    layout.commitLayoutOwnership()
    expect(readLayoutOwnership()).toEqual({ [PIPELINE]: 'generated' })
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('generated')
    expect(layout.userOwnedLayoutPipelines.get(PIPELINE)).toBe(false)

    layout.commitLayoutOwnership('user')
    expect(readLayoutOwnership()).toEqual({ [PIPELINE]: 'user' })
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('user')
    expect(layout.userOwnedLayoutPipelines.get(PIPELINE)).toBe(true)

    const { layout: empty } = setup({ pipelineId: 'other-pipeline' })
    empty.commitLayoutOwnership()
    expect(readLayoutOwnership()).toEqual({ [PIPELINE]: 'user' })

    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, JSON.stringify({ [PIPELINE]: 'generated' }))
    expect(layout.refreshPersistedLayoutOwnership()).toBe('generated')
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('generated')
    expect(layout.userOwnedLayoutPipelines.get(PIPELINE)).toBe(false)
  })

  it('ignores storage events for other keys, dirty graphs or an in-progress draft', () => {
    const { layout, dirty } = setup()
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, JSON.stringify({ [PIPELINE]: 'user' }))

    layout.handleLayoutOwnershipStorage(new StorageEvent('storage', { key: 'other-key' }))
    expect(layout.draftLayoutOwnership.value).toBeUndefined()

    dirty.value = true
    layout.handleLayoutOwnershipStorage(new StorageEvent('storage', { key: LAYOUT_OWNERSHIP_STORAGE_KEY }))
    expect(layout.draftLayoutOwnership.value).toBeUndefined()

    dirty.value = false
    layout.setDraftLayoutOwnership('generated')
    layout.handleLayoutOwnershipStorage(new StorageEvent('storage', { key: LAYOUT_OWNERSHIP_STORAGE_KEY }))
    expect(layout.draftLayoutOwnership.value).toBe('generated')
  })

  it('adopts persisted ownership from a storage event and clears it when the entry disappears', () => {
    const { layout } = setup()
    localStorage.setItem(LAYOUT_OWNERSHIP_STORAGE_KEY, JSON.stringify({ [PIPELINE]: 'user' }))
    layout.handleLayoutOwnershipStorage(new StorageEvent('storage', { key: LAYOUT_OWNERSHIP_STORAGE_KEY }))
    expect(layout.draftLayoutOwnership.value).toBe('user')
    expect(layout.layoutUserOwned.value).toBe(true)

    localStorage.removeItem(LAYOUT_OWNERSHIP_STORAGE_KEY)
    layout.setDraftLayoutOwnership(undefined)
    layout.handleLayoutOwnershipStorage(new StorageEvent('storage', { key: LAYOUT_OWNERSHIP_STORAGE_KEY }))
    expect(layout.draftLayoutOwnership.value).toBeUndefined()
    expect(layout.layoutUserOwned.value).toBe(false)
  })
})

describe('usePipelineEditorLayout positions', () => {
  it('snapshots positioned nodes and restores only the nodes present in a snapshot', () => {
    const { layout } = setup()
    expect(layout.snapshotPositions([{ id: '', position: { x: 1, y: 2 } }, { id: 'a' }, { id: 'b', position: { x: 3, y: 4 } }])).toEqual({
      b: { x: 3, y: 4 },
    })

    const nodes = [
      { id: 'a', position: { x: 9, y: 9 } },
      { id: 'b', position: { x: 8, y: 8 } },
    ]
    const restored = layout.restorePositions(nodes, { a: { x: 1, y: 2 } })
    expect(restored[0].position).toEqual({ x: 1, y: 2 })
    expect(restored[0]).not.toBe(nodes[0])
    expect(restored[1]).toBe(nodes[1])
  })

  it('detects whether a graph carries a meaningful saved arrangement', () => {
    const { layout } = setup()
    expect(layout.hasPlacedPositions([])).toBe(false)
    expect(layout.hasPlacedPositions([{ id: 'a' }])).toBe(false)
    expect(layout.hasPlacedPositions([{ id: 'a', position: { x: 0, y: 0 } }])).toBe(false)
    expect(layout.hasPlacedPositions([{ id: 'a', position: { x: Number.NaN, y: 5 } }])).toBe(false)
    expect(layout.hasPlacedPositions([{ id: 'a', position: { x: 5, y: Number.NaN } }])).toBe(false)
    expect(layout.hasPlacedPositions([{ id: 'a', position: { x: 0, y: 2 } }])).toBe(true)
  })

  it('syncs dragged flow positions into raw nodes and rebinds the selection', () => {
    const ghost = node('ghost', 9, 9)
    const { layout, rawNodes, selectedNodeData } = setup({
      rawNodes: [node('a', 1, 2), node('b', 3, 4)],
      flowNodes: flowOf(node('a', 11, 12), node('b', 3, 4)),
      selectedNodeData: ghost,
    })

    layout.syncNodePositionsFromFlow()
    expect(rawNodes.value[0].position).toEqual({ x: 11, y: 12 })
    expect(rawNodes.value[1].position).toEqual({ x: 3, y: 4 })
    expect(selectedNodeData.value?.id).toBe('ghost')
    expect(selectedNodeData.value?.position).toEqual({ x: 9, y: 9 })

    selectedNodeData.value = { id: 'a', position: { x: 0, y: 0 } }
    layout.syncNodePositionsFromFlow()
    expect(selectedNodeData.value?.id).toBe('a')
    expect(selectedNodeData.value?.position).toEqual({ x: 11, y: 12 })
    expect(selectedNodeData.value).toEqual(rawNodes.value[0])

    selectedNodeData.value = null
    layout.syncNodePositionsFromFlow()
    expect(selectedNodeData.value).toBeNull()
  })

  it('marks moved nodes as user-owned on drag stop and leaves unmoved or unknown nodes alone', () => {
    const { layout, rawNodes } = setup({
      rawNodes: [
        node('x-changed', 10, 20),
        node('y-only', 30, 40),
        node('no-move', 50, 60),
        node('no-prev-pos'),
      ],
      flowNodes: flowOf(
        node('x-changed', 110, 20),
        node('y-only', 30, 90),
        node('no-move', 50, 60),
      ),
    })

    layout.onNodeDragStop()
    expect(rawNodes.value[0].position).toEqual({ x: 110, y: 20 })
    expect(rawNodes.value[1].position).toEqual({ x: 30, y: 90 })
    expect(rawNodes.value[2].position).toEqual({ x: 50, y: 60 })
    expect(rawNodes.value[3].position).toBeUndefined()
    expect(layout.nodeProvenance.value).toEqual({ 'x-changed': 'user', 'y-only': 'user' })
    expect(layout.nodeProvenance.value['no-move']).toBeUndefined()
    expect(layout.nodeProvenance.value['no-prev-pos']).toBeUndefined()
    expect(layout.layoutUserOwned.value).toBe(true)
    expect(layout.draftLayoutOwnership.value).toBe('user')
    expect(layout.arrangeUndo.value).toBeNull()
  })

  it('clears an arrange undo snapshot on drag stop and keeps other provenance entries', () => {
    const { layout, flowNodes } = setup({
      rawNodes: [node('a', 100, 100), node('b', 250, 100)],
      rawEdges: [edge('e1', 'a', 'b')],
      fitView: async () => true,
    })
    layout.arrangeGraph()
    expect(layout.arrangeUndo.value).not.toBeNull()
    flowNodes.value = flowOf(node('a', 500, 500), node('b', 250, 100))
    layout.nodeProvenance.value = { keep: 'generated' }

    layout.onNodeDragStop()
    expect(layout.arrangeUndo.value).toBeNull()
    expect(layout.nodeProvenance.value.keep).toBe('generated')
    expect(layout.nodeProvenance.value.a).toBe('user')
  })

  it('ignores undo when the graph becomes read-only after arranging', () => {
    const { layout, rawNodes, readOnly } = setup({
      rawNodes: [node('a', 100, 100), node('b', 250, 100)],
      rawEdges: [edge('e1', 'a', 'b')],
      fitView: async () => true,
    })
    layout.arrangeGraph()
    const arranged = rawNodes.value.map((entry) => ({ ...entry.position }))
    readOnly.value = true

    layout.undoArrangeGraph()
    expect(layout.arrangeUndo.value).not.toBeNull()
    expect(rawNodes.value.map((entry) => ({ ...entry.position }))).toEqual(arranged)
  })

  it('does nothing when the graph is read-only', () => {
    const fitView = vi.fn(async () => true)
    const { layout, rawNodes } = setup({
      rawNodes: [node('a', 0, 0)],
      flowNodes: flowOf(node('a', 5, 5)),
      graphReadOnly: true,
      fitView,
    })

    layout.arrangeGraph()
    layout.undoArrangeGraph()
    layout.syncNodePositionsFromFlow()
    layout.onNodeDragStop()
    expect(layout.arrangeUndo.value).toBeNull()
    expect(rawNodes.value[0].position).toEqual({ x: 0, y: 0 })
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(layout.draftLayoutOwnership.value).toBeUndefined()
    expect(fitView).not.toHaveBeenCalled()
  })

  it('ignores an arrange or undo on an empty graph with no undo snapshot', () => {
    const { layout } = setup()
    expect(layout.arrangeUndo.value).toBeNull()
    layout.arrangeGraph()
    layout.undoArrangeGraph()
    expect(layout.arrangeUndo.value).toBeNull()
  })
})

describe('usePipelineEditorLayout generated layout and arrange', () => {
  it('leaves an empty graph untouched', () => {
    const { layout, rawNodes } = setup()
    layout.applyGeneratedLayoutIfUnplaced()
    expect(rawNodes.value).toEqual([])
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(layout.draftLayoutOwnership.value).toBeUndefined()
  })

  it('honours explicit persisted ownership over positions', () => {
    const { layout, rawNodes } = setup({ rawNodes: [node('a', 0, 0)] })
    layout.setDraftLayoutOwnership('user')
    layout.applyGeneratedLayoutIfUnplaced()
    expect(layout.layoutUserOwned.value).toBe(true)
    expect(rawNodes.value[0].position).toEqual({ x: 0, y: 0 })

    layout.setDraftLayoutOwnership('generated')
    layout.applyGeneratedLayoutIfUnplaced()
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(rawNodes.value[0].position).toEqual({ x: 0, y: 0 })
  })

  it('treats an already-placed legacy graph as user-owned', () => {
    const { layout, rawNodes } = setup({ rawNodes: [node('a', 50, 60)] })
    layout.applyGeneratedLayoutIfUnplaced()
    expect(layout.layoutUserOwned.value).toBe(true)
    expect(rawNodes.value[0].position).toEqual({ x: 50, y: 60 })
  })

  it('lays out an unplaced graph and records generated provenance', () => {
    const { layout, rawNodes, flowNodes } = setup({
      rawNodes: [node('a', 0, 0), node('b', 0, 0)],
      rawEdges: [edge('e1', 'a', 'b')],
    })
    flowNodes.value = flowOf(...rawNodes.value)

    layout.applyGeneratedLayoutIfUnplaced()
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(layout.draftLayoutOwnership.value).toBe('generated')
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('generated')
    expect(layout.nodeProvenance.value).toEqual({ a: 'generated', b: 'generated' })
    expect(layout.lastGeneratedLayout.value).toHaveProperty('a')
    expect(rawNodes.value[1].position).not.toEqual({ x: 0, y: 0 })
    expect(flowNodes.value[1].position).toEqual(rawNodes.value[1].position)
  })

  it('uses the measured canvas size when arranging nodes', async () => {
    const fitView = vi.fn(async () => true)
    const { layout, rawNodes } = setup({
      rawNodes: [node('a', 0, 0), node('b', 0, 0)],
      rawEdges: [edge('e1', 'a', 'b')],
      findNode: (id) => (id === 'a' ? { dimensions: { width: 320, height: 140 } } : undefined),
      fitView,
    })

    layout.arrangeGraph()
    expect(rawNodes.value[1].position?.x).toBe(360)
    await vi.waitFor(() => expect(fitView).toHaveBeenCalledWith({ padding: 0.1 }))
  })

  it('validates the graph before generating a layout', () => {
    const { layout } = setup({
      rawNodes: [{ id: '', node_type: 'agent', position: { x: 0, y: 0 } }],
      rawEdges: [],
    })
    expect(() => layout.applyGeneratedLayoutIfUnplaced()).toThrow(/invalid id/)
  })

  it('falls back to layout defaults when the measured box is unavailable or invalid', () => {
    for (const dimensions of [null, { width: 0, height: -5 }]) {
      const { layout, rawNodes } = setup({
        rawNodes: [node('a', 0, 0), node('b', 0, 0)],
        rawEdges: [edge('e1', 'a', 'b')],
        findNode: () => ({ dimensions }),
        fitView: async () => true,
      })
      layout.arrangeGraph()
      expect(rawNodes.value[1].position?.x).toBe(240)
    }

    const { layout, rawNodes } = setup({
      rawNodes: [node('a', 0, 0), node('b', 0, 0)],
      rawEdges: [edge('e1', 'a', 'b')],
      fitView: async () => true,
    })
    layout.arrangeGraph()
    expect(rawNodes.value[1].position?.x).toBe(240)
  })

  it('falls back to the node dimensions when no measured size exists', () => {
    const { layout, rawNodes } = setup({
      rawNodes: [
        { id: 'a', node_type: 'agent', position: { x: 0, y: 0 }, width: 320, height: 140 },
        { id: 'b', node_type: 'agent', position: { x: 0, y: 0 } },
      ],
      rawEdges: [edge('e1', 'a', 'b')],
      fitView: async () => true,
    })
    layout.arrangeGraph()
    expect(rawNodes.value[1].position?.x).toBe(360)
  })

  it('preserves user provenance, records arrange undo and reports fitView failures', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const { layout, rawNodes, flowNodes } = setup({
      rawNodes: [node('a', 100, 100), node('b', 250, 100), node('unplaced')],
      rawEdges: [edge('e1', 'a', 'b')],
      fitView: vi.fn(async () => {
        throw new Error('no viewport')
      }),
    })
    flowNodes.value = flowOf(...rawNodes.value, node('flow-only', 7, 8))
    layout.lastGeneratedLayout.value = { a: { x: 10, y: 10 }, b: { x: 210, y: 10 } }
    layout.nodeProvenance.value = { a: 'user', b: 'generated' }
    layout.layoutUserOwned.value = true
    layout.setDraftLayoutOwnership('user')

    layout.arrangeGraph()
    expect(layout.arrangeUndo.value?.raw).toEqual({ a: { x: 100, y: 100 }, b: { x: 250, y: 100 } })
    expect(layout.arrangeUndo.value?.userOwned).toBe(true)
    expect(layout.nodeProvenance.value).toEqual({ a: 'user', b: 'generated', unplaced: 'generated' })
    expect(layout.layoutUserOwned.value).toBe(false)
    expect(layout.draftLayoutOwnership.value).toBe('generated')
    expect(layout.layoutOwnershipPipelines.get(PIPELINE)).toBe('generated')
    expect(flowNodes.value[flowNodes.value.length - 1].position).toEqual({ x: 7, y: 8 })

    await vi.waitFor(() => expect(warn).toHaveBeenCalled())
  })

  it('undoes an arrange and restores the pre-arrange baseline and provenance', () => {
    const initial = [node('a', 100, 100), node('b', 250, 100), node('unplaced')]
    const { layout, rawNodes, flowNodes, selectedNodeData } = setup({
      rawNodes: initial,
      rawEdges: [edge('e1', 'a', 'b')],
      flowNodes: flowOf(...initial),
      fitView: async () => true,
    })
    layout.lastGeneratedLayout.value = { a: { x: 0, y: 0 } }
    layout.nodeProvenance.value = { a: 'user' }
    layout.layoutUserOwned.value = true
    layout.setDraftLayoutOwnership('user')
    selectedNodeData.value = rawNodes.value[0]

    layout.arrangeGraph()
    expect(rawNodes.value[1].position).not.toEqual({ x: 250, y: 100 })
    expect(flowNodes.value[1].position).not.toEqual({ x: 250, y: 100 })

    layout.undoArrangeGraph()
    expect(rawNodes.value[0].position).toEqual({ x: 100, y: 100 })
    expect(rawNodes.value[1].position).toEqual({ x: 250, y: 100 })
    expect(flowNodes.value[0].position).toEqual({ x: 100, y: 100 })
    expect(flowNodes.value[1].position).toEqual({ x: 250, y: 100 })
    expect(selectedNodeData.value).toEqual(rawNodes.value[0])
    expect(layout.arrangeUndo.value).toBeNull()
    expect(layout.lastGeneratedLayout.value).toEqual({ a: { x: 0, y: 0 } })
    expect(layout.nodeProvenance.value).toEqual({ a: 'user' })
    expect(layout.layoutUserOwned.value).toBe(true)
    expect(layout.draftLayoutOwnership.value).toBe('user')
  })
})

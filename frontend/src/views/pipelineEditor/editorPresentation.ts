import { MarkerType } from '@vue-flow/core'
import { CANVAS_EDGE_STROKE } from '../../constants/canvas'
import type { ProvenanceMap } from '../../utils/graph-layout'

/**
 * Presentation-only helpers extracted from `PipelineEditorView.vue` so the view
 * keeps within its complexity/line budget. Behaviour is unchanged;
 * the view imports these bindings directly.
 */

// Vue Flow renders edge geometry from these presentation options; semantic
// edge metadata lives on each edge's `data` and is never affected.
export const defaultEdgeOptions = {
  type: 'smoothstep',
  animated: false,
  style: { stroke: CANVAS_EDGE_STROKE },
  markerEnd: {
    type: MarkerType.ArrowClosed,
    width: 16,
    height: 16,
    color: CANVAS_EDGE_STROKE,
  },
  // FAR-2816: Vue Flow 1.48.2 writes the focusable edge's `tabIndex` attribute
  // with a capital I. SVG attribute names are case-sensitive, so `tabindex`
  // never exists on the rendered <g>, browsers do not put the edge in the tab
  // order, and `.focus()` is a no-op. `domAttributes` is spread onto that same
  // <g> AFTER Vue Flow's own attributes and is written verbatim, so this adds
  // the correctly-cased attribute the browser needs.
  domAttributes: { tabindex: '0' },
}

// Layout ownership is frontend provenance (FAR-2420), not inferred from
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
  } catch {
    // Layout persistence is an enhancement; the in-memory map remains authoritative.
  }
}

export interface PositionSnapshot { x: number; y: number }
export interface ArrangeUndoSnapshot {
  raw: Record<string, PositionSnapshot>
  flow: Record<string, PositionSnapshot>
  userOwned: boolean
  ownership: LayoutOwnership | undefined
  /** The generated layout BEFORE the Arrange action (for incremental undo). */
  generatedLayout: Record<string, PositionSnapshot>
  /** Provenance of each node before the Arrange action. */
  provenance: ProvenanceMap
}

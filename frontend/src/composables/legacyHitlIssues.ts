/**
 * HITL gate-description rules and the legacy-violation scan for the pipeline
 * editor, extracted from `PipelineEditorView.vue` (FAR-2943).
 *
 * The functions are pure over plain graph objects so the scan can be exercised
 * without mounting the editor.
 */
import { shortId } from '../utils/format'

// FAR-613/FAR-688: a HITL gate must carry a human description of at least
// this many trimmed characters — ONE constant for the template's
// aria-invalid hint and the save guard (previously the literal 20 in two
// places). Counted as CODE POINTS ([...str].length) to match the backend's
// Python len() — a description padded with astral-plane characters (emoji)
// must not be miscounted by UTF-16 units.
export const HITL_DESCRIPTION_MIN_LENGTH = 20

export function codePointLength(value: string): number {
  return [...value].length
}

// ---------------------------------------------------------------------------
// FAR-688: legacy HITL description violations.
//
// Graph READS never hard-fail on gate descriptions below the minimum (the
// forcing function applies to the next SAVE — legacy pipelines stay
// readable/editable), and the read response's ``validation_issues`` is
// always empty for reads. So the editor scans the loaded graph CLIENT-SIDE
// for gates whose description would fail the save-time check and surfaces
// them in a dismissible banner, listing the offending edges/nodes so the
// user can find legacy gates without hunting the graph.
// ---------------------------------------------------------------------------

export interface LegacyHitlIssue {
  /** Stable list key (kind + id). */
  key: string
  /** 'edge' gates report the edge; 'node' gates the FAR-402 HITL node. */
  kind: 'edge' | 'node'
  /** Human label for the list (node label or shortId pair). */
  label: string
}

export function hitlConfigDescriptionTooShort(config: unknown): boolean {
  // Mirrors GraphValidator._hitl_description_issue: a config without a
  // usable description string of >= HITL_DESCRIPTION_MIN_LENGTH trimmed
  // code points violates the rule.
  if (!config || typeof config !== 'object' || Array.isArray(config)) return true
  const description = (config as Record<string, unknown>).description
  if (typeof description !== 'string') return true
  return codePointLength(description.trim()) < HITL_DESCRIPTION_MIN_LENGTH
}

/**
 * Narrow an untrusted graph value to a plain object. Raw graph rows reach these
 * helpers untyped (the editor holds them loosely), and the scan must tolerate
 * nulls and non-objects, so every read goes through this guard rather than an
 * `any` parameter.
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function isHitlNode(node: unknown): boolean {
  if (!isRecord(node) || !node.id) return false
  return node.node_type === 'hitl'
}

export function hitlNodeIds(nodes: readonly unknown[]): Set<string> {
  const ids = new Set<string>()
  for (const node of nodes) {
    if (isRecord(node) && isHitlNode(node)) ids.add(String(node.id))
  }
  return ids
}

export function hitlNodeIssue(node: Record<string, unknown>): LegacyHitlIssue {
  const label = (typeof node.label === 'string' && node.label.trim()) || shortId(String(node.id))
  return { key: `node:${String(node.id)}`, kind: 'node', label }
}

export function hitlNodeIssues(nodes: readonly unknown[]): LegacyHitlIssue[] {
  const issues: LegacyHitlIssue[] = []
  for (const node of nodes) {
    if (!isRecord(node) || !isHitlNode(node)) continue
    if (!hitlConfigDescriptionTooShort(node.hitl_config)) continue
    issues.push(hitlNodeIssue(node))
  }
  return issues
}

export function edgeGateOwnedByHitlNode(edge: Record<string, unknown>, nodeIds: Set<string>): boolean {
  return edge.source_node_id != null && nodeIds.has(String(edge.source_node_id))
}

export function hitlEdgeIssue(edge: unknown, nodeIds: Set<string>): LegacyHitlIssue | null {
  if (!isRecord(edge)) return null
  const config = edge.hitl_review_config
  if (!isRecord(config)) return null
  // A node-level gate's config is injected onto its outgoing edges at
  // compile time; the persisted definition carries it on the NODE, and
  // the node pass already reported it — never double-list one gate.
  if (edgeGateOwnedByHitlNode(edge, nodeIds)) return null
  if (!hitlConfigDescriptionTooShort(config)) return null
  const source = shortId(String(edge.source_node_id ?? edge.source ?? '?'))
  const target = shortId(String(edge.target_node_id ?? edge.target ?? '?'))
  const fallbackKey = `${source}->${target}`
  return { key: `edge:${String(edge.id ?? fallbackKey)}`, kind: 'edge', label: `${source} ? ${target}` }
}

export function hitlEdgeIssues(edges: readonly unknown[], nodeIds: Set<string>): LegacyHitlIssue[] {
  const issues: LegacyHitlIssue[] = []
  for (const edge of edges) {
    const issue = hitlEdgeIssue(edge, nodeIds)
    if (issue) issues.push(issue)
  }
  return issues
}

export function findLegacyHitlDescriptionIssues(
  nodes: readonly unknown[],
  edges: readonly unknown[],
): LegacyHitlIssue[] {
  return [...hitlNodeIssues(nodes), ...hitlEdgeIssues(edges, hitlNodeIds(nodes))]
}

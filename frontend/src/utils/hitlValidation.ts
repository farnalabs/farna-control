/**
 * HITL gate-description validation shared by the pipeline editor.
 *
 * Extracted from `views/PipelineEditorView.vue` (which is at its complexity
 * budget) as pure, dependency-free helpers so the editor stays within its
 * line allowance. Behaviour is unchanged: these are the FAR-613/FAR-688
 * description-length rules the editor applies client-side.
 */
import { shortId } from './format'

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

function hitlConfigDescriptionTooShort(config: unknown): boolean {
  // Mirrors GraphValidator._hitl_description_issue: a config without a
  // usable description string of >= HITL_DESCRIPTION_MIN_LENGTH trimmed
  // code points violates the rule.
  if (!config || typeof config !== 'object' || Array.isArray(config)) return true
  const description = (config as Record<string, unknown>).description
  if (typeof description !== 'string') return true
  return codePointLength(description.trim()) < HITL_DESCRIPTION_MIN_LENGTH
}

function isHitlNode(node: any): boolean {
  if (!node || typeof node !== 'object' || !node.id) return false
  return node.node_type === 'hitl'
}

function hitlNodeIds(nodes: any[]): Set<string> {
  const ids = new Set<string>()
  for (const node of nodes) {
    if (isHitlNode(node)) ids.add(String(node.id))
  }
  return ids
}

function hitlNodeIssue(node: any): LegacyHitlIssue {
  const label = (typeof node.label === 'string' && node.label.trim()) || shortId(String(node.id))
  return { key: `node:${node.id}`, kind: 'node', label }
}

function hitlNodeIssues(nodes: any[]): LegacyHitlIssue[] {
  const issues: LegacyHitlIssue[] = []
  for (const node of nodes) {
    if (!isHitlNode(node)) continue
    if (!hitlConfigDescriptionTooShort(node.hitl_config)) continue
    issues.push(hitlNodeIssue(node))
  }
  return issues
}

function edgeGateOwnedByHitlNode(edge: any, nodeIds: Set<string>): boolean {
  return edge.source_node_id != null && nodeIds.has(String(edge.source_node_id))
}

function hitlEdgeIssue(edge: any, nodeIds: Set<string>): LegacyHitlIssue | null {
  if (!edge || typeof edge !== 'object') return null
  const config = edge.hitl_review_config
  if (!config || typeof config !== 'object') return null
  // A node-level gate's config is injected onto its outgoing edges at
  // compile time; the persisted definition carries it on the NODE, and
  // the node pass already reported it — never double-list one gate.
  if (edgeGateOwnedByHitlNode(edge, nodeIds)) return null
  if (!hitlConfigDescriptionTooShort(config)) return null
  const source = shortId(String(edge.source_node_id ?? edge.source ?? '?'))
  const target = shortId(String(edge.target_node_id ?? edge.target ?? '?'))
  const fallbackKey = `${source}->${target}`
  return { key: `edge:${edge.id ?? fallbackKey}`, kind: 'edge', label: `${source} ? ${target}` }
}

function hitlEdgeIssues(edges: any[], nodeIds: Set<string>): LegacyHitlIssue[] {
  const issues: LegacyHitlIssue[] = []
  for (const edge of edges) {
    const issue = hitlEdgeIssue(edge, nodeIds)
    if (issue) issues.push(issue)
  }
  return issues
}

export function findLegacyHitlDescriptionIssues(nodes: any[], edges: any[]): LegacyHitlIssue[] {
  return [...hitlNodeIssues(nodes), ...hitlEdgeIssues(edges, hitlNodeIds(nodes))]
}

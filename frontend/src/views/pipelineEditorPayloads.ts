/**
 * Graph-save payload builders for `views/PipelineEditorView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) so the editor
 * file stays within its line allowance. Pure helpers — they take the raw
 * editor node/edge records and return the plain payload records the graph API
 * contract expects.
 */
import type { EditorEdge, EditorNode } from './pipelineEditorTypes'

// Sandbox command authoring ? graph-save payload. The graph save REPLACES
// graph_nodes_json wholesale, so every command field must be serialised here
// or it is wiped. Mirrors the backend contract (routes/pipelines.py +
// sandbox_mode): sandbox_agent nodes carry ONLY the agent_commands list
// (the scalar agent_command field was removed from the backend contract — the backend
// PipelineGraphNode no longer declares it, so any scalar save is silently
// dropped and the runtime join would crash on a missing list). The joiner is
// persisted as a non-empty string — a null joiner would crash the runtime
// join (None.join), so an unset joiner saves the " && " default. Non-sandbox
// nodes never gain command mutations here: the commands editor is
// sandbox-gated and the spread round-trips whatever the graph already
// carried (the agent sync path may update a bound Agent's row from a node-level command —
// the editor must not fabricate one).
/** One command row as text: strings stay verbatim, a nullish row is empty, and
 * anything else (a structured row) is serialised so it round-trips. */
function commandRowText(command: unknown): string {
  if (typeof command === 'string') return command
  if (command == null) return ''
  return JSON.stringify(command)
}

export function nodeCommandFields(n: EditorNode): {
  agent_commands?: string[] | null
  commands_concatenation_string?: string | null
} {
  if (n.node_type !== 'sandbox_agent') {
    return {}
  }
  const rows = (Array.isArray(n.agent_commands) ? n.agent_commands : [])
    .map(commandRowText)
    .filter((c) => c.trim() !== '')
  if (rows.length === 0) {
    return { agent_commands: null, commands_concatenation_string: null }
  }
  const joiner = typeof n.commands_concatenation_string === 'string' && n.commands_concatenation_string.length > 0
    ? n.commands_concatenation_string
    : ' && '
  return { agent_commands: rows, commands_concatenation_string: joiner }
}

// View-only / UI-only keys that must never leak into a graph-save payload.
// rawNodes come from the GET /graph response (every key is a PipelineGraphNode
// field) or addNode, so none occur in practice today — this block is durable
// insurance against UI-state markers (VueFlow node fields like type/data/
// selected/dragging/dimensions, editor conveniences like hasCapabilityScope)
// ever being merged into rawNodes and silently persisted. model_backend_id is
// an Agent-level field (convert-to-agent endpoint), not a PipelineGraphNode
// field; the model tolerates extras, but it is omitted for hygiene.
// agent_command is a removed scalar; PipelineGraphNode no longer declares it,
// so any legacy value must never be persisted.
const VIEW_ONLY_NODE_KEYS = new Set([
  'type',
  'data',
  'selected',
  'dragging',
  'dimensions',
  'hasCapabilityScope',
  'model_backend_id',
  'agent_command',
])

// Build one node's save payload by spreading the raw node data — the GET
// response is typed by PipelineGraphNode, so every model-accepted field
// (template_id, composite_*, schema pins, ports, egress/resource/sandbox
// config, autonomy_recommendation, command/prompt fields, ...) survives the
// save — then layering the command normalisation on top. Position flows
// through the spread exactly as the previous hand-maintained map sent it
// (n.position, the graph's {x, y} — VueFlow drag state is not synced).
// The payload is a plain record: it is spread from the raw node and validated
// against the canonical graph, not against the generated client's body type.
export function buildNodePayload(n: EditorNode): Record<string, unknown> {
  const payload: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(n)) {
    if (!VIEW_ONLY_NODE_KEYS.has(key)) payload[key] = value
  }
  payload.node_type = n.node_type || 'agent'
  Object.assign(payload, nodeCommandFields(n))
  return payload
}

export function buildEdgePayload(e: EditorEdge): Record<string, unknown> {
  // Start from the backend edge object so fields added to the graph contract
  // (including masked HITL config) survive an editor round-trip. Only VueFlow
  // coordinates/aliases are normalised here; routing metadata must not be
  // reconstructed from edge_type because imported snapshots can carry it on
  // any edge kind.
  const payload: Record<string, unknown> = { ...e }
  delete payload.source
  delete payload.target
  delete payload.type
  delete payload.data
  payload.id = e.id
  payload.source_node_id = e.source_node_id || e.source
  payload.target_node_id = e.target_node_id || e.target
  payload.edge_type = e.edge_type || 'normal'
  payload.condition_expression = e.condition_expression ?? null
  payload.hitl_review_config = e.hitl_review_config ?? null
  payload.source_port = e.source_port || 'out'
  payload.target_port = e.target_port || 'in'
  return payload
}

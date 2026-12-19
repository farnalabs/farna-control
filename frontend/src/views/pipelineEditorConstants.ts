/**
 * Static defaults and constants for `views/PipelineEditorView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) so the editor
 * file stays within its line allowance. Pure data — no component state.
 */

// FAR-2872: the graph-write validation message that means an `agent` node has
// no agent bound. Matched so the Run action can replace it with plain language
// instead of surfacing the raw schema string. A sandbox_agent node never
// triggers it: it requires a template_id, not an agent.
export const AGENT_REQUIRED_MESSAGE = /require an agent/i

export const defaultEdgeForm = {
  edge_type: 'normal',
  condition_expression: '',
  max_iterations: 0,
  routing_label: '',
  hitl_enabled: false,
  label: '',
  description: '',
  claim_expiry_minutes: 15,
  // FAR-609: every HITL gate defaults to human_only; the checkbox opts out.
  human_only: true,
  condition_type: 'none',
  condition: '',
  check_name: '',
  check_threshold: 0.8,
  check_operator: 'lt',
}

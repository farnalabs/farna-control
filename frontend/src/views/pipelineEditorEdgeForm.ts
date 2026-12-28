/**
 * Edge-inspector form helpers for `views/PipelineEditorView.vue`.
 *
 * Extracted from the SFC (which is at its complexity budget) so the editor
 * file stays within its line allowance. The helpers populate the edge form
 * from a selected graph edge and build the HITL review config back from the
 * form; they take the form and the edge as arguments and hold no state.
 */
import { defaultEdgeForm } from './pipelineEditorConstants'
import type { EditorEdge, HitlReviewConfigWire } from './pipelineEditorTypes'

export type EdgeFormState = typeof defaultEdgeForm

export function populateEdgeForm(form: EdgeFormState, edge: EditorEdge): void {
  // Reset to defaults FIRST, then apply the edge's own values. Resetting in
  // the gate-less branch instead would wipe edge_type / condition_expression /
  // max_iterations / routing_label with defaults: a loop/llm edge without a
  // HITL gate would open as type "normal" and saving the panel would
  // overwrite the graph edge's type.
  Object.assign(form, { ...defaultEdgeForm })
  form.edge_type = edge.edge_type || 'normal'
  form.condition_expression = edge.condition_expression || ''
  form.max_iterations = edge.max_iterations || 0
  form.routing_label = edge.routing_label || ''
  const hc = edge.hitl_review_config
  if (hc) {
    form.hitl_enabled = true
    form.label = hc.label || ''
    form.description = hc.description || ''
    form.claim_expiry_minutes = hc.claim_expiry_minutes || 15
    // FAR-609: an existing config without the key is human-only now —
    // only an explicit `false` loads the checkbox unticked.
    form.human_only = hc.human_only !== false
    if (hc.condition) {
      form.condition_type = 'jmespath'
      form.condition = hc.condition
      form.check_name = ''
      form.check_threshold = 0.8
      form.check_operator = 'lt'
    } else if (hc.check_condition) {
      form.condition_type = 'check'
      form.check_name = hc.check_condition.check_name || ''
      form.check_threshold = hc.check_condition.threshold ?? 0.8
      form.check_operator = hc.check_condition.operator || 'lt'
      form.condition = ''
    } else {
      form.condition_type = 'none'
      form.condition = ''
      form.check_name = ''
      form.check_threshold = 0.8
      form.check_operator = 'lt'
    }
  }
}

export function buildHitlReviewConfig(
  form: EdgeFormState,
  existingGate: HitlReviewConfigWire | null | undefined,
  defaultLabel: string,
): HitlReviewConfigWire | null {
  if (!form.hitl_enabled) return null
  const config: HitlReviewConfigWire = {
    label: form.label || defaultLabel,
    description: form.description || '',
    reject_target: existingGate?.reject_target || null,
    claim_expiry_minutes: form.claim_expiry_minutes || 15,
    human_only: form.human_only || false,
    required_team_id: existingGate?.required_team_id || null,
  }
  // FAR-1487: carry over the reject-disposition fields this form has no control
  // for - dropping them on a save would silently flip an explicit
  // `on_reject: proceed` (or a correction_target) back to the terminate default.
  if (existingGate?.on_reject) config.on_reject = existingGate.on_reject
  if (existingGate?.correction_target) config.correction_target = existingGate.correction_target
  if (form.condition_type === 'jmespath' && form.condition) {
    config.condition = form.condition
  }
  if (form.condition_type === 'check' && form.check_name) {
    config.check_condition = {
      check_name: form.check_name,
      threshold: form.check_threshold,
      operator: form.check_operator,
    }
  }
  return config
}

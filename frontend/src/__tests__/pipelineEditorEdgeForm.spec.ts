import { describe, it, expect } from 'vitest'
import { defaultEdgeForm } from '../views/pipelineEditorConstants'
import { buildHitlReviewConfig, populateEdgeForm, type EdgeFormState } from '../views/pipelineEditorEdgeForm'
import type { EditorEdge, HitlReviewConfigWire } from '../views/pipelineEditorTypes'

function makeEdge(overrides: Partial<EditorEdge> = {}): EditorEdge {
  return {
    id: 'e1',
    source_node_id: 'n1',
    target_node_id: 'n2',
    edge_type: 'normal',
    source_port: 'out',
    target_port: 'in',
    ...overrides,
  }
}

function makeGate(overrides: Partial<HitlReviewConfigWire> = {}): HitlReviewConfigWire {
  return {
    label: 'Gate',
    description: 'Explain why',
    claim_expiry_minutes: 30,
    human_only: true,
    ...overrides,
  }
}

function makeForm(overrides: Partial<EdgeFormState> = {}): EdgeFormState {
  return { ...defaultEdgeForm, ...overrides }
}

describe('pipelineEditorEdgeForm', () => {
  describe('populateEdgeForm', () => {
    it('resets the form to defaults for a plain edge', () => {
      const form = makeForm({
        edge_type: 'loop',
        condition_expression: 'stale',
        max_iterations: 4,
        routing_label: 'stale',
        hitl_enabled: true,
        label: 'Stale',
        description: 'Stale',
        claim_expiry_minutes: 99,
        human_only: false,
        condition_type: 'check',
        condition: 'stale',
        check_name: 'stale',
        check_threshold: 0.1,
        check_operator: 'gt',
      })
      populateEdgeForm(form, makeEdge())
      expect(form).toEqual(defaultEdgeForm)
    })

    it('keeps the edge routing metadata when there is no HITL gate', () => {
      const form = makeForm()
      populateEdgeForm(
        form,
        makeEdge({
          edge_type: 'loop',
          condition_expression: 'state.ok == `true`',
          max_iterations: 5,
          routing_label: 'retry',
        }),
      )
      expect(form.edge_type).toBe('loop')
      expect(form.condition_expression).toBe('state.ok == `true`')
      expect(form.max_iterations).toBe(5)
      expect(form.routing_label).toBe('retry')
      expect(form.hitl_enabled).toBe(false)
    })

    it('normalises an empty edge type and empty routing fields', () => {
      const form = makeForm()
      populateEdgeForm(
        form,
        makeEdge({
          edge_type: '',
          condition_expression: null,
          max_iterations: null,
          routing_label: null,
        }),
      )
      expect(form.edge_type).toBe('normal')
      expect(form.condition_expression).toBe('')
      expect(form.max_iterations).toBe(0)
      expect(form.routing_label).toBe('')
    })

    it('populates a JMESPath HITL gate', () => {
      const form = makeForm({
        check_name: 'stale',
        check_threshold: 0.2,
        check_operator: 'gt',
      })
      populateEdgeForm(
        form,
        makeEdge({
          hitl_review_config: makeGate({
            label: 'Approval gate',
            description: 'Check the output',
            claim_expiry_minutes: 45,
            condition: 'state.score > `0.5`',
          }),
        }),
      )
      expect(form.hitl_enabled).toBe(true)
      expect(form.label).toBe('Approval gate')
      expect(form.description).toBe('Check the output')
      expect(form.claim_expiry_minutes).toBe(45)
      expect(form.human_only).toBe(true)
      expect(form.condition_type).toBe('jmespath')
      expect(form.condition).toBe('state.score > `0.5`')
      expect(form.check_name).toBe('')
      expect(form.check_threshold).toBe(0.8)
      expect(form.check_operator).toBe('lt')
    })

    it('populates a check-condition HITL gate', () => {
      const form = makeForm({ condition: 'stale' })
      populateEdgeForm(
        form,
        makeEdge({
          hitl_review_config: makeGate({
            label: '',
            description: '',
            claim_expiry_minutes: 0,
            human_only: false,
            check_condition: { check_name: 'quality', threshold: 0.9, operator: 'lte' },
          }),
        }),
      )
      expect(form.label).toBe('')
      expect(form.description).toBe('')
      expect(form.claim_expiry_minutes).toBe(15)
      expect(form.human_only).toBe(false)
      expect(form.condition_type).toBe('check')
      expect(form.condition).toBe('')
      expect(form.check_name).toBe('quality')
      expect(form.check_threshold).toBe(0.9)
      expect(form.check_operator).toBe('lte')
    })

    it('defaults a check-condition threshold and operator when unset', () => {
      const checkCondition = { check_name: '', threshold: 0.9, operator: '' }
      Reflect.set(checkCondition, 'threshold', undefined)
      const form = makeForm()
      populateEdgeForm(
        form,
        makeEdge({
          hitl_review_config: makeGate({
            check_condition: checkCondition,
          }),
        }),
      )
      expect(form.condition_type).toBe('check')
      expect(form.check_name).toBe('')
      expect(form.check_threshold).toBe(0.8)
      expect(form.check_operator).toBe('lt')
    })

    it('populates a HITL gate with no condition as condition_type none', () => {
      const form = makeForm({ condition: 'stale', check_name: 'stale' })
      populateEdgeForm(
        form,
        makeEdge({
          hitl_review_config: makeGate({ condition: null, check_condition: null }),
        }),
      )
      expect(form.hitl_enabled).toBe(true)
      expect(form.condition_type).toBe('none')
      expect(form.condition).toBe('')
      expect(form.check_name).toBe('')
      expect(form.check_threshold).toBe(0.8)
      expect(form.check_operator).toBe('lt')
    })
  })

  describe('buildHitlReviewConfig', () => {
    it('returns null when the gate is disabled', () => {
      const form = makeForm({ hitl_enabled: false })
      expect(buildHitlReviewConfig(form, makeGate(), 'Review gate')).toBeNull()
    })

    it('builds a defaulted config without an existing gate', () => {
      const form = makeForm({
        hitl_enabled: true,
        label: '',
        description: '',
        claim_expiry_minutes: 0,
        human_only: false,
        condition_type: 'none',
      })
      const config = buildHitlReviewConfig(form, undefined, 'Review gate')
      expect(config).toEqual({
        label: 'Review gate',
        description: '',
        reject_target: null,
        claim_expiry_minutes: 15,
        human_only: false,
        required_team_id: null,
      })
      expect('on_reject' in (config ?? {})).toBe(false)
      expect('correction_target' in (config ?? {})).toBe(false)
      expect('condition' in (config ?? {})).toBe(false)
      expect('check_condition' in (config ?? {})).toBe(false)
    })

    it('carries over the existing gate reject fields and form values', () => {
      const form = makeForm({
        hitl_enabled: true,
        label: 'My gate',
        description: 'Because',
        claim_expiry_minutes: 45,
        human_only: true,
        condition_type: 'jmespath',
        condition: 'state.ok',
      })
      const existing = makeGate({
        reject_target: 'fallback-node',
        required_team_id: 'team-1',
        on_reject: 'proceed',
        correction_target: 'fix-node',
      })
      const config = buildHitlReviewConfig(form, existing, 'Review gate')
      expect(config).toEqual({
        label: 'My gate',
        description: 'Because',
        reject_target: 'fallback-node',
        claim_expiry_minutes: 45,
        human_only: true,
        required_team_id: 'team-1',
        on_reject: 'proceed',
        correction_target: 'fix-node',
        condition: 'state.ok',
      })
    })

    it('omits reject fields and empty conditions', () => {
      const form = makeForm({
        hitl_enabled: true,
        label: 'Gate',
        condition_type: 'jmespath',
        condition: '',
      })
      const existing = makeGate({ reject_target: null, required_team_id: null })
      const config = buildHitlReviewConfig(form, existing, 'Review gate')
      expect(config).not.toBeNull()
      expect(config?.reject_target).toBeNull()
      expect(config?.required_team_id).toBeNull()
      expect('condition' in (config ?? {})).toBe(false)
      expect('on_reject' in (config ?? {})).toBe(false)
      expect('correction_target' in (config ?? {})).toBe(false)
    })

    it('builds a check condition from the form', () => {
      const form = makeForm({
        hitl_enabled: true,
        label: 'Gate',
        condition_type: 'check',
        check_name: 'quality',
        check_threshold: 0.75,
        check_operator: 'lt',
      })
      const config = buildHitlReviewConfig(form, null, 'Review gate')
      expect(config?.check_condition).toEqual({
        check_name: 'quality',
        threshold: 0.75,
        operator: 'lt',
      })
    })

    it('omits a check condition when the check name is empty', () => {
      const form = makeForm({
        hitl_enabled: true,
        label: 'Gate',
        condition_type: 'check',
        check_name: '',
      })
      const config = buildHitlReviewConfig(form, null, 'Review gate')
      expect('check_condition' in (config ?? {})).toBe(false)
    })
  })
})

import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import CheckResultDetail from '../components/check/CheckResultDetail.vue'
import type { VariantBatchRunCheck } from '../lib/api/variantBatches'

function result(overrides: Partial<VariantBatchRunCheck> = {}): VariantBatchRunCheck {
  return {
    check_id: 'c1',
    node_id: 'node-a',
    passed: true,
    score: 0.82,
    detail: 'ok',
    outcome: 'pass',
    escalated: false,
    vetoed: false,
    confidence: 0.82,
    confidence_kind: 'vendor_claimed_calibrated',
    confidence_label: 'Server Confidence Label XYZ',
    judge_display: 'Server Judge Label ABC',
    questions: [],
    rungs: [],
    cost_basis: 'vendor_reported',
    estimated_cost_usd: 0.001,
    cost_available: true,
    cost_applicable: true,
    cost_label: 'Server Cost Label QRS',
    ...overrides,
  }
}

function mountResult(overrides: Partial<VariantBatchRunCheck> = {}) {
  return mount(CheckResultDetail, {
    props: { result: result(overrides), currencyCode: 'USD' },
  })
}

describe('CheckResultDetail (ADR 066 D19)', () => {
  it('renders server supplied confidence judge and cost labels verbatim', () => {
    const wrapper = mountResult()
    expect(wrapper.find('.check-result-confidence').text()).toContain('Server Confidence Label XYZ')
    expect(wrapper.find('.check-result-judge').text()).toContain('Server Judge Label ABC')
    expect(wrapper.find('.check-result-cost').text()).toContain('Server Cost Label QRS')
    expect(wrapper.find('.check-result-aggregate').text()).toBe('0.82')
  })

  it('renders per question distributions pass confidence and veto state', () => {
    const wrapper = mountResult({
      vetoed: true,
      questions: [
        {
          question_id: 'grounded',
          answer: true,
          passed: false,
          confidence: 1,
          pass_confidence: 0.42,
          probabilities: { yes: 0.42, no: 0.58 },
          vetoed: true,
          detail: 'not grounded',
        },
      ],
    })
    expect(wrapper.find('.check-result-vetoed').exists()).toBe(true)
    const question = wrapper.find('.check-result-question')
    expect(question.text()).toContain('grounded')
    expect(question.text()).toContain('0.42')
    expect(question.find('.check-result-question-veto').exists()).toBe(true)
    const entries = question.findAll('.check-result-distribution-entry').map((node) => node.text())
    expect(entries).toEqual(['yes: 0.42', 'no: 0.58'])
  })

  it('renders the escalated marker and each rung with its own confidence kind', () => {
    const wrapper = mountResult({
      escalated: true,
      confidence_kind: 'model_self_reported',
      confidence_label: 'Server Escalated Label',
      rungs: [
        {
          rung: 0,
          judge: { mechanism: 'decision_model' },
          judge_display: 'Rung One Judge',
          outcome: 'fail',
          score: 0.4,
          confidence: 0.4,
          confidence_kind: 'vendor_claimed_calibrated',
          confidence_label: 'Rung One Vendor Label',
          latency_ms: 12,
          usage: null,
          cost_basis: 'unpriced',
          estimated_cost_usd: null,
          vetoed: false,
          error_code: null,
        },
        {
          rung: 1,
          judge: { mechanism: 'model_backend' },
          judge_display: 'Rung Two Judge',
          outcome: 'pass',
          score: 0.9,
          confidence: 0.9,
          confidence_kind: 'model_self_reported',
          confidence_label: 'Rung Two Self Label',
          latency_ms: 25,
          usage: { total_tokens: 10 },
          cost_basis: 'provider_reported',
          estimated_cost_usd: 0.001,
          vetoed: false,
          error_code: null,
        },
      ],
    })
    expect(wrapper.find('.check-result-escalated').exists()).toBe(true)
    const rungs = wrapper.findAll('.check-result-rung')
    expect(rungs).toHaveLength(2)
    expect(rungs[0].find('.check-result-rung-outcome').text()).toBe('FAIL')
    expect(rungs[1].find('.check-result-rung-outcome').text()).toBe('PASS')
    expect(rungs[0].attributes('data-confidence-kind')).toBe('vendor_claimed_calibrated')
    expect(rungs[1].attributes('data-confidence-kind')).toBe('model_self_reported')
    expect(rungs[0].text()).toContain('Rung One Vendor Label')
    expect(rungs[1].text()).toContain('Rung Two Self Label')
    expect(rungs[0].classes().join(' ')).not.toBe(rungs[1].classes().join(' '))
  })

  it('renders the explanation detail visibly and the server heuristic label verbatim', () => {
    const wrapper = mountResult({
      detail: 'Server explanation text visible to the operator',
      cascade_heuristic: true,
      cascade_heuristic_label: 'Server Heuristic Label HJK',
    })
    expect(wrapper.find('.check-result-detail-text').text()).toBe('Server explanation text visible to the operator')
    expect(wrapper.find('.check-result-heuristic').text()).toBe('Server Heuristic Label HJK')
  })

  it('hides the cost row for a non-judge result', () => {
    const wrapper = mountResult({
      cost_applicable: false,
      cost_available: false,
      cost_label: null,
      estimated_cost_usd: null,
      cost_basis: 'unpriced',
    })
    expect(wrapper.find('.check-result-cost').exists()).toBe(false)
  })

  it('shows cost unavailable rather than zero when the estimate is absent', () => {
    const wrapper = mountResult({
      cost_basis: 'unpriced',
      estimated_cost_usd: null,
      cost_available: false,
      cost_label: 'Cost unavailable',
    })
    const cost = wrapper.find('.check-result-cost').text()
    expect(cost).toContain('Cost unavailable')
    expect(cost).not.toContain('$')
    expect(cost).not.toContain('0.000000')
  })

  it('renders an error outcome distinctly', () => {
    const wrapper = mountResult({ passed: false, outcome: 'error', score: null })
    expect(wrapper.find('.check-result-outcome').text()).toBe('ERROR')
    expect(wrapper.find('.check-result-aggregate').exists()).toBe(false)
  })

  it('renders an unrecognised outcome verbatim', () => {
    const wrapper = mountResult({ outcome: 'skipped' })
    expect(wrapper.find('.check-result-outcome').text()).toBe('skipped')
  })

  it('renders null identifiers and confidence provenance with neutral fallbacks', () => {
    const wrapper = mountResult({
      confidence: null,
      confidence_kind: 'unavailable',
      confidence_label: 'Unavailable',
      questions: [
        {
          question_id: null,
          answer: null,
          passed: null,
          confidence: null,
          pass_confidence: null,
          probabilities: null,
          vetoed: false,
          detail: '',
        },
      ],
      rungs: [
        {
          rung: null,
          judge: null,
          judge_display: null,
          outcome: null,
          score: null,
          confidence: null,
          confidence_kind: null,
          confidence_label: null,
          latency_ms: null,
          usage: null,
          cost_basis: 'unpriced',
          estimated_cost_usd: null,
          vetoed: false,
          error_code: null,
        },
      ],
    })
    expect(wrapper.find('.check-result-question').exists()).toBe(true)
    expect(wrapper.find('.check-result-question-confidence').exists()).toBe(false)
    expect(wrapper.find('.check-result-distribution').exists()).toBe(false)
    expect(wrapper.find('.check-result-confidence').classes()).toContain('bg-muted')
    expect(wrapper.find('.check-result-rung').attributes('data-confidence-kind')).toBe('none')
    expect(wrapper.find('.check-result-rung').text()).toContain('Rung 1')
  })
})

describe('results UI never composes confidence labels (ADR 066 §0/D19)', () => {
  const files = [
    '../components/check/CheckResultDetail.vue',
    '../views/VariantCompareView.vue',
    '../views/VariantBatchCompareView.vue',
  ]
  const source = (path: string) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), 'utf8')

  it('does not contain backend confidence label literals', () => {
    for (const path of files) {
      const text = source(path)
      expect(text).not.toContain('Vendor-claimed calibrated')
      expect(text).not.toContain('Model self-reported')
      expect(text).not.toContain('LLM, self-reported confidence')
    }
  })

  it('binds the server-supplied confidence label directly', () => {
    const detail = source('../components/check/CheckResultDetail.vue')
    expect(detail).toContain('{{ result.confidence_label }}')
    expect(detail).toContain('{{ rung.confidence_label }}')
  })
})

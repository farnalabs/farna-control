import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RunFieldProvenance from '../components/runs/RunFieldProvenance.vue'
import {
  buildFieldProvenanceRows,
  fieldProvenanceBadgeClass,
  fieldProvenanceLabelKey,
  fieldProvenanceQualifier,
  formatFieldProvenanceValue,
  type FieldProvenanceRecord,
} from '../lib/fieldProvenance'

const records: FieldProvenanceRecord[] = [
  { field: 'status', provenance_class: 'observed', value: 'complete', method: null, author: null, reason: null },
  {
    field: 'run_classification.value',
    provenance_class: 'derived',
    value: 'delivered',
    method: 'pipeline_engine.classify_run',
    author: null,
    reason: null,
  },
  {
    field: 'run_classification.delivered_pr_urls',
    provenance_class: 'reported',
    value: ['https://github.com/farnalabs/farna-control/pull/1'],
    method: null,
    author: 'agent',
    reason: null,
  },
  {
    field: 'total_cost_usd',
    provenance_class: 'unavailable',
    value: null,
    method: null,
    author: null,
    reason: 'Total cost has not been reported for this run.',
  },
]

describe('RunFieldProvenance', () => {
  it('renders observed derived reported and unavailable distinctly with qualifiers', () => {
    const wrapper = mount(RunFieldProvenance, { props: { records } })
    const rows = wrapper.findAll('[data-testid="run-field-provenance-row"]')
    expect(rows).toHaveLength(4)

    expect(rows[0].attributes('data-provenance-class')).toBe('observed')
    expect(rows[0].get('[data-testid="run-field-provenance-class"]').text()).toBe('Observed')
    expect(rows[0].get('[data-testid="run-field-provenance-class"]').classes()).toContain('bg-info/10')
    expect(rows[0].find('[data-testid="run-field-provenance-qualifier"]').exists()).toBe(false)
    expect(rows[0].get('[data-testid="run-field-provenance-value"]').text()).toBe('complete')

    expect(rows[1].attributes('data-provenance-class')).toBe('derived')
    expect(rows[1].get('[data-testid="run-field-provenance-class"]').text()).toBe('Derived')
    expect(rows[1].get('[data-testid="run-field-provenance-class"]').classes()).toContain('bg-primary/10')
    expect(rows[1].get('[data-testid="run-field-provenance-qualifier"]').text()).toBe(
      'Method: pipeline_engine.classify_run',
    )

    expect(rows[2].attributes('data-provenance-class')).toBe('reported')
    expect(rows[2].get('[data-testid="run-field-provenance-class"]').text()).toBe('Reported')
    expect(rows[2].get('[data-testid="run-field-provenance-class"]').classes()).toContain('bg-warning/10')
    expect(rows[2].get('[data-testid="run-field-provenance-qualifier"]').text()).toBe('Author: agent')
    expect(rows[2].get('[data-testid="run-field-provenance-value"]').text()).toBe(
      'https://github.com/farnalabs/farna-control/pull/1',
    )

    expect(rows[3].attributes('data-provenance-class')).toBe('unavailable')
    expect(rows[3].get('[data-testid="run-field-provenance-class"]').text()).toBe('Unavailable')
    expect(rows[3].get('[data-testid="run-field-provenance-class"]').classes()).toContain('bg-destructive/10')
    expect(rows[3].get('[data-testid="run-field-provenance-qualifier"]').text()).toBe(
      'Reason: Total cost has not been reported for this run.',
    )
    expect(rows[3].find('[data-testid="run-field-provenance-value"]').exists()).toBe(false)
  })

  it('keeps class badge classes and label keys distinct', () => {
    const observed = fieldProvenanceBadgeClass('observed')
    const derived = fieldProvenanceBadgeClass('derived')
    const reported = fieldProvenanceBadgeClass('reported')
    const unavailable = fieldProvenanceBadgeClass('unavailable')
    expect(new Set([observed, derived, reported, unavailable]).size).toBe(4)
    expect(fieldProvenanceBadgeClass('unknown')).toBe('bg-muted text-muted-foreground')
    expect(fieldProvenanceLabelKey('observed')).toBe('components.RunFieldProvenance.class_observed')
    expect(fieldProvenanceLabelKey('derived')).toBe('components.RunFieldProvenance.class_derived')
    expect(fieldProvenanceLabelKey('reported')).toBe('components.RunFieldProvenance.class_reported')
    expect(fieldProvenanceLabelKey('unavailable')).toBe('components.RunFieldProvenance.class_unavailable')
    expect(fieldProvenanceLabelKey('mystery')).toBe('components.RunFieldProvenance.class_unknown')
  })

  it('omits a qualifier when a record is missing its class discriminator', () => {
    expect(
      fieldProvenanceQualifier({ field: 'f', provenance_class: 'derived', value: 'v', method: null, author: null, reason: null }),
    ).toBeNull()
    expect(
      fieldProvenanceQualifier({ field: 'f', provenance_class: 'reported', value: 'v', method: null, author: null, reason: null }),
    ).toBeNull()
    expect(
      fieldProvenanceQualifier({ field: 'f', provenance_class: 'unavailable', value: null, method: null, author: null, reason: null }),
    ).toBeNull()
    expect(
      fieldProvenanceQualifier({ field: 'f', provenance_class: 'observed', value: 'v', method: null, author: null, reason: null }),
    ).toBeNull()
    expect(
      fieldProvenanceQualifier({
        field: 'f',
        provenance_class: 'mystery' as FieldProvenanceRecord['provenance_class'],
        value: 'v',
        method: null,
        author: null,
        reason: null,
      }),
    ).toBeNull()
  })

  it('formats scalar, list, object and null provenance values readably', () => {
    expect(formatFieldProvenanceValue(null)).toBe('')
    expect(formatFieldProvenanceValue(undefined)).toBe('')
    expect(formatFieldProvenanceValue('complete')).toBe('complete')
    expect(formatFieldProvenanceValue(7)).toBe('7')
    expect(formatFieldProvenanceValue(true)).toBe('true')
    expect(formatFieldProvenanceValue(['a', 'b'])).toBe('a, b')
    expect(formatFieldProvenanceValue(['a', 1])).toBe('["a",1]')
    expect(formatFieldProvenanceValue({ legacy: true })).toBe('{"legacy":true}')
    const circular: Record<string, unknown> = {}
    circular.self = circular
    expect(formatFieldProvenanceValue(circular)).toBe('[unserializable]')
  })

  it('builds rows preserving the field order and each class', () => {
    const rows = buildFieldProvenanceRows(records)
    expect(rows.map((row) => row.field)).toEqual([
      'status',
      'run_classification.value',
      'run_classification.delivered_pr_urls',
      'total_cost_usd',
    ])
    expect(rows.map((row) => row.provenanceClass)).toEqual(['observed', 'derived', 'reported', 'unavailable'])
    expect(rows[1].qualifier?.value).toBe('pipeline_engine.classify_run')
    expect(rows[2].qualifier?.value).toBe('agent')
    expect(rows[3].qualifier?.value).toBe('Total cost has not been reported for this run.')
  })
})

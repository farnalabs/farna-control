import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

const fieldProvenance = [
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

describe('RunDetailView - field provenance (FAR-3410 / PROV-04)', () => {
  it('renders each provenance class distinctly with its qualifier', async () => {
    const wrapper = await mountWith(baseRun({ field_provenance: fieldProvenance }), { outputs_json: null })

    const section = wrapper.find('[data-testid="run-detail-field-provenance"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Field provenance')
    const rows = section.findAll('[data-testid="run-field-provenance-row"]')
    expect(rows).toHaveLength(4)
    expect(rows[0].attributes('data-provenance-class')).toBe('observed')
    expect(rows[0].text()).toContain('Observed')
    expect(rows[0].text()).toContain('complete')
    expect(rows[1].attributes('data-provenance-class')).toBe('derived')
    expect(rows[1].text()).toContain('Derived')
    expect(rows[1].text()).toContain('Method: pipeline_engine.classify_run')
    expect(rows[2].attributes('data-provenance-class')).toBe('reported')
    expect(rows[2].text()).toContain('Reported')
    expect(rows[2].text()).toContain('Author: agent')
    expect(rows[3].attributes('data-provenance-class')).toBe('unavailable')
    expect(rows[3].text()).toContain('Unavailable')
    expect(rows[3].text()).toContain('Reason: Total cost has not been reported for this run.')

    const badgeClasses = rows.map((row) => row.get('[data-testid="run-field-provenance-class"]').classes())
    expect(badgeClasses[0]).toContain('bg-info/10')
    expect(badgeClasses[1]).toContain('bg-primary/10')
    expect(badgeClasses[2]).toContain('bg-warning/10')
    expect(badgeClasses[3]).toContain('bg-destructive/10')
  })

  it('omits the provenance section when the run carries no per-field provenance', async () => {
    const wrapper = await mountWith(baseRun({ field_provenance: null }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-field-provenance"]').exists()).toBe(false)
  })
})

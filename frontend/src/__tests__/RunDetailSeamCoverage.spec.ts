import { describe, it, expect, vi, beforeEach } from 'vitest'

// The doubles live in ./helpers/runDetailViewApi because `vi.mock` factories are
// hoisted above this file's imports and so cannot close over spec-local state;
// the mount helpers and the shared hooks come from ./helpers/runDetailViewHarness.
vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

// No fake timers here: these cases assert the seam-coverage section of an
// already-loaded run and never advance the polling clock.
beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

function mountWithRun(run: Record<string, unknown>) {
  return mountWith(run, { outputs_json: null })
}

describe('RunDetailView — FAR-2054 seam coverage', () => {
  it('renders one row per seam statement with its state and provenance labels', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        seam_coverage: [
          {
            seam: 'ingestion_edge',
            state: 'enforced',
            provenance: 'attested',
            reason: '2 ingestion-edge guardrail(s) evaluated at run creation',
          },
          {
            seam: 'node_output_edge',
            state: 'degraded',
            provenance: 'observed',
            reason: '1 node-output guardrail bound but the executor did not report',
          },
          {
            seam: 'runtime_loop',
            state: 'not_applicable',
            provenance: 'derived',
            reason: 'runtime does not expose a tool-event contract Modulo can verify',
          },
        ],
      }),
    )

    const section = wrapper.find('[data-testid="run-detail-seam-coverage"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Guardrail Coverage by Seam')
    expect(wrapper.findAll('[data-testid="run-detail-seam-coverage-row"]')).toHaveLength(3)
    const text = section.text()
    expect(text).toContain('Enforced')
    expect(text).toContain('Degraded')
    expect(text).toContain('Not applicable')
    expect(text).toContain('Attested')
    expect(text).toContain('Observed')
    expect(text).toContain('Derived')
  })

  it('renders reported provenance with its own badge class', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        seam_coverage: [
          {
            seam: 'ingestion_edge',
            state: 'degraded',
            provenance: 'reported',
            reason: 'reported by an external source',
          },
        ],
      }),
    )

    const row = wrapper.find('[data-testid="run-detail-seam-coverage-row"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('Reported')
    expect(row.findAll('span.inline-flex')[1].classes()).toContain('bg-warning/10')
  })

  it('falls back to the muted class for an unknown state or provenance', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        seam_coverage: [
          {
            seam: 'ingestion_edge',
            state: 'unexpected_state',
            provenance: 'unexpected_provenance',
            reason: 'defensive',
          },
        ],
      }),
    )

    const rows = wrapper.findAll('[data-testid="run-detail-seam-coverage-row"]')
    expect(rows).toHaveLength(1)
    const badges = rows[0].findAll('span.inline-flex')
    expect(badges).toHaveLength(2)
    expect(badges[0].classes()).toContain('bg-muted')
    expect(badges[1].classes()).toContain('bg-muted')
  })

  it('renders no section when the run exposes no seam coverage', async () => {
    const wrapper = await mountWithRun(baseRun({ seam_coverage: null }))

    expect(wrapper.find('[data-testid="run-detail-seam-coverage"]').exists()).toBe(false)
  })
})

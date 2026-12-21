import { describe, it, expect, vi, beforeEach } from 'vitest'

// The doubles live in ./helpers/runDetailViewApi because `vi.mock` factories are
// hoisted above this file's imports and so cannot close over spec-local state;
// the mount helpers and the shared hooks come from ./helpers/runDetailViewHarness.
vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

function mountWithRun(run: Record<string, unknown>) {
  return mountWith(run, { outputs_json: null })
}

describe('RunDetailView — binding capability deltas', () => {
  it('renders every recorded delta field with its label', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        capability_deltas: [
          {
            port: 'tracker',
            contract_version: '1.0',
            adapter_identifier: 'linear',
            adapter_version: '1',
            capability: 'work_item.list',
            requirement: 'optional',
            reason: 'The Linear tracker binding is bound by issue reference and does not list work items.',
            effect: 'Ticket read, link and write remain available; work-item listing is reported as an optional capability delta.',
            reference: 'binding_snapshot.tracker:linear',
          },
        ],
      }),
    )

    const section = wrapper.find('[data-testid="run-detail-capability-deltas"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Binding capability deltas')
    const rows = wrapper.findAll('[data-testid="run-detail-capability-delta-row"]')
    expect(rows).toHaveLength(1)
    const text = rows[0].text()
    expect(text).toContain('Port')
    expect(text).toContain('tracker')
    expect(text).toContain('Adapter')
    expect(text).toContain('linear')
    expect(text).toContain('(1)')
    expect(text).toContain('Capability')
    expect(text).toContain('work_item.list')
    expect(text).toContain('Requirement')
    expect(text).toContain('Optional')
    expect(text).toContain('Reason')
    expect(text).toContain('does not list work items')
    expect(text).toContain('Effect')
    expect(text).toContain('work-item listing')
    expect(text).toContain('Snapshot reference')
    expect(text).toContain('binding_snapshot.tracker:linear')
  })

  it('renders required and unknown requirement labels distinctly', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        capability_deltas: [
          {
            port: 'source_host',
            adapter_identifier: 'github',
            adapter_version: '1',
            capability: 'repo.write',
            requirement: 'required',
            reason: 'declared degraded mode',
            effect: 'write paths are unavailable',
            reference: 'binding_snapshot.source_host:github',
          },
          {
            port: 'tracker',
            adapter_identifier: 'linear',
            adapter_version: '1',
            capability: 'ticket.write',
            requirement: 'unexpected',
            reason: 'probe reported a new requirement',
            effect: 'the run proceeds with the recorded state',
            reference: 'binding_snapshot.tracker:linear',
          },
        ],
      }),
    )

    const rows = wrapper.findAll('[data-testid="run-detail-capability-delta-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('Required')
    expect(rows[1].text()).toContain('unexpected')
  })

  it('renders placeholder fallbacks when delta fields are missing', async () => {
    const wrapper = await mountWithRun(
      baseRun({
        capability_deltas: [{}],
      }),
    )

    const rows = wrapper.findAll('[data-testid="run-detail-capability-delta-row"]')
    expect(rows).toHaveLength(1)
    const text = rows[0].text()
    expect(text).toContain('—')
    expect(text).not.toContain('()')
  })

  it('renders no section when the run exposes no capability deltas', async () => {
    const wrapper = await mountWithRun(baseRun({ capability_deltas: null }))

    expect(wrapper.find('[data-testid="run-detail-capability-deltas"]').exists()).toBe(false)
  })

  it('renders no section when capability deltas are empty', async () => {
    const wrapper = await mountWithRun(baseRun({ capability_deltas: [] }))

    expect(wrapper.find('[data-testid="run-detail-capability-deltas"]').exists()).toBe(false)
  })
})

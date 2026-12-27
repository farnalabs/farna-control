import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

function record(field: string, provenance_class: string, extra: Record<string, unknown> = {}) {
  return { field, provenance_class, value: null, method: null, author: null, reason: null, ...extra }
}

function governancePosture(overrides: Record<string, unknown> = {}) {
  return {
    schema_version: '1',
    run_id: 'test-run-id',
    requested_target: record('requested_target', 'unavailable', {
      reason: 'ADR 055 records provenance of agent-reported facts and defines no authorized_targets run-fact so requested_target is not recorded',
    }),
    credential_scope: record('credential_scope', 'derived', {
      value: { runtime_tier: 'e2b', agents: [], connectors: [] },
      method: 'governance_posture.credential_scope.binding_snapshot',
    }),
    run_scope: record('run_scope', 'derived', {
      value: { granted_connector_types: ['github'] },
      method: 'governance_posture.run_scope.binding_snapshot',
    }),
    launched_config_verification: record('launched_config_verification', 'derived', {
      value: { verification_state: 'consistent' },
      method: 'governance_posture.launched_config_verification.snapshot_pins_and_binding_snapshot',
    }),
    egress_posture: record('egress_posture', 'derived', {
      value: { posture: 'enforced_by_substrate' },
      method: 'governance_posture.egress_posture.frozen_environment_profile',
    }),
    node_start_conformance_revalidation: record('node_start_conformance_revalidation', 'unavailable', {
      reason: 'Node-start conformance re-validation records no outcome on the run-record read contract.',
    }),
    ...overrides,
  }
}

describe('RunDetailView - governance posture (FAR-1706)', () => {
  it('renders the governance posture card from the run response', async () => {
    const wrapper = await mountWith(baseRun({ governance_posture: governancePosture() }), { outputs_json: null })

    const section = wrapper.find('[data-testid="run-detail-governance-posture"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Governance posture')
    const rows = section.findAll('[data-testid="run-governance-posture-row"]')
    expect(rows).toHaveLength(6)
    expect(rows[0].text()).toContain('Requested target')
    expect(rows[0].attributes('data-provenance-class')).toBe('unavailable')
    expect(rows[0].get('[data-testid="run-governance-posture-class"]').text()).toBe('Unavailable')
    expect(rows[0].get('[data-testid="run-governance-posture-qualifier"]').text()).toContain('Reason: ADR 055')
    expect(rows[1].text()).toContain('Credential scope')
    expect(rows[1].attributes('data-provenance-class')).toBe('derived')
    expect(rows[1].get('[data-testid="run-governance-posture-class"]').text()).toBe('Derived')
    expect(rows[1].get('[data-testid="run-governance-posture-qualifier"]').text()).toContain(
      'Method: governance_posture.credential_scope.binding_snapshot',
    )
    expect(rows[1].get('[data-testid="run-governance-posture-value"]').text()).toContain('e2b')
    expect(rows[2].text()).toContain('Run scope')
    expect(rows[3].text()).toContain('Launched configuration verification')
    expect(rows[4].text()).toContain('Egress posture')
    expect(rows[4].get('[data-testid="run-governance-posture-value"]').text()).toContain('enforced_by_substrate')
    expect(rows[5].text()).toContain('Node-start conformance re-validation')
  })

  it('renders the raw field name when a posture record carries an unrecognised field name', async () => {
    const wrapper = await mountWith(
      baseRun({
        governance_posture: governancePosture({
          credential_scope: record('credential_scope_raw', 'derived', { value: { ok: true }, method: 'm' }),
        }),
      }),
      { outputs_json: null },
    )

    const rows = wrapper.findAll('[data-testid="run-governance-posture-row"]')
    expect(rows[1].text()).toContain('credential_scope_raw')
  })

  it('omits the governance posture card when the run carries no posture record', async () => {
    const wrapper = await mountWith(baseRun({ governance_posture: null }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-governance-posture"]').exists()).toBe(false)
  })
})

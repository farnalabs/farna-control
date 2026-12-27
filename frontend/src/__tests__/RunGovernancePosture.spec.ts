import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RunGovernancePosture from '../components/runs/RunGovernancePosture.vue'
import {
  buildGovernancePostureRows,
  governancePostureRecords,
  type GovernancePostureRecord,
} from '../components/runs/governancePosture'

function record(field: string, provenance_class: string, extra: Record<string, unknown> = {}) {
  return { field, provenance_class, value: null, method: null, author: null, reason: null, ...extra }
}

function posture(overrides: Record<string, unknown> = {}): GovernancePostureRecord {
  return {
    schema_version: '1',
    run_id: 'run-1',
    requested_target: record('requested_target', 'unavailable', {
      reason: 'ADR 055 records provenance of agent-reported facts and defines no authorized_targets run-fact so requested_target is not recorded',
    }),
    credential_scope: record('credential_scope', 'derived', {
      value: { runtime_tier: 'e2b', agents: [], connectors: [] },
      method: 'governance_posture.credential_scope.binding_snapshot',
    }),
    run_scope: record('run_scope', 'derived', {
      value: { granted_connector_types: ['github'], bound_connector_instance_ids: [] },
      method: 'governance_posture.run_scope.binding_snapshot',
    }),
    launched_config_verification: record('launched_config_verification', 'derived', {
      value: { verification_state: 'consistent' },
      method: 'governance_posture.launched_config_verification.snapshot_pins_and_binding_snapshot',
    }),
    egress_posture: record('egress_posture', 'derived', {
      value: { posture: 'enforced_by_substrate', runtime_tier: 'e2b' },
      method: 'governance_posture.egress_posture.frozen_environment_profile',
    }),
    node_start_conformance_revalidation: record('node_start_conformance_revalidation', 'unavailable', {
      reason: 'Node-start conformance re-validation records no outcome on the run-record read contract.',
    }),
    ...overrides,
  } as unknown as GovernancePostureRecord
}

describe('RunGovernancePosture (FAR-1706)', () => {
  it('renders every posture field with its own provenance class and qualifier', () => {
    const wrapper = mount(RunGovernancePosture, { props: { posture: posture() } })

    const rows = wrapper.findAll('[data-testid="run-governance-posture-row"]')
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
    expect(rows[5].attributes('data-provenance-class')).toBe('unavailable')
  })

  it('renders an explicit unavailable state when the posture record is absent', () => {
    const wrapper = mount(RunGovernancePosture, { props: { posture: null } })

    const unavailable = wrapper.find('[data-testid="run-governance-posture-unavailable"]')
    expect(unavailable.exists()).toBe(true)
    expect(unavailable.text()).toContain('No governance posture was recorded for this run.')
    expect(wrapper.findAll('[data-testid="run-governance-posture-row"]')).toHaveLength(0)
  })

  it('keeps the per-field order and skips a missing field', () => {
    const partial = { ...posture(), egress_posture: undefined } as unknown as GovernancePostureRecord

    const records = governancePostureRecords(partial)
    const rows = buildGovernancePostureRows(partial)

    expect(records.map((entry) => entry.field)).toEqual([
      'requested_target',
      'credential_scope',
      'run_scope',
      'launched_config_verification',
      'node_start_conformance_revalidation',
    ])
    expect(rows).toHaveLength(5)
  })

  it('falls back to the raw field name when a record carries an unrecognised field name', () => {
    const mismatched = posture({ credential_scope: record('credential_scope_raw', 'derived', { value: { ok: true }, method: 'm' }) })

    const rows = buildGovernancePostureRows(mismatched)
    const wrapper = mount(RunGovernancePosture, { props: { posture: mismatched } })

    expect(rows[1].fieldLabelKey).toBe('')
    expect(wrapper.findAll('[data-testid="run-governance-posture-row"]')[1].text()).toContain('credential_scope_raw')
  })

  it('handles a missing posture record without collapsing it to an empty list', () => {
    expect(governancePostureRecords(null)).toEqual([])
    expect(buildGovernancePostureRows(null)).toEqual([])
  })
})

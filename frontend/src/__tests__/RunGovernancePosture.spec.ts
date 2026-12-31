import { describe, it, expect } from 'vitest'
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

describe('RunGovernancePosture helpers', () => {
  it('builds per-field rows with distinct provenance classes and qualifiers', () => {
    const rows = buildGovernancePostureRows(posture())

    expect(rows).toHaveLength(6)
    expect(rows[0].fieldLabelKey).toBe('components.RunGovernancePosture.field_requested_target')
    expect(rows[0].provenanceClass).toBe('unavailable')
    expect(rows[0].qualifier?.value).toContain('ADR 055')
    expect(rows[1].provenanceClass).toBe('derived')
    expect(rows[1].qualifier?.value).toBe('governance_posture.credential_scope.binding_snapshot')
    expect(rows[1].valueText).toContain('e2b')
    expect(rows[4].valueText).toContain('enforced_by_substrate')
    expect(rows[5].provenanceClass).toBe('unavailable')
  })

  it('keeps the declared field order and skips a missing field', () => {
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

  it('falls back to an empty field label key for an unrecognised field name', () => {
    const mismatched = posture({ credential_scope: record('credential_scope_raw', 'derived', { value: { ok: true }, method: 'm' }) })

    const rows = buildGovernancePostureRows(mismatched)

    expect(rows[1].fieldLabelKey).toBe('')
  })

  it('handles a missing posture record without collapsing it to an empty list', () => {
    expect(governancePostureRecords(null)).toEqual([])
    expect(buildGovernancePostureRows(null)).toEqual([])
  })
})

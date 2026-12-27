/**
 * Presentation helpers for the per-run governance-posture record.
 *
 * The posture record is a per-field set of ProvenanceRecord entries. Every
 * field keeps its own provenance class and qualifier; no aggregate projection
 * collapses a class.
 */
import type { components } from '@/lib/api/schema'
import { buildFieldProvenanceRows, type FieldProvenanceRecord, type FieldProvenanceRow } from '../../lib/fieldProvenance'

export type GovernancePostureRecord = components['schemas']['RunGovernancePosture']

export const GOVERNANCE_POSTURE_FIELD_ORDER = [
  'requested_target',
  'credential_scope',
  'run_scope',
  'launched_config_verification',
  'egress_posture',
  'node_start_conformance_revalidation',
] as const

const FIELD_LABEL_KEYS: Record<string, string> = {
  requested_target: 'components.RunGovernancePosture.field_requested_target',
  credential_scope: 'components.RunGovernancePosture.field_credential_scope',
  run_scope: 'components.RunGovernancePosture.field_run_scope',
  launched_config_verification: 'components.RunGovernancePosture.field_launched_config_verification',
  egress_posture: 'components.RunGovernancePosture.field_egress_posture',
  node_start_conformance_revalidation: 'components.RunGovernancePosture.field_node_start_conformance_revalidation',
}

export interface GovernancePostureRow extends FieldProvenanceRow {
  fieldLabelKey: string
}

export function governancePostureRecords(posture?: GovernancePostureRecord | null): FieldProvenanceRecord[] {
  if (!posture) return []
  const raw = posture as unknown as Record<string, FieldProvenanceRecord | undefined>
  const records: FieldProvenanceRecord[] = []
  for (const field of GOVERNANCE_POSTURE_FIELD_ORDER) {
    const record = raw[field]
    if (record) records.push(record)
  }
  return records
}

export function buildGovernancePostureRows(posture?: GovernancePostureRecord | null): GovernancePostureRow[] {
  return buildFieldProvenanceRows(governancePostureRecords(posture)).map((row) => ({
    ...row,
    fieldLabelKey: FIELD_LABEL_KEYS[row.field] ?? '',
  }))
}

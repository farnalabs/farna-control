/**
 * Presentation helpers for per-field provenance records (PROV-04).
 *
 * Observed, derived, reported and unavailable stay distinct on every surface:
 * each class has its own badge styling, and derived / reported / unavailable
 * records keep their method / author / reason qualifier visible. Nothing here
 * maps one class onto another.
 */
import type { components } from '@/lib/api/schema'

export type FieldProvenanceRecord = components['schemas']['ProvenanceRecord']

export interface FieldProvenanceQualifier {
  labelKey: string
  value: string
}

export interface FieldProvenanceRow {
  key: string
  field: string
  fieldLabelKey?: string
  provenanceClass: string
  badgeClass: string
  labelKey: string
  qualifier: FieldProvenanceQualifier | null
  valueText: string
}

const BADGE_CLASSES: Record<string, string> = {
  observed: 'bg-info/10 text-info-text',
  derived: 'bg-primary/10 text-primary-text',
  reported: 'bg-warning/10 text-warning-text',
  unavailable: 'bg-destructive/10 text-destructive-text',
}

export function fieldProvenanceBadgeClass(provenanceClass: string): string {
  return BADGE_CLASSES[provenanceClass] ?? 'bg-muted text-muted-foreground'
}

export function fieldProvenanceLabelKey(provenanceClass: string): string {
  switch (provenanceClass) {
    case 'observed':
    case 'derived':
    case 'reported':
    case 'unavailable':
      return `components.RunFieldProvenance.class_${provenanceClass}`
    default:
      return 'components.RunFieldProvenance.class_unknown'
  }
}

export function fieldProvenanceQualifier(record: FieldProvenanceRecord): FieldProvenanceQualifier | null {
  const provenanceClass = String(record.provenance_class)
  if (provenanceClass === 'derived' && record.method) {
    return { labelKey: 'components.RunFieldProvenance.qualifier_method', value: record.method }
  }
  if (provenanceClass === 'reported' && record.author) {
    return { labelKey: 'components.RunFieldProvenance.qualifier_author', value: record.author }
  }
  if (provenanceClass === 'unavailable' && record.reason) {
    return { labelKey: 'components.RunFieldProvenance.qualifier_reason', value: record.reason }
  }
  return null
}

export function formatFieldProvenanceValue(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (Array.isArray(value) && value.every((entry) => typeof entry === 'string')) {
    return value.join(', ')
  }
  try {
    return JSON.stringify(value)
  } catch {
    return '[unserializable]'
  }
}

export function buildFieldProvenanceRows(records: FieldProvenanceRecord[]): FieldProvenanceRow[] {
  return records.map((record, index) => {
    const provenanceClass = String(record.provenance_class)
    return {
      key: `${record.field}:${index}`,
      field: record.field,
      provenanceClass,
      badgeClass: fieldProvenanceBadgeClass(provenanceClass),
      labelKey: fieldProvenanceLabelKey(provenanceClass),
      qualifier: fieldProvenanceQualifier(record),
      valueText: formatFieldProvenanceValue(record.value),
    }
  })
}

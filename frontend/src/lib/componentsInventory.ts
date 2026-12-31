/**
 * Runtime response guards for the Components inventory and compatibility report.
 *
 * The generated OpenAPI types describe the wire shape, but a chronological
 * mismatch between the frontend bundle and an older backend (or a stale E2E
 * fixture) must fail closed: a missing schema_version, missing stack tuples or
 * a component without its compatibility declarations is an incomplete payload,
 * never a clean empty page.
 */

import type { components } from './api/schema'

type ComponentsInventory = components['schemas']['ComponentsInventory']
type ComponentCompatibilityReport = components['schemas']['ComponentCompatibilityReport']

const COMPONENTS_INVENTORY_SCHEMA_VERSION = 3

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isCompatibilityDeclaration(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.stack_tuple !== 'string') return false
  if (typeof value.stack_name !== 'string') return false
  if (typeof value.stack_status !== 'string') return false
  if (!['supported', 'not_yet_supported', 'planned'].includes(value.stack_status)) return false
  if (!['compatible', 'incompatible'].includes(String(value.status))) return false
  if (typeof value.compatible !== 'boolean') return false
  if (typeof value.reference !== 'string') return false
  return true
}

function isComponentRecord(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.id !== 'string') return false
  if (typeof value.name !== 'string') return false
  if (!['present', 'pending'].includes(String(value.status))) return false
  if (typeof value.licence !== 'string') return false
  if (!Array.isArray(value.licence_links)) return false
  if (!isRecord(value.curatorial_health)) return false
  if (!Array.isArray(value.compatibility)) return false
  return value.compatibility.every(isCompatibilityDeclaration)
}

export function isComponentsInventory(data: unknown): data is ComponentsInventory {
  if (!isRecord(data)) return false
  if (data.schema_version !== COMPONENTS_INVENTORY_SCHEMA_VERSION) return false
  if (!isRecord(data.reference_stack)) return false
  if (
    typeof data.reference_stack.id !== 'string'
    || typeof data.reference_stack.name !== 'string'
    || typeof data.reference_stack.version !== 'string'
    || typeof data.reference_stack.stack_tuple !== 'string'
  ) return false
  if (!Array.isArray(data.supported_stack_tuples)) return false
  if (!Array.isArray(data.declared_stack_tuples)) return false
  if (!Array.isArray(data.components)) return false
  if (!Array.isArray(data.capability_deltas)) return false
  if (typeof data.curatorial_health_note !== 'string') return false
  return data.components.every(isComponentRecord)
}

function isCompatibilityDecision(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.component_id !== 'string') return false
  if (typeof value.component_name !== 'string') return false
  if (typeof value.compatible !== 'boolean') return false
  return true
}

export function isCompatibilityReport(data: unknown): data is ComponentCompatibilityReport {
  if (!isRecord(data)) return false
  if (typeof data.stack_tuple !== 'string') return false
  if (typeof data.version !== 'string') return false
  if (typeof data.selection_allowed !== 'boolean') return false
  if (!Array.isArray(data.components)) return false
  return data.components.every(isCompatibilityDecision)
}

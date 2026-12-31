/**
 * Runtime response guards for the Components inventory and compatibility report.
 *
 * The generated OpenAPI types describe the wire shape, but a chronological
 * mismatch between the frontend bundle and an older backend (or a stale E2E
 * fixture) must fail closed: a missing schema_version, missing stack tuples or
 * a component without its compatibility declarations is an incomplete payload,
 * never a clean empty page. Nested entries are validated too, so a malformed
 * array element cannot crash the view while rendering.
 */

import type { components } from './api/schema'

type ComponentsInventory = components['schemas']['ComponentsInventory']
type ComponentCompatibilityReport = components['schemas']['ComponentCompatibilityReport']

const COMPONENTS_INVENTORY_SCHEMA_VERSION = 3
const SAFE_LICENCE_URL = /^https:\/\/[^\s]+$/i

const COMPATIBILITY_RECORD_FIELD_PROVENANCE: Record<string, string> = {
  stack_tuple: 'declared',
  stack_name: 'declared',
  stack_status: 'declared',
  stack_versions: 'declared',
  status: 'declared',
  compatible: 'derived',
  versions: 'declared',
  reason: 'declared',
  reference: 'derived',
}

const COMPATIBILITY_DECISION_FIELD_PROVENANCE: Record<string, string> = {
  component_id: 'declared',
  component_name: 'declared',
  compatible: 'derived',
  reason: 'derived',
  code: 'derived',
  declared_versions: 'declared',
  reference: 'derived',
}

function hasFieldProvenance(value: unknown, expected: Record<string, string>): boolean {
  if (!isRecord(value)) return false
  const keys = Object.keys(expected)
  if (Object.keys(value).length !== keys.length) return false
  return keys.every((key) => value[key] === expected[key])
}

export function isSafeLicenceUrl(url: string | null | undefined): boolean {
  if (typeof url !== 'string') return false
  if (url.length === 0) return false
  if (/\s/.test(url)) return false
  if (url.includes('\\')) return false
  if (!SAFE_LICENCE_URL.test(url)) return false
  const afterScheme = url.slice('https://'.length)
  if (afterScheme.length === 0) return false
  if (/^[/?#]/.test(afterScheme)) return false
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'https:' && parsed.hostname.length > 0
  } catch {
    return false
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isStringOrNull(value: unknown): boolean {
  return value === null || typeof value === 'string'
}

function isStackTuple(value: unknown): value is { id: string; status: string } {
  if (!isRecord(value)) return false
  if (typeof value.id !== 'string') return false
  if (typeof value.name !== 'string') return false
  if (typeof value.milestone !== 'string') return false
  if (!['Beta', 'v1', 'Later'].includes(value.milestone)) return false
  if (!['supported', 'not_yet_supported', 'planned'].includes(String(value.status))) return false
  if (value.versions !== undefined) {
    if (!isRecord(value.versions)) return false
    if (!Object.values(value.versions).every(isStringOrNull)) return false
  }
  return true
}

function isLicenceLink(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.licence !== 'string') return false
  if (typeof value.url !== 'string') return false
  return isSafeLicenceUrl(value.url)
}

function isCuratorialHealth(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.state !== 'string') return false
  if (!['complete', 'needs_attention', 'pending'].includes(value.state)) return false
  if (!Array.isArray(value.reasons)) return false
  return value.reasons.every((reason) => typeof reason === 'string')
}

function isCapabilityDelta(value: unknown): boolean {
  if (!isRecord(value)) return false
  const fields = [
    'port',
    'contract_version',
    'adapter_identifier',
    'adapter_version',
    'capability',
    'requirement',
    'reason',
    'effect',
    'reference',
    'source_identity',
  ]
  if (!fields.every((field) => typeof value[field] === 'string')) return false
  return ['required', 'optional'].includes(String(value.requirement))
}

type CompatibilityDeclarationShape = Record<string, unknown> & {
  stack_tuple: string
  stack_status: string
  compatible: boolean
}

function isCompatibilityDeclaration(value: unknown): value is CompatibilityDeclarationShape {
  if (!isRecord(value)) return false
  if (typeof value.stack_tuple !== 'string') return false
  if (typeof value.stack_name !== 'string') return false
  if (typeof value.stack_status !== 'string') return false
  if (!['supported', 'not_yet_supported', 'planned'].includes(value.stack_status)) return false
  if (!['compatible', 'incompatible'].includes(String(value.status))) return false
  if (typeof value.compatible !== 'boolean') return false
  if ((value.status === 'compatible') !== value.compatible) return false
  if (value.compatible && value.stack_status !== 'supported') return false
  if (!Array.isArray(value.versions)) return false
  if (!value.versions.every((version) => typeof version === 'string')) return false
  if (value.compatible) {
    if (value.versions.length === 0) return false
    if (value.reason !== null && value.reason !== undefined) return false
  } else {
    if (value.versions.length !== 0) return false
    if (typeof value.reason !== 'string' || value.reason.trim().length === 0) return false
  }
  if (typeof value.reference !== 'string') return false
  if (value.provenance !== 'declared') return false
  if (!hasFieldProvenance(value.field_provenance, COMPATIBILITY_RECORD_FIELD_PROVENANCE)) return false
  if (value.stack_versions !== undefined) {
    if (!isRecord(value.stack_versions)) return false
    if (!Object.values(value.stack_versions).every(isStringOrNull)) return false
  }
  if (value.reason !== undefined && !isStringOrNull(value.reason)) return false
  return true
}

function isComponentRecord(value: unknown): value is Record<string, unknown> & { id: string; compatibility: CompatibilityDeclarationShape[] } {
  if (!isRecord(value)) return false
  if (typeof value.id !== 'string') return false
  if (typeof value.name !== 'string') return false
  if (!['present', 'pending'].includes(String(value.status))) return false
  if (typeof value.digest_pinned !== 'boolean') return false
  if (typeof value.licence !== 'string') return false
  if (!Array.isArray(value.licence_links)) return false
  if (value.licence_links.length === 0) return false
  if (!value.licence_links.every(isLicenceLink)) return false
  if (!isCuratorialHealth(value.curatorial_health)) return false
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
  const supportedTuples = data.supported_stack_tuples
  if (!Array.isArray(data.declared_stack_tuples)) return false
  const declaredTuples = data.declared_stack_tuples
  const stackStatuses = new Map<string, string>()
  for (const [tuples, expectSupported] of [[supportedTuples, true], [declaredTuples, false]] as const) {
    for (const tuple of tuples) {
      if (!isStackTuple(tuple)) return false
      if ((tuple.status === 'supported') !== expectSupported) return false
      if (stackStatuses.has(tuple.id)) return false
      stackStatuses.set(tuple.id, tuple.status)
    }
  }
  if (!Array.isArray(data.capability_deltas)) return false
  if (!data.capability_deltas.every(isCapabilityDelta)) return false
  if (data.curatorial_health_signal !== 'curation_only') return false
  if (typeof data.curatorial_health_note !== 'string') return false
  if (!Array.isArray(data.components)) return false
  const components = data.components
  if (!components.every(isComponentRecord)) return false
  const componentIds = new Set<string>()
  for (const component of components) {
    if (componentIds.has(component.id)) return false
    componentIds.add(component.id)
    const declaredStacks = new Set<string>()
    for (const declaration of component.compatibility) {
      if (declaredStacks.has(declaration.stack_tuple)) return false
      declaredStacks.add(declaration.stack_tuple)
      if (stackStatuses.get(declaration.stack_tuple) !== declaration.stack_status) return false
    }
    if (declaredStacks.size !== stackStatuses.size) return false
  }
  return true
}

function isCompatibilityDecision(value: unknown): value is Record<string, unknown> & { compatible: boolean } {
  if (!isRecord(value)) return false
  if (typeof value.component_id !== 'string') return false
  if (typeof value.component_name !== 'string') return false
  if (typeof value.compatible !== 'boolean') return false
  if (value.reason !== undefined && !isStringOrNull(value.reason)) return false
  if (value.code !== undefined && !isStringOrNull(value.code)) return false
  if (!Array.isArray(value.declared_versions)) return false
  if (!value.declared_versions.every((version) => typeof version === 'string')) return false
  if (typeof value.reference !== 'string') return false
  if (value.provenance !== 'declared') return false
  return hasFieldProvenance(value.field_provenance, COMPATIBILITY_DECISION_FIELD_PROVENANCE)
}

export function isCompatibilityReport(data: unknown): data is ComponentCompatibilityReport {
  if (!isRecord(data)) return false
  if (typeof data.stack_tuple !== 'string') return false
  if (data.stack_name !== undefined && !isStringOrNull(data.stack_name)) return false
  if (data.stack_status !== undefined && data.stack_status !== null) {
    if (typeof data.stack_status !== 'string') return false
    if (!['supported', 'not_yet_supported', 'planned'].includes(data.stack_status)) return false
  }
  if (typeof data.version !== 'string') return false
  if (typeof data.selection_allowed !== 'boolean') return false
  if (!Array.isArray(data.components)) return false
  if (!data.components.every(isCompatibilityDecision)) return false
  const stackSupported = data.stack_status === 'supported'
  const decisions = data.components
  return !decisions.some((decision) => decision.compatible && !stackSupported)
}

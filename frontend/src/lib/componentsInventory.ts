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
const TUPLE_VERSION_KEYS = ['language', 'toolchain', 'package_manager', 'test', 'lint'] as const
const STACK_TUPLE_OPTIONAL_STRING_FIELDS = ['support_window', 'repository_probe', 'declined_outcome', 'proof_cell', 'pending_reason']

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
  if (/^[/?#]/.test(afterScheme)) return false
  const authority = afterScheme.split(/[/?#]/, 1)[0]
  if (authority.includes('%')) return false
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

function isStackTuple(value: unknown): value is { id: string; name: string; status: string; versions?: Record<string, string | null> } {
  if (!isRecord(value)) return false
  if (typeof value.id !== 'string' || value.id.trim().length === 0) return false
  if (typeof value.name !== 'string' || value.name.trim().length === 0) return false
  if (typeof value.milestone !== 'string') return false
  if (!['Beta', 'v1', 'Later'].includes(value.milestone)) return false
  if (!['supported', 'not_yet_supported', 'planned'].includes(String(value.status))) return false
  for (const field of STACK_TUPLE_OPTIONAL_STRING_FIELDS) {
    if (value[field] !== undefined && !isStringOrNull(value[field])) return false
  }
  if (value.versions !== undefined) {
    if (!isRecord(value.versions)) return false
    if (!Object.values(value.versions).every(isStringOrNull)) return false
  }
  return true
}

function isLicenceLink(value: unknown): boolean {
  if (!isRecord(value)) return false
  if (typeof value.licence !== 'string' || value.licence.trim().length === 0) return false
  if (typeof value.url !== 'string') return false
  return isSafeLicenceUrl(value.url)
}

function isCuratorialHealth(value: unknown): value is { state: string; reasons: string[] } {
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
  stack_name: string
  stack_status: string
  compatible: boolean
  versions: string[]
  stack_versions: Record<string, string | null>
}

function hasValidDeclarationVerdict(value: Record<string, unknown>): boolean {
  if (typeof value.stack_tuple !== 'string' || value.stack_tuple.trim().length === 0) return false
  if (typeof value.stack_name !== 'string' || value.stack_name.trim().length === 0) return false
  if (typeof value.stack_status !== 'string') return false
  if (!['supported', 'not_yet_supported', 'planned'].includes(value.stack_status)) return false
  if (!['compatible', 'incompatible'].includes(String(value.status))) return false
  if (typeof value.compatible !== 'boolean') return false
  if ((value.status === 'compatible') !== value.compatible) return false
  return !value.compatible || value.stack_status === 'supported'
}

function hasValidDeclarationVersions(value: Record<string, unknown>): boolean {
  if (!Array.isArray(value.versions)) return false
  if (!value.versions.every((version) => typeof version === 'string' && version.trim().length > 0)) return false
  if (value.compatible) {
    if (value.versions.length === 0) return false
    if (new Set(value.versions).size !== value.versions.length) return false
    return value.reason === null || value.reason === undefined
  }
  if (value.versions.length !== 0) return false
  return typeof value.reason === 'string' && value.reason.trim().length > 0
}

function isCompatibilityDeclaration(value: unknown): value is CompatibilityDeclarationShape {
  if (!isRecord(value)) return false
  if (!hasValidDeclarationVerdict(value)) return false
  if (!hasValidDeclarationVersions(value)) return false
  if (typeof value.reference !== 'string' || value.reference.trim().length === 0) return false
  if (value.provenance !== 'declared') return false
  if (!hasFieldProvenance(value.field_provenance, COMPATIBILITY_RECORD_FIELD_PROVENANCE)) return false
  if (!isRecord(value.stack_versions)) return false
  return Object.values(value.stack_versions).every(isStringOrNull)
}

const COMPONENT_OPTIONAL_STRING_FIELDS = ['version', 'version_source', 'digest', 'pin_source', 'note', 'pending_reason']

type ComponentRecordShape = Record<string, unknown> & { id: string; compatibility: CompatibilityDeclarationShape[] }

type StackTupleShape = { name: string; status: string; versions: Record<string, string | null> }

function hasValidComponentCore(value: Record<string, unknown>): boolean {
  if (typeof value.id !== 'string' || value.id.trim().length === 0) return false
  if (typeof value.name !== 'string' || value.name.trim().length === 0) return false
  if (!['present', 'pending'].includes(String(value.status))) return false
  if (typeof value.digest_pinned !== 'boolean') return false
  if (typeof value.licence !== 'string' || value.licence.trim().length === 0) return false
  for (const field of COMPONENT_OPTIONAL_STRING_FIELDS) {
    if (value[field] !== undefined && !isStringOrNull(value[field])) return false
  }
  return true
}

function hasValidComponentLinksAndHealth(value: Record<string, unknown>): boolean {
  if (!Array.isArray(value.licence_links)) return false
  if (value.licence_links.length === 0) return false
  if (!value.licence_links.every(isLicenceLink)) return false
  const health = value.curatorial_health
  if (!isCuratorialHealth(health)) return false
  if (health.state === 'pending' && (typeof value.pending_reason !== 'string' || value.pending_reason.trim().length === 0)) return false
  if (value.status === 'pending' && health.state !== 'pending') return false
  return value.status !== 'present' || health.state !== 'pending'
}

function isComponentRecord(value: unknown): value is ComponentRecordShape {
  if (!isRecord(value)) return false
  if (!hasValidComponentCore(value)) return false
  if (!hasValidComponentLinksAndHealth(value)) return false
  if (!Array.isArray(value.compatibility)) return false
  return value.compatibility.every(isCompatibilityDeclaration)
}

function isReferenceStack(value: unknown): boolean {
  if (!isRecord(value)) return false
  return ['id', 'name', 'version', 'stack_tuple'].every((key) => typeof value[key] === 'string')
}

function collectStackTuples(supportedTuples: unknown[], declaredTuples: unknown[]): Map<string, StackTupleShape> | null {
  const stackTuples = new Map<string, StackTupleShape>()
  for (const [tuples, expectSupported] of [[supportedTuples, true], [declaredTuples, false]] as const) {
    for (const tuple of tuples) {
      if (!isStackTuple(tuple)) return null
      if ((tuple.status === 'supported') !== expectSupported) return null
      if (stackTuples.has(tuple.id)) return null
      stackTuples.set(tuple.id, { name: tuple.name, status: tuple.status, versions: tuple.versions ?? {} })
    }
  }
  return stackTuples
}

function declarationMatchesStack(declaration: CompatibilityDeclarationShape, stack: StackTupleShape): boolean {
  if (stack.status !== declaration.stack_status) return false
  if (stack.name !== declaration.stack_name) return false
  for (const key of TUPLE_VERSION_KEYS) {
    if (declaration.stack_versions[key] !== (stack.versions[key] ?? null)) return false
  }
  return Object.keys(declaration.stack_versions).length === TUPLE_VERSION_KEYS.length
}

function areComponentDeclarationsValid(components: ComponentRecordShape[], stackTuples: Map<string, StackTupleShape>): boolean {
  const componentIds = new Set<string>()
  for (const component of components) {
    if (componentIds.has(component.id)) return false
    componentIds.add(component.id)
    const declaredStacks = new Set<string>()
    for (const declaration of component.compatibility) {
      if (declaredStacks.has(declaration.stack_tuple)) return false
      declaredStacks.add(declaration.stack_tuple)
      const stack = stackTuples.get(declaration.stack_tuple)
      if (stack === undefined) return false
      if (!declarationMatchesStack(declaration, stack)) return false
    }
    if (declaredStacks.size !== stackTuples.size) return false
  }
  return true
}

export function isComponentsInventory(data: unknown): data is ComponentsInventory {
  if (!isRecord(data)) return false
  if (data.schema_version !== COMPONENTS_INVENTORY_SCHEMA_VERSION) return false
  if (!isReferenceStack(data.reference_stack)) return false
  if (!Array.isArray(data.supported_stack_tuples)) return false
  if (!Array.isArray(data.declared_stack_tuples)) return false
  const stackTuples = collectStackTuples(data.supported_stack_tuples, data.declared_stack_tuples)
  if (stackTuples === null) return false
  if (!Array.isArray(data.capability_deltas)) return false
  if (!data.capability_deltas.every(isCapabilityDelta)) return false
  if (data.curatorial_health_signal !== 'curation_only') return false
  if (typeof data.curatorial_health_note !== 'string') return false
  if (!Array.isArray(data.components)) return false
  const components = data.components
  if (!components.every(isComponentRecord)) return false
  return areComponentDeclarationsValid(components, stackTuples)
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

export function isCompatibilityReport(
  data: unknown,
  stackStatuses?: ReadonlyMap<string, string>,
  expectedStackTuple?: string,
  expectedVersion?: string,
): data is ComponentCompatibilityReport {
  if (!isRecord(data)) return false
  if (typeof data.stack_tuple !== 'string') return false
  if (expectedStackTuple !== undefined && data.stack_tuple !== expectedStackTuple) return false
  if (data.stack_name !== undefined && !isStringOrNull(data.stack_name)) return false
  if (data.stack_status !== undefined && data.stack_status !== null) {
    if (typeof data.stack_status !== 'string') return false
    if (!['supported', 'not_yet_supported', 'planned'].includes(data.stack_status)) return false
  }
  if (typeof data.version !== 'string') return false
  if (expectedVersion !== undefined && data.version !== expectedVersion) return false
  if (typeof data.selection_allowed !== 'boolean') return false
  if (!Array.isArray(data.components)) return false
  if (!data.components.every(isCompatibilityDecision)) return false
  if (stackStatuses !== undefined) {
    const expected = stackStatuses.get(data.stack_tuple)
    if (expected !== undefined && expected !== data.stack_status) return false
    if (expected === undefined && data.stack_status === 'supported') return false
  }
  const stackSupported = data.stack_status === 'supported'
  const decisions = data.components
  return !decisions.some((decision) => decision.compatible && !stackSupported)
}

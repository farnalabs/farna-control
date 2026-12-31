export interface AgentProvenanceSnippet {
  field?: string
  targetKey?: string
  snippetId?: string
  snippetVersionId?: string
  origin?: string
  versionId?: string
}

export interface AgentProvenanceOverride {
  field?: string
  targetKey?: string
  versionId?: string
  previousVersionId?: string | null
  value?: unknown
  previousValue?: unknown
  snippetKind?: string
  snippetVersionId?: string
}

export interface AgentProvenanceRemoved {
  field?: string
  targetKey?: string
  versionId?: string
  previousVersionId?: string | null
  snippetKind?: string
  snippetVersionId?: string
}

export interface AgentProvenancePermission {
  targetKey?: string
  value?: string
  origin?: string
  versionId?: string
}

export interface AgentProvenanceCapability {
  targetKey?: string
  origin?: string
  versionId?: string
}

export interface AgentProvenance {
  version?: { agentId?: string; versionId?: string; versionNo?: number; status?: string }
  parent?: { versionId?: string | null; chain?: string[]; depth?: number }
  snippet?: AgentProvenanceSnippet[]
  override?: AgentProvenanceOverride[]
  removed?: AgentProvenanceRemoved[]
  permission?: AgentProvenancePermission[]
  capability?: AgentProvenanceCapability[]
}

export interface ResolvedSnippetEntry {
  targetKey?: string
  snippetId?: string
  snippetVersionId?: string
  slug?: string
  kind?: string
  body?: string
  bodySha256?: string
  configJson?: Record<string, unknown>
  name?: string | null
  origin?: string
  versionId?: string
}

export interface ResolvedFileEntry {
  path?: string
  content?: string
  sha256?: string
  origin?: string
  versionId?: string
}

export interface ResolvedMcpServerEntry {
  mcpServerId?: string
  bundleId?: string
  transport?: string
  toolsHash?: string | null
  allowedTools?: string[]
  command?: string | null
  endpoint?: string | null
  args?: string[]
  origin?: string
  versionId?: string
}

export interface ResolvedSecretRefEntry {
  envVar?: string
  vaultKey?: string
  reference?: string
  purpose?: string | null
  origin?: string
  versionId?: string
}

export interface AgentResolvedModel {
  schemaVersion?: number
  kind?: string
  agent?: Record<string, unknown>
  harness?: string
  model?: { modelClass?: string; modelId?: string }
  roleSnippets?: ResolvedSnippetEntry[]
  guidanceSnippets?: ResolvedSnippetEntry[]
  files?: ResolvedFileEntry[]
  mcpServers?: ResolvedMcpServerEntry[]
  secretRefs?: ResolvedSecretRefEntry[]
  permissions?: Record<string, string>
  requiredEnvironmentCapabilities?: string[]
  provenance?: AgentProvenance
  [key: string]: unknown
}

export interface AgentPreviewView {
  resolved_json?: AgentResolvedModel | null
  resolved_digest?: string
  bundle_digest?: string
  provenance?: AgentProvenance
}

export type InheritanceOrigin = 'parent' | 'version' | 'override'

export interface InheritanceItem {
  key: string
  field: string
  targetKey: string
  origin: string
  value?: string
  detail?: string
}

export interface InheritanceSummary {
  inherited: InheritanceItem[]
  changed: InheritanceItem[]
  removed: InheritanceItem[]
}

export function asAgentPreviewView(data: unknown): AgentPreviewView | null {
  if (!data || typeof data !== 'object') return null
  const record = data as Record<string, unknown>
  if (!('resolved_json' in record) && !('provenance' in record)) return null
  return data as AgentPreviewView
}

export function provenanceOf(preview: AgentPreviewView | null | undefined): AgentProvenance {
  if (!preview) return {}
  return preview.provenance ?? preview.resolved_json?.provenance ?? {}
}

export function resolvedModelOf(preview: AgentPreviewView | null | undefined): AgentResolvedModel {
  if (!preview) return {}
  const resolved = preview.resolved_json
  return resolved && typeof resolved === 'object' ? resolved : {}
}

const NORMALISED_INHERITANCE_FIELDS: Record<string, string> = {
  modelClass: 'model_class',
  mcpServer: 'mcp_server',
  mcp_server: 'mcp_server',
  secretRef: 'secret_ref',
  secret_ref: 'secret_ref',
}

export function normaliseInheritanceField(field: string): string {
  return NORMALISED_INHERITANCE_FIELDS[field] ?? field
}

export function isAddedOrChangedOrigin(origin: string | null | undefined): boolean {
  return origin === 'version' || origin === 'override'
}

export function originLabelKey(origin: string | null | undefined): string {
  if (origin === 'parent') return 'origin_inherited'
  if (origin === 'override') return 'origin_changed_here'
  return 'origin_added_here'
}

/**
 * Effective INHERITED permission values (the parent's restriction), never a
 * value the current version itself declared. For an `override` provenance
 * entry the effective resolved value is the child's narrowed value and the
 * parent's value is recorded on the matching `override` entry as
 * `previousValue`; a `version` entry was added by the child and has none.
 */
function stringPermissions(permissions: Record<string, string>): Record<string, string> {
  const result: Record<string, string> = {}
  for (const [category, value] of Object.entries(permissions)) {
    if (typeof value === 'string') result[category] = value
  }
  return result
}

function permissionOverridePreviousValues(provenance: AgentProvenance): Map<string, unknown> {
  const previousByCategory = new Map<string, unknown>()
  for (const entry of provenance.override ?? []) {
    if (entry.field === 'permission' && entry.targetKey) {
      previousByCategory.set(entry.targetKey, entry.previousValue)
    }
  }
  return previousByCategory
}

function applyPermissionProvenanceEntry(
  inherited: Record<string, string>,
  entry: AgentProvenancePermission,
  resolvedPermissions: Record<string, string>,
  previousByCategory: Map<string, unknown>,
): void {
  const category = entry.targetKey
  if (!category) return
  const origin = entry.origin ?? 'parent'
  if (origin === 'parent') {
    const value = typeof entry.value === 'string' ? entry.value : resolvedPermissions[category]
    if (typeof value === 'string') inherited[category] = value
    return
  }
  if (origin !== 'override') return
  const previous = previousByCategory.get(category)
  if (typeof previous === 'string') inherited[category] = previous
}

export function inheritedPermissionValues(
  preview: AgentPreviewView | null | undefined,
): Record<string, string> {
  const provenance = provenanceOf(preview)
  const resolvedPermissions = resolvedModelOf(preview).permissions ?? {}
  const entries = provenance.permission
  if (!entries) {
    const fallback = stringPermissions(resolvedPermissions)
    applyRemovedPermissions(fallback, provenance.removed)
    return fallback
  }
  const previousByCategory = permissionOverridePreviousValues(provenance)
  const inherited: Record<string, string> = {}
  for (const entry of entries) {
    applyPermissionProvenanceEntry(inherited, entry, resolvedPermissions, previousByCategory)
  }
  applyRemovedPermissions(inherited, provenance.removed)
  return inherited
}

function applyRemovedPermissions(
  inherited: Record<string, string>,
  removed: AgentProvenance['removed'],
): void {
  for (const entry of removed ?? []) {
    if (entry.field !== 'permission') continue
    const category = entry.targetKey
    if (!category) continue
    inherited[category] = 'allow'
  }
}

function itemOrigin(origin: string | null | undefined): 'inherited' | 'changed' {
  return isAddedOrChangedOrigin(origin) ? 'changed' : 'inherited'
}

function snippetInheritanceItems(provenance: AgentProvenance): InheritanceItem[] {
  return (provenance.snippet ?? []).map((entry) => {
    const targetKey = String(entry.targetKey ?? '')
    const field = entry.field === 'guidance' ? 'guidance' : 'role'
    return {
      key: `snippet-${field}-${targetKey}`,
      field: `snippet_${field}`,
      targetKey,
      origin: String(entry.origin ?? 'parent'),
      detail: entry.snippetVersionId ? `v ${entry.snippetVersionId}` : '',
    }
  })
}

function fileInheritanceItems(resolved: AgentResolvedModel): InheritanceItem[] {
  return (resolved.files ?? []).map((entry) => ({
    key: `file-${entry.path ?? ''}`,
    field: 'file',
    targetKey: String(entry.path ?? ''),
    origin: String(entry.origin ?? 'parent'),
    detail: entry.sha256 ? String(entry.sha256).slice(0, 12) : '',
  }))
}

function mcpInheritanceItems(resolved: AgentResolvedModel): InheritanceItem[] {
  return (resolved.mcpServers ?? []).map((entry) => ({
    key: `mcp-${entry.mcpServerId ?? ''}`,
    field: 'mcp_server',
    targetKey: String(entry.mcpServerId ?? ''),
    origin: String(entry.origin ?? 'parent'),
    detail: entry.toolsHash ? String(entry.toolsHash).slice(0, 12) : '',
  }))
}

function secretInheritanceItems(resolved: AgentResolvedModel): InheritanceItem[] {
  return (resolved.secretRefs ?? []).map((entry) => ({
    key: `secret-${entry.envVar ?? ''}`,
    field: 'secret_ref',
    targetKey: String(entry.envVar ?? ''),
    origin: String(entry.origin ?? 'parent'),
    detail: entry.purpose ?? '',
  }))
}

function permissionInheritanceItems(provenance: AgentProvenance): InheritanceItem[] {
  return (provenance.permission ?? []).map((entry) => ({
    key: `permission-${String(entry.targetKey ?? '')}`,
    field: 'permission',
    targetKey: String(entry.targetKey ?? ''),
    origin: String(entry.origin ?? 'parent'),
    value: entry.value,
  }))
}

function capabilityInheritanceItems(provenance: AgentProvenance): InheritanceItem[] {
  return (provenance.capability ?? []).map((entry) => ({
    key: `capability-${String(entry.targetKey ?? '')}`,
    field: 'capability',
    targetKey: String(entry.targetKey ?? ''),
    origin: String(entry.origin ?? 'parent'),
  }))
}

const DERIVED_OVERRIDE_FIELDS = new Set([
  'permission',
  'capability',
  'snippet',
  'file',
  'mcpServer',
  'mcp_server',
  'secretRef',
  'secret_ref',
])

function formatProvenanceValue(value: unknown): string {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (value == null) return ''
  return JSON.stringify(value) ?? ''
}

function overrideInheritanceItems(provenance: AgentProvenance): InheritanceItem[] {
  const items: InheritanceItem[] = []
  for (const entry of provenance.override ?? []) {
    const field = String(entry.field ?? '')
    if (DERIVED_OVERRIDE_FIELDS.has(field)) continue
    const targetKey = String(entry.targetKey ?? '')
    const normalisedField = normaliseInheritanceField(field)
    items.push({
      key: `override-${normalisedField}-${targetKey}`,
      field: normalisedField,
      targetKey,
      origin: 'override',
      detail: entry.previousValue != null ? `${formatProvenanceValue(entry.previousValue)} -> ${formatProvenanceValue(entry.value)}` : '',
    })
  }
  return items
}

function removedInheritanceItems(provenance: AgentProvenance): InheritanceItem[] {
  return (provenance.removed ?? []).map((entry) => {
    const field = normaliseInheritanceField(String(entry.field ?? ''))
    const targetKey = String(entry.targetKey ?? '')
    return {
      key: `removed-${field}-${targetKey}`,
      field,
      targetKey,
      origin: 'removed',
    }
  })
}

export function summariseInheritance(preview: AgentPreviewView | null | undefined): InheritanceSummary {
  const provenance = provenanceOf(preview)
  const resolved = resolvedModelOf(preview)
  const sourceItems = [
    ...snippetInheritanceItems(provenance),
    ...fileInheritanceItems(resolved),
    ...mcpInheritanceItems(resolved),
    ...secretInheritanceItems(resolved),
    ...permissionInheritanceItems(provenance),
    ...capabilityInheritanceItems(provenance),
  ]
  const inherited = sourceItems.filter((item) => itemOrigin(item.origin) === 'inherited')
  const changed = [
    ...sourceItems.filter((item) => itemOrigin(item.origin) === 'changed'),
    ...overrideInheritanceItems(provenance),
  ]
  return { inherited, changed, removed: removedInheritanceItems(provenance) }
}

export function findNewerPublishedParent<T extends { version_no?: number; status?: string }>(
  publishedVersions: T[],
  currentParentVersionNo: number | null | undefined,
): T | null {
  if (currentParentVersionNo == null) return null
  const candidates = publishedVersions.filter(
    (version) => version.status === 'published' && (version.version_no ?? 0) > currentParentVersionNo,
  )
  if (candidates.length === 0) return null
  return candidates.reduce(
    (latest, candidate) => ((candidate.version_no ?? 0) > (latest.version_no ?? 0) ? candidate : latest),
    candidates[0],
  )
}

export function resolvedFieldOrigins(preview: AgentPreviewView | null | undefined): Record<string, string> {
  const provenance = provenanceOf(preview)
  const origins: Record<string, string> = {}
  for (const entry of provenance.permission ?? []) {
    if (entry.targetKey) origins[`permission:${entry.targetKey}`] = String(entry.origin ?? 'parent')
  }
  for (const entry of provenance.capability ?? []) {
    if (entry.targetKey) origins[`capability:${entry.targetKey}`] = String(entry.origin ?? 'parent')
  }
  for (const entry of provenance.snippet ?? []) {
    if (entry.targetKey) origins[`snippet:${entry.targetKey}`] = String(entry.origin ?? 'parent')
  }
  return origins
}

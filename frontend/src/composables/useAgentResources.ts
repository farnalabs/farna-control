export const AGENT_PERMISSION_CATEGORIES = ['read', 'write', 'edit', 'shell', 'network', 'mcp', 'task'] as const
export type AgentPermissionCategory = (typeof AGENT_PERMISSION_CATEGORIES)[number]
export type AgentPermissionValue = 'allow' | 'ask' | 'deny'
export const AGENT_PERMISSION_VALUES: AgentPermissionValue[] = ['allow', 'ask', 'deny']
export const AGENT_WILDCARD_PERMISSION_KEY = '*'

export type AgentSnippetMode = 'include' | 'override' | 'append' | 'remove'
export type AgentFileMode = 'include' | 'override' | 'remove'
export type AgentMcpMode = 'include' | 'override' | 'repin' | 'remove'
export type AgentSecretRefMode = 'include' | 'override' | 'remove'

export interface AgentSnippetOperation {
  mode: AgentSnippetMode
  target_key: string
  snippet_version_id: string | null
  ordinal: number
}

export interface AgentFileOperation {
  path: string
  mode: AgentFileMode
  content: string | null
  sha256: string | null
}

export interface AgentMcpOperation {
  mcp_server_id: string
  mode: AgentMcpMode
  tools_hash: string | null
  allowed_tools: string[] | null
}

export interface AgentSecretRefOperation {
  env_var: string
  mode: AgentSecretRefMode
  secret_key: string | null
  purpose: string | null
}

const PERMISSION_RANK: Record<AgentPermissionValue, number> = { allow: 1, ask: 2, deny: 3 }
const ID_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/
const ENV_NAME_RE = /^[A-Za-z_]\w*$/
const CAPABILITY_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/
const SECRET_TEMPLATE_RE = /^\{\{\s*secrets\.([A-Za-z0-9_.:-]+)\s*\}\}$/
const SECRET_REF_RE = /^secretref:\/\/(\S+)$/
const MAX_FILE_PATH_LENGTH = 512
const MAX_TARGET_ENV_VAR_LENGTH = 128

export function isPermissionValue(value: unknown): value is AgentPermissionValue {
  return value === 'allow' || value === 'ask' || value === 'deny'
}

export function permissionRank(value: AgentPermissionValue): number {
  return PERMISSION_RANK[value]
}

export function isPermissionWidening(
  inherited: AgentPermissionValue | null | undefined,
  next: AgentPermissionValue,
): boolean {
  if (!inherited) return false
  return PERMISSION_RANK[next] < PERMISSION_RANK[inherited]
}

export function canRemoveInheritedPermission(inherited: AgentPermissionValue | null | undefined): boolean {
  return inherited === 'allow'
}

export function allowedPermissionValues(
  inherited: AgentPermissionValue | null | undefined,
): AgentPermissionValue[] {
  if (!inherited) return [...AGENT_PERMISSION_VALUES]
  return AGENT_PERMISSION_VALUES.filter((value) => !isPermissionWidening(inherited, value))
}

export function strictestPermissionValue(
  permissions: Record<string, unknown>,
): AgentPermissionValue | undefined {
  let strictest: AgentPermissionValue | undefined
  for (const value of Object.values(permissions)) {
    if (!isPermissionValue(value)) continue
    if (strictest === undefined || permissionRank(value) > permissionRank(strictest)) strictest = value
  }
  return strictest
}

export function allowedWildcardPermissionValues(
  inherited: Record<string, unknown>,
): AgentPermissionValue[] {
  const strictest = strictestPermissionValue(inherited)
  if (!strictest) return [...AGENT_PERMISSION_VALUES]
  return AGENT_PERMISSION_VALUES.filter((value) => !isPermissionWidening(strictest, value))
}

export function isValidCapability(value: string): boolean {
  return CAPABILITY_RE.test(value)
}

function hasUnsafePathCharacters(path: string): boolean {
  if (path.includes('\\') || path.startsWith('/') || /^[A-Za-z]:/.test(path)) return true
  for (const char of path) {
    const code = char.codePointAt(0)!
    if (code < 0x20 || code === 0x7f) return true
  }
  return false
}

function validateScopedPath(
  kind: string,
  segments: string[],
): '' | 'file_path_unsafe' | 'file_path_identifier_invalid' {
  const remainder = segments.slice(1)
  if (kind === 'skill') {
    if (remainder.length < 2) return 'file_path_unsafe'
    return ID_RE.test(remainder[0]) ? '' : 'file_path_identifier_invalid'
  }
  if (kind === 'command' || kind === 'hook') {
    const extension = kind === 'command' ? '.md' : '.jsonc'
    if (remainder.length !== 1 || !remainder[0].endsWith(extension)) return 'file_path_unsafe'
    return ID_RE.test(remainder[0].slice(0, -extension.length)) ? '' : 'file_path_identifier_invalid'
  }
  return 'file_path_unsafe'
}

export function filePathError(path: string): '' | 'file_path_unsafe' | 'file_path_identifier_invalid' {
  if (!path || path.length > MAX_FILE_PATH_LENGTH) return 'file_path_unsafe'
  if (hasUnsafePathCharacters(path)) return 'file_path_unsafe'
  const segments = path.split('/')
  if (segments.some((segment) => segment === '' || segment === '.' || segment === '..' || segment.startsWith('.'))) {
    return 'file_path_unsafe'
  }
  return validateScopedPath(segments[0], segments)
}

export function normalizeAgentSecretReference(raw: string): string | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  const template = SECRET_TEMPLATE_RE.exec(trimmed)
  if (template) return `secretref://${template[1]}`
  const reference = SECRET_REF_RE.exec(trimmed)
  if (reference) return `secretref://${reference[1]}`
  return null
}

export function targetEnvVarError(raw: string): '' | 'env_var_invalid' | 'env_var_reserved' {
  const value = raw.trim()
  if (!value || value.length > MAX_TARGET_ENV_VAR_LENGTH) return 'env_var_invalid'
  if (!ENV_NAME_RE.test(value)) return 'env_var_invalid'
  if (value.toUpperCase().startsWith('FARNA_CONTROL_')) return 'env_var_reserved'
  return ''
}

export function uniqueTargetKey(base: string, taken: Set<string>): string {
  const normalised = base
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-/, '')
    .replace(/-$/, '') || 'snippet'
  if (!taken.has(normalised)) return normalised
  let index = 2
  while (taken.has(`${normalised}-${index}`)) index += 1
  return `${normalised}-${index}`
}

export function isMaskedSecretValue(value: string | null | undefined): boolean {
  return typeof value === 'string' && /^\u2022+$/.test(value)
}

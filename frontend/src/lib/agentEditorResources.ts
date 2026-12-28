import type { components } from './api/client'
import {
  AGENT_PERMISSION_CATEGORIES,
  AGENT_WILDCARD_PERMISSION_KEY,
  filePathError,
  isPermissionValue,
  isPermissionWidening,
  isValidCapability,
  normalizeAgentSecretReference,
  strictestPermissionValue,
  targetEnvVarError,
  type AgentFileOperation,
  type AgentMcpOperation,
  type AgentPermissionValue,
  type AgentSecretRefOperation,
  type AgentSnippetOperation,
} from '../composables/useAgentResources'

type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type Translate = (key: string, params?: Record<string, unknown>) => string

export interface AgentEditorResourceOps {
  snippetOps: AgentSnippetOperation[]
  fileOps: AgentFileOperation[]
  mcpOps: AgentMcpOperation[]
  secretOps: AgentSecretRefOperation[]
  localPermissions: Record<string, AgentPermissionValue | null>
}

export interface AgentEditorResourceValidationInput extends AgentEditorResourceOps {
  kind: string
  requiredEnvironmentCapabilities: string
  canUseSecrets: boolean
  inheritedPermission: (category: string) => AgentPermissionValue | undefined
  translate: Translate
}

export function emptyResourceOps(): AgentEditorResourceOps {
  return {
    snippetOps: [],
    fileOps: [],
    mcpOps: [],
    secretOps: [],
    localPermissions: {},
  }
}

export function resourceOpsFromVersion(version: AgentVersionResponse): AgentEditorResourceOps {
  const snippetOps = (version.snippets ?? []).map((row) => ({
    mode: (row.mode as AgentSnippetOperation['mode']) || 'include',
    target_key: row.target_key,
    snippet_version_id: row.snippet_version_id ?? null,
    ordinal: row.ordinal ?? 0,
  }))
  const fileOps = (version.files ?? []).map((row) => ({
    path: row.path,
    mode: (row.mode as AgentFileOperation['mode']) || 'include',
    content: row.content ?? null,
    sha256: row.sha256 ?? null,
  }))
  const mcpOps = (version.mcp_servers ?? []).map((row) => ({
    mcp_server_id: row.mcp_server_id,
    mode: (row.mode as AgentMcpOperation['mode']) || 'include',
    tools_hash: row.tools_hash ?? null,
    allowed_tools: row.allowed_tools ?? null,
  }))
  const secretOps = (version.secret_refs ?? []).map((row) => ({
    env_var: row.env_var,
    mode: (row.mode as AgentSecretRefOperation['mode']) || 'include',
    secret_key: row.secret_key ?? null,
    purpose: row.purpose ?? null,
  }))
  const localPermissions: Record<string, AgentPermissionValue | null> = {}
  for (const [key, value] of Object.entries(version.permissions_json ?? {})) {
    if (value === null) localPermissions[key] = null
    else if (isPermissionValue(value)) localPermissions[key] = value
  }
  return { snippetOps, fileOps, mcpOps, secretOps, localPermissions }
}

export function cleanPermissions(
  permissions: Record<string, AgentPermissionValue | null>,
): Record<string, AgentPermissionValue | null> {
  const result: Record<string, AgentPermissionValue | null> = {}
  for (const [key, value] of Object.entries(permissions)) {
    result[key] = value ?? null
  }
  return result
}

export function cleanSnippetOps(ops: AgentSnippetOperation[]): AgentSnippetOperation[] {
  return ops.map((op, index) => ({
    mode: op.mode,
    target_key: op.target_key.trim(),
    snippet_version_id: op.mode === 'remove' ? null : op.snippet_version_id,
    ordinal: index,
  }))
}

export function cleanFileOps(ops: AgentFileOperation[]): AgentFileOperation[] {
  return ops.map((op) => ({
    path: op.path.trim(),
    mode: op.mode,
    content: op.mode === 'remove' ? null : op.content,
    sha256: null,
  }))
}

export function cleanMcpOps(ops: AgentMcpOperation[]): AgentMcpOperation[] {
  return ops.map((op) => ({
    mcp_server_id: op.mcp_server_id,
    mode: op.mode,
    tools_hash: op.mode === 'remove' ? null : op.tools_hash,
    allowed_tools: op.mode === 'remove' ? null : op.allowed_tools,
  }))
}

export function cleanSecretOps(ops: AgentSecretRefOperation[]): AgentSecretRefOperation[] {
  return ops.map((op) => ({
    env_var: op.env_var.trim().toUpperCase(),
    mode: op.mode,
    secret_key: op.mode === 'remove' ? null : op.secret_key,
    purpose: op.purpose ?? null,
  }))
}

function capabilityValidationError(input: AgentEditorResourceValidationInput): string {
  const invalid = input.requiredEnvironmentCapabilities
    .split(/[\s,]+/)
    .map((part) => part.trim())
    .find((capability) => capability.length > 0 && !isValidCapability(capability))
  return invalid ? input.translate('views.AgentEditorView.capability_invalid', { capability: invalid }) : ''
}

function fileOpsValidationError(ops: AgentFileOperation[], translate: Translate): string {
  const seenFiles = new Set<string>()
  for (const op of ops) {
    const path = op.path.trim()
    const code = filePathError(path)
    if (code) return translate(`components.agents.AgentFileEditor.${code}`)
    const key = path.toLowerCase()
    if (seenFiles.has(key)) return translate('components.agents.AgentFileEditor.path_duplicate')
    seenFiles.add(key)
    if (op.mode !== 'remove' && !(op.content ?? '').trim()) {
      return translate('components.agents.AgentFileEditor.content_required')
    }
  }
  return ''
}

function snippetOpsValidationError(ops: AgentSnippetOperation[], translate: Translate): string {
  const seenTargets = new Set<string>()
  for (const op of ops) {
    const target = op.target_key.trim()
    if (!target) return translate('components.agents.AgentSnippetEditor.error_select_snippet')
    if (seenTargets.has(target)) return translate('components.agents.AgentSnippetEditor.error_duplicate_target')
    seenTargets.add(target)
    if (op.mode !== 'remove' && !op.snippet_version_id) {
      return translate('components.agents.AgentSnippetEditor.error_select_snippet')
    }
  }
  return ''
}

function mcpOpsValidationError(ops: AgentMcpOperation[], translate: Translate): string {
  const seenServers = new Set<string>()
  for (const op of ops) {
    if (seenServers.has(op.mcp_server_id)) return translate('components.agents.AgentMcpEditor.error_duplicate')
    seenServers.add(op.mcp_server_id)
  }
  return ''
}

function secretOpsValidationError(ops: AgentSecretRefOperation[], translate: Translate): string {
  const seenEnv = new Set<string>()
  for (const op of ops) {
    const envName = op.env_var.trim().toUpperCase()
    const envError = targetEnvVarError(envName)
    if (envError) return translate(`components.agents.AgentSecretEditor.${envError}`)
    if (seenEnv.has(envName)) return translate('components.agents.AgentSecretEditor.error_duplicate')
    seenEnv.add(envName)
    if (op.mode === 'remove') continue
    const key = op.secret_key ?? ''
    if (!/^\u2022+$/.test(key) && normalizeAgentSecretReference(key) === null) {
      return translate('components.agents.AgentSecretEditor.reference_invalid')
    }
  }
  return ''
}

function inheritedWildcardCeiling(
  inheritedPermission: (category: string) => AgentPermissionValue | undefined,
): AgentPermissionValue | undefined {
  const inherited: Record<string, AgentPermissionValue | undefined> = {}
  for (const category of AGENT_PERMISSION_CATEGORIES) {
    inherited[category] = inheritedPermission(category)
  }
  return strictestPermissionValue(inherited)
}

function wildcardPermissionValidationError(
  permissions: Record<string, AgentPermissionValue | null>,
  inheritedPermission: (category: string) => AgentPermissionValue | undefined,
  translate: Translate,
): string {
  if (!(AGENT_WILDCARD_PERMISSION_KEY in permissions)) return ''
  if (Object.keys(permissions).length > 1) {
    return translate('components.agents.AgentPermissionsEditor.wildcard_combined_error')
  }
  const value = permissions[AGENT_WILDCARD_PERMISSION_KEY]
  if (value === null) {
    return translate('components.agents.AgentPermissionsEditor.wildcard_remove_error')
  }
  const ceiling = inheritedWildcardCeiling(inheritedPermission)
  if (!ceiling || !isPermissionWidening(ceiling, value)) return ''
  return translate('components.agents.AgentPermissionsEditor.wildcard_widening_error', {
    inherited: ceiling,
    value,
  })
}

function permissionsValidationError(
  permissions: Record<string, AgentPermissionValue | null>,
  inheritedPermission: (category: string) => AgentPermissionValue | undefined,
  translate: Translate,
): string {
  const wildcardError = wildcardPermissionValidationError(permissions, inheritedPermission, translate)
  if (wildcardError) return wildcardError
  for (const [category, value] of Object.entries(permissions)) {
    const inherited = inheritedPermission(category)
    if (value === null) {
      if (inherited === 'ask' || inherited === 'deny') {
        return translate('components.agents.AgentPermissionsEditor.widening_error', {
          category,
          inherited,
          value: 'remove',
        })
      }
      continue
    }
    if (isPermissionWidening(inherited, value)) {
      return translate('components.agents.AgentPermissionsEditor.widening_error', {
        category,
        inherited,
        value,
      })
    }
  }
  return ''
}

export function resourceValidationError(input: AgentEditorResourceValidationInput): string {
  if (input.kind !== 'harness') return ''
  const checks = [
    () => capabilityValidationError(input),
    () => fileOpsValidationError(input.fileOps, input.translate),
    () => snippetOpsValidationError(input.snippetOps, input.translate),
    () => mcpOpsValidationError(input.mcpOps, input.translate),
    () => (input.canUseSecrets ? secretOpsValidationError(input.secretOps, input.translate) : ''),
    () =>
      permissionsValidationError(
        input.localPermissions,
        input.inheritedPermission,
        input.translate,
      ),
  ]
  for (const check of checks) {
    const message = check()
    if (message) return message
  }
  return ''
}

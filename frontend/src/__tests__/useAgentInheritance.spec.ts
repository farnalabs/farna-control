import { describe, expect, it } from 'vitest'
import {
  asAgentPreviewView,
  findNewerPublishedParent,
  summariseInheritance,
} from '../composables/useAgentInheritance'
import {
  allowedPermissionValues,
  canRemoveInheritedPermission,
  filePathError,
  isPermissionWidening,
  isValidCapability,
  normalizeAgentSecretReference,
  targetEnvVarError,
  uniqueTargetKey,
} from '../composables/useAgentResources'

describe('agent resource validation helpers', () => {
  it('accepts valid skill command and hook paths and rejects unsafe paths', () => {
    expect(filePathError('skill/review/SKILL.md')).toBe('')
    expect(filePathError('skill/review/references/checklist.md')).toBe('')
    expect(filePathError('command/check.md')).toBe('')
    expect(filePathError('hook/audit.jsonc')).toBe('')
    expect(filePathError('../secret.md')).toBe('file_path_unsafe')
    expect(filePathError('/etc/passwd')).toBe('file_path_unsafe')
    expect(filePathError('C:/x.md')).toBe('file_path_unsafe')
    expect(filePathError('skill\\review\\SKILL.md')).toBe('file_path_unsafe')
    expect(filePathError('skill/review/../SKILL.md')).toBe('file_path_unsafe')
    expect(filePathError('skill/.hidden/SKILL.md')).toBe('file_path_unsafe')
    expect(filePathError('rules/check.md')).toBe('file_path_unsafe')
    expect(filePathError('command/check.txt')).toBe('file_path_unsafe')
    expect(filePathError('hook/audit.md')).toBe('file_path_unsafe')
    expect(filePathError('skill/Bad/SKILL.md')).toBe('file_path_identifier_invalid')
  })

  it('normalises secret references and rejects literal values', () => {
    expect(normalizeAgentSecretReference('secretref://API_KEY')).toBe('secretref://API_KEY')
    expect(normalizeAgentSecretReference('{{ secrets.API_KEY }}')).toBe('secretref://API_KEY')
    expect(normalizeAgentSecretReference('sk-live-123')).toBeNull()
    expect(normalizeAgentSecretReference('secretref://')).toBeNull()
    expect(normalizeAgentSecretReference('secretref://KEY WITH SPACE')).toBeNull()
  })

  it('validates target environment variable names and reserves FARNA_CONTROL names', () => {
    expect(targetEnvVarError('API_KEY')).toBe('')
    expect(targetEnvVarError('api_key')).toBe('')
    expect(targetEnvVarError('bad-name')).toBe('env_var_invalid')
    expect(targetEnvVarError('9KEY')).toBe('env_var_invalid')
    expect(targetEnvVarError('FARNA_CONTROL_URL')).toBe('env_var_reserved')
  })

  it('applies narrow-only permission rules and removable inherited allows only', () => {
    expect(allowedPermissionValues('allow')).toEqual(['allow', 'ask', 'deny'])
    expect(allowedPermissionValues('ask')).toEqual(['ask', 'deny'])
    expect(allowedPermissionValues('deny')).toEqual(['deny'])
    expect(isPermissionWidening('deny', 'allow')).toBe(true)
    expect(isPermissionWidening('ask', 'allow')).toBe(true)
    expect(isPermissionWidening('allow', 'deny')).toBe(false)
    expect(canRemoveInheritedPermission('allow')).toBe(true)
    expect(canRemoveInheritedPermission('ask')).toBe(false)
    expect(canRemoveInheritedPermission('deny')).toBe(false)
  })

  it('validates capability tokens and uniquifies target keys', () => {
    expect(isValidCapability('harness:opencodev1')).toBe(true)
    expect(isValidCapability('bad capability')).toBe(false)
    expect(uniqueTargetKey('Review Role', new Set())).toBe('review-role')
    expect(uniqueTargetKey('review-role', new Set(['review-role']))).toBe('review-role-2')
    expect(uniqueTargetKey('review-role', new Set(['review-role', 'review-role-2']))).toBe('review-role-3')
  })
})

describe('agent inheritance helpers', () => {
  it('rejects non-preview payloads and accepts preview responses', () => {
    expect(asAgentPreviewView(null)).toBeNull()
    expect(asAgentPreviewView({ id: 'agent-1' })).toBeNull()
    expect(asAgentPreviewView({ resolved_json: {}, provenance: {}, resolved_digest: 'a', bundle_digest: 'b' })).not.toBeNull()
  })

  it('picks the newest published parent version above the pinned parent', () => {
    const versions = [
      { id: 'v1', version_no: 1, status: 'published' },
      { id: 'v2', version_no: 2, status: 'draft' },
      { id: 'v3', version_no: 3, status: 'published' },
    ]
    expect(findNewerPublishedParent(versions, 0)?.id).toBe('v3')
    expect(findNewerPublishedParent(versions, 2)?.id).toBe('v3')
    expect(findNewerPublishedParent(versions, 3)).toBeNull()
    expect(findNewerPublishedParent(versions, null)).toBeNull()
  })

  it('splits resolved entries into inherited changed and removed lists', () => {
    const summary = summariseInheritance({
      resolved_json: {
        roleSnippets: [{ targetKey: 'role-base', origin: 'parent' }],
        guidanceSnippets: [{ targetKey: 'guide-new', origin: 'version' }],
        files: [{ path: 'skill/review/SKILL.md', origin: 'parent' }],
        mcpServers: [{ mcpServerId: 'mcp-1', origin: 'override' }],
        secretRefs: [{ envVar: 'API_KEY', origin: 'parent' }],
        permissions: { read: 'ask' },
      },
      provenance: {
        snippet: [
          { field: 'role', targetKey: 'role-base', origin: 'parent' },
          { field: 'guidance', targetKey: 'guide-new', origin: 'version' },
        ],
        permission: [{ targetKey: 'read', value: 'ask', origin: 'override' }],
        capability: [{ targetKey: 'docker', origin: 'version' }],
        override: [
          { field: 'modelClass', targetKey: 'modelClass', value: 'reviewer', previousValue: 'builder' },
          { field: 'file', targetKey: 'skill/review/SKILL.md', previousVersionId: 'p1' },
          { field: 'mcpServer', targetKey: 'mcp-1', previousVersionId: 'p1' },
          { field: 'secretRef', targetKey: 'API_KEY', previousVersionId: 'p1' },
        ],
        removed: [
          { field: 'file', targetKey: 'command/old.md' },
          { field: 'mcpServer', targetKey: 'mcp-2' },
          { field: 'secretRef', targetKey: 'OLD_KEY' },
        ],
      },
    })
    expect(summary.inherited.map((item) => item.key)).toContain('snippet-role-role-base')
    expect(summary.inherited.map((item) => item.key)).toContain('file-skill/review/SKILL.md')
    expect(summary.inherited.map((item) => item.key)).toContain('secret-API_KEY')
    expect(summary.changed.map((item) => item.key)).toContain('snippet-guidance-guide-new')
    expect(summary.changed.map((item) => item.key)).toContain('mcp-mcp-1')
    expect(summary.changed.map((item) => item.key)).toContain('permission-read')
    expect(summary.changed.map((item) => item.key)).toContain('capability-docker')
    expect(summary.changed.map((item) => item.key)).toContain('override-model_class-modelClass')
    expect(summary.changed.filter((item) => item.key === 'mcp-mcp-1')).toHaveLength(1)
    expect(summary.changed.find((item) => item.key === 'mcp-mcp-1')?.field).toBe('mcp_server')
    expect(summary.changed.some((item) => item.key === 'secret-API_KEY')).toBe(false)
    expect(summary.inherited.filter((item) => item.key === 'file-skill/review/SKILL.md')).toHaveLength(1)
    expect(summary.inherited.filter((item) => item.key === 'secret-API_KEY')).toHaveLength(1)
    expect(summary.removed.map((item) => item.key)).toContain('removed-file-command/old.md')
    expect(summary.removed.find((item) => item.key === 'removed-mcp_server-mcp-2')?.field).toBe('mcp_server')
    expect(summary.removed.find((item) => item.key === 'removed-secret_ref-OLD_KEY')?.field).toBe('secret_ref')
  })
})

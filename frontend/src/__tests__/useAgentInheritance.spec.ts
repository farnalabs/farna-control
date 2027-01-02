import { describe, expect, it } from 'vitest'
import {
  asAgentPreviewView,
  findNewerPublishedParent,
  inheritedPermissionValues,
  originLabelKey,
  provenanceOf,
  resolvedFieldOrigins,
  resolvedModelOf,
  summariseInheritance,
  type AgentPreviewView,
} from '../composables/useAgentInheritance'
import {
  allowedPermissionValues,
  canRemoveInheritedPermission,
  filePathError,
  isPermissionWidening,
  isValidCapability,
  normalizeAgentSecretReference,
  normalizeVaultKeyNameReference,
  permissionRank,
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
    expect(filePathError('skill/only')).toBe('file_path_unsafe')
    expect(filePathError('command/Bad.md')).toBe('file_path_identifier_invalid')
    expect(filePathError('hook/Bad.jsonc')).toBe('file_path_identifier_invalid')
    expect(filePathError('skill/review/\u0001x')).toBe('file_path_unsafe')
    expect(filePathError('a'.repeat(513))).toBe('file_path_unsafe')
    expect(filePathError('')).toBe('file_path_unsafe')
  })

  it('normalises secret references and rejects literal values', () => {
    expect(normalizeAgentSecretReference('secretref://API_KEY')).toBe('secretref://API_KEY')
    expect(normalizeAgentSecretReference('{{ secrets.API_KEY }}')).toBe('secretref://API_KEY')
    expect(normalizeAgentSecretReference('sk-live-123')).toBeNull()
    expect(normalizeAgentSecretReference('secretref://')).toBeNull()
    expect(normalizeAgentSecretReference('secretref://KEY WITH SPACE')).toBeNull()
    expect(normalizeAgentSecretReference('   ')).toBeNull()
  })

  it('normalises vault key names and rejects raw secrets and malformed references', () => {
    expect(normalizeVaultKeyNameReference('LANGFUSE_PUBLIC')).toBe('secretref://LANGFUSE_PUBLIC')
    expect(normalizeVaultKeyNameReference('langfuse.secret-key')).toBe('secretref://langfuse.secret-key')
    expect(normalizeVaultKeyNameReference('secretref://LANGFUSE_PUBLIC')).toBe('secretref://LANGFUSE_PUBLIC')
    expect(normalizeVaultKeyNameReference('{{ secrets.LANGFUSE_SECRET }}')).toBe('secretref://LANGFUSE_SECRET')
    expect(normalizeVaultKeyNameReference('sk-live-123')).toBeNull()
    expect(normalizeVaultKeyNameReference('pk-lf-abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('sk-lf-abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('xoxb-123')).toBeNull()
    expect(normalizeVaultKeyNameReference('xoxp-123')).toBeNull()
    expect(normalizeVaultKeyNameReference('ghp_abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('gho_abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('ghu_abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('ghs_abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('ghr_abc')).toBeNull()
    expect(normalizeVaultKeyNameReference('AIzaSySecret')).toBeNull()
    expect(normalizeVaultKeyNameReference('eyJhbGciOiJIUzI1NiJ9')).toBeNull()
    expect(normalizeVaultKeyNameReference('secretref://')).toBeNull()
    expect(normalizeVaultKeyNameReference('KEY WITH SPACE')).toBeNull()
    expect(normalizeVaultKeyNameReference('secretref://KEY WITH SPACE')).toBeNull()
    expect(normalizeVaultKeyNameReference('   ')).toBeNull()
  })

  it('validates target environment variable names and reserves FARNA_CONTROL names', () => {
    expect(targetEnvVarError('API_KEY')).toBe('')
    expect(targetEnvVarError('api_key')).toBe('')
    expect(targetEnvVarError('bad-name')).toBe('env_var_invalid')
    expect(targetEnvVarError('9KEY')).toBe('env_var_invalid')
    expect(targetEnvVarError('FARNA_CONTROL_URL')).toBe('env_var_reserved')
    expect(targetEnvVarError('')).toBe('env_var_invalid')
    expect(targetEnvVarError('A'.repeat(129))).toBe('env_var_invalid')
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
    expect(permissionRank('allow')).toBe(1)
    expect(permissionRank('ask')).toBe(2)
    expect(permissionRank('deny')).toBe(3)
    expect(allowedPermissionValues(null)).toEqual(['allow', 'ask', 'deny'])
  })

  it('validates capability tokens and uniquifies target keys', () => {
    expect(isValidCapability('harness:opencodev1')).toBe(true)
    expect(isValidCapability('bad capability')).toBe(false)
    expect(uniqueTargetKey('Review Role', new Set())).toBe('review-role')
    expect(uniqueTargetKey('review-role', new Set(['review-role']))).toBe('review-role-2')
    expect(uniqueTargetKey('review-role', new Set(['review-role', 'review-role-2']))).toBe('review-role-3')
    expect(uniqueTargetKey('', new Set())).toBe('snippet')
    expect(uniqueTargetKey('Review Role', new Set())).toBe('review-role')
  })

  it('collapses leading and trailing punctuation in unique target keys', () => {
    expect(uniqueTargetKey('---Review Role---', new Set())).toBe('review-role')
    expect(uniqueTargetKey('Review -- Role', new Set())).toBe('review-role')
    expect(uniqueTargetKey('---', new Set())).toBe('snippet')
    expect(uniqueTargetKey('!!!', new Set())).toBe('snippet')
    expect(uniqueTargetKey('  -  ', new Set())).toBe('snippet')
    expect(uniqueTargetKey('review-role-', new Set(['review-role']))).toBe('review-role-2')
    expect(uniqueTargetKey('-review-role-', new Set(['review-role', 'review-role-2']))).toBe('review-role-3')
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
    const unordered = [
      { id: 'v3', version_no: 3, status: 'published' },
      { id: 'v2', version_no: 2, status: 'published' },
      { id: 'v4', status: 'published' },
    ]
    expect(findNewerPublishedParent(unordered, 1)?.id).toBe('v3')
    const missingNumbers = [
      { id: 'missing-first', status: 'published' },
      { id: 'one', version_no: 1, status: 'published' },
      { id: 'missing-last', status: 'published' },
    ]
    expect(findNewerPublishedParent(missingNumbers, -1)?.id).toBe('one')
    expect(originLabelKey('parent')).toBe('origin_inherited')
    expect(originLabelKey('override')).toBe('origin_changed_here')
    expect(originLabelKey('version')).toBe('origin_added_here')
  })

  it('handles sparse previews and resolves field origins', () => {
    expect(provenanceOf(null)).toEqual({})
    expect(provenanceOf({ resolved_json: { provenance: { parent: { depth: 1 } } } })).toEqual({
      parent: { depth: 1 },
    })
    expect(resolvedModelOf(null)).toEqual({})
    expect(resolvedModelOf({ resolved_json: null })).toEqual({})
    expect(
      resolvedModelOf({ resolved_json: 'not-an-object' } as unknown as AgentPreviewView),
    ).toEqual({})

    const sparse = summariseInheritance({
      resolved_json: {
        roleSnippets: [{}],
        guidanceSnippets: [{}],
        files: [{}],
        mcpServers: [{}],
        secretRefs: [{}],
      },
      provenance: {
        snippet: [{ field: 'guidance' }, { field: 'role', targetKey: 'role-a', snippetVersionId: 'sv-1' }],
        permission: [{}],
        capability: [{}],
        override: [
          { field: 'modelClass', targetKey: 'modelClass' },
          { field: 'harness', targetKey: 'harness', previousValue: 'old' },
          {},
        ],
        removed: [{}],
      },
    })
    expect(sparse.inherited.map((item) => item.key)).toContain('snippet-guidance-')
    expect(sparse.inherited.map((item) => item.key)).toContain('file-')
    expect(sparse.inherited.map((item) => item.key)).toContain('mcp-')
    expect(sparse.inherited.map((item) => item.key)).toContain('secret-')
    expect(sparse.inherited.map((item) => item.key)).toContain('permission-')
    expect(sparse.inherited.map((item) => item.key)).toContain('capability-')
    expect(sparse.changed.find((item) => item.key === 'override-model_class-modelClass')?.detail).toBe('')
    expect(sparse.removed.map((item) => item.key)).toContain('removed--')

    const direct: AgentPreviewView = {
      resolved_json: {
        provenance: {
          permission: [{ targetKey: 'read', origin: 'override' }, {}],
          capability: [{ targetKey: 'docker', origin: 'version' }, {}],
          snippet: [{ targetKey: 'role-a', origin: 'parent' }, {}],
        },
      },
    }
    expect(provenanceOf(direct)).toEqual(direct.resolved_json?.provenance)
    expect(resolvedFieldOrigins(direct)).toEqual({
      'permission:read': 'override',
      'capability:docker': 'version',
      'snippet:role-a': 'parent',
    })
    expect(resolvedFieldOrigins({ resolved_json: { provenance: { permission: [{}], capability: [{}], snippet: [{}] } } })).toEqual({})
    expect(
      resolvedFieldOrigins({
        resolved_json: {
          provenance: {
            permission: [{ targetKey: 'read' }],
            capability: [{ targetKey: 'docker' }],
            snippet: [{ targetKey: 'role-a' }],
          },
        },
      }),
    ).toEqual({
      'permission:read': 'parent',
      'capability:docker': 'parent',
      'snippet:role-a': 'parent',
    })
    expect(resolvedFieldOrigins(null)).toEqual({})
  })

  it('derives inherited permission values from parent provenance and override previous values', () => {
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: { read: 'allow', shell: 'deny', edit: 'ask' } },
        provenance: {
          permission: [
            { targetKey: 'read', value: 'allow', origin: 'parent' },
            { targetKey: 'shell', value: 'deny', origin: 'override' },
            { targetKey: 'write', value: 'deny', origin: 'override' },
            { targetKey: 'edit', value: 'ask', origin: 'version' },
            { value: 'allow', origin: 'parent' },
          ],
          override: [
            { field: 'permission', targetKey: 'shell', value: 'deny', previousValue: 'allow' },
            { field: 'permission', targetKey: 'write', value: 'deny', previousValue: null },
            { field: 'capability', targetKey: 'docker', value: 'x' },
            { field: 'permission' },
          ],
        },
      }),
    ).toEqual({ read: 'allow', shell: 'allow' })
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: { read: 'ask', shell: 'deny' } },
      }),
    ).toEqual({ read: 'ask', shell: 'deny' })
    expect(inheritedPermissionValues({ resolved_json: { permissions: { read: 'ask' } }, provenance: {} })).toEqual({ read: 'ask' })
    expect(inheritedPermissionValues(null)).toEqual({})
  })

  it('ignores malformed permission provenance values and sparse overrides', () => {
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: { read: 'ask', bad: 42 as unknown as string } },
      }),
    ).toEqual({ read: 'ask' })
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: {} },
        provenance: {
          permission: [{ targetKey: 'ghost', value: 7 as unknown as string, origin: 'parent' }],
        },
      }),
    ).toEqual({})
  })

  it('derives an inherited allow for a removed inherited permission', () => {
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: {} },
        provenance: {
          permission: [],
          removed: [
            { field: 'permission', targetKey: 'read' },
            { field: 'file', targetKey: 'skill/review/SKILL.md' },
            { field: 'permission' },
            {},
          ],
        },
      }),
    ).toEqual({ read: 'allow' })
    expect(
      inheritedPermissionValues({
        resolved_json: { permissions: { edit: 'ask' } },
        provenance: {
          removed: [{ field: 'permission', targetKey: 'read' }],
        },
      }),
    ).toEqual({ edit: 'ask', read: 'allow' })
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

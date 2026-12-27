import { computed, ref, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import type { AgentEditorFormState } from '../lib/agentEditorForm'
import {
  findNewerPublishedParent,
  provenanceOf,
  resolvedModelOf,
  type AgentPreviewView,
  type ResolvedFileEntry,
  type ResolvedMcpServerEntry,
  type ResolvedSecretRefEntry,
  type ResolvedSnippetEntry,
} from './useAgentInheritance'

type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type AgentVersionCreate = components['schemas']['AgentVersionCreate']
type AgentVersionUpdate = components['schemas']['AgentVersionUpdate']
type McpServerResponse = components['schemas']['McpServerResponse']
type SnippetResponse = components['schemas']['SnippetResponse']

interface ParentNewerVersion {
  id: string
  version_no: number
  agentName?: string
}

interface ParentContext {
  agentId: string
  agentName: string
  versionId: string
  versions: AgentVersionResponse[]
}

interface ParentCandidate {
  id: string
  name: string
}

export interface AgentEditorPreviewContext {
  isEdit: ComputedRef<boolean>
  agentId: ComputedRef<string>
  form: AgentEditorFormState
  agentVersions: Ref<AgentVersionResponse[]>
  draftVersionId: Ref<string | null>
  parentVersionId: Ref<string>
  basedOnParentNo: Ref<number | null>
  parentAgentId: Ref<string | null>
  parentAgentName: Ref<string>
  selectedAgentId: Ref<string>
  selectedAgentVersionId: Ref<string>
  sourceVersions: Ref<AgentVersionResponse[]>
  canEditAgent: ComputedRef<boolean>
  submitError: Ref<string | null>
  versionCreateBody: () => AgentVersionCreate
  versionUpdateBody: (options?: { omitSecretRefs?: boolean }) => AgentVersionUpdate
}

function markOriginParent<T extends { origin?: string }>(entries: T[] | undefined): T[] | undefined {
  if (!entries) return entries
  return entries.map((entry) => ({ ...entry, origin: 'parent' }))
}

function baseSnippetProvenance(
  resolved: ReturnType<typeof resolvedModelOf>,
  existing: Map<string | undefined, string | undefined>,
) {
  return [
    ...(resolved.roleSnippets ?? []).map((entry) => ({
      field: 'role',
      targetKey: entry.targetKey,
      snippetId: entry.snippetId,
      snippetVersionId: entry.snippetVersionId,
      origin: 'parent',
      versionId: existing.get(entry.targetKey),
    })),
    ...(resolved.guidanceSnippets ?? []).map((entry) => ({
      field: 'guidance',
      targetKey: entry.targetKey,
      snippetId: entry.snippetId,
      snippetVersionId: entry.snippetVersionId,
      origin: 'parent',
      versionId: existing.get(entry.targetKey),
    })),
  ]
}

function normaliseBasePreview(preview: AgentPreviewView): AgentPreviewView {
  const resolved = resolvedModelOf(preview)
  const provenance = provenanceOf(preview)
  const permissionExisting = new Map((provenance.permission ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const capabilityExisting = new Map((provenance.capability ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const snippetExisting = new Map((provenance.snippet ?? []).map((entry) => [entry.targetKey, entry.versionId]))
  const permission = Object.entries(resolved.permissions ?? {}).map(([targetKey, value]) => ({
    targetKey,
    value: String(value),
    origin: 'parent',
    versionId: permissionExisting.get(targetKey),
  }))
  const capability = (resolved.requiredEnvironmentCapabilities ?? []).map((targetKey) => ({
    targetKey: String(targetKey),
    origin: 'parent',
    versionId: capabilityExisting.get(String(targetKey)),
  }))
  const snippet = baseSnippetProvenance(resolved, snippetExisting)
  const nextResolved = {
    ...resolved,
    roleSnippets: markOriginParent(resolved.roleSnippets),
    guidanceSnippets: markOriginParent(resolved.guidanceSnippets),
    files: markOriginParent(resolved.files),
    mcpServers: markOriginParent(resolved.mcpServers),
    secretRefs: markOriginParent(resolved.secretRefs),
  }
  const nextProvenance = { ...provenance, snippet, permission, capability, override: [], removed: [] }
  return {
    ...preview,
    resolved_json: { ...nextResolved, provenance: nextProvenance },
    provenance: nextProvenance,
  }
}

function asPreview(data: unknown): AgentPreviewView | null {
  if (!data || typeof data !== 'object') return null
  const record = data as Record<string, unknown>
  if (!('resolved_json' in record) && !('provenance' in record)) return null
  return data as AgentPreviewView
}

async function fetchAllParentVersions(targetAgentId: string): Promise<AgentVersionResponse[]> {
  const items: AgentVersionResponse[] = []
  let cursor: string | null = null
  for (let page = 0; page < 50; page += 1) {
    const query: { limit: number; cursor?: string } = { limit: 100 }
    if (cursor) query.cursor = cursor
    const response = await api.GET('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: targetAgentId }, query },
    })
    if (response.error) throw new Error(formatApiError(response.error))
    const batch = (response.data?.items ?? []) as AgentVersionResponse[]
    items.push(...batch)
    if (!response.data?.has_more) break
    const nextCursor: string | null = response.data?.next_cursor ?? null
    if (!nextCursor || nextCursor === cursor) break
    cursor = nextCursor
  }
  return items
}

export function useAgentEditorPreview(ctx: AgentEditorPreviewContext) {
  const { t } = useI18n()

  const snippetCatalog = ref<SnippetResponse[]>([])
  const snippetCatalogError = ref<string | null>(null)
  const mcpServers = ref<McpServerResponse[]>([])
  const mcpCatalogError = ref<string | null>(null)
  const previewData = ref<AgentPreviewView | null>(null)
  const previewLoading = ref(false)
  const previewError = ref<string | null>(null)
  const previewIsBase = ref(false)
  const previewVersionId = ref<string | null>(null)
  const parentNewerVersion = ref<ParentNewerVersion | null>(null)
  const parentContext = ref<ParentContext | null>(null)
  const parentChecked = ref(false)
  const parentCheckMessage = ref('')
  const parentCheckError = ref(false)
  const checkingParent = ref(false)
  const rebasing = ref(false)
  const inheritanceNotice = ref<string | null>(null)
  const snippetCatalogLoaded = ref(false)
  const mcpServersLoaded = ref(false)

  const displayPreview = computed<AgentPreviewView | null>(() => {
    if (!previewData.value) return null
    return previewIsBase.value ? normaliseBasePreview(previewData.value) : previewData.value
  })

  const inheritedSnippets = computed<ResolvedSnippetEntry[]>(() => {
    const resolved = resolvedModelOf(displayPreview.value)
    return [...(resolved.roleSnippets ?? []), ...(resolved.guidanceSnippets ?? [])].filter(
      (entry) => entry.origin === 'parent',
    )
  })
  const inheritedFiles = computed<ResolvedFileEntry[]>(() =>
    (resolvedModelOf(displayPreview.value).files ?? []).filter((entry) => entry.origin === 'parent'),
  )
  const inheritedMcp = computed<ResolvedMcpServerEntry[]>(() =>
    (resolvedModelOf(displayPreview.value).mcpServers ?? []).filter((entry) => entry.origin === 'parent'),
  )
  const inheritedSecrets = computed<ResolvedSecretRefEntry[]>(() =>
    (resolvedModelOf(displayPreview.value).secretRefs ?? []).filter((entry) => entry.origin === 'parent'),
  )

  const showParentCheck = computed(
    () =>
      ctx.isEdit.value
      && Boolean(ctx.parentVersionId.value)
      && !parentChecked.value
      && !parentNewerVersion.value
      && !parentContext.value,
  )

  async function loadPreview(targetAgentId: string, versionId: string, isBase = false): Promise<void> {
    previewVersionId.value = versionId
    previewIsBase.value = isBase
    previewLoading.value = true
    previewError.value = null
    try {
      const response = await api.GET('/api/v1/agents/{agent_id}/versions/{version_id}/preview', {
        params: { path: { agent_id: targetAgentId, version_id: versionId } },
      })
      if (response.error) throw new Error(formatApiError(response.error))
      previewData.value = asPreview(response.data)
    } catch (err) {
      previewError.value = formatApiError(err)
      previewData.value = null
    } finally {
      previewLoading.value = false
    }
  }

  function refreshPreview(): void {
    const versionId = previewVersionId.value
    if (!versionId) return
    if (ctx.isEdit.value || ctx.draftVersionId.value) {
      void loadPreview(ctx.agentId.value, versionId, previewIsBase.value)
      return
    }
    void loadPreview(ctx.selectedAgentId.value, versionId, previewIsBase.value)
  }

  async function loadSnippetCatalog(): Promise<void> {
    if (snippetCatalogLoaded.value) return
    snippetCatalogError.value = null
    try {
      const response = await api.GET('/api/v1/snippets', { params: { query: { limit: 100 } } })
      if (response.error) throw new Error(formatApiError(response.error))
      const items = response.data?.items
      snippetCatalog.value = Array.isArray(items) ? (items as SnippetResponse[]) : []
      snippetCatalogLoaded.value = true
    } catch (err) {
      snippetCatalogError.value = formatApiError(err)
    }
  }

  async function loadMcpServers(): Promise<void> {
    if (mcpServersLoaded.value) return
    mcpCatalogError.value = null
    try {
      const response = await api.GET('/api/v1/mcp-servers', { params: { query: { page: 1, page_size: 100 } } })
      if (response.error) throw new Error(formatApiError(response.error))
      const items = response.data?.items
      mcpServers.value = Array.isArray(items) ? (items as McpServerResponse[]) : []
      mcpServersLoaded.value = true
    } catch (err) {
      mcpCatalogError.value = formatApiError(err)
    }
  }

  async function ensureResourceCatalogs(): Promise<void> {
    await Promise.all([loadSnippetCatalog(), loadMcpServers()])
  }

  function setParentNewerFromVersions(
    agentName: string,
    versions: AgentVersionResponse[],
    currentParentVersionNo: number | null,
  ): void {
    const newer = findNewerPublishedParent(versions, currentParentVersionNo)
    if (newer?.id && newer.version_no != null) {
      parentNewerVersion.value = { id: newer.id, version_no: newer.version_no, agentName }
    } else {
      parentNewerVersion.value = null
    }
  }

  function recomputeParentNewer(): void {
    const parentId = ctx.parentVersionId.value
    if (!parentId) {
      parentNewerVersion.value = null
      return
    }
    const ownParent = ctx.agentVersions.value.find((version) => version.id === parentId)
    if (ownParent) {
      parentChecked.value = true
      setParentNewerFromVersions(ctx.form.name, ctx.agentVersions.value, ownParent.version_no)
      return
    }
    const context = parentContext.value
    const parent = context?.versions.find((version) => version.id === parentId)
    if (context && parent) {
      parentChecked.value = true
      setParentNewerFromVersions(context.agentName, context.versions, parent.version_no)
      return
    }
    if (!ctx.isEdit.value) {
      const sourceParent = ctx.sourceVersions.value.find((version) => version.id === parentId)
      if (sourceParent) {
        parentChecked.value = true
        setParentNewerFromVersions(ctx.parentAgentName.value, ctx.sourceVersions.value, sourceParent.version_no)
        return
      }
    }
    parentNewerVersion.value = null
  }

  async function loadParentContext(
    versionIdParent: string,
    targetAgentId: string,
    targetAgentName: string,
  ): Promise<AgentVersionResponse | null> {
    const versions = await fetchAllParentVersions(targetAgentId)
    const parentVersion = versions.find((version) => version.id === versionIdParent) ?? null
    if (!parentVersion) {
      parentContext.value = null
      return null
    }
    parentContext.value = {
      agentId: targetAgentId,
      agentName: targetAgentName,
      versionId: versionIdParent,
      versions,
    }
    recomputeParentNewer()
    return parentVersion
  }

  async function lookupKnownParent(parentId: string, parentAgentId: string): Promise<void> {
    const name = ctx.parentAgentName.value || parentAgentId.slice(0, 8)
    const parentVersion = await loadParentContext(parentId, parentAgentId, name)
    if (!parentVersion) {
      parentCheckMessage.value = t('views.AgentEditorView.parent_not_resolved')
    } else if (!parentNewerVersion.value) {
      parentCheckMessage.value = t('views.AgentEditorView.no_newer_parent')
    }
  }

  async function findParentCandidate(
    candidate: ParentCandidate,
    parentId: string,
  ): Promise<{ versions: AgentVersionResponse[]; parentVersion: AgentVersionResponse } | null> {
    let versions: AgentVersionResponse[]
    try {
      versions = await fetchAllParentVersions(candidate.id)
    } catch {
      return null
    }
    const parentVersion = versions.find((version) => version.id === parentId)
    return parentVersion ? { versions, parentVersion } : null
  }

  function acceptParentCandidate(
    candidate: ParentCandidate,
    parentId: string,
    found: { versions: AgentVersionResponse[]; parentVersion: AgentVersionResponse },
  ): void {
    ctx.parentAgentId.value = candidate.id
    ctx.parentAgentName.value = candidate.name
    parentContext.value = {
      agentId: candidate.id,
      agentName: candidate.name,
      versionId: parentId,
      versions: found.versions,
    }
    parentChecked.value = true
    setParentNewerFromVersions(candidate.name, found.versions, found.parentVersion.version_no)
    if (!parentNewerVersion.value) {
      parentCheckMessage.value = t('views.AgentEditorView.no_newer_parent')
    }
  }

  async function scanCandidatePage(candidates: ParentCandidate[], parentId: string): Promise<boolean> {
    for (const candidate of candidates) {
      if (candidate.id === ctx.agentId.value) continue
      const found = await findParentCandidate(candidate, parentId)
      if (!found) continue
      acceptParentCandidate(candidate, parentId, found)
      return true
    }
    return false
  }

  async function scanLegacyParent(parentId: string): Promise<void> {
    let resolved = false
    for (let page = 1; page <= 50 && !resolved; page += 1) {
      const agentsResponse = await api.GET('/api/v1/agents', { params: { query: { page, page_size: 100 } } })
      if (agentsResponse.error) throw new Error(formatApiError(agentsResponse.error))
      const candidates = agentsResponse.data?.items ?? []
      if (candidates.length === 0) break
      resolved = await scanCandidatePage(candidates, parentId)
      if (resolved) break
      const total = agentsResponse.data?.total ?? candidates.length
      if (page * 100 >= total) break
    }
    if (!resolved) {
      parentCheckMessage.value = t('views.AgentEditorView.parent_not_resolved')
    }
  }

  async function checkParentUpdates(): Promise<void> {
    if (checkingParent.value) return
    const parentId = ctx.parentVersionId.value
    if (!ctx.isEdit.value || !parentId) return
    checkingParent.value = true
    parentCheckMessage.value = ''
    parentCheckError.value = false
    try {
      const parentAgentId = ctx.parentAgentId.value
      if (parentAgentId) await lookupKnownParent(parentId, parentAgentId)
      else await scanLegacyParent(parentId)
    } catch (err) {
      parentCheckError.value = true
      parentCheckMessage.value = formatApiError(err)
    } finally {
      checkingParent.value = false
    }
  }

  function rebaseNewAgent(newer: ParentNewerVersion): void {
    ctx.selectedAgentVersionId.value = newer.id
    ctx.parentVersionId.value = newer.id
    ctx.basedOnParentNo.value = newer.version_no
    parentNewerVersion.value = null
    inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
      version: newer.version_no,
    })
  }

  async function rebaseExistingDraft(
    id: string,
    existingDraftId: string,
    newer: ParentNewerVersion,
  ): Promise<void> {
    const body = ctx.versionUpdateBody({ omitSecretRefs: true })
    body.parent_version_id = newer.id
    const { error: err } = await api.PATCH('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: id, version_id: existingDraftId } },
      body,
    })
    if (err) {
      ctx.submitError.value = formatApiError(err)
      return
    }
    ctx.parentVersionId.value = newer.id
    ctx.basedOnParentNo.value = newer.version_no
    parentNewerVersion.value = null
    ctx.agentVersions.value = ctx.agentVersions.value.map((version) =>
      version.id === existingDraftId
        ? {
            ...version,
            parent_version_id: newer.id,
            parent_version_no: newer.version_no,
            parent_agent_id: ctx.parentAgentId.value,
            parent_agent_name: ctx.parentAgentName.value || null,
          }
        : version,
    )
    inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
      version: newer.version_no,
    })
    await loadPreview(id, existingDraftId, false)
  }

  async function createRebasedDraft(id: string, newer: ParentNewerVersion): Promise<void> {
    const body = ctx.versionCreateBody()
    body.parent_version_id = newer.id
    const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: id } },
      body,
    })
    if (err) {
      ctx.submitError.value = formatApiError(err)
      return
    }
    if (!data?.id) {
      ctx.submitError.value = t('views.AgentEditorView.create_failed')
      return
    }
    ctx.draftVersionId.value = data.id
    ctx.parentVersionId.value = newer.id
    ctx.basedOnParentNo.value = newer.version_no
    parentNewerVersion.value = null
    ctx.agentVersions.value = [data, ...ctx.agentVersions.value.filter((version) => version.id !== data.id)]
    inheritanceNotice.value = t('views.AgentEditorView.parent_updated_notice', {
      version: newer.version_no,
    })
    await loadPreview(id, data.id, false)
  }

  async function rebaseOntoNewerParent(): Promise<void> {
    const newer = parentNewerVersion.value
    if (!newer || rebasing.value) return
    if (!ctx.canEditAgent.value) return
    ctx.submitError.value = null
    inheritanceNotice.value = null
    if (!ctx.isEdit.value) {
      rebaseNewAgent(newer)
      return
    }
    rebasing.value = true
    try {
      const id = ctx.agentId.value
      const existingDraftId = ctx.draftVersionId.value
      if (existingDraftId) await rebaseExistingDraft(id, existingDraftId, newer)
      else await createRebasedDraft(id, newer)
    } catch (err) {
      ctx.submitError.value = formatApiError(err)
    } finally {
      rebasing.value = false
    }
  }

  function resetPreviewState(): void {
    previewData.value = null
    previewLoading.value = false
    previewError.value = null
    previewIsBase.value = false
    previewVersionId.value = null
    parentNewerVersion.value = null
    parentContext.value = null
    ctx.parentAgentId.value = null
    ctx.parentAgentName.value = ''
    parentChecked.value = false
    parentCheckMessage.value = ''
    parentCheckError.value = false
    checkingParent.value = false
    rebasing.value = false
    inheritanceNotice.value = null
  }

  return {
    snippetCatalog,
    snippetCatalogError,
    mcpServers,
    mcpCatalogError,
    previewData,
    previewLoading,
    previewError,
    parentNewerVersion,
    parentContext,
    parentChecked,
    parentCheckMessage,
    parentCheckError,
    checkingParent,
    rebasing,
    inheritanceNotice,
    displayPreview,
    inheritedSnippets,
    inheritedFiles,
    inheritedMcp,
    inheritedSecrets,
    showParentCheck,
    loadPreview,
    refreshPreview,
    ensureResourceCatalogs,
    recomputeParentNewer,
    loadParentContext,
    checkParentUpdates,
    rebaseOntoNewerParent,
    resetPreviewState,
  }
}

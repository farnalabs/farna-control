import type { Ref } from 'vue'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { fetchAllModelBackends } from '../lib/api/modelBackends'
import { formatApiError } from '../lib/api/formatError'

type AgentResponse = components['schemas']['AgentResponse']
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type ModelBackendResponse = components['schemas']['ModelBackendResponse']
type SchemaResponse = components['schemas']['farna__api__routes__schemas__SchemaResponse']

export interface AgentEditorLoaderContext {
  isEdit: Ref<boolean>
  agentId: Ref<string>
  startMode: Ref<'blank' | 'existing' | 'seeded'>
  isHarness: () => boolean
  modelBackends: Ref<ModelBackendResponse[]>
  schemas: Ref<SchemaResponse[]>
  agentVersions: Ref<AgentVersionResponse[]>
  draftVersionId: Ref<string | null>
  parentVersionId: Ref<string>
  basedOnParentNo: Ref<number | null>
  parentAgentId: Ref<string | null>
  parentAgentName: Ref<string>
  parentCheckError: Ref<boolean>
  parentCheckMessage: Ref<string>
  applyAgent: (agent: AgentResponse) => void
  applyVersionConfig: (version: AgentVersionResponse) => void
  applyVersionResources: (version: AgentVersionResponse) => void
  loadSourceAgents: () => Promise<void>
  loadSourceExamples: () => Promise<void>
  ensureResourceCatalogs: () => Promise<void>
  loadPreview: (agentId: string, versionId: string, isBase?: boolean) => Promise<void>
  recomputeParentNewer: () => void
  loadParentContext: (versionId: string, agentId: string, agentName: string) => Promise<unknown>
  translate: (key: string) => string
}

async function fetchEditorModelBackends(): Promise<ModelBackendResponse[]> {
  try {
    return await fetchAllModelBackends()
  } catch (err) {
    throw new Error(formatApiError(err))
  }
}

async function loadEditorCatalogues(ctx: AgentEditorLoaderContext): Promise<void> {
  const [backends, schemasResp] = await Promise.all([
    fetchEditorModelBackends(),
    api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
  ])
  if (schemasResp.error) throw new Error(formatApiError(schemasResp.error))
  ctx.modelBackends.value = backends
  ctx.schemas.value = schemasResp.data?.items ?? []
}

function clearParentSelection(ctx: AgentEditorLoaderContext): void {
  ctx.parentVersionId.value = ''
  ctx.basedOnParentNo.value = null
  ctx.parentAgentId.value = null
  ctx.parentAgentName.value = ''
}

function applyDraftSelection(
  ctx: AgentEditorLoaderContext,
  draft: AgentVersionResponse,
): void {
  ctx.draftVersionId.value = draft.id
  ctx.applyVersionConfig(draft)
  ctx.applyVersionResources(draft)
  ctx.parentVersionId.value = draft.parent_version_id ?? ''
  ctx.basedOnParentNo.value = draft.parent_version_no ?? null
  ctx.parentAgentId.value = draft.parent_agent_id ?? null
  ctx.parentAgentName.value = draft.parent_agent_name ?? ''
}

function applyLoadedVersionSelection(
  ctx: AgentEditorLoaderContext,
  agentData: AgentResponse,
): boolean {
  const draft = ctx.agentVersions.value.find((version) => version.status === 'draft')
  if (draft) {
    applyDraftSelection(ctx, draft)
    return true
  }
  const current = ctx.agentVersions.value.find((version) => version.id === agentData.current_version_id)
  if (current) {
    ctx.applyVersionConfig(current)
    ctx.parentVersionId.value = current.id
    ctx.basedOnParentNo.value = current.version_no
    ctx.parentAgentId.value = ctx.agentId.value
    ctx.parentAgentName.value = agentData.name
    return false
  }
  clearParentSelection(ctx)
  ctx.parentVersionId.value = agentData.current_version_id ?? ''
  return false
}

async function finishHarnessLoad(
  ctx: AgentEditorLoaderContext,
  agentData: AgentResponse,
  hasDraft: boolean,
): Promise<void> {
  await ctx.ensureResourceCatalogs()
  const draft = ctx.agentVersions.value.find((version) => version.status === 'draft')
  if (draft) {
    await ctx.loadPreview(ctx.agentId.value, draft.id, false)
  } else if (agentData.current_version_id) {
    await ctx.loadPreview(ctx.agentId.value, agentData.current_version_id, true)
  }
  ctx.recomputeParentNewer()
  const parentAgentId = ctx.parentAgentId.value
  if (hasDraft && parentAgentId && parentAgentId !== ctx.agentId.value && ctx.parentVersionId.value) {
    try {
      await ctx.loadParentContext(ctx.parentVersionId.value, parentAgentId, ctx.parentAgentName.value)
    } catch (err) {
      ctx.parentCheckError.value = true
      ctx.parentCheckMessage.value = formatApiError(err)
    }
  }
}

async function loadEditAgent(ctx: AgentEditorLoaderContext): Promise<void> {
  if (!ctx.agentId.value) throw new Error(ctx.translate('views.AgentEditorView.load_agent_failed'))
  const agentResp = await api.GET('/api/v1/agents/{agent_id}', {
    params: { path: { agent_id: ctx.agentId.value } },
  })
  if (agentResp.error) throw new Error(formatApiError(agentResp.error))
  ctx.applyAgent(agentResp.data)
  if (!ctx.isHarness()) return
  const versionsResp = await api.GET('/api/v1/agents/{agent_id}/versions', {
    params: { path: { agent_id: ctx.agentId.value }, query: { limit: 100 } },
  })
  if (versionsResp.error) throw new Error(formatApiError(versionsResp.error))
  ctx.agentVersions.value = versionsResp.data?.items ?? []
  const hasDraft = applyLoadedVersionSelection(ctx, agentResp.data)
  await finishHarnessLoad(ctx, agentResp.data, hasDraft)
}

async function loadCreateAgent(ctx: AgentEditorLoaderContext): Promise<void> {
  if (ctx.startMode.value === 'existing') {
    await ctx.loadSourceAgents()
    return
  }
  if (ctx.startMode.value === 'seeded') await ctx.loadSourceExamples()
  await ctx.ensureResourceCatalogs()
}

export function createAgentEditorLoader(ctx: AgentEditorLoaderContext): () => Promise<{ data: null }> {
  return async () => {
    await loadEditorCatalogues(ctx)
    if (ctx.isEdit.value) {
      await loadEditAgent(ctx)
    } else {
      await loadCreateAgent(ctx)
    }
    return { data: null }
  }
}

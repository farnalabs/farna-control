import type { Ref } from 'vue'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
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
  applyAgent: (agent: AgentResponse) => void
  applyVersionConfig: (version: AgentVersionResponse) => void
  loadSourceAgents: () => Promise<void>
  loadSourceExamples: () => Promise<void>
  translate: (key: string) => string
}

async function loadEditorCatalogues(ctx: AgentEditorLoaderContext): Promise<void> {
  const [backendsResp, schemasResp] = await Promise.all([
    api.GET('/api/v1/model-backends', { params: { query: { page: 1, page_size: 100 } } }),
    api.GET('/api/v1/schemas', { params: { query: { page: 1, page_size: 100 } } }),
  ])
  if (backendsResp.error) throw new Error(formatApiError(backendsResp.error))
  if (schemasResp.error) throw new Error(formatApiError(schemasResp.error))
  ctx.modelBackends.value = backendsResp.data?.items ?? []
  ctx.schemas.value = schemasResp.data?.items ?? []
}

function applyLoadedVersionSelection(ctx: AgentEditorLoaderContext, agentData: AgentResponse): void {
  const draft = ctx.agentVersions.value.find((version) => version.status === 'draft')
  if (draft) {
    ctx.draftVersionId.value = draft.id
    ctx.applyVersionConfig(draft)
    ctx.parentVersionId.value = draft.parent_version_id ?? ''
    ctx.basedOnParentNo.value = draft.parent_version_no ?? null
    return
  }
  const current = ctx.agentVersions.value.find((version) => version.id === agentData.current_version_id)
  if (current) {
    ctx.applyVersionConfig(current)
    ctx.parentVersionId.value = current.id
    ctx.basedOnParentNo.value = current.version_no
    return
  }
  ctx.parentVersionId.value = agentData.current_version_id ?? ''
  ctx.basedOnParentNo.value = null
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
  applyLoadedVersionSelection(ctx, agentResp.data)
}

export function createAgentEditorLoader(ctx: AgentEditorLoaderContext): () => Promise<{ data: null }> {
  return async () => {
    await loadEditorCatalogues(ctx)
    if (ctx.isEdit.value) {
      await loadEditAgent(ctx)
    } else if (ctx.startMode.value === 'existing') {
      await ctx.loadSourceAgents()
    } else if (ctx.startMode.value === 'seeded') {
      await ctx.loadSourceExamples()
    }
    return { data: null }
  }
}

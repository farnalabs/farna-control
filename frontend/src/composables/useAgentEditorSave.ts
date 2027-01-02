import type { ComputedRef, Ref } from 'vue'
import type { RouteLocationNormalizedLoaded, Router } from 'vue-router'
import type { components } from '../lib/api/client'
import { api } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { resolveDefaultWorkspaceId } from '../lib/api/workspaces'
import type { AgentEditorFormState } from '../lib/agentEditorForm'
import {
  agentCreateBody,
  agentUpdateBody,
  versionCreateBody,
  versionUpdateBody,
  type AgentEditorPayloadContext,
} from '../lib/agentEditorPayloads'

type AgentResponse = components['schemas']['AgentResponse']
type AgentVersionResponse = components['schemas']['AgentVersionResponse']
type Translate = (key: string, params?: Record<string, unknown>) => string

export interface AgentEditorSaveContext {
  route: RouteLocationNormalizedLoaded
  router: Router
  isEdit: ComputedRef<boolean>
  isCreate: ComputedRef<boolean>
  agentId: ComputedRef<string>
  form: AgentEditorFormState
  createdId: Ref<string | null>
  draftVersionId: Ref<string | null>
  parentVersionId: Ref<string>
  basedOnParentNo: Ref<number | null>
  parentAgentId: Ref<string | null>
  parentAgentName: Ref<string>
  agentVersions: Ref<AgentVersionResponse[]>
  submitted: Ref<boolean>
  publishAttempted: Ref<boolean>
  saving: Ref<boolean>
  publishing: Ref<boolean>
  submitError: Ref<string | null>
  publishedNotice: Ref<string | null>
  inheritanceNotice: Ref<string | null>
  hasFieldErrors: ComputedRef<boolean>
  resourceValidationError: ComputedRef<string>
  payloadContext: () => AgentEditorPayloadContext
  loadPreview: (agentId: string, versionId: string, isBase?: boolean) => Promise<void>
  applyAgent: (agent: AgentResponse) => void
  translate: Translate
}

export function useAgentEditorSave(ctx: AgentEditorSaveContext) {
  async function saveAgentBasics(): Promise<string | null> {
    if (!ctx.isCreate.value || ctx.createdId.value) {
      const id = ctx.createdId.value ?? ctx.agentId.value
      const { error: err } = await api.PATCH('/api/v1/agents/{agent_id}', {
        params: { path: { agent_id: id } },
        body: agentUpdateBody(ctx.payloadContext()),
      })
      if (err) {
        ctx.submitError.value = formatApiError(err)
        return null
      }
      return id
    }
    const { data, error: err } = await api.POST('/api/v1/agents', {
      body: { ...agentCreateBody(ctx.payloadContext()), workspace_id: await resolveDefaultWorkspaceId() },
    })
    if (err) {
      ctx.submitError.value = formatApiError(err)
      return null
    }
    if (!data?.id) {
      ctx.submitError.value = ctx.translate('views.AgentEditorView.create_failed')
      return null
    }
    ctx.createdId.value = data.id
    return data.id
  }

  async function saveHarnessDraft(id: string): Promise<string | null> {
    if (ctx.form.kind !== 'harness') return null
    if (ctx.draftVersionId.value) {
      const { data, error: err } = await api.PATCH('/api/v1/agents/{agent_id}/versions/{version_id}', {
        params: { path: { agent_id: id, version_id: ctx.draftVersionId.value } },
        body: versionUpdateBody(ctx.payloadContext()),
      })
      if (err) {
        ctx.submitError.value = formatApiError(err)
        return null
      }
      const savedId = data?.id ?? ctx.draftVersionId.value
      void ctx.loadPreview(id, savedId, false)
      return savedId
    }
    const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions', {
      params: { path: { agent_id: id } },
      body: versionCreateBody(ctx.payloadContext()),
    })
    if (err) {
      ctx.submitError.value = formatApiError(err)
      return null
    }
    if (!data?.id) {
      ctx.submitError.value = ctx.translate('views.AgentEditorView.create_failed')
      return null
    }
    ctx.draftVersionId.value = data.id
    void ctx.loadPreview(id, data.id, false)
    return data.id
  }

  function validationBlocker(): string | null {
    if (ctx.hasFieldErrors.value) return ctx.translate('views.AgentEditorView.validation_failed')
    if (ctx.resourceValidationError.value) return ctx.resourceValidationError.value
    return null
  }

  async function submit(): Promise<void> {
    ctx.submitted.value = true
    ctx.publishAttempted.value = false
    ctx.submitError.value = null
    ctx.publishedNotice.value = null
    ctx.inheritanceNotice.value = null
    const blocker = validationBlocker()
    if (blocker) {
      ctx.submitError.value = blocker
      return
    }
    ctx.saving.value = true
    try {
      const id = await saveAgentBasics()
      if (!id) return
      if (ctx.form.kind === 'harness') {
        const versionId = await saveHarnessDraft(id)
        if (!versionId) return
      }
      if (ctx.isCreate.value) {
        await ctx.router.replace({ name: 'agent-edit', params: { id }, query: { created: '1' } })
        return
      }
      const agentResp = await api.GET('/api/v1/agents/{agent_id}', {
        params: { path: { agent_id: id } },
      })
      if (!agentResp.error) ctx.applyAgent(agentResp.data)
      if (ctx.route.query.created) {
        await ctx.router.replace({ name: 'agent-edit', params: { id }, query: {} })
      }
    } catch (err) {
      ctx.submitError.value = formatApiError(err)
    } finally {
      ctx.saving.value = false
    }
  }

  async function publishCurrent(): Promise<void> {
    ctx.submitted.value = true
    ctx.publishAttempted.value = true
    ctx.submitError.value = null
    ctx.publishedNotice.value = null
    ctx.inheritanceNotice.value = null
    const blocker = validationBlocker()
    if (blocker) {
      ctx.submitError.value = blocker
      return
    }
    ctx.saving.value = true
    ctx.publishing.value = true
    try {
      const id = await saveAgentBasics()
      if (!id) return
      const versionId = await saveHarnessDraft(id)
      if (!versionId) return
      const { data, error: err } = await api.POST('/api/v1/agents/{agent_id}/versions/{version_id}/publish', {
        params: { path: { agent_id: id, version_id: versionId } },
      })
      if (err) {
        ctx.submitError.value = formatApiError(err)
        return
      }
      if (!data) {
        ctx.submitError.value = ctx.translate('views.AgentEditorView.create_failed')
        return
      }
      ctx.draftVersionId.value = null
      ctx.parentVersionId.value = data.id
      ctx.basedOnParentNo.value = data.version_no
      ctx.parentAgentId.value = ctx.agentId.value
      ctx.parentAgentName.value = ctx.form.name
      ctx.agentVersions.value = [data, ...ctx.agentVersions.value.filter((version) => version.id !== data.id)]
      void ctx.loadPreview(id, data.id, true)
      ctx.publishedNotice.value = ctx.translate('views.AgentEditorView.publish_success', {
        version: data.version_no,
        digest:
          data.bundle_digest || data.resolved_digest || ctx.translate('common.not_available'),
      })
    } catch (err) {
      ctx.submitError.value = formatApiError(err)
    } finally {
      ctx.saving.value = false
      ctx.publishing.value = false
    }
  }

  return {
    saveAgentBasics,
    saveHarnessDraft,
    submit,
    publishCurrent,
  }
}

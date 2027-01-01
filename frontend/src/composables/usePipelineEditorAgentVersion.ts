import { computed, ref, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '../lib/api/schema'
import { shortId } from '../utils/format'
import {
  isAgentVersionServerMessage,
  messageNamesDifferentNode,
  selectedVersionNumber,
  type AgentSelectionUpdate,
} from '../components/pipeline/nodeAgentVersion'
import { isNodeRunnerServerMessage } from '../components/pipeline/nodeRunner'
import { useNodeAgentVersions } from '../components/pipeline/useNodeAgentVersions'
import type { AgentRecord, EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'

export interface UsePipelineEditorAgentVersionOptions {
  pipeline: Ref<PipelineRecord | null | undefined>
  agents: Ref<AgentRecord[]>
  rawNodes: Ref<EditorNode[]>
  selectedNodeData: Ref<EditorNode | null>
  graphReadOnly: ComputedRef<boolean>
  canRunPipeline: ComputedRef<boolean>
  canEditGraph: ComputedRef<boolean>
  isViewing: () => boolean
  graphValidationIssues: Ref<components['schemas']['GraphValidationIssue'][]>
  saveGraphError: Ref<string | null>
  edgeSaveError: Ref<string | null>
  runError: Ref<string | null>
  runErrorNeedsModelBackend: Ref<boolean>
  saveGraphImpl: () => Promise<void>
  triggerRunImpl: () => Promise<void>
  saveEdgeConfigImpl: () => Promise<void>
}

export function usePipelineEditorAgentVersion({
  pipeline,
  agents,
  rawNodes,
  selectedNodeData,
  graphReadOnly,
  canRunPipeline,
  canEditGraph,
  isViewing,
  graphValidationIssues,
  saveGraphError,
  edgeSaveError,
  runError,
  runErrorNeedsModelBackend,
  saveGraphImpl,
  triggerRunImpl,
  saveEdgeConfigImpl,
}: UsePipelineEditorAgentVersionOptions) {
  const { t } = useI18n()

  const selectedNodeAgentId = computed<string | null>(() => {
    const node = selectedNodeData.value
    if (!node || node.node_type !== 'sandbox_agent') return null
    const raw = node.agent_id
    if (typeof raw !== 'string') return null
    const trimmed = raw.trim()
    return trimmed.length > 0 ? trimmed : null
  })
  const {
    versions: selectedNodeAgentVersions,
    loading: selectedNodeAgentVersionsLoading,
    error: selectedNodeAgentVersionsError,
    reload: reloadSelectedNodeAgentVersions,
  } = useNodeAgentVersions(selectedNodeAgentId)
  const selectedNodeAgent = computed(() => {
    const agentId = selectedNodeAgentId.value
    if (!agentId) return null
    return agents.value.find((agent) => agent.id === agentId) ?? null
  })
  const selectedNodeAgentSummaryLabel = computed<string | null>(() => {
    const node = selectedNodeData.value
    if (!node || node.node_type !== 'sandbox_agent') return null
    const agentId = selectedNodeAgentId.value
    const agent = selectedNodeAgent.value
    if (!agent) return agentId ? shortId(agentId) : null
    const versionNo = selectedVersionNumber(selectedNodeAgentVersions.value, agent, node.agent_version_id)
    if (versionNo !== null) {
      return t('views.PipelineEditorView.node_agent_summary_label_versioned', {
        agent: agent.name,
        version: versionNo,
      })
    }
    if (typeof node.agent_version_id === 'string' && node.agent_version_id.trim() !== '') {
      return agent.name
    }
    return t('views.PipelineEditorView.node_agent_summary_label_unversioned', { agent: agent.name })
  })

  const pendingAgentVersionNodes = ref<Record<string, boolean>>({})
  const pendingAgentVersionSaveError = ref<string | null>(null)

  function markAgentVersionPending(nodeId: string | null | undefined, pending: boolean): void {
    if (!nodeId) return
    const next = { ...pendingAgentVersionNodes.value }
    if (pending) next[nodeId] = true
    else delete next[nodeId]
    pendingAgentVersionNodes.value = next
  }

  function isAgentVersionPending(node: EditorNode | null | undefined): boolean {
    if (!node || node.node_type !== 'sandbox_agent') return false
    if (typeof node.id !== 'string' || !node.id) return false
    return Boolean(pendingAgentVersionNodes.value[node.id])
  }

  function pendingAgentVersionLabels(): string[] {
    return rawNodes.value
      .filter((node) => {
        if (node.node_type !== 'sandbox_agent') return false
        if (typeof node.id !== 'string' || !pendingAgentVersionNodes.value[node.id]) return false
        const agentId = typeof node.agent_id === 'string' ? node.agent_id.trim() : ''
        const versionId = typeof node.agent_version_id === 'string' ? node.agent_version_id.trim() : ''
        return agentId.length > 0 && versionId.length === 0
      })
      .map((node) => node.label || shortId(node.id))
  }

  function pendingAgentVersionSaveMessage(): string | null {
    const labels = pendingAgentVersionLabels()
    if (labels.length === 0) return null
    const message = t('views.PipelineEditorView.node_agent_version_required_save', {
      nodes: labels.join(', '),
    })
    pendingAgentVersionSaveError.value = message
    return message
  }

  async function saveGraph(): Promise<void> {
    const pendingMessage = pendingAgentVersionSaveMessage()
    if (pendingMessage) {
      saveGraphError.value = pendingMessage
      return
    }
    pendingAgentVersionSaveError.value = null
    await saveGraphImpl()
  }

  async function triggerRun(): Promise<void> {
    if (pipeline.value && !isViewing() && canRunPipeline.value && canEditGraph.value) {
      const pendingMessage = pendingAgentVersionSaveMessage()
      if (pendingMessage) {
        saveGraphError.value = pendingMessage
        runError.value = t('views.PipelineEditorView.failed_to_save_graph', { error: pendingMessage })
        runErrorNeedsModelBackend.value = false
        return
      }
    }
    await triggerRunImpl()
  }

  async function saveEdgeConfig(): Promise<void> {
    if (graphReadOnly.value) return
    const pendingMessage = pendingAgentVersionSaveMessage()
    if (pendingMessage) {
      edgeSaveError.value = pendingMessage
      return
    }
    pendingAgentVersionSaveError.value = null
    await saveEdgeConfigImpl()
  }

  function clearPendingAgentVersionErrors(): void {
    if (!pendingAgentVersionSaveError.value) return
    const previousPendingError = pendingAgentVersionSaveError.value
    if (saveGraphError.value === previousPendingError) saveGraphError.value = null
    if (edgeSaveError.value === previousPendingError) edgeSaveError.value = null
    pendingAgentVersionSaveError.value = null
  }

  function clearAgentOrRunnerErrorForNode(nodeId: string): void {
    if (
      runError.value &&
      (isAgentVersionServerMessage(runError.value) || isNodeRunnerServerMessage(runError.value)) &&
      !messageNamesDifferentNode(runError.value, nodeId)
    ) {
      runError.value = null
      runErrorNeedsModelBackend.value = false
    }
  }

  function setSelectedNodeAgentSelection(update: AgentSelectionUpdate): void {
    const node = selectedNodeData.value
    if (!node || node.node_type !== 'sandbox_agent' || graphReadOnly.value) return
    node.agent_id = update.agentId?.trim() || null
    node.agent_version_id = update.agentVersionId?.trim() || null
    markAgentVersionPending(node.id, update.pendingVersion)
    clearPendingAgentVersionErrors()
    if (!node.id) return
    graphValidationIssues.value = graphValidationIssues.value.filter((issue) => issue.node_id !== node.id)
    if (saveGraphError.value?.includes(node.id)) saveGraphError.value = null
    clearAgentOrRunnerErrorForNode(node.id)
  }

  return {
    selectedNodeAgentVersions,
    selectedNodeAgentVersionsLoading,
    selectedNodeAgentVersionsError,
    reloadSelectedNodeAgentVersions,
    selectedNodeAgentSummaryLabel,
    isAgentVersionPending,
    setSelectedNodeAgentSelection,
    saveGraph,
    triggerRun,
    saveEdgeConfig,
  }
}

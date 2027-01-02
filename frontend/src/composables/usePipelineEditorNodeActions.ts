import type { ComputedRef, Ref } from 'vue'
import type { Router } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import { randomUuid } from '../lib/randomId'
import { withTimeout } from '../lib/requestTimeout'
import type { CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { AgentRecord, ConnectorRecord, EditorNode } from '../views/pipelineEditorTypes'
import { spotlight } from './useSpotlight'

/**
 * FAR-3293: the pipeline editor's node palette, manual-to-agent conversion and
 * save-as-composite actions.
 *
 * Extracted from PipelineEditorView so that view stays inside its complexity
 * budget. Behaviour is unchanged:
 *
 * - `addNode` appends a matching pair (a CanvasNodeProjection on the canvas and
 *   an EditorNode in the raw graph) at the fixed palette position, so the
 *   inspector has a node to edit before the first save. A connector node also
 *   gets the binding skeleton the inspector's controls need.
 * - `openAgentPicker` / `openRevertDialog` / `openSaveAsComposite` reset their
 *   dialog state on open, `onAgentChange` resets the connector pick, and
 *   `startEmptyStateWalkthrough` / `openTemplateLibrary` drive the empty-state
 *   actions.
 * - `handleSaveAsComposite`, `convertToAgent` and `revertToManual` POST through
 *   the typed client (`throwOnError` rejects a resolved error envelope) and
 *   surface failure through their inline dialog error. Both node mutations
 *   reload the graph and reselect the refreshed node by id.
 */
export interface UsePipelineEditorNodeActionsOptions {
  pipelineId: string
  router: Router
  newNodeType: Ref<'agent' | 'router' | 'hitl' | 'connector'>
  graphReadOnly: ComputedRef<boolean>
  flowNodes: Ref<CanvasNodeProjection[]>
  rawNodes: Ref<EditorNode[]>
  canvasAnnouncement: Ref<string>
  convertError: Ref<string | null>
  pickerAgentId: Ref<string>
  pickerConnectorId: Ref<string>
  showAgentPicker: Ref<boolean>
  revertError: Ref<string | null>
  revertSnapshotId: Ref<string>
  showRevertDialog: Ref<boolean>
  showSaveAsDropdown: Ref<boolean>
  saveAsName: Ref<string>
  saveAsDescription: Ref<string>
  saveAsSelectedNodeIds: Ref<string[]>
  saveAsError: Ref<string | null>
  showSaveAsComposite: Ref<boolean>
  saving: Ref<boolean>
  isViewing: ComputedRef<boolean>
  canCreatePipeline: ComputedRef<boolean>
  canConvert: ComputedRef<boolean>
  selectedNodeData: Ref<EditorNode | null>
  selectedAgent: ComputedRef<AgentRecord | null>
  connectors: Ref<ConnectorRecord[]>
  loadGraph: () => Promise<boolean>
  revertLoading: Ref<boolean>
}

export function usePipelineEditorNodeActions({
  pipelineId,
  router,
  newNodeType,
  graphReadOnly,
  flowNodes,
  rawNodes,
  canvasAnnouncement,
  convertError,
  pickerAgentId,
  pickerConnectorId,
  showAgentPicker,
  revertError,
  revertSnapshotId,
  showRevertDialog,
  showSaveAsDropdown,
  saveAsName,
  saveAsDescription,
  saveAsSelectedNodeIds,
  saveAsError,
  showSaveAsComposite,
  saving,
  isViewing,
  canCreatePipeline,
  canConvert,
  selectedNodeData,
  selectedAgent,
  connectors,
  loadGraph,
  revertLoading,
}: UsePipelineEditorNodeActionsOptions) {
  const { t } = useI18n()

  function startEmptyStateWalkthrough() {
    spotlight.start([
      { targetTestId: 'pipeline-editor-empty-add-node', message: t('views.PipelineEditorView.empty_state_walkthrough_add_node') },
      { targetTestId: 'pipeline-editor-canvas', message: t('views.PipelineEditorView.empty_state_walkthrough_canvas') },
      { targetTestId: 'pipeline-editor-arrange-graph', message: t('views.PipelineEditorView.empty_state_walkthrough_arrange') },
    ])
  }

  function openTemplateLibrary() {
    void router.push({ name: 'library', query: { type: 'pipeline_template' } })
  }

  function addNode(nodeType: 'agent' | 'router' | 'hitl' | 'connector' = newNodeType.value) {
    if (graphReadOnly.value) return
    const id = randomUuid()
    const newNode: CanvasNodeProjection = {
      id, type: nodeType, position: { x: 250, y: 100 },
      data: { label: t('views.PipelineEditorView.new_node_label'), description: '', node_type: nodeType, hitl_config: null, policy_gate: null, parameter_set_id: null, parameter_overrides: null, hasCapabilityScope: false, connector_binding: null, router_config: null },
    }
    flowNodes.value = [...flowNodes.value, newNode]
    const rawNode: EditorNode = {
      id,
      node_type: nodeType,
      label: t('views.PipelineEditorView.new_node_label'),
      description: '',
      position: { x: 250, y: 100 },
    }
    if (nodeType === 'connector') {
      // The binding skeleton lets the inspector render its controls immediately;
      // the author must still choose an instance and a resource before the save
      // is accepted (the backend rejects an incomplete connector binding).
      rawNode.connector_binding = { type: '', instance_id: '', operation: 'query' }
    }
    rawNodes.value = [...rawNodes.value, rawNode]
    canvasAnnouncement.value = t('views.PipelineEditorView.canvas_node_added')
  }

  function openAgentPicker() {
    convertError.value = null
    pickerAgentId.value = '__all__'
    pickerConnectorId.value = '__all__'
    showAgentPicker.value = true
  }

  function openRevertDialog() {
    revertError.value = null
    revertSnapshotId.value = '__all__'
    showRevertDialog.value = true
  }

  function openSaveAsComposite() {
    showSaveAsDropdown.value = false
    saveAsName.value = ''
    saveAsDescription.value = ''
    saveAsSelectedNodeIds.value = rawNodes.value.map((n) => n.id)
    saveAsError.value = null
    showSaveAsComposite.value = true
  }

  async function handleSaveAsComposite() {
    if (isViewing.value || !canCreatePipeline.value) return
    if (!saveAsName.value || saveAsSelectedNodeIds.value.length === 0) return
    saving.value = true
    saveAsError.value = null
    try {
      throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/save-as-composite', {
        params: { path: { pipeline_id: pipelineId } },
        body: {
          name: saveAsName.value,
          description: saveAsDescription.value || null,
          selected_node_ids: saveAsSelectedNodeIds.value,
        },
        signal,
      })))
      showSaveAsComposite.value = false
      router.push({ name: 'library' })
    } catch (e: unknown) {
      saveAsError.value = formatApiError(e)
    } finally {
      saving.value = false
    }
  }

  function onAgentChange() {
    pickerConnectorId.value = '__all__'
  }

  async function convertToAgent() {
    if (graphReadOnly.value) return
    if (!canConvert.value || !selectedNodeData.value) return
    convertError.value = null
    try {
      const nodeId = selectedNodeData.value.id
      throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/convert-to-agent', {
        params: { path: { pipeline_id: pipelineId, node_id: nodeId } },
        body: {
          agent_id: pickerAgentId.value,
          // FAR-1141: `operation` / `dispatch_action` are now part of the
          // generated ConnectorBinding contract (they used to be silently
          // dropped on save). A converted agent node performs a plain query
          // binding, which is exactly the API default — stated explicitly so
          // the wire payload matches the schema instead of relying on it.
          connector_binding: {
            type: connectors.value.find(c => c.id === pickerConnectorId.value)?.connector_type_id || '',
            instance_id: pickerConnectorId.value,
            operation: 'query' as const,
            dispatch_action: 'trigger_run' as const,
          },
          // The contract requires a model backend; an agent without one cannot convert.
          model_backend_id: selectedAgent.value?.model_backend_id ?? '',
        },
        signal,
      })))
      showAgentPicker.value = false
      await loadGraph()
      selectedNodeData.value = rawNodes.value.find((n) => n.id === nodeId) || null
    } catch (e: unknown) {
      convertError.value = formatApiError(e)
    }
  }

  async function revertToManual() {
    if (graphReadOnly.value) return
    if (revertSnapshotId.value === '__all__' || !selectedNodeData.value) return
    revertError.value = null
    revertLoading.value = true
    try {
      const nodeId = selectedNodeData.value.id
      throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/nodes/{node_id}/revert-to-manual', {
        params: {
          path: { pipeline_id: pipelineId, node_id: nodeId },
          query: { snapshot_id: revertSnapshotId.value },
        },
        signal,
      })))
      showRevertDialog.value = false
      await loadGraph()
      selectedNodeData.value = rawNodes.value.find((n) => n.id === nodeId) || null
    } catch (e: unknown) {
      revertError.value = formatApiError(e)
    } finally {
      revertLoading.value = false
    }
  }

  return {
    startEmptyStateWalkthrough,
    openTemplateLibrary,
    addNode,
    openAgentPicker,
    openRevertDialog,
    openSaveAsComposite,
    handleSaveAsComposite,
    onAgentChange,
    convertToAgent,
    revertToManual,
  }
}

import { ref, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { Connection } from '@vue-flow/core'
import { api } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import type { components } from '../lib/api/schema'
import { withTimeout } from '../lib/requestTimeout'
import { validateCanonicalGraph, type CanonicalPipelineGraphUpdate } from '../types/pipeline-graph'
import { buildHitlReviewConfig, populateEdgeForm, type EdgeFormState } from '../views/pipelineEditorEdgeForm'
import { buildEdgePayload, buildNodePayload } from '../views/pipelineEditorPayloads'
import type {
  CanvasEdgeClickEvent,
  CanvasNodeClickEvent,
  EditorEdge,
  EditorNode,
} from '../views/pipelineEditorTypes'
import { narrowValueMap, type ParameterValueMap } from '../views/parameterValues'

export interface UsePipelineEditorCanvasInteractionOptions {
  pipelineId: string
  rawNodes: Ref<EditorNode[]>
  rawEdges: Ref<EditorEdge[]>
  selectedNodeData: Ref<EditorNode | null>
  selectedEdgeData: Ref<EditorEdge | null>
  graphReadOnly: ComputedRef<boolean>
  edgeForm: EdgeFormState
  hitlDescriptionTooShort: ComputedRef<boolean>
  inspectSourceNodes: () => EditorNode[]
  inspectSourceEdges: () => EditorEdge[]
  keyboardConnectSourceId: () => string | null
  clearKeyboardConnectSourceId: () => void
  connectNodes: (sourceId: string, targetId: string) => void
  loadConnectorNodeFields: (node: EditorNode | null) => void
  nodeCapabilityScope: {
    allowed_connectors: string[]
    allowed_tools: string[]
    context_scope: string[]
  }
  capabilityToolInput: Ref<string>
  capabilityContextInput: Ref<string>
  selectedNodeParamSetId: Ref<string | undefined>
  selectedNodeOverrides: Ref<ParameterValueMap>
  loadParamSets: () => Promise<void>
  closeCanvasPalette: () => void
  showSaveAsDropdown: Ref<boolean>
  loadGraph: (preserveDraftOwnership?: boolean) => Promise<boolean>
}

export function usePipelineEditorCanvasInteraction({
  pipelineId,
  rawNodes,
  rawEdges,
  selectedNodeData,
  selectedEdgeData,
  graphReadOnly,
  edgeForm,
  hitlDescriptionTooShort,
  inspectSourceNodes,
  inspectSourceEdges,
  keyboardConnectSourceId,
  clearKeyboardConnectSourceId,
  connectNodes,
  loadConnectorNodeFields,
  nodeCapabilityScope,
  capabilityToolInput,
  capabilityContextInput,
  selectedNodeParamSetId,
  selectedNodeOverrides,
  loadParamSets,
  closeCanvasPalette,
  showSaveAsDropdown,
  loadGraph,
}: UsePipelineEditorCanvasInteractionOptions) {
  const { t } = useI18n()

  const connectionAnnouncement = ref('')
  const savingEdge = ref(false)
  const edgeSaveError = ref<string | null>(null)

  function onNodeClick(event: CanvasNodeClickEvent) {
    selectedEdgeData.value = null
    connectionAnnouncement.value = ''
    const node = event.node
    if (!node) return
    const sourceId = keyboardConnectSourceId()
    if (sourceId && sourceId !== node.id && !graphReadOnly.value) {
      connectNodes(sourceId, node.id)
      clearKeyboardConnectSourceId()
    }
    const backendNode = inspectSourceNodes().find((n) => n.id === node.id)
    selectedNodeData.value = backendNode ?? null
    loadConnectorNodeFields(backendNode ?? null)
    const scope = backendNode?.capability_scope
    nodeCapabilityScope.allowed_connectors = Array.isArray(scope?.allowed_connectors) ? [...scope.allowed_connectors] : []
    nodeCapabilityScope.allowed_tools = Array.isArray(scope?.allowed_tools) ? [...scope.allowed_tools] : []
    nodeCapabilityScope.context_scope = Array.isArray(scope?.context_scope) ? [...scope.context_scope] : []
    if (backendNode?.parameter_set_id) {
      selectedNodeParamSetId.value = backendNode.parameter_set_id
      selectedNodeOverrides.value = narrowValueMap(backendNode.parameter_overrides)
      void loadParamSets()
    } else {
      selectedNodeParamSetId.value = undefined
      selectedNodeOverrides.value = {}
    }
  }

  function onEdgeClick(event: CanvasEdgeClickEvent) {
    selectedNodeData.value = null
    const edge = event.edge
    if (!edge) return
    const backendEdge = inspectSourceEdges().find((e) => e.id === edge.id)
    if (backendEdge) {
      selectedEdgeData.value = backendEdge
      populateEdgeForm(edgeForm, backendEdge)
      const labelFor = (id: string): string =>
        inspectSourceNodes().find((node) => node.id === id)?.label || id
      connectionAnnouncement.value = t('views.PipelineEditorView.connection_selected', {
        source: labelFor(backendEdge.source_node_id),
        target: labelFor(backendEdge.target_node_id),
        type: backendEdge.edge_type || 'normal',
      })
    }
  }

  async function saveEdgeConfig() {
    if (graphReadOnly.value) return
    if (!selectedEdgeData.value) return
    if (hitlDescriptionTooShort.value) {
      edgeSaveError.value = t('views.PipelineEditorView.hitl_description_required')
      return
    }
    savingEdge.value = true
    edgeSaveError.value = null

    const selectedEdgeId = selectedEdgeData.value.id
    const updatedEdges = rawEdges.value.map((e) => {
      if (e.id === selectedEdgeId) {
        return {
          ...buildEdgePayload(e),
          edge_type: edgeForm.edge_type,
          condition_expression: edgeForm.condition_expression || null,
          max_iterations: edgeForm.edge_type === 'loop' ? (edgeForm.max_iterations || 0) : undefined,
          routing_label: edgeForm.edge_type === 'llm' ? (edgeForm.routing_label || undefined) : undefined,
          hitl_review_config: buildHitlReviewConfig(edgeForm, selectedEdgeData.value?.hitl_review_config, t('views.PipelineEditorView.review_gate')),
        }
      }
      return buildEdgePayload(e)
    })

    try {
      const graphPayload: CanonicalPipelineGraphUpdate = validateCanonicalGraph({
        nodes: rawNodes.value.map(buildNodePayload),
        edges: updatedEdges,
      })
      throwOnError(await withTimeout((signal) => api.PUT('/api/v1/pipelines/{pipeline_id}/graph', {
        params: { path: { pipeline_id: pipelineId } },
        body: graphPayload as unknown as components['schemas']['PipelineGraphUpdate'],
        signal,
      })))
      await loadGraph()
      const updatedEdge = rawEdges.value.find((e) => e.id === selectedEdgeId)
      if (updatedEdge) {
        selectedEdgeData.value = updatedEdge
        populateEdgeForm(edgeForm, updatedEdge)
      }
    } catch (e: unknown) {
      edgeSaveError.value = formatApiError(e)
    } finally {
      savingEdge.value = false
    }
  }

  function onPaneClick() {
    closeCanvasPalette()
    clearKeyboardConnectSourceId()
    selectedNodeData.value = null
    selectedEdgeData.value = null
    connectionAnnouncement.value = ''
    showSaveAsDropdown.value = false
    selectedNodeParamSetId.value = undefined
    selectedNodeOverrides.value = {}
    nodeCapabilityScope.allowed_connectors = []
    nodeCapabilityScope.allowed_tools = []
    nodeCapabilityScope.context_scope = []
    capabilityToolInput.value = ''
    capabilityContextInput.value = ''
    loadConnectorNodeFields(null)
  }

  function onConnect(connection: Connection): void {
    connectNodes(connection.source, connection.target)
  }

  return {
    connectionAnnouncement,
    savingEdge,
    edgeSaveError,
    onNodeClick,
    onEdgeClick,
    saveEdgeConfig,
    onPaneClick,
    onConnect,
  }
}

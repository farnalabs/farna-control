import { nextTick, onBeforeUnmount, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { Router } from 'vue-router'
import Button from '../components/ui/Button.vue'
import { api } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import type { components } from '../lib/api/schema'
import { withTimeout } from '../lib/requestTimeout'
import { validateCanonicalGraph, type CanonicalPipelineGraphUpdate } from '../types/pipeline-graph'
import { AGENT_REQUIRED_MESSAGE } from '../views/pipelineEditorConstants'
import { buildEdgePayload, buildNodePayload } from '../views/pipelineEditorPayloads'
import type { EditorEdge, EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'
import type { ParameterValueMap } from '../views/parameterValues'
import { ANALYTICS_EVENTS, type AnalyticsEventType } from './productAnalyticsEvents'
import { trapTabInElement } from './useFocusTrap'
import type { LayoutOwnership } from './usePipelineEditorLayout'

type ButtonInstance = InstanceType<typeof Button>

export interface UsePipelineEditorRunFlowOptions {
  pipelineId: string
  pipeline: Ref<PipelineRecord | null | undefined>
  router: Router
  track: (eventType: AnalyticsEventType, payload?: Record<string, unknown>) => void
  canEditGraph: ComputedRef<boolean>
  canRunPipeline: ComputedRef<boolean>
  graphReadOnly: ComputedRef<boolean>
  isViewing: () => boolean
  rawNodes: Ref<EditorNode[]>
  rawEdges: Ref<EditorEdge[]>
  selectedNodeData: Ref<EditorNode | null>
  selectedNodeParamSetId: () => string | undefined
  selectedNodeOverrides: () => ParameterValueMap
  draftLayoutOwnership: () => LayoutOwnership | undefined
  commitLayoutOwnership: (ownership?: LayoutOwnership) => void
  loadGraph: (preserveDraftOwnership?: boolean) => Promise<boolean>
  unboundAgentNodeLabels: () => string[]
  showModelBackendPrerequisite: ComputedRef<boolean>
  graphValidationIssues: Ref<components['schemas']['GraphValidationIssue'][]>
}

export function usePipelineEditorRunFlow({
  pipelineId,
  pipeline,
  router,
  track,
  canEditGraph,
  canRunPipeline,
  graphReadOnly,
  isViewing,
  rawNodes,
  rawEdges,
  selectedNodeData,
  selectedNodeParamSetId,
  selectedNodeOverrides,
  draftLayoutOwnership,
  commitLayoutOwnership,
  loadGraph,
  unboundAgentNodeLabels,
  showModelBackendPrerequisite,
  graphValidationIssues,
}: UsePipelineEditorRunFlowOptions) {
  const { t } = useI18n()

  const savingGraph = ref(false)
  const saveGraphError = ref<string | null>(null)
  const showRunDialog = ref(false)
  const runDialogTriggerRef = ref<ButtonInstance | null>(null)
  const runDialogRef = ref<HTMLDialogElement | null>(null)
  const runPrompt = ref('')
  const running = ref(false)
  const runError = ref<string | null>(null)
  // FAR-2891: true only when the run was refused because a node has no agent AND
  // the org has no model backend — the one refusal that has a setup page to link.
  const runErrorNeedsModelBackend = ref(false)
  const confirmEmptyRun = ref(false)
  const emptyRunWarning = ref<string | null>(null)

  watch(runPrompt, () => {
    if (confirmEmptyRun.value) {
      confirmEmptyRun.value = false
      emptyRunWarning.value = null
    }
  })

  function openRunDialog() {
    runPrompt.value = ''
    runError.value = null
    runErrorNeedsModelBackend.value = false
    confirmEmptyRun.value = false
    emptyRunWarning.value = null
    showRunDialog.value = true
    nextTick(() => runDialogRef.value?.focus())
  }

  function closeRunDialog() {
    showRunDialog.value = false
    runPrompt.value = ''
    runError.value = null
    runErrorNeedsModelBackend.value = false
    confirmEmptyRun.value = false
    emptyRunWarning.value = null
    runDialogTriggerRef.value?.focus()
  }

  function onRunDialogKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && showRunDialog.value) {
      event.preventDefault()
      closeRunDialog()
      return
    }
    if (showRunDialog.value && event.key === 'Tab') {
      trapTabInElement(event, runDialogRef.value)
    }
  }

  watch(showRunDialog, (open) => {
    if (open) {
      document.addEventListener('keydown', onRunDialogKeydown)
    } else {
      document.removeEventListener('keydown', onRunDialogKeydown)
    }
  })

  onBeforeUnmount(() => {
    document.removeEventListener('keydown', onRunDialogKeydown)
  })

  async function saveGraph() {
    if (graphReadOnly.value) return
    savingGraph.value = true
    saveGraphError.value = null
    graphValidationIssues.value = []
    const ownershipToCommit = draftLayoutOwnership()
    try {
      // Sync current param set + overrides into selected node data
      if (selectedNodeData.value) {
        selectedNodeData.value.parameter_set_id = selectedNodeParamSetId() || null
        selectedNodeData.value.parameter_overrides = Object.keys(selectedNodeOverrides()).length > 0
          ? { ...selectedNodeOverrides() }
          : null
      }
      const graphPayload: CanonicalPipelineGraphUpdate = validateCanonicalGraph({
        nodes: rawNodes.value.map(buildNodePayload),
        edges: rawEdges.value.map(buildEdgePayload),
      })
      const saveResponse = await withTimeout((signal) => api.PUT('/api/v1/pipelines/{pipeline_id}/graph', {
        params: { path: { pipeline_id: pipelineId } },
        body: graphPayload as unknown as components['schemas']['PipelineGraphUpdate'],
        signal,
      }))
      // openapi-fetch returns HTTP failures in `error` without rejecting. Treat
      // those responses like transport failures so local ownership is committed
      // only after the server has accepted the graph.
      const savedGraph = throwOnError(saveResponse)
      // The server write is the commit point for ownership. Keep the local draft
      // until the PUT succeeds; a failed PUT never changes the persisted cache.
      if (ownershipToCommit) commitLayoutOwnership(ownershipToCommit)
      // Reload graph to sync flowNodes with saved state. Preserve the ownership
      // just committed even though this read starts from the backend graph.
      await loadGraph(true)
      graphValidationIssues.value = savedGraph?.validation_issues ?? []
    } catch (e: unknown) {
      saveGraphError.value = formatApiError(e)
    } finally {
      savingGraph.value = false
    }
  }

  /**
   * Turn a failed pre-run graph save into a plain-language run error.
   *
   * FAR-2872: an agent node with no agent bound makes the graph write fail with a
   * raw schema string ("body.nodes.0: Value error, Agent nodes require an
   * agent"). Intercept that and name the node(s) instead of surfacing the schema
   * message. A sandbox_agent is excluded: it requires a template_id, not an
   * agent.
   *
   * FAR-2891: with no model backend configured, an operator cannot even create
   * the agent this node needs, so name that prerequisite too (it changes the copy
   * and offers the page that fixes it). With a backend present the existing
   * picker guidance stands.
   */
  function presentRunSaveFailure(message: string): void {
    const missingAgentLabels = unboundAgentNodeLabels()
    if (missingAgentLabels.length > 0 && AGENT_REQUIRED_MESSAGE.test(message)) {
      // Plural-aware: one unbound node is "has / the node", several are
      // "have / the nodes" (vue-i18n pluralisation on `count`).
      const needsModelBackend = showModelBackendPrerequisite.value
      runErrorNeedsModelBackend.value = needsModelBackend
      runError.value = t(
        needsModelBackend
          ? 'views.PipelineEditorView.missing_agent_no_model_backend_before_run'
          : 'views.PipelineEditorView.missing_agent_before_run',
        {
          count: missingAgentLabels.length,
          nodes: missingAgentLabels.join(', '),
        },
      )
      return
    }
    runErrorNeedsModelBackend.value = false
    runError.value = t('views.PipelineEditorView.failed_to_save_graph', { error: message })
  }

  async function triggerRun() {
    if (isViewing() || !canRunPipeline.value) return
    if (!pipeline.value) return
    const trimmedPrompt = runPrompt.value.trim()
    if (!trimmedPrompt) {
      if (!confirmEmptyRun.value) {
        confirmEmptyRun.value = true
        emptyRunWarning.value = t('views.PipelineEditorView.empty_run_warning')
        return
      }
      emptyRunWarning.value = null
    }
    running.value = true
    runError.value = null
    runErrorNeedsModelBackend.value = false
    try {
      // FAR-2855: a runner may start a run but not update the graph, so only a
      // graph editor's run saves the canvas first.
      if (canEditGraph.value) await saveGraph()
      if (saveGraphError.value) {
        presentRunSaveFailure(saveGraphError.value)
        return
      }
      const runResponse = await withTimeout((signal) => api.POST('/api/v1/runs', {
        body: {
          pipeline_id: pipelineId,
          input_payload: trimmedPrompt ? { prompt: trimmedPrompt } : {},
        },
        signal,
      }))
      // openapi-fetch returns HTTP failures in `error` without rejecting, so
      // throwOnError turns them into the caught error path that keeps the run
      // dialog open and shows the problem detail.
      // RunResponse's id field is run_id (POST /api/v1/runs) — reading `.id`
      // navigated to /runs/undefined. Typed off the generated schema so a field
      // rename fails vue-tsc instead of silently breaking the nav.
      const data = throwOnError(runResponse)
      if (!data?.run_id) {
        runError.value = t('views.PipelineEditorView.failed_to_start_run')
        return
      }
      showRunDialog.value = false
      track(ANALYTICS_EVENTS.PIPELINE_RUN_STARTED, { run_id: data.run_id })
      router.push({ name: 'run-detail', params: { id: data.run_id } })
    } catch (e: unknown) {
      runErrorNeedsModelBackend.value = false
      runError.value = formatApiError(e)
    } finally {
      running.value = false
    }
  }

  return {
    savingGraph,
    saveGraphError,
    showRunDialog,
    runDialogTriggerRef,
    runDialogRef,
    runPrompt,
    running,
    runError,
    runErrorNeedsModelBackend,
    confirmEmptyRun,
    emptyRunWarning,
    openRunDialog,
    closeRunDialog,
    onRunDialogKeydown,
    saveGraph,
    presentRunSaveFailure,
    triggerRun,
  }
}

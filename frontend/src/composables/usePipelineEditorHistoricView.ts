import { computed, onBeforeUnmount, ref, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { LocationQueryRaw, RouteLocationNormalizedLoaded, Router } from 'vue-router'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/schema'
import { formatApiError } from '../lib/api/formatError'
import { withTimeout } from '../lib/requestTimeout'
import { formatDateShort } from '../lib/formatDate'
import { shortId } from '../utils/format'
import { currentSubstantiveVersion } from '../lib/pipelineVersion'
import type { CanvasFlowEdge, CanvasNodeProjection } from '../types/pipeline-graph-projection'
import type { EditorEdge, EditorNode, SnapshotRecord } from '../views/pipelineEditorTypes'
import { convertBackendEdge, convertBackendNode } from '../views/pipelineEditorGraph'
import { readHistoricGraph, stripHistoricList } from '../views/pipelineEditorHistoric'

export type VersionDetailStatus = 'idle' | 'loading' | 'ready' | 'missing' | 'failed'
export type VersionLookupStatus = 'idle' | 'loading' | 'found' | 'absent' | 'failed'

export interface HistoricViewState {
  versionDetailStatus: Ref<VersionDetailStatus>
  viewSnapshot: Ref<components['schemas']['SnapshotDetailResponse'] | null>
  viewSnapshotId: Ref<string | null>
  viewRawNodes: Ref<EditorNode[]>
  viewRawEdges: Ref<EditorEdge[]>
  viewFlowNodes: Ref<CanvasNodeProjection[]>
  viewFlowEdges: Ref<CanvasFlowEdge[]>
}

export interface HistoricVersionQueryState {
  snapshotParam: Ref<string | null>
  versionParam: Ref<string | null>
  historicRequested: Ref<boolean>
  compareRequested: Ref<boolean>
  latestSnapshotId: Ref<string | null>
  requestedVersion: Ref<number | null>
  versionLookupStatus: Ref<VersionLookupStatus>
  resolvedSnapshotId: Ref<string | null>
}

export interface UsePipelineEditorHistoricViewOptions {
  pipelineId: string
  route: RouteLocationNormalizedLoaded
  router: Router
  snapshots: Ref<SnapshotRecord[]>
  currentVersionSnapshots: Ref<SnapshotRecord[]>
  query: HistoricVersionQueryState
  state: HistoricViewState
  rawNodes: Ref<EditorNode[]>
  rawEdges: Ref<EditorEdge[]>
  flowNodes: Ref<CanvasNodeProjection[]>
  flowEdges: Ref<CanvasFlowEdge[]>
  pageError: Ref<string | null>
  showVersionTimeline: Ref<boolean>
  onPaneClick: () => void
}

export function usePipelineEditorHistoricView({
  pipelineId,
  route,
  router,
  snapshots,
  currentVersionSnapshots,
  query,
  state,
  rawNodes,
  rawEdges,
  flowNodes,
  flowEdges,
  pageError,
  showVersionTimeline,
  onPaneClick,
}: UsePipelineEditorHistoricViewOptions) {
  const { t } = useI18n()

  const {
    snapshotParam,
    versionParam,
    historicRequested,
    compareRequested,
    latestSnapshotId,
    requestedVersion,
    versionLookupStatus,
    resolvedSnapshotId,
  } = query

  const {
    versionDetailStatus,
    viewSnapshot,
    viewSnapshotId,
    viewRawNodes,
    viewRawEdges,
    viewFlowNodes,
    viewFlowEdges,
  } = state

  const displayNodes = computed<CanvasNodeProjection[]>({
    get: () => (isViewing.value ? stripHistoricList(viewFlowNodes.value) : flowNodes.value),
    set: (value) => {
      if (isViewing.value) viewFlowNodes.value = stripHistoricList(value)
      else flowNodes.value = value
    },
  })

  const displayEdges = computed<CanvasFlowEdge[]>({
    get: () => (isViewing.value ? stripHistoricList(viewFlowEdges.value) : flowEdges.value),
    set: (value) => {
      if (isViewing.value) viewFlowEdges.value = stripHistoricList(value)
      else flowEdges.value = value
    },
  })

  const inspectSourceNodes = computed<EditorNode[]>(() =>
    isViewing.value ? stripHistoricList(viewRawNodes.value) : rawNodes.value,
  )
  const inspectSourceEdges = computed<EditorEdge[]>(() =>
    isViewing.value ? stripHistoricList(viewRawEdges.value) : rawEdges.value,
  )

  const isViewing = computed(
    () =>
      resolvedSnapshotId.value !== null &&
      viewSnapshotId.value === resolvedSnapshotId.value &&
      viewSnapshot.value !== null,
  )

  const compareMode = computed(
    () => compareRequested.value && isViewing.value && resolvedSnapshotId.value !== null,
  )

  const versionMissing = computed(() => {
    if (versionDetailStatus.value === 'missing') return true
    if (snapshotParam.value !== null) return false
    if (versionParam.value === null) return false
    const version = requestedVersion.value
    if (version === null || version <= 0) return true
    return versionLookupStatus.value === 'absent'
  })

  const historicResolving = computed(
    () =>
      historicRequested.value &&
      !isViewing.value &&
      !versionMissing.value &&
      versionLookupStatus.value !== 'failed' &&
      versionDetailStatus.value !== 'failed',
  )

  const currentVersionSnapshot = computed(
    () =>
      currentSubstantiveVersion(currentVersionSnapshots.value)
      ?? currentSubstantiveVersion(snapshots.value),
  )
  const versionChipSnapshot = computed(() => (isViewing.value ? viewSnapshot.value : currentVersionSnapshot.value))

  const viewedVersionDate = computed(() => formatDateShort(viewSnapshot.value?.created_at ?? null))
  const viewedVersionAuthor = computed(() => {
    const createdBy = viewSnapshot.value?.created_by
    return createdBy ? shortId(createdBy) : t('views.PipelineEditorView.historic_unknown_author')
  })

  async function loadViewedSnapshot(id: string): Promise<void> {
    versionDetailStatus.value = 'loading'
    try {
      const { data, error, response } = await withTimeout((signal) =>
        api.GET('/api/v1/pipelines/{pipeline_id}/snapshots/{snapshot_id}', {
          params: { path: { pipeline_id: pipelineId, snapshot_id: id } },
          signal,
        }),
      )
      if (resolvedSnapshotId.value !== id) return
      if (error) {
        if (response?.status === 404) {
          versionDetailStatus.value = 'missing'
        } else {
          versionDetailStatus.value = 'failed'
          pageError.value = t('views.PipelineEditorView.version_load_failed', { error: formatApiError(error) })
        }
        return
      }
      if (!data) {
        versionDetailStatus.value = 'missing'
        return
      }
      const graph = readHistoricGraph(data.graph_json)
      if (!graph) {
        versionDetailStatus.value = 'missing'
        return
      }
      viewSnapshot.value = data
      viewSnapshotId.value = id
      viewRawNodes.value = graph.nodes
      viewRawEdges.value = graph.edges
      viewFlowNodes.value = graph.nodes.map((n) => convertBackendNode(n))
      viewFlowEdges.value = graph.edges.map((e, i) => convertBackendEdge(e, i))
      versionDetailStatus.value = 'ready'
    } catch (e: unknown) {
      if (resolvedSnapshotId.value !== id) return
      versionDetailStatus.value = 'failed'
      pageError.value = t('views.PipelineEditorView.version_load_failed', { error: formatApiError(e) })
    }
  }

  function resetHistoricView(id: string | null): void {
    viewSnapshot.value = null
    viewSnapshotId.value = null
    viewRawNodes.value = []
    viewRawEdges.value = []
    viewFlowNodes.value = []
    viewFlowEdges.value = []
    versionDetailStatus.value = id ? 'loading' : 'idle'
    onPaneClick()
    if (id) void loadViewedSnapshot(id)
  }

  const VERSION_SELECTION_KEYS = new Set(['snapshot', 'version', 'compare'])

  function versionParamsExceptSnapshot(): LocationQueryRaw {
    const out: LocationQueryRaw = {}
    for (const [key, value] of Object.entries(route.query)) {
      if (!VERSION_SELECTION_KEYS.has(key)) out[key] = value
    }
    return out
  }

  function viewLatest(): void {
    void router.push({ path: route.path, query: versionParamsExceptSnapshot() })
  }

  function openCompare(): void {
    const base = resolvedSnapshotId.value
    if (!base) return
    onPaneClick()
    const query = versionParamsExceptSnapshot()
    query.snapshot = base
    query.compare = latestSnapshotId.value ?? ''
    void router.push({ path: route.path, query })
  }

  function updateCompare(payload: { base: string; compare: string }): void {
    if (!payload.base) return
    const query = versionParamsExceptSnapshot()
    query.snapshot = payload.base
    query.compare = payload.compare
    void router.push({ path: route.path, query })
  }

  function exitCompare(): void {
    const query = versionParamsExceptSnapshot()
    const base = resolvedSnapshotId.value
    if (base) query.snapshot = base
    void router.push({ path: route.path, query })
  }

  const graphBaseline = ref<string | null>(null)

  function graphFingerprint(): string {
    return JSON.stringify({ nodes: rawNodes.value, edges: rawEdges.value })
  }

  const isGraphDirty = computed(
    () => graphBaseline.value !== null && graphFingerprint() !== graphBaseline.value,
  )

  const unsavedConfirmVisible = ref(false)
  let unsavedConfirmResolve: ((proceed: boolean) => void) | null = null

  function confirmLeaveUnsaved(): Promise<boolean> {
    return new Promise((resolve) => {
      unsavedConfirmResolve = resolve
      unsavedConfirmVisible.value = true
    })
  }

  function resolveUnsavedConfirm(proceed: boolean): void {
    unsavedConfirmVisible.value = false
    const resolve = unsavedConfirmResolve
    unsavedConfirmResolve = null
    resolve?.(proceed)
  }

  async function requestViewSnapshot(snapshotId: string): Promise<void> {
    if (isGraphDirty.value && !(await confirmLeaveUnsaved())) return
    showVersionTimeline.value = false
    const query = versionParamsExceptSnapshot()
    query.snapshot = snapshotId
    await router.push({ path: route.path, query })
  }

  function openVersionTimeline(): void {
    showVersionTimeline.value = true
  }

  onBeforeUnmount(() => {
    if (unsavedConfirmResolve) {
      unsavedConfirmResolve(false)
      unsavedConfirmResolve = null
    }
  })

  return {
    displayNodes,
    displayEdges,
    inspectSourceNodes,
    inspectSourceEdges,
    isViewing,
    compareMode,
    versionMissing,
    historicResolving,
    currentVersionSnapshot,
    versionChipSnapshot,
    viewedVersionDate,
    viewedVersionAuthor,
    graphBaseline,
    graphFingerprint,
    isGraphDirty,
    unsavedConfirmVisible,
    confirmLeaveUnsaved,
    resolveUnsavedConfirm,
    resetHistoricView,
    requestViewSnapshot,
    openVersionTimeline,
    viewLatest,
    openCompare,
    updateCompare,
    exitCompare,
  }
}

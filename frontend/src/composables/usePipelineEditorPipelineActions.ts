import type { ComputedRef, Ref } from 'vue'
import type { Router } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import { withTimeout } from '../lib/requestTimeout'
import type { PipelineRecord } from '../views/pipelineEditorTypes'

// Archive / unarchive / pause / resume are in-place lifecycle toggles and keep
// the same longer deadline as PipelineListView's list-level toggles. Rename and
// delete use the default deadline.
const TOGGLE_REQUEST_TIMEOUT_MS = 30000

/**
 * FAR-3293: the pipeline editor's record lifecycle — load the pipeline record,
 * rename / archive / unarchive / pause / resume / delete it.
 *
 * Extracted from PipelineEditorView so that view stays inside its complexity
 * budget. Behaviour is unchanged:
 *
 * - `loadPipeline` clears `pageError` and `pipelineLoadError`, then fetches the
 *   record with the default timeout. A non-2xx response RESOLVES with `error`
 *   set rather than throwing, so that branch writes `pipelineLoadError` and
 *   returns without touching `pipeline` — the graph-driven editor stays usable
 *   and the inline banner offers the retry.
 * - Archive / unarchive / pause / resume keep the 30s toggle deadline
 *   (`TOGGLE_REQUEST_TIMEOUT_MS`); rename and delete use the default deadline.
 *   `PipelineListView` holds the same constant for its own list-level toggles.
 * - Archive / unarchive failures report through `pageError`, pause / resume
 *   through `saveGraphError` (the inline toolbar error), rename through
 *   `renameError` and delete through `deleteError`.
 */
export interface UsePipelineEditorPipelineActionsOptions {
  pipelineId: string
  pageError: Ref<string | null>
  pipelineLoadError: Ref<string | null>
  pipeline: Ref<PipelineRecord | null | undefined>
  maxDurationInput: Ref<number | undefined>
  circuitBreakerInput: Ref<string | number>
  maxAutonomyInput: Ref<string | null>
  syncHitlReviewWindowFromPipeline: () => void
  syncQueueTimeoutFromPipeline: () => void
  syncLostRunPolicyFromPipeline: () => void
  syncOwnerTeamFromPipeline: () => void
  syncRetryPolicyFromPipeline: () => void
  renameName: Ref<string>
  renameError: Ref<string | null>
  showRenameDialog: Ref<boolean>
  renaming: Ref<boolean>
  canUpdatePipeline: ComputedRef<boolean>
  canDeletePipeline: ComputedRef<boolean>
  deleteError: Ref<string | null>
  saveGraphError: Ref<string | null>
  router: Router
}

export function usePipelineEditorPipelineActions({
  pipelineId,
  pageError,
  pipelineLoadError,
  pipeline,
  maxDurationInput,
  circuitBreakerInput,
  maxAutonomyInput,
  syncHitlReviewWindowFromPipeline,
  syncQueueTimeoutFromPipeline,
  syncLostRunPolicyFromPipeline,
  syncOwnerTeamFromPipeline,
  syncRetryPolicyFromPipeline,
  renameName,
  renameError,
  showRenameDialog,
  renaming,
  canUpdatePipeline,
  canDeletePipeline,
  deleteError,
  saveGraphError,
  router,
}: UsePipelineEditorPipelineActionsOptions) {
  const { t } = useI18n()

  async function loadPipeline() {
    pageError.value = null
    pipelineLoadError.value = null
    try {
      const { data, error: pipelineError } = await withTimeout((signal) => api.GET('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }))
      // A non-2xx response RESOLVES with `error` set rather than throwing, so
      // without this branch a 403/404/500 left `pipeline` null and the editor
      // rendered nameless with no failure surface at all. It is non-fatal: the
      // graph-driven editor stays usable and this banner offers the retry.
      if (pipelineError) {
        pipelineLoadError.value = t('views.PipelineEditorView.failed_to_load_pipeline', { error: formatApiError(pipelineError) })
        return
      }
      pipeline.value = data
      maxDurationInput.value = data?.max_duration_seconds ?? undefined
      circuitBreakerInput.value = data?.circuit_breaker_threshold ?? ''
      maxAutonomyInput.value = data?.max_autonomy_level ?? null
      syncHitlReviewWindowFromPipeline()
      syncQueueTimeoutFromPipeline()
      syncLostRunPolicyFromPipeline()
      syncOwnerTeamFromPipeline()
      syncRetryPolicyFromPipeline()
    } catch (e) {
      pipelineLoadError.value = t('views.PipelineEditorView.failed_to_load_pipeline', { error: formatApiError(e) })
    }
  }

  function openRenameDialog() {
    renameName.value = pipeline.value?.name || ''
    renameError.value = null
    showRenameDialog.value = true
  }

  async function handleRename() {
    if (!canUpdatePipeline.value) return
    if (!renameName.value.trim()) return
    renaming.value = true
    renameError.value = null
    try {
      const data = throwOnError(await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { name: renameName.value.trim() },
        signal,
      })))
      pipeline.value = data
      showRenameDialog.value = false
    } catch (e: unknown) {
      renameError.value = formatApiError(e)
    } finally {
      renaming.value = false
    }
  }

  async function handleArchive() {
    if (!canUpdatePipeline.value) return
    try {
      pipeline.value = throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/archive', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }), TOGGLE_REQUEST_TIMEOUT_MS))
    } catch (e: unknown) {
      pageError.value = t('views.PipelineEditorView.failed_to_archive_pipeline', { error: formatApiError(e) })
    }
  }

  async function handleUnarchive() {
    if (!canUpdatePipeline.value) return
    try {
      pipeline.value = throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/unarchive', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }), TOGGLE_REQUEST_TIMEOUT_MS))
    } catch (e: unknown) {
      pageError.value = t('views.PipelineEditorView.failed_to_unarchive_pipeline', { error: formatApiError(e) })
    }
  }

  // FAR-1530: pause/resume are in-place toolbar toggles, so their failures report
  // through the inline toolbar error (not `pageError`, which replaces the whole
  // editor and would drop the open graph over a failed toggle).
  async function handlePause() {
    if (!canUpdatePipeline.value) return
    try {
      pipeline.value = throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/pause', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }), TOGGLE_REQUEST_TIMEOUT_MS))
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_pause_pipeline', { error: formatApiError(e) })
    }
  }

  async function handleResume() {
    if (!canUpdatePipeline.value) return
    try {
      pipeline.value = throwOnError(await withTimeout((signal) => api.POST('/api/v1/pipelines/{pipeline_id}/resume', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }), TOGGLE_REQUEST_TIMEOUT_MS))
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_resume_pipeline', { error: formatApiError(e) })
    }
  }

  async function handleDelete() {
    if (!canDeletePipeline.value) return
    deleteError.value = null
    try {
      throwOnError(await withTimeout((signal) => api.DELETE('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      })))
      router.push({ name: 'library' })
    } catch (e: unknown) {
      deleteError.value = formatApiError(e)
    }
  }

  return {
    loadPipeline,
    openRenameDialog,
    handleRename,
    handleArchive,
    handleUnarchive,
    handlePause,
    handleResume,
    handleDelete,
  }
}

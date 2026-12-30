import { computed, ref, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { api } from '../lib/api/client'
import { formatApiError, isFeatureRequiredProblem } from '../lib/api/formatError'
import { withTimeout } from '../lib/requestTimeout'
import { usePlanStore } from '../stores/planStore'
import { QUEUE_PRIORITY_MAX, QUEUE_PRIORITY_MIN, queuePriorityBandLabel } from '../utils/queuePriority'
import type { PipelineRecord } from '../views/pipelineEditorTypes'
import { useCurrentUser } from './useCurrentUser'

export interface UsePipelineEditorPipelineSettingsOptions {
  pipelineId: string
  pipeline: Ref<PipelineRecord | null | undefined>
  canUpdatePipeline: ComputedRef<boolean>
  saveGraphError: Ref<string | null>
}

export function usePipelineEditorPipelineSettings({
  pipelineId,
  pipeline,
  canUpdatePipeline,
  saveGraphError,
}: UsePipelineEditorPipelineSettingsOptions) {
  const { t } = useI18n()
  const { orgRole } = useCurrentUser()
  const planStore = usePlanStore()

  const maxDurationInput = ref<number | undefined>(undefined)
  const maxAutonomyInput = ref<string | null>(null)
  const circuitBreakerInput = ref<string | number>('')
  const resettingCircuitBreaker = ref(false)
  const canResetCircuitBreaker = computed(() => orgRole.value === 'admin')

  const HITL_WINDOW_MIN_SECONDS = 60
  const HITL_WINDOW_MAX_SECONDS = 604800
  const hitlReviewWindowInput = ref<string | number>('')

  function syncHitlReviewWindowFromPipeline() {
    const stored = (pipeline.value as { hitl_review_window_seconds?: number | null } | null)?.hitl_review_window_seconds
    hitlReviewWindowInput.value = stored ?? ''
  }

  async function updateHitlReviewWindow() {
    if (!canUpdatePipeline.value) return
    const raw = String(hitlReviewWindowInput.value ?? '').trim()
    let seconds: number | null
    if (raw === '') {
      seconds = null
    } else {
      const parsed = Number(raw)
      if (!Number.isFinite(parsed) || !Number.isInteger(parsed) || parsed < HITL_WINDOW_MIN_SECONDS || parsed > HITL_WINDOW_MAX_SECONDS) {
        saveGraphError.value = t('views.PipelineEditorView.hitl_review_window_out_of_range', {
          min: HITL_WINDOW_MIN_SECONDS,
          max: HITL_WINDOW_MAX_SECONDS,
        })
        syncHitlReviewWindowFromPipeline()
        return
      }
      seconds = parsed
    }
    try {
      await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { hitl_review_window_seconds: seconds },
        signal,
      }))
      if (pipeline.value) pipeline.value.hitl_review_window_seconds = seconds
      hitlReviewWindowInput.value = seconds ?? ''
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.hitl_review_window_update_failed', { error: formatApiError(e) })
      syncHitlReviewWindowFromPipeline()
    }
  }

  const QUEUE_TIMEOUT_MIN_SECONDS = 1
  const QUEUE_TIMEOUT_MAX_SECONDS = 604800
  const queueTimeoutInput = ref<string | number>('')

  function syncQueueTimeoutFromPipeline() {
    const stored = (pipeline.value as { queue_timeout_seconds?: number | null } | null)?.queue_timeout_seconds
    queueTimeoutInput.value = stored ?? ''
  }

  async function updateQueueTimeout() {
    if (!canUpdatePipeline.value) return
    const raw = String(queueTimeoutInput.value ?? '').trim()
    let seconds: number | null
    if (raw === '') {
      seconds = null
    } else {
      const parsed = Number(raw)
      if (!Number.isFinite(parsed) || !Number.isInteger(parsed) || parsed < QUEUE_TIMEOUT_MIN_SECONDS || parsed > QUEUE_TIMEOUT_MAX_SECONDS) {
        saveGraphError.value = t('views.PipelineEditorView.queue_timeout_out_of_range', {
          min: QUEUE_TIMEOUT_MIN_SECONDS,
          max: QUEUE_TIMEOUT_MAX_SECONDS,
        })
        syncQueueTimeoutFromPipeline()
        return
      }
      seconds = parsed
    }
    try {
      await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { queue_timeout_seconds: seconds },
        signal,
      }))
      if (pipeline.value) pipeline.value.queue_timeout_seconds = seconds
      queueTimeoutInput.value = seconds ?? ''
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.queue_timeout_update_failed', { error: formatApiError(e) })
      syncQueueTimeoutFromPipeline()
    }
  }

  // FAR-3739: per-pipeline capacity-queue priority (0..9, lower runs sooner;
  // 5 = Normal). The band name is derived from the number; the number is the
  // only stored value.
  const queuePriorityInput = ref<string | number>('')

  function syncQueuePriorityFromPipeline() {
    const stored = pipeline.value?.queue_priority
    queuePriorityInput.value = stored ?? ''
  }

  const queuePriorityBandName = computed(() => {
    const raw = String(queuePriorityInput.value ?? '').trim()
    if (raw === '') return ''
    const parsed = Number(raw)
    if (!Number.isInteger(parsed) || parsed < QUEUE_PRIORITY_MIN || parsed > QUEUE_PRIORITY_MAX) return ''
    return queuePriorityBandLabel(parsed, 'pipeline queue_priority', t)
  })

  async function updateQueuePriority() {
    if (!canUpdatePipeline.value) return
    const raw = String(queuePriorityInput.value ?? '').trim()
    const parsed = Number(raw)
    if (raw === '' || !Number.isInteger(parsed) || parsed < QUEUE_PRIORITY_MIN || parsed > QUEUE_PRIORITY_MAX) {
      saveGraphError.value = t('views.PipelineEditorView.queue_priority_out_of_range', {
        min: QUEUE_PRIORITY_MIN,
        max: QUEUE_PRIORITY_MAX,
      })
      syncQueuePriorityFromPipeline()
      return
    }
    try {
      await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { queue_priority: parsed },
        signal,
      }))
      if (pipeline.value) pipeline.value.queue_priority = parsed
      queuePriorityInput.value = parsed
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.queue_priority_update_failed', { error: formatApiError(e) })
      syncQueuePriorityFromPipeline()
    }
  }

  async function updateMaxDuration() {
    if (!canUpdatePipeline.value) return
    const val = maxDurationInput.value && maxDurationInput.value > 0 ? maxDurationInput.value : undefined
    try {
      await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { max_duration_seconds: val },
        signal,
      }))
      if (pipeline.value) pipeline.value.max_duration_seconds = val
      saveGraphError.value = null
    } catch (e) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_update_max_duration', { error: formatApiError(e) })
    }
  }

  async function updateCircuitBreakerThreshold() {
    if (!canUpdatePipeline.value) return
    const raw = circuitBreakerInput.value
    const empty = raw === '' || raw === null || raw === undefined
    const parsed = empty ? null : Number(raw)
    if (parsed !== null && (!Number.isFinite(parsed) || parsed <= 0)) {
      saveGraphError.value = t('views.PipelineEditorView.spend_circuit_breaker_invalid')
      return
    }
    try {
      const { data } = await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { circuit_breaker_threshold: parsed },
        signal,
      }))
      if (pipeline.value) pipeline.value.circuit_breaker_threshold = data?.circuit_breaker_threshold ?? parsed
      circuitBreakerInput.value = data?.circuit_breaker_threshold ?? parsed ?? ''
      saveGraphError.value = null
    } catch (e) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_update_spend_circuit_breaker', { error: formatApiError(e) })
    }
  }

  async function resetCircuitBreaker() {
    if (!canResetCircuitBreaker.value) return
    resettingCircuitBreaker.value = true
    try {
      await withTimeout((signal) => api.POST('/api/v1/admin/costs/circuit-breaker/{pipeline_id}/reset', {
        params: { path: { pipeline_id: pipelineId } },
        signal,
      }))
      if (pipeline.value) {
        pipeline.value.circuit_breaker_tripped = false
        pipeline.value.circuit_breaker_tripped_at = null
      }
      saveGraphError.value = null
    } catch (e) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_reset_circuit_breaker', { error: formatApiError(e) })
    } finally {
      resettingCircuitBreaker.value = false
    }
  }

  async function updateMaxAutonomyLevel(selected: unknown) {
    if (!canUpdatePipeline.value) return
    const raw = typeof selected === 'string' ? selected : ''
    const val = raw === '' ? null : raw
    maxAutonomyInput.value = val
    try {
      const { error, response } = await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { max_autonomy_level: val },
        signal,
      }))
      if (error) {
        saveGraphError.value = response?.status === 422
          ? t('views.PipelineEditorView.max_autonomy_below_default', { error: formatApiError(error) })
          : t('views.PipelineEditorView.failed_to_update_max_autonomy', { error: formatApiError(error) })
        maxAutonomyInput.value = pipeline.value?.max_autonomy_level ?? null
        return
      }
      if (pipeline.value) pipeline.value.max_autonomy_level = val
      saveGraphError.value = null
    } catch (e: unknown) {
      saveGraphError.value = t('views.PipelineEditorView.failed_to_update_max_autonomy', { error: formatApiError(e) })
      maxAutonomyInput.value = pipeline.value?.max_autonomy_level ?? null
    }
  }

  const ownerTeamInput = ref('')
  const ownerTeams = ref<Array<{ id: string; name: string }>>([])
  const ownerTeamLoadError = ref<string | null>(null)
  const ownerTeamUpdateError = ref<string | null>(null)
  const ownerTeamStatus = ref<string | null>(null)

  const ownerTeamOptions = computed(() => {
    const rows = ownerTeams.value.map((tm) => ({ id: tm.id, label: tm.name }))
    const current = ownerTeamInput.value
    if (current && !rows.some((row) => row.id === current)) {
      rows.unshift({ id: current, label: t('views.PipelineEditorView.owner_team_unavailable') })
    }
    return rows
  })

  const maxAutonomyOptions = computed(() => [
    { value: '', label: t('views.PipelineEditorView.max_autonomy_level_inherit') },
    { value: 'manual_approval', label: t('views.PipelineEditorView.autonomy_manual_approval') },
    { value: 'notify_on_complete', label: t('views.PipelineEditorView.autonomy_notify_on_complete') },
    { value: 'fully_autonomous', label: t('views.PipelineEditorView.autonomy_fully_autonomous') },
  ])

  const ownerTeamSelectOptions = computed(() => [
    { value: '', label: t('views.PipelineEditorView.owner_team_none') },
    ...ownerTeamOptions.value.map((row) => ({ value: row.id, label: row.label })),
  ])

  const teamNamesById = computed<Record<string, string>>(() =>
    Object.fromEntries(ownerTeams.value.map((tm) => [tm.id, tm.name])),
  )

  const ownerTeamError = computed(() => {
    if (ownerTeamUpdateError.value) return ownerTeamUpdateError.value
    if (ownerTeamLoadError.value && canUpdatePipeline.value) {
      return t('views.PipelineEditorView.owner_team_load_failed', { error: ownerTeamLoadError.value })
    }
    return null
  })

  function syncOwnerTeamFromPipeline() {
    const stored = (pipeline.value as { owner_team_id?: string | null } | null)?.owner_team_id
    ownerTeamInput.value = stored ?? ''
  }

  async function loadOwnerTeamsIfEntitled() {
    if (!planStore.loaded) await planStore.fetchPlan()
    if (planStore.loaded && !planStore.hasEntitlement('identity')) return
    try {
      const { data, error, response } = await api.GET('/api/v1/teams', { params: { query: { page_size: 100 } } })
      if (error) {
        if (isFeatureRequiredProblem(error, response)) return
        ownerTeamLoadError.value = formatApiError(error)
        return
      }
      ownerTeams.value = (data?.items ?? []).map((tm) => ({ id: tm.id, name: tm.name }))
    } catch (e: unknown) {
      ownerTeamLoadError.value = formatApiError(e)
    }
  }

  function ownerTeamLabelForId(id: string): string {
    return ownerTeams.value.find((tm) => tm.id === id)?.name ?? id
  }

  async function updateOwnerTeam(selected: unknown) {
    if (!canUpdatePipeline.value) return
    const raw = typeof selected === 'string' ? selected : ''
    const val = raw === '' ? null : raw
    ownerTeamInput.value = raw
    ownerTeamUpdateError.value = null
    ownerTeamStatus.value = null
    try {
      const { data, error } = await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body: { owner_team_id: val },
        signal,
      }))
      if (error) {
        ownerTeamUpdateError.value = t('views.PipelineEditorView.owner_team_update_failed', {
          error: formatApiError(error),
        })
        syncOwnerTeamFromPipeline()
        return
      }
      if (pipeline.value) (pipeline.value as { owner_team_id?: string | null }).owner_team_id = val
      const rebind = Boolean((data as { connector_rebind_required?: boolean } | undefined)?.connector_rebind_required)
      ownerTeamStatus.value = val
        ? t('views.PipelineEditorView.owner_team_set', { label: ownerTeamLabelForId(val) })
        : t('views.PipelineEditorView.owner_team_cleared')
      if (rebind) {
        ownerTeamStatus.value += ' ' + t('views.PipelineEditorView.owner_team_rebind_required')
      }
    } catch (e: unknown) {
      ownerTeamUpdateError.value = t('views.PipelineEditorView.owner_team_update_failed', {
        error: formatApiError(e),
      })
      syncOwnerTeamFromPipeline()
    }
  }

  return {
    maxDurationInput,
    updateMaxDuration,
    circuitBreakerInput,
    resettingCircuitBreaker,
    canResetCircuitBreaker,
    updateCircuitBreakerThreshold,
    resetCircuitBreaker,
    maxAutonomyInput,
    maxAutonomyOptions,
    updateMaxAutonomyLevel,
    hitlReviewWindowInput,
    updateHitlReviewWindow,
    syncHitlReviewWindowFromPipeline,
    queueTimeoutInput,
    updateQueueTimeout,
    syncQueueTimeoutFromPipeline,
    queuePriorityInput,
    queuePriorityBandName,
    updateQueuePriority,
    syncQueuePriorityFromPipeline,
    ownerTeamInput,
    ownerTeamSelectOptions,
    ownerTeamError,
    ownerTeamStatus,
    teamNamesById,
    syncOwnerTeamFromPipeline,
    loadOwnerTeamsIfEntitled,
    updateOwnerTeam,
  }
}

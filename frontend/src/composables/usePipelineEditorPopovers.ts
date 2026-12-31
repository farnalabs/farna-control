import { computed, nextTick, onBeforeUnmount, ref, watch, type ComputedRef, type Ref } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../components/ui/Button.vue'
import { api } from '../lib/api/client'
import { formatApiError, throwOnError } from '../lib/api/formatError'
import { withTimeout } from '../lib/requestTimeout'
import { formatCompactDuration, worstCaseForEvent, type WorstCase } from '../lib/worstCase'
import type { EditorNode, PipelineRecord } from '../views/pipelineEditorTypes'
import {
  AUTONOMY_PANEL_METRICS,
  RETRY_POLICY_PANEL_METRICS,
  SAVE_AS_DROPDOWN_METRICS,
  anchoredPopoverStyle,
} from './overlayPanelPosition'
import {
  coverageFromStored,
  maxRetriesFromStored,
  retryPolicyOptions,
  scheduleFromStored,
} from './pipelineRetryPolicy'
import type { PipelineRetryPolicySource, RetryPolicy } from './pipelineRetryPolicy'
import { trapTabInElement } from './useFocusTrap'

type ButtonInstance = InstanceType<typeof Button>

export interface UsePipelineEditorPopoversOptions {
  pipelineId: string
  pipeline: Ref<PipelineRecord | null | undefined>
  selectedNodeData: Ref<EditorNode | null>
  canUpdatePipeline: ComputedRef<boolean>
  loadPipeline: () => Promise<void>
  saveGraphError: Ref<string | null>
}

export function usePipelineEditorPopovers({
  pipelineId,
  pipeline,
  selectedNodeData,
  canUpdatePipeline,
  loadPipeline,
  saveGraphError,
}: UsePipelineEditorPopoversOptions) {
  const { t } = useI18n()

  const showSaveAsDropdown = ref(false)
  const saveAsDropdownTriggerRef = ref<ButtonInstance | null>(null)
  const saveAsDropdownRef = ref<HTMLElement | null>(null)
  const saveAsDropdownStyle = ref<Record<string, string>>({})

  const retryPolicyOpen = ref(false)
  const retryPolicySaving = ref(false)
  const retryPolicyMode = ref<'all' | 'specific'>('all')
  const retryPolicyEvents = ref<string[]>([])
  const retryPolicyMaxRetries = ref(0)
  const retryPolicyDelaySeconds = ref(45)
  const retryPolicyMultiplier = ref(2)
  const retryPolicyScheduleWarning = ref<string | null>(null)
  const retryPolicyLegacyBackoff = ref<number | undefined>(undefined)
  const retryPolicyError = ref<string | null>(null)
  const retryPolicyToggleRef = ref<ButtonInstance | null>(null)
  const retryPolicyPanelRef = ref<HTMLElement | null>(null)
  const retryPolicyPanelStyle = ref<Record<string, string>>({})
  const retryPolicyToggleId = 'pipeline-editor-retry-policy-toggle'
  const retryPolicyPanelId = 'pipeline-editor-retry-policy-panel'

  function positionRetryPolicyPanel() {
    retryPolicyPanelStyle.value = anchoredPopoverStyle(
      retryPolicyToggleRef.value?.el ?? null,
      RETRY_POLICY_PANEL_METRICS.widthPx,
    )
  }

  function bindRetryPolicyPositioning() {
    document.addEventListener('scroll', positionRetryPolicyPanel, { capture: true, passive: true })
    window.addEventListener('resize', positionRetryPolicyPanel, { passive: true })
  }

  function unbindRetryPolicyPositioning() {
    document.removeEventListener('scroll', positionRetryPolicyPanel, true)
    window.removeEventListener('resize', positionRetryPolicyPanel)
  }
  const retryEventOptions = computed(() =>
    retryPolicyOptions.map((opt) => ({
      value: opt.value,
      label: t(opt.labelKey),
      testid: `pipeline-editor-retry-event-${opt.value}`,
    })),
  )

  const retryPolicyNoRetriesWarning = computed(() => {
    const max = Number(retryPolicyMaxRetries.value) || 0
    if (retryPolicyMode.value === 'specific' && retryPolicyEvents.value.length === 0) {
      return t('views.PipelineEditorView.retry_policy_warning_no_events')
    }
    if (max === 0) {
      return t('views.PipelineEditorView.retry_policy_warning_no_max')
    }
    return null
  })

  const retryPolicySaveBlocked = computed(
    () => retryPolicyMode.value === 'specific' && retryPolicyEvents.value.length === 0,
  )

  const storedPipelineRetryPolicy = computed<Record<string, unknown> | null>(() => {
    const policy = (pipeline.value as PipelineRetryPolicySource | null)?.retry_policy
    return policy && typeof policy === 'object' && !Array.isArray(policy)
      ? (policy as Record<string, unknown>)
      : null
  })

  const draftRetryPolicy = computed<Record<string, unknown>>(() => {
    const draft: Record<string, unknown> = {
      max_retries: Number(retryPolicyMaxRetries.value) || 0,
    }
    if (retryPolicyMode.value === 'specific') draft.on = [...retryPolicyEvents.value]
    return draft
  })

  const effectiveRetryPolicyForWorstCase = computed<Record<string, unknown> | null>(() =>
    retryPolicyOpen.value ? draftRetryPolicy.value : storedPipelineRetryPolicy.value,
  )

  const worstCaseTimeoutSeconds = computed<number | null>(() => {
    const nodeTimeout = Number(selectedNodeData.value?.timeout_seconds)
    if (Number.isFinite(nodeTimeout) && nodeTimeout > 0) return nodeTimeout
    const defaultTimeout = Number((pipeline.value as { node_timeout_seconds?: number | null } | null)?.node_timeout_seconds)
    return Number.isFinite(defaultTimeout) && defaultTimeout > 0 ? defaultTimeout : null
  })

  const retryPanelWorstCase = computed<WorstCase | null>(() =>
    worstCaseForEvent(effectiveRetryPolicyForWorstCase.value, worstCaseTimeoutSeconds.value, 'timeout'),
  )

  const selectedNodeWorstCase = computed<WorstCase | null>(() =>
    worstCaseForEvent(
      effectiveRetryPolicyForWorstCase.value,
      Number(selectedNodeData.value?.timeout_seconds) > 0
        ? Number(selectedNodeData.value?.timeout_seconds)
        : worstCaseTimeoutSeconds.value,
      'timeout',
    ),
  )

  function worstCaseText(worstCase: WorstCase): string {
    return t('views.PipelineEditorView.worst_case', {
      count: worstCase.attempts,
      timeout: formatCompactDuration(worstCase.timeoutSeconds),
      total: formatCompactDuration(worstCase.totalSeconds),
    })
  }

  function syncRetryPolicyFromPipeline() {
    const rp = (pipeline.value as PipelineRetryPolicySource | null)?.retry_policy
    retryPolicyScheduleWarning.value = null
    if (rp && typeof rp === 'object' && !Array.isArray(rp)) {
      const coverage = coverageFromStored(rp)
      retryPolicyMode.value = coverage.mode
      retryPolicyEvents.value = coverage.events
      retryPolicyMaxRetries.value = maxRetriesFromStored(rp)

      const legacyBackoff = (rp as Record<string, unknown>).backoff
      retryPolicyLegacyBackoff.value =
        typeof legacyBackoff === 'number' && Number.isFinite(legacyBackoff) ? legacyBackoff : undefined

      const schedule = scheduleFromStored(rp)
      retryPolicyDelaySeconds.value = schedule.delay
      retryPolicyMultiplier.value = schedule.multiplier
      if (schedule.clamped) {
        retryPolicyScheduleWarning.value = t('views.PipelineEditorView.retry_policy_schedule_clamped_warning')
      }
    } else {
      retryPolicyMode.value = 'all'
      retryPolicyEvents.value = []
      retryPolicyMaxRetries.value = 0
      retryPolicyLegacyBackoff.value = undefined
      retryPolicyDelaySeconds.value = 45
      retryPolicyMultiplier.value = 2
    }
    retryPolicyError.value = null
  }

  function toggleRetryPolicy() {
    if (retryPolicyOpen.value) {
      retryPolicyOpen.value = false
      retryPolicyToggleRef.value?.focus()
      return
    }
    syncRetryPolicyFromPipeline()
    positionRetryPolicyPanel()
    retryPolicyOpen.value = true
    nextTick(() => {
      retryPolicyPanelRef.value?.focus()
    })
  }

  function closeRetryPolicy() {
    retryPolicyOpen.value = false
    retryPolicyToggleRef.value?.focus()
  }

  function onRetryPolicyKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && retryPolicyOpen.value) {
      event.preventDefault()
      closeRetryPolicy()
      return
    }
    if (retryPolicyOpen.value && event.key === 'Tab') {
      trapTabInElement(event, retryPolicyPanelRef.value)
    }
  }

  watch(retryPolicyOpen, (open) => {
    if (open) {
      document.addEventListener('keydown', onRetryPolicyKeydown)
      bindRetryPolicyPositioning()
    } else {
      document.removeEventListener('keydown', onRetryPolicyKeydown)
      unbindRetryPolicyPositioning()
    }
  })

  onBeforeUnmount(() => {
    document.removeEventListener('keydown', onRetryPolicyKeydown)
    unbindRetryPolicyPositioning()
  })

  const autonomyPanelDialogId = 'pipeline-editor-autonomy-panel-dialog'
  const autonomyPanelOpen = ref(false)
  const autonomyPanelToggleRef = ref<ButtonInstance | null>(null)
  const autonomyPanelDialogRef = ref<HTMLDialogElement | null>(null)
  const autonomyPanelStyle = ref<Record<string, string>>({})

  function positionAutonomyPanel() {
    autonomyPanelStyle.value = anchoredPopoverStyle(
      autonomyPanelToggleRef.value?.el ?? null,
      AUTONOMY_PANEL_METRICS.widthPx,
    )
  }

  function bindAutonomyPanelPositioning() {
    document.addEventListener('scroll', positionAutonomyPanel, { capture: true, passive: true })
    window.addEventListener('resize', positionAutonomyPanel, { passive: true })
  }

  function unbindAutonomyPanelPositioning() {
    document.removeEventListener('scroll', positionAutonomyPanel, true)
    window.removeEventListener('resize', positionAutonomyPanel)
  }

  function toggleAutonomyPanel() {
    if (autonomyPanelOpen.value) {
      autonomyPanelOpen.value = false
      autonomyPanelToggleRef.value?.focus()
      return
    }
    positionAutonomyPanel()
    autonomyPanelOpen.value = true
    nextTick(() => {
      autonomyPanelDialogRef.value?.focus()
    })
  }

  function closeAutonomyPanel() {
    autonomyPanelOpen.value = false
    autonomyPanelToggleRef.value?.focus()
  }

  function onAutonomyPanelKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && autonomyPanelOpen.value) {
      event.preventDefault()
      closeAutonomyPanel()
      return
    }
    if (autonomyPanelOpen.value && event.key === 'Tab') {
      trapTabInElement(event, autonomyPanelDialogRef.value)
    }
  }

  watch(autonomyPanelOpen, (open) => {
    if (open) {
      document.addEventListener('keydown', onAutonomyPanelKeydown)
      bindAutonomyPanelPositioning()
    } else {
      document.removeEventListener('keydown', onAutonomyPanelKeydown)
      unbindAutonomyPanelPositioning()
    }
  })

  onBeforeUnmount(() => {
    document.removeEventListener('keydown', onAutonomyPanelKeydown)
    unbindAutonomyPanelPositioning()
  })

  function positionSaveAsDropdown() {
    saveAsDropdownStyle.value = anchoredPopoverStyle(
      saveAsDropdownTriggerRef.value?.el ?? null,
      SAVE_AS_DROPDOWN_METRICS.widthPx,
      'left',
    )
  }

  function bindSaveAsDropdownPositioning() {
    document.addEventListener('scroll', positionSaveAsDropdown, { capture: true, passive: true })
    window.addEventListener('resize', positionSaveAsDropdown, { passive: true })
  }

  function unbindSaveAsDropdownPositioning() {
    document.removeEventListener('scroll', positionSaveAsDropdown, true)
    window.removeEventListener('resize', positionSaveAsDropdown)
  }

  function toggleSaveAsDropdown() {
    if (showSaveAsDropdown.value) {
      closeSaveAsDropdown()
      return
    }
    positionSaveAsDropdown()
    showSaveAsDropdown.value = true
    nextTick(() => saveAsDropdownRef.value?.querySelector<HTMLElement>('[role="menuitem"]')?.focus())
  }

  function closeSaveAsDropdown() {
    showSaveAsDropdown.value = false
    saveAsDropdownTriggerRef.value?.focus()
  }

  function onSaveAsDropdownKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && showSaveAsDropdown.value) {
      event.preventDefault()
      closeSaveAsDropdown()
    }
  }

  watch(showSaveAsDropdown, (open) => {
    if (open) {
      document.addEventListener('keydown', onSaveAsDropdownKeydown)
      bindSaveAsDropdownPositioning()
    } else {
      document.removeEventListener('keydown', onSaveAsDropdownKeydown)
      unbindSaveAsDropdownPositioning()
    }
  })

  onBeforeUnmount(() => {
    document.removeEventListener('keydown', onSaveAsDropdownKeydown)
    unbindSaveAsDropdownPositioning()
  })

  async function onAutonomyChanged() {
    await loadPipeline()
  }

  async function saveRetryPolicy() {
    if (!canUpdatePipeline.value) return
    if (retryPolicySaving.value) return
    retryPolicyError.value = null
    const max = Math.min(5, Math.max(0, Number(retryPolicyMaxRetries.value) || 0))
    const granular = retryPolicyMode.value === 'specific'
    const on = [...retryPolicyEvents.value]
    if (granular && on.length === 0) {
      retryPolicyError.value = t('views.PipelineEditorView.retry_policy_warning_no_events')
      return
    }
    if (granular && on.length > 0 && max === 0) {
      retryPolicyError.value = t('views.PipelineEditorView.retry_policy_warning_no_max')
      return
    }
    const delay = Math.min(300, Math.max(1, Math.round(Number(retryPolicyDelaySeconds.value) || 0)))
    const multiplier = Math.min(10, Math.max(1, Number(retryPolicyMultiplier.value) || 0))
    const policy: RetryPolicy = { max_retries: max }
    if (granular) {
      policy.on = on
    }
    if (retryPolicyLegacyBackoff.value !== undefined) {
      policy.backoff = retryPolicyLegacyBackoff.value
    }
    policy.backoff_schedule = { delay_seconds: delay, multiplier }
    const body: { retry_policy: RetryPolicy } = {
      retry_policy: policy,
    }
    retryPolicySaving.value = true
    try {
      throwOnError(await withTimeout((signal) => api.PATCH('/api/v1/pipelines/{pipeline_id}', {
        params: { path: { pipeline_id: pipelineId } },
        body,
        signal,
      })))
      await loadPipeline()
      retryPolicyOpen.value = false
      retryPolicyToggleRef.value?.focus()
      saveGraphError.value = null
    } catch (e) {
      retryPolicyError.value = `${t('views.PipelineEditorView.retry_policy_update_failed')}${formatApiError(e)}`
    } finally {
      retryPolicySaving.value = false
    }
  }

  return {
    anchoredPopoverStyle,
    showSaveAsDropdown,
    saveAsDropdownTriggerRef,
    saveAsDropdownRef,
    saveAsDropdownStyle,
    retryPolicyOpen,
    retryPolicySaving,
    retryPolicyMode,
    retryPolicyEvents,
    retryPolicyMaxRetries,
    retryPolicyDelaySeconds,
    retryPolicyMultiplier,
    retryPolicyScheduleWarning,
    retryPolicyError,
    retryPolicyToggleRef,
    retryPolicyPanelRef,
    retryPolicyPanelStyle,
    retryPolicyToggleId,
    retryPolicyPanelId,
    positionRetryPolicyPanel,
    retryEventOptions,
    retryPolicyNoRetriesWarning,
    retryPolicySaveBlocked,
    storedPipelineRetryPolicy,
    worstCaseTimeoutSeconds,
    retryPanelWorstCase,
    selectedNodeWorstCase,
    worstCaseText,
    syncRetryPolicyFromPipeline,
    toggleRetryPolicy,
    closeRetryPolicy,
    onRetryPolicyKeydown,
    autonomyPanelDialogId,
    autonomyPanelOpen,
    autonomyPanelToggleRef,
    autonomyPanelDialogRef,
    autonomyPanelStyle,
    toggleAutonomyPanel,
    closeAutonomyPanel,
    onAutonomyPanelKeydown,
    toggleSaveAsDropdown,
    onAutonomyChanged,
    saveRetryPolicy,
  }
}

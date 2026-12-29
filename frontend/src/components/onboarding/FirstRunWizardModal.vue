<template>
  <ModalDialog
    v-model:visible="visible"
    :id="dialogId"
    :modal="true"
    :closable="false"
    :dismissable-mask="!closeBlocked"
    :close-on-escape="!closeBlocked"
    :style="{ width: '46rem', maxWidth: '95vw' }"
    class="first-run-wizard-dialog"
    data-testid="first-run-wizard-dialog"
  >
    <template #header>
      <CardHeader
        :id="`${dialogId}_header`"
        ref="headingRef"
        :title="headingText"
        :description="screen === 'action' ? $t('components.onboarding.FirstRunWizard.subtitle') : undefined"
        heading-level="h2"
        class="w-full outline-none"
        data-testid="first-run-wizard-heading"
        tabindex="-1"
      >
        <template #actions>
          <Button
            variant="secondary-text"
            size="sm"
            type="button"
            :disabled="closeBlocked"
            :aria-label="$t('common.close')"
            data-testid="first-run-wizard-close"
            @click="requestClose"
          >
            {{ $t('common.close') }}
          </Button>
        </template>
      </CardHeader>
    </template>

    <div v-if="store.open" class="first-run-wizard-content space-y-4">
      <output aria-live="polite" data-testid="first-run-wizard-status-announcer" class="sr-only">{{ politeStatus }}</output>
      <p role="alert" aria-live="assertive" data-testid="first-run-wizard-error-announcer" class="sr-only">{{ assertiveError }}</p>

      <FirstRunWizardGoalStep
        v-if="screen === 'goal'"
        ref="goalStepRef"
        :runnable-goals="normalizedRunnableGoals"
        :recommended-goal="recommendedGoal"
        :initial-goal="store.selectedGoal"
        @continue="handleGoalContinue"
      />
      <FirstRunWizardActionScreen
        v-else-if="screen === 'action'"
        v-model:spec="spec"
        :runner-readiness="runnerReadiness"
        :dismissing="store.dismissing"
        :dismiss-error="store.error"
        :goal="store.selectedGoal"
        :source-selection="store.selectedSource"
        @run="handleRun"
        @dismiss="handleDismiss"
        @update:saving="formSaving = $event"
        @update:error="actionError = $event"
        @source-change="store.setSelectedSource($event)"
      />
      <FirstRunWizardResultScreen
        v-else
        :phase="phase"
        :error="runError"
        :missing-workflow="missingWorkflow"
        :run-id="runId"
        :run-record="runRecord"
        :run-io="runResult"
        :run-audit="runAudit"
        :run-audit-error="runAuditError"
        :run-checks="runChecks"
        :run-checks-error="runChecksError"
        :readiness-runnable="readinessRunnable"
        :readiness-unmet="readiness?.unmet ?? []"
        :pipeline-id="pipelineId"
        :pipeline-name="pipelineName"
        :model-backend-name="modelBackendName"
        :runner-readiness="runnerReadiness"
        :runner-rechecking="store.loading"
        :available-jobs="normalizedRunnableGoals"
        :system-maps-available="systemMapsAvailable"
        :dismissing="store.dismissing"
        :dismiss-error="store.error"
        @retry="handleRetry"
        @retry-audit="handleRetryAudit"
        @retry-checks="handleRetryChecks"
        @navigate="handleNavigate"
        @recheck-runner="handleRecheckRunner"
        @change-setup="handleChangeSetup"
        @dismiss="handleDismiss"
        @start-job="handleStartJob"
        @fix-review="handleFixReview"
      />
    </div>
  </ModalDialog>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch, type ComponentPublicInstance } from 'vue'
import { useI18n } from 'vue-i18n'
import Button from '../ui/Button.vue'
import CardHeader from '../ui/CardHeader.vue'
import ModalDialog from '../shared/ModalDialog.vue'
import FirstRunWizardActionScreen from './FirstRunWizardActionScreen.vue'
import FirstRunWizardGoalStep from './FirstRunWizardGoalStep.vue'
import FirstRunWizardResultScreen from './FirstRunWizardResultScreen.vue'
import { useFirstRun } from '../../composables/useFirstRun'
import {
  ONBOARDING_GOAL_STEP_ENABLED,
  normalizeRunnableGoals,
  recommendedFirstRunGoal,
  useFirstRunOnboardingStore,
  type FirstRunGoal,
} from '../../stores/onboardingFirstRun'
import { usePlanStore } from '../../stores/planStore'
import { resolveSystemMapsReleased } from '../../stores/systemMaps'
import { isDemoSession } from '../../lib/api/auth'
import {
  deriveResultState,
  isSystemMapsAvailable,
  resolveFailureReason,
  type OnboardingFixReviewRequest,
  type ResolvedPostedReview,
} from './onboardingOutcome'

const props = withDefaults(defineProps<{
  /**
   * The single gate for the outcome-first goal step. Defaults to the exported
   * flag so production stays on the existing action flow until the Source,
   * Model, Runner and Result steps are runnable.
   */
  goalStepEnabled?: boolean
  /** Goals whose follow-on step and job are runnable in the shipped UI. */
  runnableGoals?: FirstRunGoal[]
  /** Whether a codebase source is connected and readable. */
  sourceRunnable?: boolean
}>(), {
  goalStepEnabled: undefined,
  runnableGoals: () => [],
  sourceRunnable: false,
})

const emit = defineEmits<{
  (e: 'goal-continue', goal: FirstRunGoal): void
  (e: 'fix-review', request: OnboardingFixReviewRequest): void
}>()

const dialogId = useId()
const { t } = useI18n()
const store = useFirstRunOnboardingStore()
const planStore = usePlanStore()

const {
  phase,
  error: runError,
  missingWorkflow,
  readiness,
  readinessRunnable,
  runId,
  runRecord,
  runResult,
  runAudit,
  runAuditError,
  runChecks,
  runChecksError,
  pipelineId,
  pipelineName,
  startFirstRun,
  loadRunAudit,
  loadRunChecks,
  reset,
  dispose,
} = useFirstRun()

const spec = ref(t('components.onboarding.FirstRunWizard.default_spec'))
const started = ref(false)
const goalChosen = ref(false)
const modelBackendId = ref<string | null>(null)
const modelBackendName = ref<string | null>(null)
const formSaving = ref(false)
const actionError = ref<string | null>(null)
const politeStatus = ref('')
const assertiveError = ref('')
const headingRef = ref<ComponentPublicInstance | null>(null)
const goalStepRef = ref<InstanceType<typeof FirstRunWizardGoalStep> | null>(null)
let previousFocus: HTMLElement | null = null

const goalStepActive = computed(() => props.goalStepEnabled ?? ONBOARDING_GOAL_STEP_ENABLED)
const normalizedRunnableGoals = computed(() => normalizeRunnableGoals(props.runnableGoals))
const recommendedGoal = computed(() =>
  recommendedFirstRunGoal({
    runnableGoals: normalizedRunnableGoals.value,
    sourceRunnable: props.sourceRunnable === true,
    runnerRunnable: store.runnerReadiness?.state === 'ready',
  }),
)

const screen = computed<'goal' | 'action' | 'result'>(() => {
  if (started.value) return 'result'
  if (goalStepActive.value && !goalChosen.value && normalizedRunnableGoals.value.length > 0) return 'goal'
  return 'action'
})

const headingText = computed(() =>
  screen.value === 'result'
    ? t('components.onboarding.FirstRunWizard.result_title')
    : t('components.onboarding.FirstRunWizard.title'),
)

const runnerReadiness = computed(() => store.readiness?.runner_readiness ?? null)

const systemMapsReadFeatureEnabled = computed(
  () => planStore.loaded && planStore.featureEnabled('system_maps_read'),
)
const systemMapsAvailable = computed(() => isSystemMapsAvailable({
  planLoaded: planStore.loaded,
  featureEnabled: planStore.featureEnabled('system_maps_read'),
  released: resolveSystemMapsReleased({
    devMode: planStore.devMode,
    demoSession: isDemoSession(),
  }),
  permissions: planStore.userPermissions,
}))

watch(systemMapsReadFeatureEnabled, (enabled) => {
  // FAR-3642: SidebarNav (via useNavVisibilityContext) already resolves the
  // caller's permissions at mount. Only ask when nothing has settled yet, so a
  // default-enabled instance does not issue a redundant permissions call on
  // the first plan load.
  if (enabled && planStore.permissionsSource === 'none') void planStore.fetchPermissions()
}, { immediate: true })

const closeBlocked = computed(
  () => formSaving.value || store.dismissing || phase.value === 'creating',
)

const visible = computed({
  get: () => store.open,
  set: () => {
    requestClose()
  },
})

function focusHeading(): void {
  const element = headingRef.value?.$el as HTMLElement | undefined
  element?.focus()
}

function focusScreenHeading(): void {
  if (screen.value === 'goal') {
    goalStepRef.value?.focusHeading()
    return
  }
  focusHeading()
}

function requestClose(): void {
  if (closeBlocked.value) return
  store.close()
}

function onDocumentKeydown(event: KeyboardEvent): void {
  if (!store.open) return
  if (event.key !== 'Escape' && event.code !== 'Escape') return
  if (closeBlocked.value) return
  event.preventDefault()
  requestClose()
}

function handleRun(payload: { modelBackendId: string | null; modelBackendName: string | null }): void {
  modelBackendId.value = payload.modelBackendId
  modelBackendName.value = payload.modelBackendName
  started.value = true
  void startFirstRun(spec.value, payload.modelBackendId)
}

function handleGoalContinue(goal: FirstRunGoal): void {
  store.setSelectedGoal(goal)
  goalChosen.value = true
  emit('goal-continue', goal)
}

function handleRetry(): void {
  void startFirstRun(spec.value, modelBackendId.value)
}

function handleRetryAudit(): void {
  if (runId.value) void loadRunAudit(runId.value)
}

function handleRetryChecks(): void {
  if (runId.value) void loadRunChecks(runId.value)
}

function handleDismiss(): void {
  void store.dismiss()
}

function handleNavigate(): void {
  store.close()
}

function handleChangeSetup(): void {
  started.value = false
}

function handleStartJob(goal: FirstRunGoal): void {
  started.value = false
  goalChosen.value = true
  store.setSelectedGoal(goal)
  emit('goal-continue', goal)
}

function handleFixReview(review: ResolvedPostedReview | null = null): void {
  started.value = false
  goalChosen.value = true
  store.setSelectedGoal('deliver_ticket')
  emit('fix-review', {
    intent: 'fix_review',
    goal: 'deliver_ticket',
    review,
  })
}

function handleRecheckRunner(): void {
  void store.recheckRunner()
}

function computePoliteStatus(): string {
  if (screen.value === 'goal') {
    return t('components.onboarding.FirstRunWizard.goal_announce')
  }
  if (screen.value === 'action') {
    return t('components.onboarding.FirstRunWizard.announce_action')
  }
  switch (phase.value) {
    case 'creating':
      return t('components.onboarding.FirstRunWizard.announce_creating')
    case 'running':
      return runRecord.value?.status === 'pending'
        ? t('components.onboarding.FirstRunWizard.announce_queued')
        : t('components.onboarding.FirstRunWizard.announce_running', {
          status: runRecord.value?.status ?? t('views.OnboardingWizard.first_run_unknown'),
        })
    case 'handed_off':
      return t('components.onboarding.FirstRunWizard.announce_handoff')
    case 'done':
      return t('components.onboarding.FirstRunWizard.announce_done', {
        status: runRecord.value?.status ?? t('views.OnboardingWizard.first_run_unknown'),
      })
    case 'error':
      return t('components.onboarding.FirstRunWizard.announce_error')
    default:
      return t('components.onboarding.FirstRunWizard.announce_result')
  }
}

const outcomeState = computed(() => deriveResultState(phase.value, runRecord.value?.status))

function resolveOutcomeFailureReason(): string {
  const readinessUnmet = readiness.value?.unmet ?? []
  return resolveFailureReason({
    phase: phase.value,
    error: runError.value,
    missingWorkflow: missingWorkflow.value,
    readinessMessage: readinessUnmet.length > 0
      ? t('components.onboarding.FirstRunWizard.readiness_blocked', {
        requirements: readinessUnmet.map(requirement => requirement.detail).join('; '),
      })
      : null,
    run: runRecord.value,
    workflowMissingText: t('views.OnboardingWizard.first_run_workflow_missing'),
    phaseFailureText: t('views.OnboardingWizard.first_run_failed'),
    genericFailureText: t('components.onboarding.FirstRunWizard.failure_generic'),
  })
}

function computeAssertiveError(): string {
  if (screen.value === 'goal') return store.error ?? ''
  if (screen.value === 'action') return store.error ?? actionError.value ?? ''
  if (outcomeState.value === 'failed') return resolveOutcomeFailureReason()
  return store.error ?? ''
}

watch(
  () => store.open,
  async (isOpen) => {
    if (isOpen) {
      previousFocus = document.activeElement as HTMLElement | null
      started.value = false
      goalChosen.value = false
      store.setSelectedGoal(null)
      store.setSelectedSource(null)
      modelBackendId.value = null
      modelBackendName.value = null
      formSaving.value = false
      actionError.value = null
      spec.value = t('components.onboarding.FirstRunWizard.default_spec')
      await nextTick()
      focusScreenHeading()
      return
    }
    reset()
    started.value = false
    goalChosen.value = false
    store.setSelectedGoal(null)
    store.setSelectedSource(null)
    modelBackendId.value = null
    modelBackendName.value = null
    formSaving.value = false
    actionError.value = null
    await nextTick()
    if (previousFocus?.isConnected) previousFocus.focus()
    previousFocus = null
  },
)

watch(screen, async (next, previous) => {
  if (!store.open || next === previous) return
  await nextTick()
  focusScreenHeading()
})

watch(
  () => [
    store.open,
    screen.value,
    phase.value,
    runRecord.value?.status,
    runRecord.value?.error_detail,
    runRecord.value?.error_code,
    store.error,
    actionError.value,
    runError.value,
    missingWorkflow.value,
    readiness.value,
  ] as const,
  async () => {
    if (!store.open) {
      politeStatus.value = ''
      assertiveError.value = ''
      return
    }
    await nextTick()
    politeStatus.value = computePoliteStatus()
    assertiveError.value = computeAssertiveError()
  },
  { immediate: true },
)

onMounted(() => {
  document.addEventListener('keydown', onDocumentKeydown)
  void store.load()
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onDocumentKeydown)
  dispose()
})
</script>

<style>
@media (prefers-reduced-motion: reduce) {
  .first-run-wizard-dialog,
  .first-run-wizard-dialog * {
    animation: none !important;
    transition: none !important;
    scroll-behavior: auto !important;
  }
}
</style>

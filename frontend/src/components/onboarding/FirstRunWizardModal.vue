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

      <FirstRunWizardActionScreen
        v-if="screen === 'action'"
        v-model:spec="spec"
        :model-backend-configured="modelBackendConfigured"
        :runner-readiness="runnerReadiness"
        :dismissing="store.dismissing"
        :dismiss-error="store.error"
        @run="handleRun"
        @dismiss="handleDismiss"
        @update:saving="formSaving = $event"
        @update:error="actionError = $event"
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
        @retry="handleRetry"
        @retry-audit="handleRetryAudit"
        @retry-checks="handleRetryChecks"
        @navigate="handleNavigate"
        @recheck-runner="handleRecheckRunner"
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
import FirstRunWizardResultScreen from './FirstRunWizardResultScreen.vue'
import { useFirstRun } from '../../composables/useFirstRun'
import { useFirstRunOnboardingStore } from '../../stores/onboardingFirstRun'

const dialogId = useId()
const { t } = useI18n()
const store = useFirstRunOnboardingStore()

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
const modelBackendName = ref<string | null>(null)
const formSaving = ref(false)
const actionError = ref<string | null>(null)
const politeStatus = ref('')
const assertiveError = ref('')
const headingRef = ref<ComponentPublicInstance | null>(null)
let previousFocus: HTMLElement | null = null

const screen = computed<'action' | 'result'>(() => (started.value ? 'result' : 'action'))

const headingText = computed(() =>
  screen.value === 'action'
    ? t('components.onboarding.FirstRunWizard.title')
    : t('components.onboarding.FirstRunWizard.result_title'),
)

const modelBackendConfigured = computed(() => store.readiness?.model_backend_configured === true)
const runnerReadiness = computed(() => store.readiness?.runner_readiness ?? null)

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

function handleRun(payload: { modelBackendName: string | null }): void {
  modelBackendName.value = payload.modelBackendName
  started.value = true
  void startFirstRun(spec.value)
}

function handleRetry(): void {
  void startFirstRun(spec.value)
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

function handleRecheckRunner(): void {
  void store.recheckRunner()
}

function computePoliteStatus(): string {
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

function computeAssertiveError(): string {
  if (screen.value === 'action') return store.error ?? actionError.value ?? ''
  if (phase.value === 'error') {
    if (missingWorkflow.value) return t('views.OnboardingWizard.first_run_workflow_missing')
    if ((readiness.value?.unmet ?? []).length > 0) {
      return t('components.onboarding.FirstRunWizard.readiness_blocked', {
        requirements: (readiness.value?.unmet ?? []).map(requirement => requirement.detail).join('; '),
      })
    }
    return runError.value ?? t('views.OnboardingWizard.first_run_failed')
  }
  if (phase.value === 'done' && runRecord.value?.status === 'failed') {
    return (
      runRecord.value.error_detail
      || runRecord.value.error_code
      || t('components.onboarding.FirstRunWizard.failure_generic')
    )
  }
  return store.error ?? ''
}

watch(
  () => store.open,
  async (isOpen) => {
    if (isOpen) {
      previousFocus = document.activeElement as HTMLElement | null
      started.value = false
      modelBackendName.value = null
      formSaving.value = false
      actionError.value = null
      spec.value = t('components.onboarding.FirstRunWizard.default_spec')
      await nextTick()
      focusHeading()
      return
    }
    reset()
    started.value = false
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
  focusHeading()
})

watch(
  () => [
    store.open,
    screen.value,
    phase.value,
    runRecord.value?.status,
    store.error,
    actionError.value,
    runError.value,
    missingWorkflow.value,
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

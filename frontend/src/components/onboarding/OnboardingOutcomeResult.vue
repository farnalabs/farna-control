<template>
  <div class="space-y-4" data-testid="first-run-wizard-outcome">
    <DataCard
      v-if="state === 'running'"
      padding="md"
      variant="muted"
      class="space-y-2"
      data-testid="first-run-wizard-live-status"
    >
      <p class="text-sm font-medium">{{ liveText }}</p>
      <router-link
        v-if="runId"
        :to="{ name: 'run-detail', params: { id: runId } }"
        data-testid="first-run-wizard-live-open-run"
        class="text-sm text-primary-text underline"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.open_live_run') }}
      </router-link>
    </DataCard>

    <Notice
      v-else-if="state === 'awaiting_human'"
      variant="info"
      :icon="false"
      class="space-y-2"
      data-testid="first-run-wizard-awaiting-human"
    >
      <p class="text-sm font-medium">{{ $t('components.onboarding.FirstRunWizard.awaiting_human_title') }}</p>
      <p class="text-sm">{{ $t('components.onboarding.FirstRunWizard.awaiting_human_body') }}</p>
      <p class="text-sm">
        <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_status_label') }}:</span>
        <span data-testid="first-run-wizard-live-status">{{ firstRunStatusLabel }}</span>
      </p>
      <router-link
        v-if="runId"
        :to="{ name: 'run-detail', params: { id: runId } }"
        data-testid="first-run-wizard-awaiting-human-open-run"
        class="inline-block text-sm text-primary-text underline"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.open_run') }}
      </router-link>
    </Notice>

    <Notice
      v-else-if="state === 'handed_off'"
      variant="warning"
      :icon="false"
      class="space-y-2"
      data-testid="first-run-wizard-handoff"
    >
      <p class="text-sm font-medium">{{ $t('views.OnboardingWizard.first_run_handoff_title') }}</p>
      <p class="text-sm">{{ $t('views.OnboardingWizard.first_run_handoff_body') }}</p>
      <p class="text-sm">
        <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_status_label') }}:</span>
        <span data-testid="first-run-wizard-live-status">{{ firstRunStatusLabel }}</span>
      </p>
      <router-link
        v-if="runId"
        :to="{ name: 'run-detail', params: { id: runId } }"
        data-testid="first-run-wizard-handoff-open-run"
        class="inline-block text-sm text-primary-text underline"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.open_live_run') }}
      </router-link>
    </Notice>

    <Notice
      v-else-if="state === 'failed'"
      variant="warning"
      :icon="false"
      class="space-y-3"
      data-testid="first-run-wizard-failure"
    >
      <p class="font-medium text-warning-text">{{ $t('views.OnboardingWizard.first_run_failed_title') }}</p>
      <p class="text-sm" data-testid="first-run-wizard-failure-reason">{{ failureText }}</p>
      <p v-if="lastSuccessfulStep" class="text-sm" data-testid="first-run-wizard-failure-last-step">
        <span class="font-medium">{{ $t('components.onboarding.FirstRunWizard.failure_last_step') }}:</span>
        {{ lastSuccessfulStep }}
      </p>
      <div class="flex flex-wrap items-center gap-3">
        <Button type="button" data-testid="first-run-wizard-retry" @click="emit('retry')">
          {{ $t('components.onboarding.FirstRunWizard.retry') }}
        </Button>
        <Button
          type="button"
          variant="secondary"
          data-testid="first-run-wizard-change-setup"
          @click="emit('change-setup')"
        >
          {{ $t('components.onboarding.FirstRunWizard.change_setup') }}
        </Button>
        <router-link
          v-if="runId"
          :to="{ name: 'run-detail', params: { id: runId }, hash: '#run-detail-logs' }"
          data-testid="first-run-wizard-failure-logs"
          class="text-sm text-primary-text underline"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.failure_view_logs') }}
        </router-link>
        <router-link
          :to="runId ? { name: 'run-detail', params: { id: runId } } : { name: 'runs-list' }"
          data-testid="first-run-wizard-failure-open-run"
          class="text-sm text-primary-text underline"
          @click="emit('navigate')"
        >
          {{ runId ? $t('components.onboarding.FirstRunWizard.failure_view_details') : $t('components.onboarding.FirstRunWizard.open_runs') }}
        </router-link>
      </div>
    </Notice>

    <div
      v-else
      class="rounded-lg p-4 text-sm"
      :class="summaryToneClass"
      data-testid="first-run-wizard-result-summary"
    >
      <p class="font-medium">{{ headline }}</p>
      <p class="mt-1">{{ summaryBody }}</p>
    </div>

    <OnboardingChangeFacts
      v-if="showChangeFacts"
      ref="changeFactsRef"
      :facts="changeFacts"
    />

    <div v-if="showRecord" class="space-y-3">
      <dl class="grid gap-3 sm:grid-cols-2" data-testid="first-run-wizard-evidence-row">
        <DataCard padding="sm">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_status_label') }}</dt>
          <dd class="mt-1 text-sm font-medium" data-testid="first-run-wizard-status">
            {{ firstRunStatusLabel }}
          </dd>
        </DataCard>
        <DataCard padding="sm">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_label') }}</dt>
          <dd class="mt-1 text-sm font-medium" data-testid="first-run-wizard-usage">
            <template v-if="hasUsage">
              <span v-if="costText">{{ costText }}</span>
              <span v-if="tokenCount !== null" class="text-muted-foreground"> {{ $t('views.OnboardingWizard.first_run_tokens', { count: tokenCount }) }}</span>
            </template>
            <span v-else class="text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_not_reported') }}</span>
          </dd>
        </DataCard>
        <DataCard padding="sm" class="sm:col-span-2">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_gate_label') }}</dt>
          <dd class="mt-1 space-y-1 text-sm" data-testid="first-run-wizard-checks">
            <p>
              <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_readiness_gate') }}:</span>
              {{ readinessRunnable ? $t('views.OnboardingWizard.first_run_gate_passed') : $t('views.OnboardingWizard.first_run_gate_blocked') }}
            </p>
            <p v-if="run?.gate_fired">
              <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_runtime_gate') }}:</span>
              {{ $t('views.OnboardingWizard.first_run_gate_fired') }}
            </p>
            <ul v-if="guardrailEntries.length > 0" class="list-disc space-y-1 pl-5 text-muted-foreground">
              <li v-for="[name, count] in guardrailEntries" :key="name">{{ name }}: {{ count }}</li>
            </ul>
            <p data-testid="first-run-wizard-checks-summary" class="text-muted-foreground">
              {{ checkSummaryText }}
            </p>
            <p v-if="auditEntries.length > 0" data-testid="first-run-wizard-attested-summary" class="text-muted-foreground">
              {{ $t('components.onboarding.FirstRunWizard.attested_events', { count: auditEntries.length }) }}
            </p>
          </dd>
        </DataCard>
      </dl>

      <DataCard padding="sm" class="space-y-1 text-sm">
        <div class="flex flex-wrap items-center gap-2">
          <h3 class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.output_label') }}
          </h3>
          <span
            class="rounded-full bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning-text"
            data-testid="first-run-wizard-output-provenance"
          >{{ $t('components.onboarding.FirstRunWizard.output_provenance') }}</span>
        </div>
        <p class="whitespace-pre-wrap break-words text-sm" data-testid="first-run-wizard-output">
          {{ resultPreview || $t('views.OnboardingWizard.first_run_result_not_reported') }}
        </p>
      </DataCard>

      <div
        v-if="evidenceAvailable"
        ref="evidenceSectionRef"
        data-testid="first-run-wizard-evidence"
      >
        <Disclosure
          v-model:open="evidenceOpen"
          :label="evidenceToggleLabel"
          chevron="down"
          data-testid="first-run-wizard-evidence-toggle"
          class="flex w-full items-center gap-2 rounded-lg border bg-card px-3 py-2 text-left text-sm font-medium text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <div class="mt-3">
            <slot name="evidence" />
          </div>
        </Disclosure>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import Button from '../ui/Button.vue'
import DataCard from '../ui/DataCard.vue'
import Disclosure from '../ui/Disclosure.vue'
import Notice from '../shared/Notice.vue'
import OnboardingChangeFacts from './OnboardingChangeFacts.vue'
import { useFirstRunOutcome } from '../../composables/useFirstRunOutcome'
import { captureDegradedStatusLabel } from '../../utils/runUtils'
import {
  resolveChangeFacts,
  resolveLastSuccessfulStep,
  summarizeChecks,
  type OnboardingChangeEvidence,
  type OnboardingResultState,
} from './onboardingOutcome'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunCheckResult = components['schemas']['RunCheckResultResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']

const props = withDefaults(defineProps<{
  state: OnboardingResultState
  creating?: boolean
  runId: string | null
  run: RunRecord | null
  runIo: RunIo | null
  runChecks: RunCheckResult[] | null
  runChecksError?: boolean
  runAudit?: RunAuditEntry[] | null
  failureReason?: string | null
  readinessRunnable?: boolean
  change?: OnboardingChangeEvidence | null
  showRecord?: boolean
  evidenceAvailable?: boolean
}>(), {
  creating: false,
  runChecksError: false,
  runAudit: null,
  failureReason: null,
  readinessRunnable: true,
  change: null,
  showRecord: false,
  evidenceAvailable: false,
})

const emit = defineEmits<{
  (e: 'retry'): void
  (e: 'change-setup'): void
  (e: 'navigate'): void
}>()

const { t } = useI18n()

const firstRunStatusLabel = computed(() => {
  const status = props.run?.status
  const plain = status ?? t('views.OnboardingWizard.first_run_unknown')
  return captureDegradedStatusLabel(
    plain,
    status,
    props.run?.capture_degraded,
    t('common.capture_degraded_status_label'),
  )
})

const evidenceOpen = ref(true)
const evidenceSectionRef = ref<HTMLElement | null>(null)
const changeFactsRef = ref<InstanceType<typeof OnboardingChangeFacts> | null>(null)

const {
  costText,
  tokenCount,
  hasUsage,
  resultPreview,
  guardrailEntries,
  auditEntries,
  checkResults,
} = useFirstRunOutcome(
  () => props.run,
  () => props.runIo,
  () => props.runAudit,
  () => props.runChecks,
)

const changeFacts = computed(() => resolveChangeFacts(props.run, props.change))

const showChangeFacts = computed(() =>
  changeFacts.value.hasAny && (props.state === 'success' || props.state === 'failed'),
)

const lastSuccessfulStep = computed(() => resolveLastSuccessfulStep(props.runIo))

const failureText = computed(() =>
  props.failureReason
  || props.run?.error_detail
  || props.run?.error_code
  || t('components.onboarding.FirstRunWizard.failure_generic'),
)

const liveText = computed(() => {
  if (props.creating) {
    return t('components.onboarding.FirstRunWizard.live_creating')
  }
  const status = props.run?.status
  if (status === 'pending') {
    return t('components.onboarding.FirstRunWizard.live_queued')
  }
  return t('components.onboarding.FirstRunWizard.live_running', {
    status: status ?? t('views.OnboardingWizard.first_run_unknown'),
  })
})

const checkSummaryText = computed(() => {
  if (props.runChecksError) return t('components.onboarding.FirstRunWizard.checks_unavailable')
  const summary = summarizeChecks(checkResults.value)
  if (summary.total === 0) return t('components.onboarding.FirstRunWizard.checks_none')
  return t('components.onboarding.FirstRunWizard.checks_summary', {
    passed: summary.passed,
    failed: summary.failed,
  })
})

const hasObservedChangeShape = computed(() =>
  changeFacts.value.observedPrUrls.length > 0
  || changeFacts.value.hasLocalChange,
)

const headline = computed(() => {
  if (props.state === 'cancelled') return t('views.OnboardingWizard.first_run_cancelled_title')
  if (props.state !== 'success') return t('views.OnboardingWizard.first_run_terminal_title')
  if (hasObservedChangeShape.value) return t('components.onboarding.FirstRunWizard.result_change_ready_title')
  if (changeFacts.value.postedReview) return t('components.onboarding.FirstRunWizard.result_review_ready_title')
  return t('components.onboarding.FirstRunWizard.result_run_ready_title')
})

const summaryBody = computed(() => {
  if (props.state === 'cancelled') return t('views.OnboardingWizard.first_run_cancelled_body')
  if (props.state !== 'success') return t('views.OnboardingWizard.first_run_terminal_body')
  if (hasObservedChangeShape.value) return t('components.onboarding.FirstRunWizard.result_change_ready_body')
  if (changeFacts.value.postedReview) return t('components.onboarding.FirstRunWizard.result_review_ready_body')
  return t('views.OnboardingWizard.first_run_done_body')
})

const summaryToneClass = computed(() =>
  props.state === 'success'
    ? 'bg-success/10 text-success-text'
    : 'border border-warning/30 bg-warning/10 text-warning-text',
)

const evidenceToggleLabel = computed(() =>
  evidenceOpen.value
    ? t('components.onboarding.FirstRunWizard.evidence_hide')
    : t('components.onboarding.FirstRunWizard.evidence_show'),
)

function openEvidence(): void {
  if (!props.evidenceAvailable) return
  evidenceOpen.value = true
  void nextTick(() => {
    const section = evidenceSectionRef.value
    if (!section) return
    if (typeof section.scrollIntoView === 'function') {
      section.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
    section.querySelector<HTMLButtonElement>('button')?.focus()
  })
}

function focusChange(): void {
  if (changeFactsRef.value) {
    changeFactsRef.value.focusChange()
    return
  }
  openEvidence()
}

defineExpose({ openEvidence, focusChange })
</script>

<template>
  <div class="space-y-4" data-testid="first-run-wizard-result-screen">
    <OnboardingOutcomeResult
      ref="outcomeRef"
      :state="outcomeState"
      :creating="phase === 'creating'"
      :run-id="runId"
      :run="runRecord"
      :run-io="runIo"
      :run-checks="runChecks"
      :run-checks-error="runChecksError"
      :run-audit="runAudit"
      :failure-reason="failureReason"
      :readiness-runnable="readinessRunnable"
      :change="changeEvidence"
      :show-record="phase === 'done'"
      :evidence-available="showReceipt"
      @retry="emit('retry')"
      @change-setup="emit('change-setup')"
      @navigate="emit('navigate')"
    >
      <template #evidence>
        <DataCard padding="md" class="space-y-3" data-testid="first-run-wizard-receipt">
          <h3 class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.receipt_title') }}</h3>
          <dl class="grid gap-2 text-sm sm:grid-cols-2">
            <div>
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.receipt_run_id') }}</dt>
              <dd class="font-mono text-xs break-all" data-testid="first-run-wizard-receipt-run-id">{{ runId }}</dd>
            </div>
            <div v-if="pipelineId">
              <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.receipt_pipeline_id') }}</dt>
              <dd class="font-mono text-xs break-all" data-testid="first-run-wizard-receipt-pipeline-id">{{ pipelineId }}</dd>
            </div>
          </dl>

          <div v-if="fieldProvenance.length > 0" data-testid="first-run-wizard-receipt-provenance">
            <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.RunFieldProvenance.title') }}</h4>
            <RunFieldProvenance :records="fieldProvenance" />
          </div>
          <div v-if="runRecord?.binding_snapshot" data-testid="first-run-wizard-receipt-binding-snapshot">
            <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.RunBindingSnapshot.title') }}</h4>
            <RunBindingSnapshot :snapshot="runRecord.binding_snapshot" />
          </div>

          <div>
            <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_label') }}</h4>
            <div class="mt-1 text-sm" data-testid="first-run-wizard-audit">
              <p v-if="runAuditError" class="text-muted-foreground">
                {{ $t('views.OnboardingWizard.first_run_audit_error') }}
                <Button variant="link" size="sm" class="underline" data-testid="first-run-wizard-audit-retry" @click="emit('retry-audit')">
                  {{ $t('components.onboarding.FirstRunWizard.retry') }}
                </Button>
              </p>
              <p v-else-if="auditEntries.length === 0" class="text-muted-foreground">
                {{ $t('views.OnboardingWizard.first_run_audit_none') }}
              </p>
              <ul v-else class="space-y-1">
                <li v-for="(entry, index) in auditEntries" :key="index" class="flex flex-wrap items-baseline gap-x-2">
                  <code class="font-mono text-xs">{{ entry.excerpt }}</code>
                  <span v-if="entry.recorded_at" class="text-xs text-muted-foreground">{{ formatAuditTime(entry.recorded_at) }}</span>
                  <span class="rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_attested') }}</span>
                </li>
              </ul>
            </div>
          </div>

          <div>
            <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_check_label') }}</h4>
            <div class="mt-1 text-sm" data-testid="first-run-wizard-check">
              <p v-if="runChecksError" class="text-muted-foreground">
                {{ $t('views.OnboardingWizard.first_run_check_error') }}
                <Button variant="link" size="sm" class="underline" data-testid="first-run-wizard-check-retry" @click="emit('retry-checks')">
                  {{ $t('components.onboarding.FirstRunWizard.retry') }}
                </Button>
              </p>
              <p v-else-if="checkResults.length === 0" class="text-muted-foreground">
                {{ $t('views.OnboardingWizard.first_run_check_none') }}
              </p>
              <ul v-else class="space-y-1">
                <li v-for="result in checkResults" :key="result.id">
                  <span class="font-medium">{{ result.passed ? $t('views.OnboardingWizard.first_run_check_passed') : $t('views.OnboardingWizard.first_run_check_failed') }}</span>
                  <span v-if="result.outcome" class="text-muted-foreground"> · {{ result.outcome }}</span>
                  <span v-if="result.score !== null" class="text-muted-foreground"> · {{ $t('views.OnboardingWizard.first_run_check_score', { score: result.score }) }}</span>
                  <span v-if="result.detail" class="mt-0.5 block text-xs text-muted-foreground">{{ result.detail }}</span>
                </li>
              </ul>
            </div>
          </div>

          <div data-testid="first-run-wizard-evidence-export">
            <RunEvidencePackExport :run-id="runId" />
          </div>
        </DataCard>
      </template>
    </OnboardingOutcomeResult>

    <OnboardingNextSteps
      v-if="showNextSteps"
      :state="outcomeState"
      :run-id="runId"
      :run="runRecord"
      :change="changeEvidence"
      :available-jobs="availableJobs"
      :can-run-again="canRunAgain"
      :evidence-available="showReceipt"
      :system-maps-available="systemMapsAvailable"
      :runner-readiness="runnerReadiness ?? null"
      :runner-rechecking="runnerRechecking ?? false"
      :dismissing="dismissing"
      :dismiss-error="dismissError"
      @run-again="emit('retry')"
      @inspect-change="handleInspectChange"
      @view-evidence="handleViewEvidence"
      @fix-review="handleFixReview"
      @start-job="emit('start-job', $event)"
      @dismiss="emit('dismiss')"
      @navigate="emit('navigate')"
      @recheck-runner="emit('recheck-runner')"
    />

    <DataCard v-if="showNotes" padding="sm" class="space-y-1 text-sm" data-testid="first-run-wizard-concept-notes">
      <p data-testid="first-run-wizard-note-model">{{ modelNote }}</p>
      <p data-testid="first-run-wizard-note-pipeline">{{ pipelineNote }}</p>
      <p data-testid="first-run-wizard-note-runner">{{ runnerNote }}</p>
    </DataCard>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import Button from '../ui/Button.vue'
import DataCard from '../ui/DataCard.vue'
import RunBindingSnapshot from '../runs/RunBindingSnapshot.vue'
import RunEvidencePackExport from '../runs/RunEvidencePackExport.vue'
import RunFieldProvenance from '../runs/RunFieldProvenance.vue'
import OnboardingNextSteps from './OnboardingNextSteps.vue'
import OnboardingOutcomeResult from './OnboardingOutcomeResult.vue'
import { formatAuditTime, useFirstRunOutcome } from '../../composables/useFirstRunOutcome'
import type { FirstRunPhase } from '../../composables/useFirstRun'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'
import {
  deriveResultState,
  resolveFailureReason,
  type OnboardingChangeEvidence,
  type ResolvedPostedReview,
} from './onboardingOutcome'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunCheckResult = components['schemas']['RunCheckResultResponse']

const props = withDefaults(defineProps<{
  phase: FirstRunPhase
  error: string | null
  missingWorkflow: boolean
  runId: string | null
  runRecord: RunRecord | null
  runIo: RunIo | null
  runAudit: RunAuditEntry[] | null
  runAuditError: boolean
  runChecks: RunCheckResult[] | null
  runChecksError: boolean
  readinessRunnable: boolean
  readinessUnmet: components['schemas']['ReadinessRequirementResponse'][]
  pipelineId: string | null
  pipelineName: string | null
  modelBackendName: string | null
  runnerReadiness?: components['schemas']['RunnerReadiness'] | null
  runnerRechecking?: boolean
  changeEvidence?: OnboardingChangeEvidence | null
  availableJobs?: FirstRunGoal[]
  systemMapsAvailable?: boolean
  dismissing?: boolean
  dismissError?: string | null
}>(), {
  changeEvidence: null,
  availableJobs: () => [],
  systemMapsAvailable: false,
  dismissing: false,
  dismissError: null,
})

const emit = defineEmits<{
  (e: 'retry'): void
  (e: 'retry-audit'): void
  (e: 'retry-checks'): void
  (e: 'navigate'): void
  (e: 'recheck-runner'): void
  (e: 'change-setup'): void
  (e: 'dismiss'): void
  (e: 'start-job', goal: FirstRunGoal): void
  (e: 'fix-review', review: ResolvedPostedReview | null): void
}>()

const { t } = useI18n()

const outcomeRef = ref<InstanceType<typeof OnboardingOutcomeResult> | null>(null)

const isLive = computed(() => props.phase === 'creating' || props.phase === 'running')
const showNextSteps = computed(() => !isLive.value)

const outcomeState = computed(() => deriveResultState(props.phase, props.runRecord?.status))

const failureReason = computed(() => resolveFailureReason({
  phase: props.phase,
  error: props.error,
  missingWorkflow: props.missingWorkflow,
  readinessMessage: props.readinessUnmet.length > 0
    ? t('components.onboarding.FirstRunWizard.readiness_blocked', {
      requirements: props.readinessUnmet.map(requirement => requirement.detail).join('; '),
    })
    : null,
  run: props.runRecord,
  workflowMissingText: t('views.OnboardingWizard.first_run_workflow_missing'),
  phaseFailureText: t('views.OnboardingWizard.first_run_failed'),
  genericFailureText: t('components.onboarding.FirstRunWizard.failure_generic'),
}))

const {
  auditEntries,
  checkResults,
} = useFirstRunOutcome(
  () => props.runRecord,
  () => props.runIo,
  () => props.runAudit,
  () => props.runChecks,
)

const showNotes = computed(() => props.phase !== 'creating' && Boolean(props.runId))
const showReceipt = computed(() => Boolean(props.runId) && props.phase === 'done')
const canRunAgain = computed(() => props.phase === 'done' && outcomeState.value !== 'failed')

const fieldProvenance = computed(() => props.runRecord?.field_provenance ?? [])

const modelNote = computed(() => {
  if (props.modelBackendName) {
    return t('components.onboarding.FirstRunWizard.note_model_named', { model: props.modelBackendName })
  }
  return t('components.onboarding.FirstRunWizard.note_model')
})

const pipelineNote = computed(() => {
  if (props.pipelineName) {
    return t('components.onboarding.FirstRunWizard.note_pipeline_named', { pipeline: props.pipelineName })
  }
  return t('components.onboarding.FirstRunWizard.note_pipeline')
})

const runnerNote = computed(() => {
  const record = props.runRecord
  if (record?.execution_origin === 'dispatched') {
    if (record.dispatcher) {
      return t('components.onboarding.FirstRunWizard.note_runner_dispatched_named', { dispatcher: record.dispatcher })
    }
    return t('components.onboarding.FirstRunWizard.note_runner_dispatched')
  }
  return t('components.onboarding.FirstRunWizard.note_runner_in_process')
})

function handleFixReview(review: ResolvedPostedReview | null): void {
  emit('fix-review', review)
}

function handleInspectChange(): void {
  outcomeRef.value?.focusChange()
}

function handleViewEvidence(): void {
  outcomeRef.value?.openEvidence()
}
</script>

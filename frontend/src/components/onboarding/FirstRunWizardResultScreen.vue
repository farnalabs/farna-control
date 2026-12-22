<template>
  <div class="space-y-4" data-testid="first-run-wizard-result-screen">
    <DataCard v-if="isLive" padding="md" variant="muted" class="space-y-2" data-testid="first-run-wizard-live-status">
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

    <Notice v-else-if="phase === 'handed_off'" variant="warning" :icon="false" class="space-y-2" data-testid="first-run-wizard-handoff">
      <p class="text-sm font-medium">{{ $t('views.OnboardingWizard.first_run_handoff_title') }}</p>
      <p class="text-sm">{{ $t('views.OnboardingWizard.first_run_handoff_body') }}</p>
      <p class="text-sm">
        <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_status_label') }}:</span>
        <span data-testid="first-run-wizard-live-status">{{ runRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}</span>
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

    <Notice v-if="isFailure" variant="warning" :icon="false" class="space-y-3" data-testid="first-run-wizard-failure">
      <p class="font-medium text-warning-text">{{ $t('views.OnboardingWizard.first_run_failed_title') }}</p>
      <p class="text-sm" data-testid="first-run-wizard-failure-reason">{{ failureReason }}</p>
      <div class="flex flex-wrap items-center gap-3">
        <Button type="button" data-testid="first-run-wizard-retry" @click="emit('retry')">
          {{ $t('components.onboarding.FirstRunWizard.retry') }}
        </Button>
        <router-link
          :to="runId ? { name: 'run-detail', params: { id: runId } } : { name: 'runs-list' }"
          data-testid="first-run-wizard-failure-open-run"
          class="text-sm text-primary-text underline"
          @click="emit('navigate')"
        >
          {{ runId ? $t('components.onboarding.FirstRunWizard.open_run') : $t('components.onboarding.FirstRunWizard.open_runs') }}
        </router-link>
      </div>
    </Notice>

    <div v-else-if="phase === 'done'" class="rounded-lg p-4 text-sm" :class="resultToneClass" data-testid="first-run-wizard-result-summary">
      <p class="font-medium">{{ resultTitle }}</p>
      <p class="mt-1">{{ resultBody }}</p>
    </div>

    <dl v-if="phase === 'done'" class="grid gap-3 sm:grid-cols-2">
      <DataCard padding="sm">
        <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_status_label') }}</dt>
        <dd class="mt-1 text-sm font-medium" data-testid="first-run-wizard-status">
          {{ runRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}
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
          <p v-if="runRecord?.gate_fired">
            <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_runtime_gate') }}:</span>
            {{ $t('views.OnboardingWizard.first_run_gate_fired') }}
          </p>
          <ul v-if="guardrailEntries.length > 0" class="list-disc space-y-1 pl-5 text-muted-foreground">
            <li v-for="[name, count] in guardrailEntries" :key="name">{{ name }}: {{ count }}</li>
          </ul>
        </dd>
      </DataCard>
      <DataCard padding="sm" class="sm:col-span-2">
        <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_result_label') }}</dt>
        <dd class="mt-1 whitespace-pre-wrap break-words text-sm" data-testid="first-run-wizard-output">
          {{ resultPreview || $t('views.OnboardingWizard.first_run_result_not_reported') }}
        </dd>
      </DataCard>
    </dl>

    <DataCard v-if="showNotes" padding="sm" class="space-y-1 text-sm" data-testid="first-run-wizard-concept-notes">
      <p data-testid="first-run-wizard-note-model">{{ modelNote }}</p>
      <p data-testid="first-run-wizard-note-pipeline">{{ pipelineNote }}</p>
      <p data-testid="first-run-wizard-note-runner">{{ runnerNote }}</p>
    </DataCard>

    <DataCard v-if="showReceipt" padding="md" class="space-y-3" data-testid="first-run-wizard-receipt">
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

      <div v-if="runRecord?.binding_snapshot" data-testid="first-run-wizard-receipt-binding-snapshot">
        <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.RunBindingSnapshot.title') }}</h4>
        <RunBindingSnapshot :snapshot="runRecord.binding_snapshot" />
      </div>

      <div v-if="fieldProvenance.length > 0" data-testid="first-run-wizard-receipt-provenance">
        <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('components.RunFieldProvenance.title') }}</h4>
        <RunFieldProvenance :records="fieldProvenance" />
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

    <div v-if="!isLive" class="space-y-2" data-testid="first-run-wizard-next-steps">
      <h3 class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.next_steps_title') }}</h3>
      <RunnerPrerequisiteGate
        :runner-readiness="runnerReadiness ?? null"
        :rechecking="runnerRechecking ?? false"
        @recheck="emit('recheck-runner')"
        @navigate="emit('navigate')"
      />
      <div class="grid gap-2 sm:grid-cols-2">
        <router-link
          v-if="runId"
          :to="{ name: 'run-detail', params: { id: runId } }"
          data-testid="first-run-wizard-next-open-run"
          class="rounded-lg border bg-card px-3 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.next_open_run') }}
        </router-link>
        <router-link
          :to="{ name: 'admin-connectors' }"
          data-testid="first-run-wizard-next-connector"
          class="rounded-lg border bg-card px-3 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.next_add_connector') }}
        </router-link>
        <router-link
          :to="{ name: 'pipeline-list' }"
          data-testid="first-run-wizard-next-pipeline"
          class="rounded-lg border bg-card px-3 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.next_build_pipeline') }}
        </router-link>
        <router-link
          :to="{ name: 'settings-triggers' }"
          data-testid="first-run-wizard-next-trigger"
          class="rounded-lg border bg-card px-3 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.next_add_trigger') }}
        </router-link>
        <router-link
          :to="{ name: 'settings-teams' }"
          data-testid="first-run-wizard-next-teammate"
          class="rounded-lg border bg-card px-3 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          @click="emit('navigate')"
        >
          {{ $t('components.onboarding.FirstRunWizard.next_invite_teammate') }}
        </router-link>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import Button from '../ui/Button.vue'
import DataCard from '../ui/DataCard.vue'
import Notice from '../shared/Notice.vue'
import RunBindingSnapshot from '../runs/RunBindingSnapshot.vue'
import RunEvidencePackExport from '../runs/RunEvidencePackExport.vue'
import RunFieldProvenance from '../runs/RunFieldProvenance.vue'
import RunnerPrerequisiteGate from './RunnerPrerequisiteGate.vue'
import { formatAuditTime, useFirstRunOutcome } from '../../composables/useFirstRunOutcome'
import type { FirstRunPhase } from '../../composables/useFirstRun'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunCheckResult = components['schemas']['RunCheckResultResponse']

const props = defineProps<{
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
}>()

const emit = defineEmits<{
  (e: 'retry'): void
  (e: 'retry-audit'): void
  (e: 'retry-checks'): void
  (e: 'navigate'): void
  (e: 'recheck-runner'): void
}>()

const { t } = useI18n()

const isLive = computed(() => props.phase === 'creating' || props.phase === 'running')

const outcome = computed<'complete' | 'failed' | 'cancelled' | 'other'>(() => {
  const status = props.runRecord?.status
  if (status === 'complete') return 'complete'
  if (status === 'failed') return 'failed'
  if (status === 'cancelled') return 'cancelled'
  return 'other'
})

const isFailure = computed(
  () => props.phase === 'error' || (props.phase === 'done' && outcome.value === 'failed'),
)

const resultToneClass = computed(() =>
  outcome.value === 'complete'
    ? 'bg-success/10 text-success-text'
    : 'border border-warning/30 bg-warning/10 text-warning-text',
)

const resultTitle = computed(() => {
  switch (outcome.value) {
    case 'complete':
      return t('views.OnboardingWizard.first_run_done_title')
    case 'cancelled':
      return t('views.OnboardingWizard.first_run_cancelled_title')
    default:
      return t('views.OnboardingWizard.first_run_terminal_title')
  }
})

const resultBody = computed(() => {
  switch (outcome.value) {
    case 'complete':
      return t('views.OnboardingWizard.first_run_done_body')
    case 'cancelled':
      return t('views.OnboardingWizard.first_run_cancelled_body')
    default:
      return t('views.OnboardingWizard.first_run_terminal_body')
  }
})

const liveText = computed(() => {
  if (props.phase === 'creating') {
    return t('components.onboarding.FirstRunWizard.live_creating')
  }
  const status = props.runRecord?.status
  if (status === 'pending') {
    return t('components.onboarding.FirstRunWizard.live_queued')
  }
  return t('components.onboarding.FirstRunWizard.live_running', {
    status: status ?? t('views.OnboardingWizard.first_run_unknown'),
  })
})

const failureReason = computed(() => {
  if (props.phase === 'error') {
    if (props.missingWorkflow) {
      return t('views.OnboardingWizard.first_run_workflow_missing')
    }
    if (props.readinessUnmet.length > 0) {
      return t('components.onboarding.FirstRunWizard.readiness_blocked', {
        requirements: props.readinessUnmet.map(requirement => requirement.detail).join('; '),
      })
    }
    return props.error ?? t('views.OnboardingWizard.first_run_failed')
  }
  return (
    props.runRecord?.error_detail
    || props.runRecord?.error_code
    || t('components.onboarding.FirstRunWizard.failure_generic')
  )
})

const {
  costText,
  tokenCount,
  hasUsage,
  resultPreview,
  guardrailEntries,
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
</script>

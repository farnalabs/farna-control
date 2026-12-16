<template>
  <div class="space-y-4" data-testid="first-run-wizard-result-screen">
    <div v-if="isLive" class="space-y-2 rounded-lg border bg-muted/30 p-4" data-testid="first-run-wizard-live-status">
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
    </div>

    <div v-else-if="phase === 'handed_off'" class="space-y-2 rounded-lg border border-warning/30 bg-warning/10 p-4" data-testid="first-run-wizard-handoff">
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
    </div>

    <div v-if="isFailure" class="space-y-3 rounded-lg border border-warning/30 bg-warning/10 p-4" data-testid="first-run-wizard-failure">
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
    </div>

    <div v-else-if="phase === 'done'" class="rounded-lg p-4 text-sm" :class="resultToneClass" data-testid="first-run-wizard-result-summary">
      <p class="font-medium">{{ resultTitle }}</p>
      <p class="mt-1">{{ resultBody }}</p>
    </div>

    <dl v-if="phase === 'done'" class="grid gap-3 sm:grid-cols-2">
      <div class="rounded-lg border p-3">
        <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_status_label') }}</dt>
        <dd class="mt-1 text-sm font-medium" data-testid="first-run-wizard-status">
          {{ runRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}
        </dd>
      </div>
      <div class="rounded-lg border p-3">
        <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_label') }}</dt>
        <dd class="mt-1 text-sm font-medium" data-testid="first-run-wizard-usage">
          <template v-if="hasUsage">
            <span v-if="costText">{{ costText }}</span>
            <span v-if="tokenCount !== null" class="text-muted-foreground"> {{ $t('views.OnboardingWizard.first_run_tokens', { count: tokenCount }) }}</span>
          </template>
          <span v-else class="text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_not_reported') }}</span>
        </dd>
      </div>
      <div class="rounded-lg border p-3 sm:col-span-2">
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
      </div>
      <div class="rounded-lg border p-3 sm:col-span-2">
        <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_result_label') }}</dt>
        <dd class="mt-1 whitespace-pre-wrap break-words text-sm" data-testid="first-run-wizard-output">
          {{ resultPreview || $t('views.OnboardingWizard.first_run_result_not_reported') }}
        </dd>
      </div>
    </dl>

    <div v-if="showNotes" class="space-y-1 rounded-lg border p-3 text-sm" data-testid="first-run-wizard-concept-notes">
      <p data-testid="first-run-wizard-note-model">{{ modelNote }}</p>
      <p data-testid="first-run-wizard-note-pipeline">{{ pipelineNote }}</p>
      <p data-testid="first-run-wizard-note-runner">{{ runnerNote }}</p>
    </div>

    <div v-if="showReceipt" class="space-y-3 rounded-lg border p-4" data-testid="first-run-wizard-receipt">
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

      <div>
        <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_label') }}</h4>
        <div class="mt-1 text-sm" data-testid="first-run-wizard-audit">
          <p v-if="runAuditError" class="text-muted-foreground">
            {{ $t('views.OnboardingWizard.first_run_audit_error') }}
            <button type="button" class="underline" data-testid="first-run-wizard-audit-retry" @click="emit('retry-audit')">
              {{ $t('components.onboarding.FirstRunWizard.retry') }}
            </button>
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
        <h4 class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_eval_label') }}</h4>
        <div class="mt-1 text-sm" data-testid="first-run-wizard-eval">
          <p v-if="runEvalsError" class="text-muted-foreground">
            {{ $t('views.OnboardingWizard.first_run_eval_error') }}
            <button type="button" class="underline" data-testid="first-run-wizard-eval-retry" @click="emit('retry-evals')">
              {{ $t('components.onboarding.FirstRunWizard.retry') }}
            </button>
          </p>
          <p v-else-if="evalResults.length === 0" class="text-muted-foreground">
            {{ $t('views.OnboardingWizard.first_run_eval_none') }}
          </p>
          <ul v-else class="space-y-1">
            <li v-for="result in evalResults" :key="result.id">
              <span class="font-medium">{{ result.passed ? $t('views.OnboardingWizard.first_run_eval_passed') : $t('views.OnboardingWizard.first_run_eval_failed') }}</span>
              <span v-if="result.outcome" class="text-muted-foreground"> · {{ result.outcome }}</span>
              <span v-if="result.score !== null" class="text-muted-foreground"> · {{ $t('views.OnboardingWizard.first_run_eval_score', { score: result.score }) }}</span>
              <span v-if="result.detail" class="mt-0.5 block text-xs text-muted-foreground">{{ result.detail }}</span>
            </li>
          </ul>
        </div>
      </div>

      <div data-testid="first-run-wizard-evidence-export">
        <RunEvidencePackExport :run-id="runId" />
      </div>
    </div>

    <div v-if="!isLive" class="space-y-2" data-testid="first-run-wizard-next-steps">
      <h3 class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.next_steps_title') }}</h3>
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
import { formatDateLogTimestamp, toDate } from '@/lib/formatDate'
import Button from '../ui/Button.vue'
import RunEvidencePackExport from '../runs/RunEvidencePackExport.vue'
import type { FirstRunPhase } from '../../composables/useFirstRun'

type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunEvalResult = components['schemas']['RunEvalResultResponse']

const props = defineProps<{
  phase: FirstRunPhase
  error: string | null
  missingWorkflow: boolean
  runId: string | null
  runRecord: RunRecord | null
  runIo: RunIo | null
  runAudit: RunAuditEntry[] | null
  runAuditError: boolean
  runEvals: RunEvalResult[] | null
  runEvalsError: boolean
  readinessRunnable: boolean
  pipelineId: string | null
  pipelineName: string | null
  modelBackendName: string | null
}>()

const emit = defineEmits<{
  (e: 'retry'): void
  (e: 'retry-audit'): void
  (e: 'retry-evals'): void
  (e: 'navigate'): void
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
    return props.error ?? t('views.OnboardingWizard.first_run_failed')
  }
  return (
    props.runRecord?.error_detail
    || props.runRecord?.error_code
    || t('components.onboarding.FirstRunWizard.failure_generic')
  )
})

const costUsd = computed<number | null>(() => {
  const record = props.runRecord
  if (!record) return null
  for (const raw of [record.total_cost_usd, record.aggregate_cost_usd]) {
    if (raw === null || raw === undefined || raw === '') continue
    const parsed = Number(raw)
    if (Number.isFinite(parsed) && parsed > 0) return parsed
  }
  return null
})

function trimTrailingFractionalZeros(fixed: string): string {
  let end = fixed.length
  while (end > 0 && fixed[end - 1] === '0') end -= 1
  if (end > 0 && fixed[end - 1] === '.') end -= 1
  return fixed.slice(0, end)
}

const costText = computed<string>(() => {
  const value = costUsd.value
  if (value === null) return ''
  return `$${trimTrailingFractionalZeros(value.toFixed(6))}`
})

const tokenCount = computed<number | null>(() => {
  const usage = props.runRecord?.token_consumption as { total_tokens?: unknown } | null | undefined
  const total = usage?.total_tokens
  return typeof total === 'number' && total > 0 ? total : null
})

const hasUsage = computed(() => costUsd.value !== null || tokenCount.value !== null)

function textFromValue(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>
    for (const key of ['output', 'text', 'result', 'message']) {
      const candidate = record[key]
      if (typeof candidate === 'string' && candidate.trim()) return candidate.trim()
    }
    try {
      return JSON.stringify(value)
    } catch {
      return ''
    }
  }
  return ''
}

const resultPreview = computed<string>(() => {
  const outputs = props.runIo?.outputs_json
  if (!outputs) return ''
  for (const entry of Object.values(outputs)) {
    const text = textFromValue(entry)
    if (text) return text.length > 1600 ? `${text.slice(0, 1600)}…` : text
  }
  return ''
})

const guardrailEntries = computed<Array<[string, number]>>(() => {
  const summary = props.runRecord?.guardrail_summary
  if (!summary) return []
  return Object.entries(summary).filter(([, count]) => typeof count === 'number')
})

const auditEntries = computed<RunAuditEntry[]>(() => props.runAudit ?? [])
const evalResults = computed<RunEvalResult[]>(() => props.runEvals ?? [])

function formatAuditTime(value: string): string {
  return toDate(value) ? formatDateLogTimestamp(value) : value
}

const showNotes = computed(() => props.phase !== 'creating' && Boolean(props.runId || props.pipelineId))
const showReceipt = computed(() => Boolean(props.runId) && props.phase === 'done')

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

<template>
  <BaseCard padding="lg" elevation="sm">
    <header class="mb-6">
      <h2 class="text-xl font-semibold">{{ $t('views.OnboardingWizard.first_run_title') }}</h2>
      <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_subtitle') }}</p>
    </header>

    <div v-if="modelBackendCheck === 'loading'" class="space-y-3 py-4" aria-hidden="true">
      <SkeletonBlock height-class="h-16 w-full" />
    </div>

    <ErrorAlert
      v-else-if="modelBackendCheck === 'error'"
      :message="`${$t('views.OnboardingWizard.first_run_model_check_failed')}${modelBackendError ?? ''}`"
      :on-retry="() => emit('check-backend')"
    />

    <!-- The single prerequisite: a model backend, and nothing else. -->
    <Notice
      v-else-if="modelBackendCheck === 'missing'"
      variant="warning"
      live="polite"
      :icon="false"
      class="text-sm"
      data-testid="onboarding-wizard-first-run-needs-backend"
    >
      <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_needs_backend_title') }}</p>
      <p class="mt-1">{{ $t('views.OnboardingWizard.first_run_needs_backend_body') }}</p>
      <div class="mt-3 flex flex-wrap items-center gap-3">
        <router-link
          :to="{ name: 'admin-model-backends' }"
          data-testid="onboarding-wizard-first-run-add-backend"
          class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {{ $t('views.OnboardingWizard.first_run_add_backend') }}
        </router-link>
        <Button variant="secondary" data-testid="onboarding-wizard-first-run-full-setup" @click="emit('exit-full-setup')">
          {{ $t('views.OnboardingWizard.first_run_use_full_setup') }}
        </Button>
      </div>
    </Notice>

    <template v-else-if="modelBackendCheck === 'present'">
      <!-- In flight: creating the pipeline, then running the agent. -->
      <div
        v-if="phase === 'running'"
        class="space-y-3 py-6 text-center"
        data-testid="onboarding-wizard-first-run-running"
        aria-live="polite"
      >
        <p class="text-sm font-medium">{{ runningTitle }}</p>
        <p class="text-sm text-muted-foreground">{{ runningBody }}</p>
        <router-link
          v-if="runId"
          :to="{ name: 'run-detail', params: { id: runId } }"
          data-testid="onboarding-wizard-first-run-open-run"
          class="inline-block text-sm text-primary-text underline"
        >
          {{ $t('views.OnboardingWizard.first_run_open_run') }}
        </router-link>
      </div>

      <!-- Polling budget spent but the run is still live: hand off, never claim done. -->
      <Notice
        v-else-if="phase === 'handed_off'"
        variant="warning"
        live="polite"
        :icon="false"
        class="space-y-3 text-sm"
        data-testid="onboarding-wizard-first-run-handoff"
      >
        <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_handoff_title') }}</p>
        <p>{{ $t('views.OnboardingWizard.first_run_handoff_body') }}</p>
        <p>
          <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_status_label') }}:</span>
          <span data-testid="onboarding-wizard-first-run-status">{{ runRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}</span>
        </p>
        <router-link
          v-if="runId"
          :to="{ name: 'run-detail', params: { id: runId } }"
          data-testid="onboarding-wizard-first-run-open-run"
          class="inline-block text-primary-text underline"
        >
          {{ $t('views.OnboardingWizard.first_run_open_run') }}
        </router-link>
      </Notice>

      <!-- Complete: the real run record, the gate result, and what happens next. -->
      <div v-else-if="phase === 'done'" class="space-y-4" data-testid="onboarding-wizard-first-run-result">
        <div
          class="rounded-lg p-4 text-sm"
          :class="resultToneClass"
          aria-live="polite"
        >
          <p class="font-medium">{{ resultTitle }}</p>
          <p class="mt-1">{{ resultBody }}</p>
        </div>

        <dl class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <DataCard padding="sm">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_status_label') }}</dt>
            <dd class="mt-1 text-sm font-medium" data-testid="onboarding-wizard-first-run-status">
              {{ runRecord?.status ?? $t('views.OnboardingWizard.first_run_unknown') }}
            </dd>
          </DataCard>
          <DataCard padding="sm">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_label') }}</dt>
            <dd class="mt-1 text-sm font-medium" data-testid="onboarding-wizard-first-run-usage">
              <template v-if="hasUsage">
                <span v-if="costUsd !== null">{{ costText }}</span>
                <span v-if="tokenCount !== null" class="text-muted-foreground">
                  {{ $t('views.OnboardingWizard.first_run_tokens', { count: tokenCount }) }}
                </span>
              </template>
              <span v-else class="text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_usage_not_reported') }}</span>
            </dd>
          </DataCard>
          <DataCard padding="sm" class="sm:col-span-2">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_gate_label') }}</dt>
            <dd class="mt-1 text-sm" data-testid="onboarding-wizard-first-run-gate">
              <p>
                <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_readiness_gate') }}:</span>
                {{ readinessRunnable ? $t('views.OnboardingWizard.first_run_gate_passed') : $t('views.OnboardingWizard.first_run_gate_blocked') }}
              </p>
              <!-- FAR-2885 (Markie claim boundary): ``gate_fired`` is the
                   delivery/idempotency marker, not a policy gate. Show the
                   row ONLY when it fired; a first run must never read "Not
                   triggered", and the row is not a check the user passed. -->
              <p v-if="runRecord?.gate_fired" class="mt-1">
                <span class="font-medium">{{ $t('views.OnboardingWizard.first_run_runtime_gate') }}:</span>
                {{ $t('views.OnboardingWizard.first_run_gate_fired') }}
              </p>
              <ul v-if="guardrailEntries.length > 0" class="mt-1 list-disc space-y-1 pl-5 text-muted-foreground">
                <li v-for="[name, count] in guardrailEntries" :key="name">{{ name }}: {{ count }}</li>
              </ul>
            </dd>
          </DataCard>
          <DataCard padding="sm" class="sm:col-span-2">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_label') }}</dt>
            <dd class="mt-1 text-sm" data-testid="onboarding-wizard-first-run-audit">
              <ErrorAlert
                v-if="runAuditError"
                :message="$t('views.OnboardingWizard.first_run_audit_error')"
                retry-test-id="onboarding-wizard-first-run-audit-retry"
                :on-retry="() => emit('retry-audit')"
              />
              <p v-else-if="auditEntries.length === 0" class="text-muted-foreground">
                {{ $t('views.OnboardingWizard.first_run_audit_none') }}
              </p>
              <template v-else>
                <ul class="space-y-1">
                  <li v-for="(entry, index) in auditEntries" :key="index" class="flex flex-wrap items-baseline gap-x-2">
                    <code class="font-mono text-xs">{{ entry.excerpt }}</code>
                    <span v-if="entry.recorded_at" class="text-xs text-muted-foreground">{{ formatAuditTime(entry.recorded_at) }}</span>
                    <span class="rounded bg-muted px-1.5 py-0.5 text-xs text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_attested') }}</span>
                  </li>
                </ul>
                <p class="mt-1 text-xs text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_audit_hint') }}</p>
              </template>
            </dd>
          </DataCard>
          <DataCard padding="sm" class="sm:col-span-2">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_check_label') }}</dt>
            <dd class="mt-1 text-sm" data-testid="onboarding-wizard-first-run-check">
              <ErrorAlert
                v-if="runChecksError"
                :message="$t('views.OnboardingWizard.first_run_check_error')"
                retry-test-id="onboarding-wizard-first-run-check-retry"
                :on-retry="() => emit('retry-checks')"
              />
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
            </dd>
          </DataCard>
          <DataCard padding="sm" class="sm:col-span-2">
            <dt class="text-xs uppercase tracking-wide text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_result_label') }}</dt>
            <dd class="mt-1 whitespace-pre-wrap break-words text-sm" data-testid="onboarding-wizard-first-run-output">
              {{ resultPreview || $t('views.OnboardingWizard.first_run_result_not_reported') }}
            </dd>
          </DataCard>
        </dl>

        <div class="rounded-lg bg-muted p-4 text-sm">
          <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_next_title') }}</p>
          <p class="mt-1 text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_next_body') }}</p>
          <div class="mt-3 flex flex-wrap items-center gap-3">
            <router-link
              v-if="runId"
              :to="{ name: 'run-detail', params: { id: runId } }"
              data-testid="onboarding-wizard-first-run-view-run"
              class="rounded-lg border border-input bg-background px-4 py-2 text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              {{ $t('views.OnboardingWizard.first_run_view_run') }}
            </router-link>
            <Button data-testid="onboarding-wizard-first-run-add-bundle" @click="emit('exit-library')">
              {{ $t('views.OnboardingWizard.first_run_add_bundle') }}
            </Button>
            <router-link
              :to="{ name: 'dashboard' }"
              data-testid="onboarding-wizard-first-run-dashboard"
              class="text-sm text-muted-foreground hover:text-foreground underline"
            >
              {{ $t('views.OnboardingWizard.first_run_go_dashboard') }}
            </router-link>
            <a
              href="https://farna.dev/control/docs/first-governed-run"
              target="_blank"
              rel="noopener noreferrer"
              data-testid="onboarding-wizard-first-run-walkthrough"
              class="text-sm text-muted-foreground hover:text-foreground underline"
            >
              {{ $t('views.OnboardingWizard.first_run_walkthrough') }}
            </a>
          </div>
        </div>
      </div>

      <!-- Idle / creating / error: the pre-selected outcome + spec + run button. -->
      <div v-else class="space-y-4">
        <DataCard padding="md">
          <span class="inline-block rounded bg-muted px-1.5 py-0.5 text-xs font-medium text-muted-foreground">
            {{ $t('views.OnboardingWizard.first_run_outcome_badge') }}
          </span>
          <CardHeader
            :title="$t('views.OnboardingWizard.first_run_outcome_title')"
            heading-level="h3"
            data-testid="onboarding-wizard-first-run-outcome-title"
            class="mt-2"
          />
          <p class="mt-1 text-sm text-muted-foreground">{{ $t('views.OnboardingWizard.first_run_outcome_body') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5 text-sm text-muted-foreground">
            <li>{{ $t('views.OnboardingWizard.first_run_outcome_point_backend') }}</li>
            <li>{{ $t('views.OnboardingWizard.first_run_outcome_point_no_connector') }}</li>
          </ul>
        </DataCard>

        <Notice
          v-if="readiness && !readinessRunnable"
          variant="warning"
          live="polite"
          :icon="false"
          padding="sm"
          class="text-sm"
          data-testid="onboarding-wizard-first-run-blocked"
        >
          <p class="font-medium">{{ $t('views.OnboardingWizard.first_run_blocked_title') }}</p>
          <ul class="mt-2 list-disc space-y-1 pl-5">
            <li v-for="requirement in readiness.unmet" :key="`${requirement.code}-${requirement.detail}`">
              {{ requirement.detail }}
            </li>
          </ul>
        </Notice>

        <div>
          <label for="onboarding-first-run-spec" class="mb-1 block text-sm font-medium">{{ $t('views.OnboardingWizard.first_run_spec_label') }}</label>
          <textarea
            id="onboarding-first-run-spec"
            :value="spec"
            rows="6"
            data-testid="onboarding-wizard-first-run-spec"
            class="w-full rounded-lg border border-input bg-background px-3 py-2 text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :placeholder="$t('views.OnboardingWizard.first_run_spec_placeholder')"
            @input="emit('update:spec', ($event.target as HTMLTextAreaElement).value)"
          />
        </div>

        <div class="flex flex-wrap items-center gap-3">
          <Button :disabled="!spec.trim() || starting || !readinessRunnable" data-testid="onboarding-wizard-first-run-start" @click="emit('run')">
            {{ starting ? $t('views.OnboardingWizard.first_run_creating') : $t('views.OnboardingWizard.first_run_start') }}
          </Button>
          <Button
            variant="plain"
            type="button"
            data-testid="onboarding-wizard-first-run-full-setup"
            @click="emit('exit-full-setup')"
          >
            {{ $t('views.OnboardingWizard.first_run_use_full_setup') }}
          </Button>
        </div>

        <ErrorAlert
          v-if="phase === 'error'"
          :message="missingWorkflow
            ? $t('views.OnboardingWizard.first_run_workflow_missing')
            : (error ?? $t('views.OnboardingWizard.first_run_failed'))"
          :on-retry="() => emit('run')"
        />
      </div>
    </template>
  </BaseCard>
</template>

<script setup lang="ts">
/*
 * FAR-2842: the first-run fast path, extracted from OnboardingWizard.vue so the
 * view stays under the complexity ceiling. This presents a pre-selected outcome
 * (run an agent on a spec with the no-connector Simplest Workflow) that needs
 * only a model backend; the view owns the state and passes it down.
 */
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import type { components } from '@/lib/api/client'
import { formatDateLogTimestamp, toDate } from '@/lib/formatDate'
import BaseCard from '../ui/BaseCard.vue'
import DataCard from '../ui/DataCard.vue'
import CardHeader from '../ui/CardHeader.vue'
import Button from '../ui/Button.vue'
import SkeletonBlock from '../shared/SkeletonBlock.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Notice from '../shared/Notice.vue'

type ModelBackendCheck = 'idle' | 'loading' | 'present' | 'missing' | 'error'
type FirstRunPhase = 'idle' | 'creating' | 'running' | 'done' | 'handed_off' | 'error'
type Readiness = components['schemas']['LibraryReadinessResponse']
type RunRecord = components['schemas']['RunResponse']
type RunIo = components['schemas']['RunIOResponse']
type RunAuditEntry = components['schemas']['RunLogEntryModel']
type RunCheckResult = components['schemas']['RunCheckResultResponse']

const props = defineProps<{
  modelBackendCheck: ModelBackendCheck
  modelBackendError: string | null
  phase: FirstRunPhase
  spec: string
  readiness: Readiness | null
  readinessRunnable: boolean
  runId: string | null
  runRecord: RunRecord | null
  runIo: RunIo | null
  runAudit: RunAuditEntry[] | null
  runAuditError: boolean
  runChecks: RunCheckResult[] | null
  runChecksError: boolean
  starting: boolean
  missingWorkflow: boolean
  error: string | null
}>()

const emit = defineEmits<{
  (e: 'update:spec', value: string): void
  (e: 'run'): void
  (e: 'check-backend'): void
  (e: 'retry-audit'): void
  (e: 'retry-checks'): void
  (e: 'exit-full-setup'): void
  (e: 'exit-library'): void
}>()

const { t } = useI18n()

const costUsd = computed<number | null>(() => {
  const record = props.runRecord
  if (!record) return null
  // ``total_cost_usd`` is the run's own model spend; ``aggregate_cost_usd``
  // includes child runs. Show the first non-zero value, and if neither reports
  // a cost, leave it to the token figure rather than claim a fake $0.
  for (const raw of [record.total_cost_usd, record.aggregate_cost_usd]) {
    if (raw === null || raw === undefined || raw === '') continue
    const parsed = Number(raw)
    if (Number.isFinite(parsed) && parsed > 0) return parsed
  }
  return null
})

/**
 * Drop the trailing fractional zeros from a fixed-point string, then a dot they
 * leave behind: ``"0.012300"`` -> ``"0.0123"`` and ``"15.000000"`` -> ``"15"``.
 * A single linear scan (S8786): the previous ``/0+$/`` pattern backtracked
 * quadratically on a long non-terminal run of zeros.
 */
function trimTrailingFractionalZeros(fixed: string): string {
  let end = fixed.length
  while (end > 0 && fixed[end - 1] === '0') end -= 1
  if (end > 0 && fixed[end - 1] === '.') end -= 1
  return fixed.slice(0, end)
}

const costText = computed<string>(() => {
  const value = costUsd.value
  if (value === null) return ''
  const fixed = trimTrailingFractionalZeros(value.toFixed(6))
  return `$${fixed}`
})

const tokenCount = computed<number | null>(() => {
  // The run detail endpoint serialises token usage as ``{ total_tokens }``
  // (``_resolve_token_consumption`` in the runs route). Reading
  // ``total``/``input``/``output`` would always render "Not reported".
  const usage = props.runRecord?.token_consumption as
    | { total_tokens?: unknown }
    | null
    | undefined
  const total = usage?.total_tokens
  return typeof total === 'number' && total > 0 ? total : null
})

const hasUsage = computed(
  () => costUsd.value !== null || tokenCount.value !== null,
)

type FirstRunOutcome = 'complete' | 'failed' | 'cancelled' | 'other'

const outcome = computed<FirstRunOutcome>(() => {
  const status = props.runRecord?.status
  if (status === 'complete') return 'complete'
  if (status === 'failed') return 'failed'
  if (status === 'cancelled') return 'cancelled'
  return 'other'
})

const resultToneClass = computed(() =>
  outcome.value === 'complete'
    ? 'bg-success/10 text-success-text'
    : 'border border-warning/30 bg-warning/10 text-warning-text',
)

const resultTitle = computed(() => {
  switch (outcome.value) {
    case 'complete':
      return t('views.OnboardingWizard.first_run_done_title')
    case 'failed':
      return t('views.OnboardingWizard.first_run_failed_title')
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
    case 'failed':
      return t('views.OnboardingWizard.first_run_failed_body')
    case 'cancelled':
      return t('views.OnboardingWizard.first_run_cancelled_body')
    default:
      return t('views.OnboardingWizard.first_run_terminal_body')
  }
})

const runningTitle = computed(() =>
  props.runRecord?.status === 'pending'
    ? t('views.OnboardingWizard.first_run_queued_title')
    : t('views.OnboardingWizard.first_run_running_title'),
)

const runningBody = computed(() =>
  props.runRecord?.status === 'pending'
    ? t('views.OnboardingWizard.first_run_queued_body')
    : t('views.OnboardingWizard.first_run_running_body'),
)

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

// FAR-2885: the run's real audit events (attested rows of the run's log
// projection) and its real check results. ``null`` means "not loaded / failed",
// so an empty list is a genuine "none recorded", never a fabricated pass.
const auditEntries = computed<RunAuditEntry[]>(() => props.runAudit ?? [])
const checkResults = computed<RunCheckResult[]>(() => props.runChecks ?? [])

/**
 * Render an audit event timestamp. The audit line is a log timestamp, so this
 * reuses the shared ``formatDateLogTimestamp`` formatter; an invalid value falls
 * back to the raw recorded string (via ``toDate``) rather than the shared dash,
 * so an audit line never hides what the run actually recorded.
 */
function formatAuditTime(value: string): string {
  return toDate(value) ? formatDateLogTimestamp(value) : value
}
</script>

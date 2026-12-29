<template>
  <section class="space-y-4" aria-labelledby="reference-stack-wizard-heading" data-testid="reference-stack-wizard">
    <div class="space-y-1">
      <h3 id="reference-stack-wizard-heading" class="text-sm font-semibold" data-testid="reference-stack-wizard-heading">
        {{ $t('components.onboarding.ReferenceStackWizard.title') }}
      </h3>
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.ReferenceStackWizard.subtitle') }}</p>
      <p v-if="preflight" class="text-xs text-muted-foreground" data-testid="reference-stack-wizard-stack">
        {{ $t('components.onboarding.ReferenceStackWizard.stack_summary', { tuple: stackTuple, status: stackStatusText, shape: packagingShape }) }}
      </p>
    </div>

    <p class="sr-only" role="status" aria-live="polite" data-testid="reference-stack-announcement">{{ announcement }}</p>

    <div v-if="loading" class="space-y-2" data-testid="reference-stack-wizard-loading">
      <SkeletonBlock height-class="h-10 w-full" />
      <SkeletonBlock v-for="n in 3" :key="`reference-stack-skeleton-${n}`" height-class="h-12 w-full" />
      <span class="sr-only">{{ $t('components.onboarding.ReferenceStackWizard.loading') }}</span>
    </div>

    <ErrorAlert
      v-if="loadError"
      class="space-y-2"
      data-testid="reference-stack-wizard-load-error"
      :message="loadError"
      :on-retry="loadSteps"
      retry-test-id="reference-stack-wizard-retry"
    />

    <ol
      v-if="steps.length > 0"
      class="space-y-2"
      :aria-label="$t('components.onboarding.ReferenceStackWizard.steps_label')"
      data-testid="reference-stack-wizard-steps"
    >
      <BaseCard
        v-for="step in steps"
        :key="step.key"
        as="li"
        padding="sm"
        class="space-y-1"
        :data-step-key="step.key"
        :data-step-state="step.state"
        data-testid="reference-stack-step"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-sm font-medium" data-testid="reference-stack-step-label">{{ step.label }}</span>
          <span
            class="inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium"
            :class="stateBadgeClass(step.state)"
            data-testid="reference-stack-step-state"
          >{{ stateLabel(step.state) }}</span>
        </div>
        <p class="text-sm text-foreground" data-testid="reference-stack-step-summary">{{ step.summary }}</p>
        <p v-if="step.remedy" class="text-xs text-muted-foreground" data-testid="reference-stack-step-remedy">
          {{ $t('components.onboarding.ReferenceStackWizard.remedy_label', { remedy: step.remedy }) }}
        </p>
        <details v-if="(step.provenance ?? []).length > 0" class="text-xs" data-testid="reference-stack-step-provenance">
          <summary class="cursor-pointer text-muted-foreground" data-testid="reference-stack-step-provenance-summary">{{ $t('components.onboarding.ReferenceStackWizard.provenance_label') }}</summary>
          <RunFieldProvenance :records="step.provenance" />
        </details>
      </BaseCard>
    </ol>

    <div v-if="preflight" class="space-y-3" data-testid="reference-stack-run-form">
      <div class="grid gap-3 sm:grid-cols-3">
        <div class="space-y-1">
          <label for="reference-stack-ticket-ref" class="block text-sm font-medium">
            {{ $t('components.onboarding.ReferenceStackWizard.ticket_ref_label') }}
          </label>
          <Input
            id="reference-stack-ticket-ref"
            v-model="ticketRef"
            type="text"
            :disabled="running"
            :placeholder="$t('components.onboarding.ReferenceStackWizard.ticket_ref_placeholder')"
            :aria-label="$t('components.onboarding.ReferenceStackWizard.ticket_ref_label')"
            data-testid="reference-stack-ticket-ref"
          />
        </div>
        <div class="space-y-1">
          <label for="reference-stack-repository" class="block text-sm font-medium">
            {{ $t('components.onboarding.ReferenceStackWizard.repository_label') }}
          </label>
          <Input
            id="reference-stack-repository"
            v-model="repository"
            type="text"
            :disabled="running"
            :placeholder="$t('components.onboarding.ReferenceStackWizard.repository_placeholder')"
            :aria-label="$t('components.onboarding.ReferenceStackWizard.repository_label')"
            data-testid="reference-stack-repository"
          />
        </div>
        <div class="space-y-1">
          <label for="reference-stack-base-branch" class="block text-sm font-medium">
            {{ $t('components.onboarding.ReferenceStackWizard.base_branch_label') }}
          </label>
          <Input
            id="reference-stack-base-branch"
            v-model="baseBranch"
            type="text"
            :disabled="running"
            :placeholder="$t('components.onboarding.ReferenceStackWizard.base_branch_placeholder')"
            :aria-label="$t('components.onboarding.ReferenceStackWizard.base_branch_label')"
            data-testid="reference-stack-base-branch"
          />
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button type="button" :disabled="!canRun" :loading="running" data-testid="reference-stack-run" @click="handleRun">
          {{ running ? $t('components.onboarding.ReferenceStackWizard.running') : $t('components.onboarding.ReferenceStackWizard.run') }}
        </Button>
        <p v-if="preflight && !preflight.ready_to_run && receipt === null" class="text-xs text-muted-foreground" data-testid="reference-stack-run-blocked">
          {{ $t('components.onboarding.ReferenceStackWizard.run_blocked') }}
        </p>
      </div>
      <ErrorAlert
        v-if="runError"
        class="space-y-2"
        data-testid="reference-stack-run-error"
      >
        <p class="text-sm">{{ runError }}</p>
        <Button
          type="button"
          variant="link"
          size="sm"
          class="ml-2"
          data-testid="reference-stack-run-retry"
          @click="handleRun"
        >
          {{ $t('components.onboarding.ReferenceStackWizard.run_retry') }}
        </Button>
      </ErrorAlert>
    </div>

    <BaseCard v-if="receipt" variant="muted" padding="sm" class="space-y-3" data-testid="reference-stack-receipt">
      <h4 class="text-sm font-semibold">{{ $t('components.onboarding.ReferenceStackWizard.receipt_title') }}</h4>
      <p class="text-sm" data-testid="reference-stack-receipt-outcome" :data-outcome="receipt.outcome">
        <span class="text-muted-foreground">{{ $t('components.onboarding.ReferenceStackWizard.receipt_outcome_label') }}:</span>
        {{ outcomeLabel(receipt.outcome) }}
      </p>
      <div class="space-y-1 text-sm" data-testid="reference-stack-receipt-snapshot">
        <h5 class="text-xs uppercase tracking-wide text-muted-foreground">
          {{ $t('components.onboarding.ReferenceStackWizard.receipt_snapshot_label') }}
        </h5>
        <p data-testid="reference-stack-receipt-snapshot-run-id">
          <span class="text-muted-foreground">{{ $t('components.onboarding.ReferenceStackWizard.receipt_snapshot_run_id') }}:</span>
          <span class="font-mono break-all">{{ receipt.snapshot_identity.run_id ?? $t('components.onboarding.ReferenceStackWizard.not_recorded') }}</span>
        </p>
        <p data-testid="reference-stack-receipt-snapshot-minted-at">
          <span class="text-muted-foreground">{{ $t('components.onboarding.ReferenceStackWizard.receipt_snapshot_minted_at') }}:</span>
          <span class="font-mono break-all">{{ receipt.snapshot_identity.minted_at ?? $t('components.onboarding.ReferenceStackWizard.not_recorded') }}</span>
        </p>
        <p data-testid="reference-stack-receipt-snapshot-digest">
          <span class="text-muted-foreground">{{ $t('components.onboarding.ReferenceStackWizard.receipt_snapshot_digest') }}:</span>
          <span class="font-mono break-all">{{ receipt.snapshot_identity.snapshot_digest }}</span>
        </p>
      </div>
      <div class="space-y-1 text-sm" data-testid="reference-stack-receipt-policy-decisions">
        <h5 class="text-xs uppercase tracking-wide text-muted-foreground">
          {{ $t('components.onboarding.ReferenceStackWizard.receipt_policy_decisions_label') }}
        </h5>
        <ul class="space-y-1">
          <li
            v-for="decision in receipt.policy_decisions ?? []"
            :key="decision.decision_id"
            class="rounded border bg-card px-2 py-1 text-xs"
            data-testid="reference-stack-receipt-policy-decision"
          >
            <span class="font-mono">{{ decision.action }}</span>
            <span class="ml-2 font-medium">{{ decision.outcome }}</span>
            <span class="ml-2 text-muted-foreground">{{ decision.policy_bundle_id }} v{{ decision.policy_bundle_version }}</span>
            <span class="ml-2 font-mono break-all text-muted-foreground">{{ decision.policy_bundle_digest }}</span>
          </li>
        </ul>
      </div>
      <div class="space-y-1" data-testid="reference-stack-receipt-provenance">
        <h5 class="text-xs uppercase tracking-wide text-muted-foreground">
          {{ $t('components.onboarding.ReferenceStackWizard.receipt_provenance_label') }}
        </h5>
        <RunFieldProvenance :records="receipt.per_field_provenance ?? []" />
      </div>
    </BaseCard>
  </section>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import BaseCard from '../ui/BaseCard.vue'
import Button from '../ui/Button.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Input from '../ui/Input.vue'
import RunFieldProvenance from '../runs/RunFieldProvenance.vue'
import SkeletonBlock from '../shared/SkeletonBlock.vue'
import { useReferenceStackWizard } from '../../composables/useReferenceStackWizard'

const { t } = useI18n()
const wizard = useReferenceStackWizard()
const {
  preflight,
  loading,
  loadError,
  running,
  runError,
  receipt,
  steps,
  readyToRun,
  stackTuple,
  stackStatus,
  packagingShape,
} = wizard

const ticketRef = ref('')
const repository = ref('')
const baseBranch = ref('main')

const canRun = computed(
  () =>
    readyToRun.value
    && ticketRef.value.trim().length > 0
    && repository.value.trim().length > 0,
)

const STATE_LABEL_KEYS: Record<string, string> = {
  ready: 'components.onboarding.ReferenceStackWizard.state_ready',
  needs_setup: 'components.onboarding.ReferenceStackWizard.state_needs_setup',
  unavailable: 'components.onboarding.ReferenceStackWizard.state_unavailable',
}

const STATE_BADGE_CLASSES: Record<string, string> = {
  ready: 'bg-info/10 text-info-text',
  needs_setup: 'bg-warning/10 text-warning-text',
  unavailable: 'bg-destructive/10 text-destructive-text',
}

const STACK_STATUS_KEYS: Record<string, string> = {
  supported: 'components.onboarding.ReferenceStackWizard.stack_status_supported',
  not_yet_supported: 'components.onboarding.ReferenceStackWizard.stack_status_not_yet_supported',
  planned: 'components.onboarding.ReferenceStackWizard.stack_status_planned',
}

const stackStatusText = computed(() => {
  const status = stackStatus.value
  const key = STACK_STATUS_KEYS[status]
  return key ? t(key) : status
})

const announcement = computed(() => {
  if (loading.value) return t('components.onboarding.ReferenceStackWizard.announce_loading')
  if (loadError.value) return t('components.onboarding.ReferenceStackWizard.announce_load_error')
  if (running.value) return t('components.onboarding.ReferenceStackWizard.announce_running')
  if (receipt.value) return t('components.onboarding.ReferenceStackWizard.announce_receipt')
  if (steps.value.length > 0) return t('components.onboarding.ReferenceStackWizard.announce_loaded')
  return ''
})

function stateLabel(state: string): string {
  const key = STATE_LABEL_KEYS[state]
  return key ? t(key) : state
}

function stateBadgeClass(state: string): string {
  return STATE_BADGE_CLASSES[state] ?? 'bg-muted text-muted-foreground'
}

function outcomeLabel(outcome: string): string {
  if (outcome === 'created') return t('components.onboarding.ReferenceStackWizard.outcome_created')
  if (outcome === 'deduplicated') return t('components.onboarding.ReferenceStackWizard.outcome_deduplicated')
  return outcome
}

async function loadSteps(): Promise<void> {
  await wizard.loadPreflight()
}

async function handleRun(): Promise<void> {
  await wizard.run({
    ticket_ref: ticketRef.value.trim(),
    repository: repository.value.trim(),
    base_branch: baseBranch.value.trim() || 'main',
  })
}

onMounted(() => {
  void wizard.loadPreflight()
})

onBeforeUnmount(() => {
  wizard.dispose()
})
</script>

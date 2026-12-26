<template>
  <section class="space-y-3" data-testid="first-run-wizard-next-steps">
    <h3 class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.next_steps_title') }}</h3>

    <RunnerPrerequisiteGate
      :runner-readiness="runnerReadiness ?? null"
      :rechecking="runnerRechecking"
      @recheck="emit('recheck-runner')"
      @navigate="emit('navigate')"
    />

    <div v-if="primary" class="flex flex-wrap items-center gap-2" data-testid="first-run-wizard-next-primary">
      <div v-if="primary.kind === 'pr'" class="flex flex-wrap items-center gap-2">
        <a
          :href="primary.url"
          target="_blank"
          rel="noopener noreferrer"
          data-testid="first-run-wizard-next-open-pr"
          class="inline-flex items-center rounded-lg bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >{{ primary.reported ? $t('components.onboarding.FirstRunWizard.result_open_reported_pr') : $t('components.onboarding.FirstRunWizard.result_open_pr') }}</a>
        <span
          v-if="primary.reported"
          data-testid="first-run-wizard-next-open-pr-provenance"
          class="rounded-full bg-warning/10 px-2 py-0.5 text-xs font-medium text-warning-text"
        >{{ $t('components.onboarding.FirstRunWizard.provenance_reported') }}</span>
      </div>
      <a
        v-else-if="primary.kind === 'review'"
        :href="primary.url"
        target="_blank"
        rel="noopener noreferrer"
        data-testid="first-run-wizard-next-open-review"
        class="inline-flex items-center rounded-lg bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >{{ $t('components.onboarding.FirstRunWizard.result_open_review') }}</a>
      <Button
        v-else-if="primary.kind === 'change'"
        type="button"
        data-testid="first-run-wizard-next-inspect-change"
        @click="emit('inspect-change')"
      >
        {{ $t('components.onboarding.FirstRunWizard.result_inspect_change') }}
      </Button>
      <router-link
        v-else-if="primary.kind === 'run'"
        :to="{ name: 'run-detail', params: { id: primary.runId } }"
        data-testid="first-run-wizard-next-open-run"
        class="inline-flex items-center rounded-lg bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition-colors hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_open_run') }}
      </router-link>
    </div>

    <div class="grid gap-2 sm:grid-cols-2">
      <Button
        v-if="changeFacts.postedReview"
        type="button"
        variant="secondary"
        class="justify-center sm:col-span-2"
        data-testid="first-run-wizard-next-fix-review"
        @click="emitFixReview"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_fix_review') }}
      </Button>

      <Button
        v-if="hasJob('find_bug')"
        type="button"
        variant="secondary"
        data-testid="first-run-wizard-next-job-find-bug"
        @click="emit('start-job', 'find_bug')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_job_find_bug') }}
      </Button>
      <Button
        v-if="hasJob('review_pr')"
        type="button"
        variant="secondary"
        data-testid="first-run-wizard-next-job-review-pr"
        @click="emit('start-job', 'review_pr')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_job_review_pr') }}
      </Button>
      <Button
        v-if="hasJob('deliver_ticket')"
        type="button"
        variant="secondary"
        data-testid="first-run-wizard-next-job-deliver-ticket"
        @click="emit('start-job', 'deliver_ticket')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_job_deliver_ticket') }}
      </Button>

      <Button
        v-if="canRunAgain"
        type="button"
        variant="secondary"
        data-testid="first-run-wizard-next-run-again"
        @click="emit('run-again')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_run_again') }}
      </Button>

      <Button
        v-if="evidenceAvailable"
        type="button"
        variant="secondary"
        data-testid="first-run-wizard-next-view-evidence"
        @click="emit('view-evidence')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_view_evidence') }}
      </Button>

      <router-link
        :to="{ name: 'library' }"
        data-testid="first-run-wizard-next-pipeline"
        class="rounded-lg border bg-card px-3 py-2 text-center text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_browse_templates') }}
      </router-link>

      <router-link
        v-if="systemMapsAvailable"
        :to="{ name: 'system-maps' }"
        data-testid="first-run-wizard-next-system-maps"
        class="rounded-lg border bg-card px-3 py-2 text-center text-sm font-medium hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        @click="emit('navigate')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_system_maps') }}
      </router-link>

      <Button
        type="button"
        variant="secondary"
        :disabled="dismissing"
        data-testid="first-run-wizard-next-explore"
        @click="emit('dismiss')"
      >
        {{ $t('components.onboarding.FirstRunWizard.next_leave_explore') }}
      </Button>

      <p
        v-if="dismissError"
        role="alert"
        class="text-sm text-destructive sm:col-span-2"
        data-testid="first-run-wizard-dismiss-error"
      >{{ dismissError }}</p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { components } from '@/lib/api/client'
import Button from '../ui/Button.vue'
import RunnerPrerequisiteGate from './RunnerPrerequisiteGate.vue'
import {
  resolveChangeFacts,
  resolvePrimaryAction,
  type OnboardingChangeEvidence,
  type OnboardingResultState,
  type ResolvedPostedReview,
} from './onboardingOutcome'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

type RunRecord = components['schemas']['RunResponse']

const props = withDefaults(defineProps<{
  state: OnboardingResultState
  runId: string | null
  run: RunRecord | null
  change?: OnboardingChangeEvidence | null
  availableJobs?: FirstRunGoal[]
  canRunAgain?: boolean
  evidenceAvailable?: boolean
  systemMapsAvailable?: boolean
  runnerReadiness?: components['schemas']['RunnerReadiness'] | null
  runnerRechecking?: boolean
  dismissing?: boolean
  dismissError?: string | null
}>(), {
  change: null,
  availableJobs: () => [],
  canRunAgain: false,
  evidenceAvailable: false,
  systemMapsAvailable: false,
  runnerReadiness: null,
  runnerRechecking: false,
  dismissing: false,
  dismissError: null,
})

const emit = defineEmits<{
  (e: 'run-again'): void
  (e: 'inspect-change'): void
  (e: 'view-evidence'): void
  (e: 'fix-review', review: ResolvedPostedReview): void
  (e: 'start-job', goal: FirstRunGoal): void
  (e: 'dismiss'): void
  (e: 'navigate'): void
  (e: 'recheck-runner'): void
}>()

const changeFacts = computed(() => resolveChangeFacts(props.run, props.change))
const primary = computed(() => resolvePrimaryAction(props.state, props.runId, changeFacts.value))

function hasJob(goal: FirstRunGoal): boolean {
  return props.availableJobs.includes(goal)
}

function emitFixReview(): void {
  const review = changeFacts.value.postedReview
  if (review) emit('fix-review', review)
}
</script>

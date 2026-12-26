<template>
  <DataCard
    v-if="facts.hasAny"
    ref="rootRef"
    as="section"
    padding="md"
    class="space-y-3"
    data-testid="first-run-wizard-change"
  >
    <div v-if="facts.hasObservedChange" class="space-y-2" data-testid="first-run-wizard-observed-change">
      <h3
        ref="headingRef"
        tabindex="-1"
        class="rounded text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {{ $t('components.onboarding.FirstRunWizard.observed_change_title') }}
      </h3>
      <dl class="grid gap-2 text-sm sm:grid-cols-2">
        <div
          v-if="facts.hasChangedFiles"
          class="sm:col-span-2"
          data-testid="first-run-wizard-change-files"
        >
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_files') }}
          </dt>
          <dd class="mt-1">
            <ul class="list-disc space-y-0.5 pl-5">
              <li v-for="file in facts.changedFiles" :key="file" class="font-mono text-xs break-all">{{ file }}</li>
            </ul>
          </dd>
        </div>
        <div v-if="facts.branchName">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_branch') }}
          </dt>
          <dd class="mt-1 font-mono text-xs break-all" data-testid="first-run-wizard-change-branch">
            {{ facts.branchName }}
          </dd>
        </div>
        <div v-if="facts.commitSha">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_commit') }}
          </dt>
          <dd class="mt-1 font-mono text-xs break-all" data-testid="first-run-wizard-change-commit">
            {{ facts.commitSha }}
          </dd>
        </div>
        <div v-if="facts.worktreePath" class="sm:col-span-2">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_worktree') }}
          </dt>
          <dd class="mt-1 font-mono text-xs break-all" data-testid="first-run-wizard-change-worktree">
            {{ facts.worktreePath }}
          </dd>
        </div>
        <div v-if="facts.observedPrUrls.length > 0" class="sm:col-span-2">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_pull_requests') }}
          </dt>
          <dd class="mt-1 space-y-1">
            <p v-for="url in facts.observedPrUrls" :key="url">
              <a
                :href="url"
                target="_blank"
                rel="noopener noreferrer"
                data-testid="first-run-wizard-change-observed-pr"
                class="text-xs text-primary-text underline break-all"
              >{{ url }}</a>
            </p>
          </dd>
        </div>
        <div v-if="facts.postedReview" class="sm:col-span-2" data-testid="first-run-wizard-change-review">
          <dt class="text-xs uppercase tracking-wide text-muted-foreground">
            {{ $t('components.onboarding.FirstRunWizard.change_posted_review') }}
          </dt>
          <dd class="mt-1 space-y-1 text-xs">
            <p v-if="facts.postedReview.status">
              <span class="font-medium">{{ $t('components.onboarding.FirstRunWizard.change_review_status') }}:</span>
              {{ facts.postedReview.status }}
            </p>
            <p v-if="facts.postedReview.id">
              <span class="font-medium">{{ $t('components.onboarding.FirstRunWizard.change_review_id') }}:</span>
              <code class="font-mono">{{ facts.postedReview.id }}</code>
            </p>
            <p v-if="facts.postedReview.url">
              <a
                :href="facts.postedReview.url"
                target="_blank"
                rel="noopener noreferrer"
                data-testid="first-run-wizard-change-review-link"
                class="text-primary-text underline break-all"
              >{{ $t('components.onboarding.FirstRunWizard.result_open_review') }}</a>
            </p>
          </dd>
        </div>
      </dl>
    </div>
    <div v-if="facts.reportedPrUrls.length > 0" class="space-y-2" data-testid="first-run-wizard-reported-change">
      <h3 class="text-sm font-semibold">{{ $t('components.onboarding.FirstRunWizard.reported_change_title') }}</h3>
      <p class="text-xs text-muted-foreground">{{ $t('components.onboarding.FirstRunWizard.reported_change_hint') }}</p>
      <ul class="space-y-1">
        <li v-for="url in facts.reportedPrUrls" :key="url">
          <a
            :href="url"
            target="_blank"
            rel="noopener noreferrer"
            data-testid="first-run-wizard-change-reported-pr"
            class="text-xs text-primary-text underline break-all"
          >{{ url }}</a>
        </li>
      </ul>
    </div>
  </DataCard>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import DataCard from '../ui/DataCard.vue'
import type { ResolvedChangeFacts } from './onboardingOutcome'

defineProps<{
  facts: ResolvedChangeFacts
}>()

const rootRef = ref<InstanceType<typeof DataCard> | null>(null)
const headingRef = ref<HTMLElement | null>(null)

function focusChange(): void {
  const section = rootRef.value?.$el as HTMLElement | undefined
  if (section && typeof section.scrollIntoView === 'function') {
    section.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }
  headingRef.value?.focus()
}

defineExpose({ focusChange })
</script>

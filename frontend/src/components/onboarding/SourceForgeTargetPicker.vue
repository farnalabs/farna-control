<template>
  <section class="space-y-3" data-testid="first-run-wizard-source-target">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <p class="text-sm font-medium" data-testid="first-run-wizard-source-target-heading">
        {{ $t('components.onboarding.OnboardingSourceStep.picker.heading', { repository: repositoryNounLower }) }}
      </p>
      <Button
        type="button"
        variant="plain"
        size="sm"
        class="min-h-11"
        data-testid="first-run-wizard-source-repo-mode-toggle"
        @click="toggleMode"
      >
        {{ mode === 'pick'
          ? $t('components.onboarding.OnboardingSourceStep.picker.enter_manually')
          : $t('components.onboarding.OnboardingSourceStep.picker.choose_from_list') }}
      </Button>
    </div>

    <template v-if="mode === 'manual'">
      <SourceForgeTargetManualForm
        :id-prefix="idPrefix"
        :owner-required="ownerRequired"
        :owner-noun="ownerNoun"
        :repository-noun="repositoryNoun"
        :repository-noun-lower="repositoryNounLower"
        :pull-request-noun="pullRequestNoun"
        :uses-pull-request="usesPullRequest"
        :owner="manualOwner"
        :repository="manualRepository"
        :branch-ref="manualRef"
        :pull-request-number="manualPrNumber"
        @update:owner="manualOwner = $event"
        @update:repository="manualRepository = $event"
        @update:branch-ref="manualRef = $event"
        @update:pull-request-number="manualPrNumber = $event"
      />
    </template>

    <template v-else>
      <div v-if="needsOwnerContext" class="space-y-1">
        <label :for="`${idPrefix}-owner-context`" class="block text-sm font-medium">{{ ownerNoun }}</label>
        <div class="flex flex-wrap items-center gap-2">
          <Input
            :id="`${idPrefix}-owner-context`"
            v-model="ownerContext"
            type="text"
            class="min-w-0 flex-1 min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.owner_placeholder', { noun: ownerNoun.toLowerCase() })"
            data-testid="first-run-wizard-source-owner-context"
            @keyup.enter="loadRepositories"
          />
          <Button
            type="button"
            variant="secondary"
            class="min-h-11"
            :loading="repoLoading"
            :disabled="!ownerContext.trim()"
            data-testid="first-run-wizard-source-load-repositories"
            @click="loadRepositories"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.picker.load_list') }}
          </Button>
        </div>
      </div>

      <p
        v-if="!needsOwnerContext && repoLoading"
        class="text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="first-run-wizard-source-repositories-loading"
      >
        {{ $t('components.onboarding.OnboardingSourceStep.picker.loading_repositories', { repository: repositoryNounLower }) }}
      </p>
      <p
        v-else-if="needsOwnerContext && repoLoading"
        class="text-sm text-muted-foreground"
        aria-live="polite"
        data-testid="first-run-wizard-source-repositories-loading"
      >
        {{ $t('components.onboarding.OnboardingSourceStep.picker.loading_repositories', { repository: repositoryNounLower }) }}
      </p>
      <ErrorAlert
        v-else-if="repoError"
        :message="errorMessage(repoError)"
        :on-retry="loadRepositories"
        retry-test-id="first-run-wizard-source-repositories-retry"
        compact
        data-testid="first-run-wizard-source-repositories-error"
      >
        <template #actions>
          <Button
            type="button"
            variant="plain"
            size="sm"
            class="min-h-11"
            data-testid="first-run-wizard-source-repositories-manual"
            @click="toggleMode"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.picker.enter_manually') }}
          </Button>
        </template>
      </ErrorAlert>
      <EmptyState
        v-else-if="repositoriesLoaded && repoOptions.length === 0"
        variant="bare"
        :title="$t('components.onboarding.OnboardingSourceStep.picker.empty_repositories_title', { repository: repositoryNounLower })"
        :description="$t('components.onboarding.OnboardingSourceStep.picker.empty_repositories_description')"
        data-testid="first-run-wizard-source-repositories-empty"
      >
        <Button
          type="button"
          variant="secondary"
          size="sm"
          class="min-h-11"
          data-testid="first-run-wizard-source-repositories-manual"
          @click="toggleMode"
        >
          {{ $t('components.onboarding.OnboardingSourceStep.picker.enter_manually') }}
        </Button>
      </EmptyState>

      <div v-if="!repoLoading && !repoError && repoOptions.length > 0" class="space-y-1">
        <label :for="`${idPrefix}-repository`" class="block text-sm font-medium">{{ repositoryNoun }}</label>
        <AppSelect
          :aria-label="repositoryNoun"
          :input-id="`${idPrefix}-repository`"
          :model-value="selectedRepoKey ?? ''"
          :options="repoOptions"
          option-label="label"
          option-value="value"
          class="w-full"
          data-testid="first-run-wizard-source-repository"
          @update:model-value="selectRepository"
        />
      </div>

      <template v-if="hasSelectedRepository">
        <div class="space-y-1">
          <label :for="`${idPrefix}-ref`" class="block text-sm font-medium">
            {{ $t('components.onboarding.OnboardingSourceStep.picker.ref_label') }}
          </label>
          <p
            v-if="branchLoading"
            class="text-sm text-muted-foreground"
            aria-live="polite"
            data-testid="first-run-wizard-source-branches-loading"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.picker.loading_branches') }}
          </p>
          <ErrorAlert
            v-else-if="branchError"
            :message="errorMessage(branchError)"
            :on-retry="loadBranches"
            retry-test-id="first-run-wizard-source-branches-retry"
            compact
            data-testid="first-run-wizard-source-branches-error"
          />
          <EmptyState
            v-else-if="branchesLoaded && branchOptions.length === 0"
            variant="bare"
            :title="$t('components.onboarding.OnboardingSourceStep.picker.empty_branches_title')"
            :description="$t('components.onboarding.OnboardingSourceStep.picker.empty_branches_description')"
            data-testid="first-run-wizard-source-branches-empty"
          />
          <Input
            v-if="branchManual"
            :id="`${idPrefix}-ref`"
            v-model="manualSelectedRef"
            type="text"
            class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
            :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.ref_placeholder')"
            data-testid="first-run-wizard-source-ref-input"
          />
          <template v-else-if="branchOptions.length > 0">
            <AppSelect
              :aria-label="$t('components.onboarding.OnboardingSourceStep.picker.ref_label')"
              :input-id="`${idPrefix}-ref`"
              :model-value="selectedRef"
              :options="branchOptions"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="first-run-wizard-source-branch"
              @update:model-value="selectBranch"
            />
            <Button
              type="button"
              variant="plain"
              size="sm"
              class="min-h-11"
              data-testid="first-run-wizard-source-ref-manual-toggle"
              @click="enterManualRef"
            >
              {{ $t('components.onboarding.OnboardingSourceStep.picker.enter_ref_manually') }}
            </Button>
          </template>
        </div>

        <div v-if="usesPullRequest" class="space-y-1">
          <label :for="`${idPrefix}-pull-request`" class="block text-sm font-medium">
            {{ pullRequestNoun }}
          </label>
          <p
            v-if="prLoading"
            class="text-sm text-muted-foreground"
            aria-live="polite"
            data-testid="first-run-wizard-source-pull-requests-loading"
          >
            {{ $t('components.onboarding.OnboardingSourceStep.picker.loading_pull_requests', { pullRequest: pullRequestNoun.toLowerCase() }) }}
          </p>
          <ErrorAlert
            v-else-if="prError"
            :message="errorMessage(prError)"
            :on-retry="loadPullRequests"
            retry-test-id="first-run-wizard-source-pull-requests-retry"
            compact
            data-testid="first-run-wizard-source-pull-requests-error"
          >
            <template #actions>
              <Button
                type="button"
                variant="plain"
                size="sm"
                class="min-h-11"
                data-testid="first-run-wizard-source-pull-requests-manual"
                @click="openPullRequestFallback"
              >
                {{ $t('components.onboarding.OnboardingSourceStep.picker.enter_pull_request_manually', { pullRequest: pullRequestNoun.toLowerCase() }) }}
              </Button>
            </template>
          </ErrorAlert>
          <EmptyState
            v-else-if="pullRequestsLoaded && prOptions.length === 0"
            variant="bare"
            :title="$t('components.onboarding.OnboardingSourceStep.picker.empty_pull_requests_title', { pullRequest: pullRequestNoun.toLowerCase() })"
            :description="$t('components.onboarding.OnboardingSourceStep.picker.empty_pull_requests_description')"
            data-testid="first-run-wizard-source-pull-requests-empty"
          >
            <Button
              type="button"
              variant="secondary"
              size="sm"
              class="min-h-11"
              data-testid="first-run-wizard-source-pull-requests-manual"
              @click="openPullRequestFallback"
            >
              {{ $t('components.onboarding.OnboardingSourceStep.picker.enter_pull_request_manually', { pullRequest: pullRequestNoun.toLowerCase() }) }}
            </Button>
          </EmptyState>
          <template v-else-if="prOptions.length > 0">
            <AppSelect
              :aria-label="pullRequestNoun"
              :input-id="`${idPrefix}-pull-request`"
              :model-value="selectedPrNumber ?? ''"
              :options="prOptions"
              option-label="label"
              option-value="value"
              class="w-full"
              data-testid="first-run-wizard-source-pull-request"
              @update:model-value="selectPullRequest"
            />
          </template>
        </div>
      </template>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Input from '../ui/Input.vue'
import SourceForgeTargetManualForm from './SourceForgeTargetManualForm.vue'
import {
  CODE_SOURCE_PROVIDER_PROFILES,
  ownerContextNoun,
  terminologyKey,
  type CodeSourceCapability,
  type CodeSourceProviderId,
  type CodeSourceTerminology,
  type SourceErrorKind,
  type SourceForgeTarget,
} from '../../composables/onboardingSourceSelection'
import { useSourceForgeTargetPicker } from '../../composables/useSourceForgeTargetPicker'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

const props = withDefaults(defineProps<{
  connectorId: string
  provider: CodeSourceProviderId
  goal?: FirstRunGoal
  initialTarget?: SourceForgeTarget | null
  terminology?: CodeSourceTerminology | null
  capabilities?: readonly CodeSourceCapability[] | null
}>(), {
  goal: 'find_bug',
  initialTarget: null,
  terminology: null,
  capabilities: null,
})

const emit = defineEmits<{
  (e: 'update:value', value: SourceForgeTarget | null): void
}>()

const { t } = useI18n()
const idPrefix = 'first-run-wizard-source'

const profile = computed(() => CODE_SOURCE_PROVIDER_PROFILES[props.provider])
const resolvedTerminology = computed<CodeSourceTerminology>(() => props.terminology ?? profile.value.terminology)
const resolvedCapabilities = computed<readonly CodeSourceCapability[]>(() => props.capabilities ?? profile.value.capabilities)

const repositoryNoun = computed(() => t(
  `components.onboarding.OnboardingSourceStep.terminology.${terminologyKey(resolvedTerminology.value.repository, 'repository')}`,
))
const repositoryNounLower = computed(() => repositoryNoun.value.toLowerCase())
const pullRequestNoun = computed(() => t(
  `components.onboarding.OnboardingSourceStep.terminology.${terminologyKey(resolvedTerminology.value.pull_request, 'pull_request')}`,
))
const ownerNoun = computed(() => {
  const noun = ownerContextNoun(props.provider)
  if (noun === 'workspace') return t('components.onboarding.OnboardingSourceStep.terminology.workspace')
  if (noun === 'project') return t('components.onboarding.OnboardingSourceStep.terminology.project')
  return t('components.onboarding.OnboardingSourceStep.terminology.owner')
})

const {
  mode,
  ownerContext,
  repositoriesLoaded,
  repoLoading,
  repoError,
  selectedRepoKey,
  branchesLoaded,
  branchLoading,
  branchError,
  selectedRef,
  branchManual,
  manualSelectedRef,
  pullRequestsLoaded,
  prLoading,
  prError,
  selectedPrNumber,
  manualOwner,
  manualRepository,
  manualRef,
  manualPrNumber,
  usesPullRequest,
  needsOwnerContext,
  ownerRequired,
  repoOptions,
  branchOptions,
  prOptions,
  target,
  hasSelectedRepository,
  loadRepositories,
  selectRepository,
  loadBranches,
  selectBranch,
  enterManualRef,
  loadPullRequests,
  selectPullRequest,
  toggleMode,
  openPullRequestFallback,
  startInitialLoad,
} = useSourceForgeTargetPicker({
  connectorId: () => props.connectorId,
  provider: () => props.provider,
  goal: () => props.goal,
  initialTarget: () => props.initialTarget,
  capabilities: () => resolvedCapabilities.value,
})

watch(target, next => emit('update:value', next), { immediate: true })

function errorMessage(kind: SourceErrorKind): string {
  return t(`components.onboarding.OnboardingSourceStep.errors.${kind}`)
}

onMounted(() => {
  startInitialLoad()
})
</script>

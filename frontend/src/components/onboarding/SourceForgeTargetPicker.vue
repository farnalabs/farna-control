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
      <div class="space-y-1">
        <label :for="`${idPrefix}-manual-owner`" class="block text-sm font-medium">{{ ownerNoun }}</label>
        <Input
          :id="`${idPrefix}-manual-owner`"
          v-model="manualOwner"
          type="text"
          class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.owner_placeholder', { noun: ownerNoun.toLowerCase() })"
          data-testid="first-run-wizard-source-manual-owner"
        />
      </div>
      <div class="space-y-1">
        <label :for="`${idPrefix}-manual-repository`" class="block text-sm font-medium">{{ repositoryNoun }}</label>
        <Input
          :id="`${idPrefix}-manual-repository`"
          v-model="manualRepository"
          type="text"
          class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.repository_placeholder', { repository: repositoryNounLower })"
          data-testid="first-run-wizard-source-manual-repository"
        />
      </div>
      <div class="space-y-1">
        <label :for="`${idPrefix}-manual-ref`" class="block text-sm font-medium">
          {{ $t('components.onboarding.OnboardingSourceStep.picker.ref_label') }}
        </label>
        <Input
          :id="`${idPrefix}-manual-ref`"
          v-model="manualRef"
          type="text"
          class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.ref_placeholder')"
          data-testid="first-run-wizard-source-manual-ref"
        />
      </div>
      <div v-if="usesPullRequest" class="space-y-1">
        <label :for="`${idPrefix}-manual-pr`" class="block text-sm font-medium">
          {{ $t('components.onboarding.OnboardingSourceStep.picker.pull_request_number_label', { pullRequest: pullRequestNoun }) }}
        </label>
        <Input
          :id="`${idPrefix}-manual-pr`"
          v-model="manualPrNumber"
          type="text"
          inputmode="numeric"
          class="w-full min-h-11 rounded-lg border border-input bg-background px-3 py-2 text-sm"
          :placeholder="$t('components.onboarding.OnboardingSourceStep.picker.pull_request_number_placeholder')"
          data-testid="first-run-wizard-source-manual-pr"
        />
      </div>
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
        v-else-if="repositoriesLoaded && repositories.length === 0"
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

      <div v-if="!repoLoading && !repoError && repositories.length > 0" class="space-y-1">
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

      <template v-if="selectedRepository !== null">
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
              @click="branchManual = true"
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
/**
 * Provider-neutral repository/project, branch/ref and open pull-request picker.
 *
 * Every list comes from the bounded code-source listing endpoints
 * (`/api/v1/connectors/{id}/code-source/{repositories,branches,pull-requests}`)
 * so native terminology and upstream failure mapping stay on the backend. A
 * manual owner/repository/ref fallback (plus a pull/merge request number for
 * Review a PR) keeps every error or empty state non-dead-ending.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { api, type components } from '@/lib/api/client'
import AppSelect from '../shared/AppSelect.vue'
import Button from '../ui/Button.vue'
import EmptyState from '../shared/EmptyState.vue'
import ErrorAlert from '../shared/ErrorAlert.vue'
import Input from '../ui/Input.vue'
import {
  classifySourceError,
  goalUsesPullRequest,
  ownerContextNoun,
  parseRepositoryItem,
  providerNeedsContextOwnerForListing,
  providerRequiresOwner,
  type CodeSourceProviderId,
  type SourceErrorKind,
  type SourceForgeTarget,
} from '../../composables/onboardingSourceSelection'
import type { FirstRunGoal } from '../../stores/onboardingFirstRun'

type CodeSourceListItem = components['schemas']['CodeSourceListItem']

const props = withDefaults(defineProps<{
  connectorId: string
  provider: CodeSourceProviderId
  goal?: FirstRunGoal
  initialTarget?: SourceForgeTarget | null
}>(), {
  goal: 'find_bug',
  initialTarget: null,
})

const emit = defineEmits<{
  (e: 'update:value', value: SourceForgeTarget | null): void
}>()

const { t } = useI18n()
const idPrefix = 'first-run-wizard-source'

const usesPullRequest = computed(() => goalUsesPullRequest(props.goal))
const needsOwnerContext = computed(() => providerNeedsContextOwnerForListing(props.provider))
const ownerRequired = computed(() => providerRequiresOwner(props.provider))

const repositoryNoun = computed(() => (
  props.provider === 'gitlab'
    ? t('components.onboarding.OnboardingSourceStep.terminology.project')
    : t('components.onboarding.OnboardingSourceStep.terminology.repository')
))
const repositoryNounLower = computed(() => repositoryNoun.value.toLowerCase())
const pullRequestNoun = computed(() => (
  props.provider === 'gitlab'
    ? t('components.onboarding.OnboardingSourceStep.terminology.merge_request')
    : t('components.onboarding.OnboardingSourceStep.terminology.pull_request')
))
const ownerNoun = computed(() => {
  const noun = ownerContextNoun(props.provider)
  if (noun === 'workspace') return t('components.onboarding.OnboardingSourceStep.terminology.workspace')
  if (noun === 'project') return t('components.onboarding.OnboardingSourceStep.terminology.project')
  return t('components.onboarding.OnboardingSourceStep.terminology.owner')
})

const mode = ref<'pick' | 'manual'>(props.initialTarget ? 'manual' : 'pick')

const ownerContext = ref(props.initialTarget?.owner ?? '')
const repositories = ref<CodeSourceListItem[]>([])
const repositoriesLoaded = ref(false)
const repoLoading = ref(false)
const repoError = ref<SourceErrorKind | null>(null)
const selectedRepoKey = ref<string | null>(null)

const branches = ref<CodeSourceListItem[]>([])
const branchesLoaded = ref(false)
const branchLoading = ref(false)
const branchError = ref<SourceErrorKind | null>(null)
const selectedRef = ref('')
const branchManual = ref(false)
const manualSelectedRef = ref('')

const pullRequests = ref<CodeSourceListItem[]>([])
const pullRequestsLoaded = ref(false)
const prLoading = ref(false)
const prError = ref<SourceErrorKind | null>(null)
const selectedPrNumber = ref<string | null>(null)

const manualOwner = ref(props.initialTarget?.owner ?? '')
const manualRepository = ref(props.initialTarget?.repository ?? '')
const manualRef = ref(props.initialTarget?.ref ?? 'main')
const manualPrNumber = ref(props.initialTarget?.pullRequestNumber ?? '')

interface SelectedRepository {
  owner: string | null
  repository: string
  defaultBranch: string | null
}

const selectedRepository = ref<SelectedRepository | null>(null)

const repoOptions = computed(() => repositories.value.map((item, index) => ({
  value: String(index),
  label: item.name ?? String(item.id ?? index),
})))
const branchOptions = computed(() => branches.value
  .map(branch => branch.name)
  .filter((name): name is string => typeof name === 'string' && name.length > 0)
  .map(name => ({ value: name, label: name })))
const prOptions = computed(() => pullRequests.value
  .filter(item => item.number !== null && item.number !== undefined)
  .map(item => ({
    value: String(item.number),
    label: `#${String(item.number)} ${item.title ?? ''}`.trim(),
  })))

const target = computed<SourceForgeTarget | null>(() => {
  if (mode.value === 'manual') {
    const owner = manualOwner.value.trim()
    const repository = manualRepository.value.trim()
    const ref = manualRef.value.trim()
    const number = usesPullRequest.value ? manualPrNumber.value.trim() : ''
    if (!repository || !ref) return null
    if (ownerRequired.value && !owner) return null
    if (usesPullRequest.value && !number) return null
    return {
      owner: owner || null,
      repository,
      ref,
      pullRequestNumber: usesPullRequest.value ? number : null,
    }
  }
  const selected = selectedRepository.value
  if (!selected) return null
  const ref = branchManual.value ? manualSelectedRef.value.trim() : selectedRef.value.trim()
  const number = usesPullRequest.value ? (selectedPrNumber.value ?? '').trim() : ''
  if (!ref) return null
  if (ownerRequired.value && !selected.owner) return null
  if (usesPullRequest.value && !number) return null
  return {
    owner: selected.owner,
    repository: selected.repository,
    ref,
    pullRequestNumber: usesPullRequest.value ? number : null,
  }
})

watch(target, next => emit('update:value', next), { immediate: true })

let reposToken = 0
let branchesToken = 0
let prToken = 0

function errorMessage(kind: SourceErrorKind): string {
  return t(`components.onboarding.OnboardingSourceStep.errors.${kind}`)
}

function resetRepositorySelection(): void {
  selectedRepoKey.value = null
  selectedRepository.value = null
  branches.value = []
  branchesLoaded.value = false
  branchError.value = null
  selectedRef.value = ''
  branchManual.value = false
  manualSelectedRef.value = ''
  pullRequests.value = []
  pullRequestsLoaded.value = false
  prError.value = null
  selectedPrNumber.value = null
}

async function loadRepositories(): Promise<void> {
  if (needsOwnerContext.value && !ownerContext.value.trim()) return
  const token = ++reposToken
  repoLoading.value = true
  repoError.value = null
  repositoriesLoaded.value = false
  repositories.value = []
  resetRepositorySelection()
  try {
    const owner = ownerContext.value.trim()
    const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/code-source/repositories', {
      params: {
        path: { connector_id: props.connectorId },
        query: { limit: 100, ...(owner ? { owner } : {}) },
      },
    })
    if (token !== reposToken) return
    if (error || !data) {
      repoError.value = classifySourceError(error, response?.status, 'list')
      return
    }
    repositories.value = data.items ?? []
    repositoriesLoaded.value = true
  } catch (error: unknown) {
    if (token !== reposToken) return
    repoError.value = classifySourceError(error, undefined, 'list')
  } finally {
    if (token === reposToken) repoLoading.value = false
  }
}

function selectRepository(value: unknown): void {
  const key = String(value)
  const index = Number.parseInt(key, 10)
  const item = Number.isNaN(index) ? undefined : repositories.value[index]
  selectedRepoKey.value = key
  if (!item) {
    selectedRepository.value = null
    return
  }
  const parsed = parseRepositoryItem(props.provider, item.name, ownerContext.value)
  if (!parsed) {
    selectedRepository.value = null
    return
  }
  selectedRepository.value = {
    owner: parsed.owner,
    repository: parsed.repository,
    defaultBranch: item.default_branch ?? null,
  }
  branches.value = []
  branchesLoaded.value = false
  branchError.value = null
  selectedRef.value = ''
  branchManual.value = false
  manualSelectedRef.value = ''
  pullRequests.value = []
  pullRequestsLoaded.value = false
  prError.value = null
  selectedPrNumber.value = null
  void loadBranches()
  if (usesPullRequest.value) void loadPullRequests()
}

async function loadBranches(): Promise<void> {
  const selected = selectedRepository.value
  if (!selected) return
  const token = ++branchesToken
  branchLoading.value = true
  branchError.value = null
  branchesLoaded.value = false
  branches.value = []
  try {
    const owner = selected.owner ?? ''
    const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/code-source/branches', {
      params: {
        path: { connector_id: props.connectorId },
        query: {
          repository: selected.repository,
          limit: 100,
          ...(owner ? { owner } : {}),
        },
      },
    })
    if (token !== branchesToken) return
    if (error || !data) {
      branchError.value = classifySourceError(error, response?.status, 'list')
      branchManual.value = true
      manualSelectedRef.value = selected.defaultBranch ?? ''
      selectedRef.value = ''
      return
    }
    branches.value = data.items ?? []
    branchesLoaded.value = true
    const names = branchOptions.value.map(option => option.value)
    if (names.length === 0) {
      branchManual.value = true
      manualSelectedRef.value = selected.defaultBranch ?? ''
      selectedRef.value = ''
      return
    }
    if (selected.defaultBranch && names.includes(selected.defaultBranch)) {
      branchManual.value = false
      selectedRef.value = selected.defaultBranch
    } else if (selected.defaultBranch) {
      branchManual.value = true
      manualSelectedRef.value = selected.defaultBranch
      selectedRef.value = ''
    } else {
      branchManual.value = false
      selectedRef.value = names[0]
    }
  } catch (error: unknown) {
    if (token !== branchesToken) return
    branchError.value = classifySourceError(error, undefined, 'list')
    branchManual.value = true
    manualSelectedRef.value = selected.defaultBranch ?? ''
  } finally {
    if (token === branchesToken) branchLoading.value = false
  }
}

function selectBranch(value: unknown): void {
  selectedRef.value = String(value)
}

async function loadPullRequests(): Promise<void> {
  const selected = selectedRepository.value
  if (!selected || !usesPullRequest.value) return
  const token = ++prToken
  prLoading.value = true
  prError.value = null
  pullRequestsLoaded.value = false
  pullRequests.value = []
  selectedPrNumber.value = null
  try {
    const owner = selected.owner ?? ''
    const { data, error, response } = await api.GET('/api/v1/connectors/{connector_id}/code-source/pull-requests', {
      params: {
        path: { connector_id: props.connectorId },
        query: {
          repository: selected.repository,
          limit: 100,
          ...(owner ? { owner } : {}),
        },
      },
    })
    if (token !== prToken) return
    if (error || !data) {
      prError.value = classifySourceError(error, response?.status, 'list')
      return
    }
    pullRequests.value = data.items ?? []
    pullRequestsLoaded.value = true
  } catch (error: unknown) {
    if (token !== prToken) return
    prError.value = classifySourceError(error, undefined, 'list')
  } finally {
    if (token === prToken) prLoading.value = false
  }
}

function selectPullRequest(value: unknown): void {
  selectedPrNumber.value = String(value)
  const match = pullRequests.value.find(item => String(item.number) === String(value))
  const targetBranch = match?.target_branch ?? null
  if (targetBranch) {
    selectedRef.value = targetBranch
    branchManual.value = false
    if (!branchOptions.value.some(option => option.value === targetBranch)) {
      manualSelectedRef.value = targetBranch
      branchManual.value = true
    }
  }
}

function preferredRef(selected: SelectedRepository): string {
  return selectedRef.value || manualSelectedRef.value || selected.defaultBranch || 'main'
}

function prefillManualFromSelection(): void {
  const selected = selectedRepository.value
  if (!selected) return
  manualOwner.value = selected.owner ?? manualOwner.value
  manualRepository.value = selected.repository
  manualRef.value = preferredRef(selected)
  if (usesPullRequest.value) manualPrNumber.value = selectedPrNumber.value ?? manualPrNumber.value
}

function toggleMode(): void {
  if (mode.value === 'pick') {
    prefillManualFromSelection()
    mode.value = 'manual'
    return
  }
  mode.value = 'pick'
  if (!repositoriesLoaded.value) void loadRepositories()
}

function openPullRequestFallback(): void {
  prefillManualFromSelection()
  mode.value = 'manual'
}

onMounted(() => {
  if (mode.value === 'pick' && !needsOwnerContext.value) void loadRepositories()
})

watch(
  () => props.connectorId,
  () => {
    repositories.value = []
    repositoriesLoaded.value = false
    repoError.value = null
    resetRepositorySelection()
    if (mode.value === 'pick' && !needsOwnerContext.value) void loadRepositories()
  },
)

onBeforeUnmount(() => {
  reposToken += 1
  branchesToken += 1
  prToken += 1
})
</script>

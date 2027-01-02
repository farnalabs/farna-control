import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api, type components } from '../lib/api/client'
import {
  classifySourceError,
  goalSupportedByCapabilities,
  goalUsesPullRequest,
  parseRepositoryItem,
  providerNeedsContextOwnerForListing,
  providerRequiresOwner,
  type CodeSourceCapability,
  type CodeSourceProviderId,
  type SourceErrorKind,
  type SourceForgeTarget,
} from './onboardingSourceSelection'
import type { FirstRunGoal } from '../stores/onboardingFirstRun'

type CodeSourceListItem = components['schemas']['CodeSourceListItem']

export interface SelectedRepository {
  owner: string | null
  repository: string
  defaultBranch: string | null
}

export interface UseSourceForgeTargetPickerOptions {
  connectorId: () => string
  provider: () => CodeSourceProviderId
  goal: () => FirstRunGoal
  initialTarget: () => SourceForgeTarget | null
  capabilities: () => readonly CodeSourceCapability[]
}

export function useSourceForgeTargetPicker(options: UseSourceForgeTargetPickerOptions) {
  const initial = options.initialTarget()

  const mode = ref<'pick' | 'manual'>(initial ? 'manual' : 'pick')

  const ownerContext = ref(initial?.owner ?? '')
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

  const manualOwner = ref(initial?.owner ?? '')
  const manualRepository = ref(initial?.repository ?? '')
  const manualRef = ref(initial?.ref ?? 'main')
  const manualPrNumber = ref(initial?.pullRequestNumber ?? '')

  const selectedRepository = ref<SelectedRepository | null>(null)

  const goalRequiresPullRequest = computed(() => goalUsesPullRequest(options.goal()))
  const needsOwnerContext = computed(() => providerNeedsContextOwnerForListing(options.provider()))
  const ownerRequired = computed(() => providerRequiresOwner(options.provider()))
  const goalSupported = computed(() => goalSupportedByCapabilities(options.capabilities(), options.goal()))
  const usesPullRequest = computed(() => goalRequiresPullRequest.value && goalSupported.value)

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

  function manualTarget(): SourceForgeTarget | null {
    const owner = ownerRequired.value ? manualOwner.value.trim() : ''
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

  function pickedTarget(): SourceForgeTarget | null {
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
  }

  const target = computed<SourceForgeTarget | null>(() => {
    if (!goalSupported.value) return null
    if (mode.value === 'manual') return manualTarget()
    return pickedTarget()
  })

  let reposToken = 0
  let branchesToken = 0
  let prToken = 0

  function clearPullRequests(): void {
    prToken += 1
    prLoading.value = false
    pullRequests.value = []
    pullRequestsLoaded.value = false
    prError.value = null
    selectedPrNumber.value = null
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
    clearPullRequests()
  }

  function currentPickedRef(): string {
    return (branchManual.value ? manualSelectedRef.value : selectedRef.value).trim()
  }

  function applyRefSelection(ref: string, names: readonly string[]): void {
    if (names.includes(ref)) {
      selectedRef.value = ref
      branchManual.value = false
      manualSelectedRef.value = ''
      return
    }
    selectedRef.value = ''
    branchManual.value = true
    manualSelectedRef.value = ref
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
          path: { connector_id: options.connectorId() },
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
    const parsed = parseRepositoryItem(options.provider(), item.name, ownerContext.value)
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
    clearPullRequests()
    void loadBranches()
    if (usesPullRequest.value) void loadPullRequests()
  }

  function enterManualBranch(defaultBranch: string | null | undefined): void {
    branchManual.value = true
    manualSelectedRef.value = defaultBranch ?? ''
    selectedRef.value = ''
  }

  function applyBranchDefault(names: readonly string[], defaultBranch: string | null | undefined): void {
    if (defaultBranch && names.includes(defaultBranch)) {
      branchManual.value = false
      selectedRef.value = defaultBranch
      return
    }
    if (defaultBranch) {
      branchManual.value = true
      manualSelectedRef.value = defaultBranch
      selectedRef.value = ''
      return
    }
    branchManual.value = false
    selectedRef.value = names[0]
  }

  function applyExistingRefOrManual(
    existingRef: string,
    names: readonly string[],
    defaultBranch: string | null | undefined,
  ): void {
    if (existingRef) {
      applyRefSelection(existingRef, names)
      return
    }
    enterManualBranch(defaultBranch)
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
          path: { connector_id: options.connectorId() },
          query: {
            repository: selected.repository,
            limit: 100,
            ...(owner ? { owner } : {}),
          },
        },
      })
      if (token !== branchesToken) return
      const existingRef = currentPickedRef()
      if (error || !data) {
        branchError.value = classifySourceError(error, response?.status, 'list')
        applyExistingRefOrManual(existingRef, [], selected.defaultBranch)
        return
      }
      branches.value = data.items ?? []
      branchesLoaded.value = true
      const names = branchOptions.value.map(option => option.value)
      if (existingRef) {
        applyRefSelection(existingRef, names)
        return
      }
      if (names.length === 0) {
        enterManualBranch(selected.defaultBranch)
        return
      }
      applyBranchDefault(names, selected.defaultBranch)
    } catch (error: unknown) {
      if (token !== branchesToken) return
      branchError.value = classifySourceError(error, undefined, 'list')
      const existingRef = currentPickedRef()
      if (existingRef) {
        applyRefSelection(existingRef, [])
        return
      }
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
          path: { connector_id: options.connectorId() },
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
      applyRefSelection(targetBranch, branchOptions.value.map(option => option.value))
    }
  }

  function preferredRef(selected: SelectedRepository): string {
    if (branchManual.value && manualSelectedRef.value.trim()) return manualSelectedRef.value
    return selectedRef.value || manualSelectedRef.value || selected.defaultBranch || 'main'
  }

  function enterManualRef(): void {
    if (!branchManual.value) manualSelectedRef.value = selectedRef.value
    branchManual.value = true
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
    if (!repositoriesLoaded.value) {
      void loadRepositories()
      return
    }
    if (
      usesPullRequest.value
      && selectedRepository.value
      && !pullRequestsLoaded.value
      && !prLoading.value
    ) {
      void loadPullRequests()
    }
  }

  function openPullRequestFallback(): void {
    prefillManualFromSelection()
    mode.value = 'manual'
  }

  function startInitialLoad(): void {
    if (mode.value === 'pick' && !needsOwnerContext.value) void loadRepositories()
  }

  watch(usesPullRequest, (wantsPullRequest) => {
    if (!wantsPullRequest) {
      clearPullRequests()
      return
    }
    if (mode.value === 'pick' && selectedRepository.value) void loadPullRequests()
  })

  watch(
    () => options.connectorId(),
    () => {
      repositories.value = []
      repositoriesLoaded.value = false
      repoError.value = null
      resetRepositorySelection()
      startInitialLoad()
    },
  )

  onBeforeUnmount(() => {
    reposToken += 1
    branchesToken += 1
    prToken += 1
  })

  return {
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
    goalSupported,
    repoOptions,
    branchOptions,
    prOptions,
    target,
    hasSelectedRepository: computed(() => selectedRepository.value !== null),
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
  }
}

import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { api } from '../lib/api/client'
import type { components } from '../lib/api/client'
import { formatApiError } from '../lib/api/formatError'
import { isDemoSession } from '../lib/api/auth'
import { useCurrentUser } from '../composables/useCurrentUser'
import type { OnboardingSourceSelection } from '../composables/onboardingSourceSelection'

type FirstRunReadiness = components['schemas']['FirstRunReadiness']
type RunnerReadiness = components['schemas']['RunnerReadiness']

export type FirstRunGoal = 'find_bug' | 'review_pr' | 'deliver_ticket'

export const FIRST_RUN_GOAL_ORDER: readonly FirstRunGoal[] = ['find_bug', 'review_pr', 'deliver_ticket']

/**
 * The single gate for the outcome-first onboarding flow. Keep it false until
 * the Source, Model, Runner and Result steps are runnable: with it false the
 * wizard keeps its existing model-key-first action screen untouched.
 */
export const ONBOARDING_GOAL_STEP_ENABLED = false

export interface FirstRunGoalRecommendationInput {
  runnableGoals: readonly FirstRunGoal[]
  sourceRunnable: boolean
  runnerRunnable: boolean
}

/** Keep only known goals, in card order, with duplicates removed. */
export function normalizeRunnableGoals(goals: readonly FirstRunGoal[]): FirstRunGoal[] {
  const runnable = new Set(goals)
  return FIRST_RUN_GOAL_ORDER.filter(goal => runnable.has(goal))
}

/** Find a bug is recommended only when a source and runner can run it. */
export function recommendedFirstRunGoal(input: FirstRunGoalRecommendationInput): FirstRunGoal | null {
  if (!input.sourceRunnable || !input.runnerRunnable) return null
  return input.runnableGoals.includes('find_bug') ? 'find_bug' : null
}

/**
 * The first runnable card is pre-selected; a stored choice wins only while it
 * is still runnable.
 */
export function resolveFirstRunGoalSelection(
  runnableGoals: readonly FirstRunGoal[],
  preferred?: FirstRunGoal | null,
): FirstRunGoal | null {
  if (preferred && runnableGoals.includes(preferred)) return preferred
  return runnableGoals[0] ?? null
}

export const useFirstRunOnboardingStore = defineStore('onboardingFirstRun', () => {
  const { isOperator } = useCurrentUser()

  const readiness = ref<FirstRunReadiness | null>(null)
  const loaded = ref(false)
  const loading = ref(false)
  const loadError = ref<string | null>(null)
  const error = ref<string | null>(null)
  const dismissing = ref(false)
  const dismissedLocally = ref(false)
  const open = ref(false)
  const selectedGoal = ref<FirstRunGoal | null>(null)
  // Captured credential-free source selection. The onboarding flow controller
  // wires the step order and dispatch from this state; the current first-run
  // surface captures it without gating the existing fast path.
  const selectedSource = ref<OnboardingSourceSelection | null>(null)

  let loadPromise: Promise<void> | null = null
  let autoOpened = false

  const runnerReadiness = computed<RunnerReadiness | null>(
    () => readiness.value?.runner_readiness ?? null,
  )

  const wizardDismissed = computed(
    () => dismissedLocally.value || readiness.value?.dismissed === true,
  )

  const shouldShowWizard = computed(() => {
    if (!loaded.value || dismissedLocally.value) return false
    const current = readiness.value
    if (current?.should_show !== true || current?.dismissed === true) return false
    if (isDemoSession()) return false
    return isOperator.value
  })

  const suppressesBanner = computed(() => {
    if (!loaded.value) return false
    if (shouldShowWizard.value) return true
    return wizardDismissed.value
  })

  async function load(force = false): Promise<void> {
    if (loadPromise) return loadPromise
    if (loaded.value && !force) return
    loading.value = true
    loadError.value = null
    loadPromise = (async () => {
      try {
        const res = await api.GET('/api/v1/onboarding/first-run')
        if (res?.error) {
          loadError.value = formatApiError(res.error)
          readiness.value = null
          return
        }
        const data = res?.data
        if (!data || typeof data.should_show !== 'boolean') {
          readiness.value = null
          return
        }
        readiness.value = data
      } catch (e: unknown) {
        loadError.value = formatApiError(e)
        readiness.value = null
      } finally {
        loaded.value = true
        loading.value = false
        loadPromise = null
        if (!autoOpened && shouldShowWizard.value) {
          autoOpened = true
          open.value = true
        }
      }
    })()
    await loadPromise
  }

  async function dismiss(): Promise<boolean> {
    if (dismissing.value) return false
    dismissing.value = true
    error.value = null
    try {
      const res = await api.POST('/api/v1/onboarding/dismiss')
      if (res?.error) {
        error.value = formatApiError(res.error)
        return false
      }
      dismissedLocally.value = true
      if (readiness.value) {
        readiness.value = { ...readiness.value, dismissed: true, should_show: false }
      }
      autoOpened = true
      selectedGoal.value = null
      selectedSource.value = null
      open.value = false
      return true
    } catch (e: unknown) {
      error.value = formatApiError(e)
      return false
    } finally {
      dismissing.value = false
    }
  }

  async function recheckRunner(): Promise<void> {
    await load(true)
  }

  function setSelectedGoal(goal: FirstRunGoal | null): void {
    selectedGoal.value = goal
  }

  function setSelectedSource(selection: OnboardingSourceSelection | null): void {
    selectedSource.value = selection
  }

  function close(): void {
    if (dismissing.value) return
    selectedGoal.value = null
    selectedSource.value = null
    open.value = false
  }

  return {
    readiness,
    runnerReadiness,
    loaded,
    loading,
    loadError,
    error,
    dismissing,
    open,
    selectedGoal,
    selectedSource,
    shouldShowWizard,
    suppressesBanner,
    load,
    recheckRunner,
    dismiss,
    close,
    setSelectedGoal,
    setSelectedSource,
  }
})

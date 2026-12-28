import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())
const getAccessTokenMock = vi.hoisted(() => vi.fn())

vi.mock('../lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
  getAccessToken: (...args: unknown[]) => getAccessTokenMock(...args),
}))

import {
  recommendedFirstRunGoal,
  resolveFirstRunGoalSelection,
  useFirstRunOnboardingStore,
} from '../stores/onboardingFirstRun'
import { setDemoSession } from '../lib/api/auth'

function tokenFor(role: string): string {
  return `x.${btoa(JSON.stringify({ sub: 'user-1', org_role: role, is_system_admin: false }))}.y`
}

function readiness(over: Record<string, unknown> = {}) {
  return {
    model_backend_configured: false,
    pipeline_exists: false,
    successful_terminal_run_exists: false,
    runner_readiness: { state: 'unknown', runner: null, reason: null, fix: null, required_for_first_run: false },
    actionable_steps: ['model_backend'],
    dismissed: false,
    should_show: true,
    ...over,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  getMock.mockReset()
  postMock.mockReset()
  getAccessTokenMock.mockReset()
  getAccessTokenMock.mockReturnValue(tokenFor('admin'))
})

afterEach(() => {
  localStorage.clear()
  vi.restoreAllMocks()
})

describe('useFirstRunOnboardingStore - auto-open decision', () => {
  it('leaves the banner alone before readiness has loaded', () => {
    const store = useFirstRunOnboardingStore()
    expect(store.suppressesBanner).toBe(false)
  })

  it('auto-opens for an operator or admin when readiness says should_show and suppresses the banner', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(getMock).toHaveBeenCalledWith('/api/v1/onboarding/first-run')
    expect(store.loaded).toBe(true)
    expect(store.loading).toBe(false)
    expect(store.open).toBe(true)
    expect(store.shouldShowWizard).toBe(true)
    expect(store.suppressesBanner).toBe(true)
    expect(store.readiness?.should_show).toBe(true)
  })

  it('also auto-opens for the operator role', async () => {
    getAccessTokenMock.mockReturnValue(tokenFor('operator'))
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()
    expect(store.open).toBe(true)
  })

  it('does not auto-open for a viewer and leaves the banner alone', async () => {
    setActivePinia(createPinia())
    getAccessTokenMock.mockReturnValue(tokenFor('viewer'))
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.loaded).toBe(true)
    expect(store.shouldShowWizard).toBe(false)
    expect(store.open).toBe(false)
    expect(store.suppressesBanner).toBe(false)
  })

  it('does not auto-open in a demo session', async () => {
    setDemoSession(true)
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.shouldShowWizard).toBe(false)
    expect(store.open).toBe(false)
    expect(store.suppressesBanner).toBe(false)
  })

  it('does not auto-open when should_show is false', async () => {
    getMock.mockResolvedValue({ data: readiness({ should_show: false }), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.shouldShowWizard).toBe(false)
    expect(store.open).toBe(false)
    expect(store.suppressesBanner).toBe(false)
  })

  it('suppresses the banner when readiness reports a per-user dismissal', async () => {
    getMock.mockResolvedValue({ data: readiness({ should_show: false, dismissed: true }), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.open).toBe(false)
    expect(store.suppressesBanner).toBe(true)
  })

  it('does not open when the readiness read returns nothing or an invalid payload', async () => {
    const store = useFirstRunOnboardingStore()
    getMock.mockResolvedValueOnce({ data: null, error: undefined })
    await store.load()
    expect(store.loaded).toBe(true)
    expect(store.readiness).toBeNull()
    expect(store.open).toBe(false)

    getMock.mockResolvedValueOnce({ data: { unexpected: true }, error: undefined })
    await store.load(true)
    expect(store.readiness).toBeNull()
    expect(store.open).toBe(false)
  })

  it('records a load error and never opens when the readiness read fails', async () => {
    getMock.mockResolvedValue({ data: undefined, error: { detail: 'onboarding offline' } })
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.loaded).toBe(true)
    expect(store.loadError).toBeTruthy()
    expect(store.open).toBe(false)
  })

  it('records a load error when the readiness read throws', async () => {
    getMock.mockRejectedValue(new Error('network down'))
    const store = useFirstRunOnboardingStore()
    await store.load()

    expect(store.loaded).toBe(true)
    expect(store.loadError).toContain('network down')
    expect(store.open).toBe(false)
  })

  it('dedupes concurrent loads and only refreshes when forced', async () => {
    const pending = deferred<{ data: unknown; error: undefined }>()
    getMock.mockReturnValue(pending.promise)
    const store = useFirstRunOnboardingStore()

    const first = store.load()
    const second = store.load()
    pending.resolve({ data: readiness(), error: undefined })
    await Promise.all([first, second])
    await store.load()
    expect(getMock).toHaveBeenCalledTimes(1)

    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    await store.load(true)
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('exposes the runner readiness slice and re-checks it through a forced load', async () => {
    getMock.mockResolvedValueOnce({
      data: readiness({
        runner_readiness: { state: 'unknown', runner: null, reason: null, fix: null, required_for_first_run: false },
      }),
      error: undefined,
    })
    const store = useFirstRunOnboardingStore()
    expect(store.runnerReadiness).toBeNull()

    await store.load()
    expect(store.runnerReadiness?.state).toBe('unknown')

    getMock.mockResolvedValueOnce({
      data: readiness({
        runner_readiness: { state: 'ready', runner: 'bundled-runner', reason: null, fix: null, required_for_first_run: false },
      }),
      error: undefined,
    })
    await store.recheckRunner()

    expect(getMock).toHaveBeenCalledTimes(2)
    expect(store.runnerReadiness?.state).toBe('ready')
    expect(store.runnerReadiness?.runner).toBe('bundled-runner')
  })
})

describe('useFirstRunOnboardingStore - dismissal', () => {
  it('dismisses for the caller, closes and never auto-reopens after dismissal', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    postMock.mockResolvedValue({ data: { dismissed: true }, error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()
    expect(store.open).toBe(true)

    await expect(store.dismiss()).resolves.toBe(true)
    expect(postMock).toHaveBeenCalledWith('/api/v1/onboarding/dismiss')
    expect(store.open).toBe(false)
    expect(store.dismissing).toBe(false)
    expect(store.readiness?.dismissed).toBe(true)
    expect(store.readiness?.should_show).toBe(false)
    expect(store.shouldShowWizard).toBe(false)
    expect(store.suppressesBanner).toBe(true)

    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    await store.load(true)
    expect(store.open).toBe(false)
    expect(store.shouldShowWizard).toBe(false)
  })

  it('can dismiss before readiness has loaded', async () => {
    postMock.mockResolvedValue({ data: { dismissed: true }, error: undefined })
    const store = useFirstRunOnboardingStore()
    await expect(store.dismiss()).resolves.toBe(true)
    expect(store.readiness).toBeNull()
    expect(store.open).toBe(false)
  })

  it('keeps the modal open and records the error when dismissal fails', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    postMock.mockResolvedValue({ data: undefined, error: { detail: 'cannot dismiss' } })
    const store = useFirstRunOnboardingStore()
    await store.load()

    await expect(store.dismiss()).resolves.toBe(false)
    expect(store.open).toBe(true)
    expect(store.error).toBeTruthy()
    expect(store.dismissing).toBe(false)
  })

  it('records the error when the dismissal request throws', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    postMock.mockRejectedValue(new Error('dismiss network failure'))
    const store = useFirstRunOnboardingStore()
    await store.load()

    await expect(store.dismiss()).resolves.toBe(false)
    expect(store.error).toContain('dismiss network failure')
    expect(store.open).toBe(true)
  })

  it('ignores a second dismissal while one is in flight and blocks close during it', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const pending = deferred<{ data: unknown; error: undefined }>()
    postMock.mockReturnValue(pending.promise)
    const store = useFirstRunOnboardingStore()
    await store.load()

    const first = store.dismiss()
    await expect(store.dismiss()).resolves.toBe(false)
    store.close()
    expect(store.open).toBe(true)

    pending.resolve({ data: { dismissed: true }, error: undefined })
    await expect(first).resolves.toBe(true)
    expect(store.open).toBe(false)
  })

  it('closes the modal without dismissing and does not reopen it', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()
    expect(store.open).toBe(true)

    store.close()
    expect(store.open).toBe(false)

    await store.load(true)
    expect(store.open).toBe(false)
    expect(store.suppressesBanner).toBe(true)
  })
})

describe('first-run goal flow state', () => {
  it('recommends Find a bug only when a source and runner are runnable', () => {
    expect(recommendedFirstRunGoal({ runnableGoals: ['find_bug', 'review_pr'], sourceRunnable: true, runnerRunnable: true })).toBe('find_bug')
    expect(recommendedFirstRunGoal({ runnableGoals: ['find_bug', 'review_pr'], sourceRunnable: false, runnerRunnable: true })).toBeNull()
    expect(recommendedFirstRunGoal({ runnableGoals: ['find_bug', 'review_pr'], sourceRunnable: true, runnerRunnable: false })).toBeNull()
    expect(recommendedFirstRunGoal({ runnableGoals: ['review_pr'], sourceRunnable: true, runnerRunnable: true })).toBeNull()
  })

  it('pre-selects the first runnable card and keeps a still-runnable stored choice', () => {
    expect(resolveFirstRunGoalSelection(['review_pr', 'deliver_ticket'])).toBe('review_pr')
    expect(resolveFirstRunGoalSelection(['find_bug', 'review_pr'], 'review_pr')).toBe('review_pr')
    expect(resolveFirstRunGoalSelection(['find_bug', 'review_pr'], 'deliver_ticket')).toBe('find_bug')
    expect(resolveFirstRunGoalSelection([])).toBeNull()
  })

  it('stores the chosen goal in the flow state and clears it when the wizard closes', async () => {
    getMock.mockResolvedValue({ data: readiness(), error: undefined })
    const store = useFirstRunOnboardingStore()
    await store.load()

    store.setSelectedGoal('deliver_ticket')
    expect(store.selectedGoal).toBe('deliver_ticket')

    store.close()
    expect(store.selectedGoal).toBeNull()
  })
})

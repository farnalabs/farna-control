import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'

const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())
const getAccessTokenMock = vi.hoisted(() => vi.fn())
const composable = vi.hoisted(() => ({ current: null as unknown as Record<string, unknown> }))

vi.mock('../../lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
  getAccessToken: (...args: unknown[]) => getAccessTokenMock(...args),
}))

vi.mock('../../composables/useFirstRun', () => ({
  useFirstRun: () => composable.current,
}))

import FirstRunWizardModal from '../../components/onboarding/FirstRunWizardModal.vue'
import { useFirstRunOnboardingStore } from '../../stores/onboardingFirstRun'

function tokenFor(role: string): string {
  return `x.${btoa(JSON.stringify({ sub: 'admin@farna.test', org_role: role, is_system_admin: false }))}.y`
}

function readyReadiness(over: Record<string, unknown> = {}) {
  return {
    model_backend_configured: true,
    pipeline_exists: false,
    successful_terminal_run_exists: false,
    runner_readiness: { state: 'ready', runner: 'bundled-runner', reason: null, fix: null, required_for_first_run: false },
    actionable_steps: ['model_backend'],
    dismissed: false,
    should_show: true,
    ...over,
  }
}

function makeFirstRunState() {
  return {
    phase: { value: 'idle' },
    error: { value: null },
    missingWorkflow: { value: false },
    readiness: { value: null },
    readinessRunnable: { value: true },
    runId: { value: null },
    runRecord: { value: null },
    runResult: { value: null },
    runAudit: { value: null },
    runAuditError: { value: false },
    runChecks: { value: null },
    runChecksError: { value: false },
    pipelineId: { value: null },
    pipelineName: { value: null },
    startFirstRun: vi.fn(),
    loadRunAudit: vi.fn(),
    loadRunChecks: vi.fn(),
    reset: vi.fn(),
    dispose: vi.fn(),
  }
}

async function settle(times = 4) {
  for (let index = 0; index < times; index += 1) {
    await flushPromises()
    await nextTick()
  }
}

function mountModal(props: Record<string, unknown> = {}) {
  return mount(FirstRunWizardModal, {
    attachTo: document.body,
    props,
    global: { plugins: [createPinia()] },
  })
}

beforeEach(() => {
  localStorage.clear()
  getMock.mockReset()
  postMock.mockReset()
  getAccessTokenMock.mockReset()
  getAccessTokenMock.mockReturnValue(tokenFor('admin'))
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/onboarding/first-run') return { data: readyReadiness(), error: undefined }
    if (url === '/api/v1/model-backends/presets') return { data: { items: [], base_url_providers: [] }, error: undefined }
    if (url === '/api/v1/model-backends') return { data: { total: 0, items: [] }, error: undefined }
    return { data: null, error: undefined }
  })
  postMock.mockResolvedValue({ data: null, error: undefined })
  composable.current = makeFirstRunState()
  vi.spyOn(console, 'warn').mockImplementation(() => {})
})

afterEach(() => {
  document.body.querySelectorAll('.p-dialog-mask').forEach((node) => node.remove())
  document.body.innerHTML = ''
  localStorage.clear()
  vi.restoreAllMocks()
})

describe('FirstRunWizardModal goal-step seam', () => {
  it('keeps the existing action screen by default when the gate is off', async () => {
    mountModal({ runnableGoals: ['find_bug'], sourceRunnable: true })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-action-screen"]')).not.toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).toBeNull()
  })

  it('keeps the existing action screen when the gate is explicitly off', async () => {
    mountModal({ goalStepEnabled: false, runnableGoals: ['find_bug'], sourceRunnable: true })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-action-screen"]')).not.toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).toBeNull()
  })

  it('renders the goal step, focuses its heading and announces the step once when gated on', async () => {
    mountModal({
      goalStepEnabled: true,
      runnableGoals: ['find_bug', 'review_pr', 'deliver_ticket'],
      sourceRunnable: true,
    })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).not.toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-action-screen"]')).toBeNull()
    expect(document.activeElement).toBe(document.body.querySelector('[data-testid="first-run-wizard-goal-heading"]'))
    const politeRegions = document.body.querySelectorAll('[data-testid="first-run-wizard-status-announcer"]')
    expect(politeRegions).toHaveLength(1)
    expect(politeRegions[0].textContent).toContain('Step 1: What shall we do first?')
    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-options"]')?.textContent).toContain('Recommended')
  })

  it('stores the chosen goal and emits it to the next step on Continue', async () => {
    const wrapper = mountModal({
      goalStepEnabled: true,
      runnableGoals: ['find_bug', 'review_pr'],
      sourceRunnable: true,
    })
    await settle()

    const store = useFirstRunOnboardingStore()
    expect(store.selectedGoal).toBeNull()
    ;(document.body.querySelector('[data-testid="first-run-wizard-goal-continue"]') as HTMLButtonElement).click()
    await settle()

    expect(store.selectedGoal).toBe('find_bug')
    expect(wrapper.emitted('goal-continue')).toEqual([['find_bug']])
  })

  it('falls back to the existing action screen when no goal is runnable', async () => {
    mountModal({ goalStepEnabled: true, runnableGoals: [], sourceRunnable: true })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-action-screen"]')).not.toBeNull()
  })

  it('omits the recommended marker when no source is connected', async () => {
    mountModal({
      goalStepEnabled: true,
      runnableGoals: ['find_bug', 'review_pr'],
      sourceRunnable: false,
    })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).not.toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-options"]')?.textContent).not.toContain('Recommended')
  })

  it('omits the recommended marker for Find a bug when the runner is not ready', async () => {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/first-run') {
        return {
          data: readyReadiness({
            runner_readiness: { state: 'not_ready', runner: 'bundled-runner', reason: null, fix: null, required_for_first_run: false },
          }),
          error: undefined,
        }
      }
      return { data: null, error: undefined }
    })
    mountModal({
      goalStepEnabled: true,
      runnableGoals: ['find_bug', 'review_pr'],
      sourceRunnable: true,
    })
    await settle()

    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-step"]')).not.toBeNull()
    expect(document.body.querySelector('[data-testid="first-run-wizard-goal-options"]')?.textContent).not.toContain('Recommended')
  })
})

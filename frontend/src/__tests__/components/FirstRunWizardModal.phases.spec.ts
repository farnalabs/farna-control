import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { computed, nextTick, ref } from 'vue'
import Dialog from 'primevue/dialog'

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
import FirstRunWizardResultScreen from '../../components/onboarding/FirstRunWizardResultScreen.vue'
import { useFirstRunOnboardingStore } from '../../stores/onboardingFirstRun'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" @click="$emit(\'click\')"><slot /></a>',
}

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
    modelBackendCheck: ref('idle'),
    modelBackendError: ref<string | null>(null),
    phase: ref('idle'),
    error: ref<string | null>(null),
    missingWorkflow: ref(false),
    spec: ref(''),
    pipelineId: ref<string | null>(null),
    pipelineName: ref<string | null>(null),
    readiness: ref(null),
    readinessRunnable: ref(true),
    starting: computed(() => false),
    runId: ref<string | null>(null),
    runRecord: ref<Record<string, unknown> | null>(null),
    runResult: ref(null),
    runAudit: ref(null),
    runAuditError: ref(false),
    runChecks: ref(null),
    runChecksError: ref(false),
    checkModelBackend: vi.fn(),
    startFirstRun: vi.fn(),
    loadRunAudit: vi.fn(),
    loadRunChecks: vi.fn(),
    reset: vi.fn(),
    dispose: vi.fn(),
  }
}

async function settle(times = 3) {
  for (let index = 0; index < times; index += 1) {
    await flushPromises()
    await nextTick()
  }
}

function el(selector: string): HTMLElement {
  const node = document.body.querySelector<HTMLElement>(selector)
  if (!node) throw new Error(`missing element: ${selector}`)
  return node
}

function maybeEl(selector: string): HTMLElement | null {
  return document.body.querySelector<HTMLElement>(selector)
}

async function click(testid: string): Promise<void> {
  el(`[data-testid="${testid}"]`).click()
  await nextTick()
}

function mountShell(pinia = createPinia()) {
  return mount(FirstRunWizardModal, {
    attachTo: document.body,
    global: {
      plugins: [pinia],
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

const healthyBackend = {
  id: 'backend-1',
  name: 'existing',
  display_name: 'Existing Model',
  provider: 'openai',
  model_id: 'gpt-4o',
  has_credentials: true,
  status: 'active',
  tier: 'native',
  visibility: 'org',
  default_params: {},
  base_url: null,
}

const modelBackendsResponse = { data: { total: 1, items: [healthyBackend] }, error: undefined }

function mockApis() {
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/onboarding/first-run') return { data: readyReadiness(), error: undefined }
    if (url === '/api/v1/model-backends/presets') return { data: { items: [], base_url_providers: [] }, error: undefined }
    if (url === '/api/v1/model-backends') return modelBackendsResponse
    return { data: null, error: undefined }
  })
  postMock.mockImplementation(async (url: string) => {
    if (url.includes('/health-check')) {
      return { data: { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }, error: undefined }
    }
    return { data: null, error: undefined }
  })
}

let state: ReturnType<typeof makeFirstRunState>

beforeEach(() => {
  localStorage.clear()
  getMock.mockReset()
  postMock.mockReset()
  getAccessTokenMock.mockReset()
  getAccessTokenMock.mockReturnValue(tokenFor('admin'))
  mockApis()
  state = makeFirstRunState()
  composable.current = state
  vi.spyOn(console, 'warn').mockImplementation(() => {})
})

afterEach(() => {
  document.body.querySelectorAll('.p-dialog-mask').forEach((node) => node.remove())
  document.body.innerHTML = ''
  localStorage.clear()
  vi.restoreAllMocks()
})

describe('FirstRunWizardModal - driven phase branches', () => {
  it('announces creating, running, queued, handed-off and error phases with the right assertive text', async () => {
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(3)

    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Step 2: Result')

    state.phase.value = 'creating'
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Creating the Simplest Workflow pipeline')
    expect(el('[data-testid="first-run-wizard-close"]').hasAttribute('disabled')).toBe(true)

    wrapper.findComponent(Dialog).vm.$emit('update:visible', false)
    await settle(3)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()

    state.phase.value = 'running'
    state.runRecord.value = { status: 'pending' }
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Run queued')

    state.runRecord.value = { status: 'running' }
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Run in progress, status running')

    state.runRecord.value = null
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('status Unknown')

    state.phase.value = 'handed_off'
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('still in progress')

    state.phase.value = 'error'
    state.missingWorkflow.value = false
    state.error.value = 'boom'
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('could not be started')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('boom')

    state.error.value = null
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('The first run could not be started')

    state.missingWorkflow.value = true
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('Simplest Workflow starter could not be found')

    wrapper.unmount()
  })

  it('announces every terminal failure status through the derived failed outcome', async () => {
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(3)

    for (const status of ['check_failed', 'stalled', 'budget_exceeded', 'cost_ceiling_exceeded', 'router_no_match', 'compensation_failed']) {
      state.phase.value = 'done'
      state.runRecord.value = { status, error_detail: `reason for ${status}` }
      await settle(3)
      expect(el('[data-testid="first-run-wizard-failure"]')).toBeTruthy()
      expect(el('[data-testid="first-run-wizard-failure-reason"]').textContent).toBe(`reason for ${status}`)
      expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe(`reason for ${status}`)
    }
    wrapper.unmount()
  })

  it('announces terminal failed details and clears the error once no failure text remains', async () => {
    const pinia = createPinia()
    const wrapper = mountShell(pinia)
    await settle(5)
    await click('first-run-wizard-run')
    await settle(3)

    state.phase.value = 'done'
    state.runRecord.value = { status: 'failed', error_detail: 'exploded' }
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('exploded')

    state.runRecord.value = { status: 'failed', error_detail: null, error_code: 'provider.rate_limited' }
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('provider.rate_limited')

    state.runRecord.value = { status: 'failed', error_detail: null, error_code: null }
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('The run ended in failure.')

    state.runRecord.value = null
    await settle(3)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Status: Unknown')

    state.runRecord.value = { status: 'complete' }
    const store = useFirstRunOnboardingStore(pinia)
    store.error = 'dismiss failed elsewhere'
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('dismiss failed elsewhere')

    store.error = null
    await settle(3)
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('')
    wrapper.unmount()
  })

  it('ignores retry-audit and retry-checks events when there is no run id', async () => {
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(3)

    const result = wrapper.findComponent(FirstRunWizardResultScreen)
    result.vm.$emit('retry-audit')
    result.vm.$emit('retry-checks')
    await settle(2)
    expect(state.loadRunAudit).not.toHaveBeenCalled()
    expect(state.loadRunChecks).not.toHaveBeenCalled()

    state.runId.value = 'run-9'
    await settle(2)
    wrapper.findComponent(FirstRunWizardResultScreen).vm.$emit('retry-audit')
    wrapper.findComponent(FirstRunWizardResultScreen).vm.$emit('retry-checks')
    await settle(2)
    expect(state.loadRunAudit).toHaveBeenCalledWith('run-9')
    expect(state.loadRunChecks).toHaveBeenCalledWith('run-9')
    wrapper.unmount()
  })

  it('handles Escape only while open and closes on either key or code', async () => {
    const first = mountShell()
    await settle(5)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', code: 'KeyA', bubbles: true }))
    await settle(2)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'KeyA', bubbles: true }))
    await settle(3)
    expect(maybeEl('[role="dialog"]')).toBeNull()

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }))
    await settle(2)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    first.unmount()

    const second = mountShell()
    await settle(5)
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'a', code: 'Escape', bubbles: true }))
    await settle(3)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    second.unmount()
  })

  it('closes safely when no active element was captured for focus restore', async () => {
    vi.spyOn(document, 'activeElement', 'get').mockReturnValue(null)
    const wrapper = mountShell()
    await settle(5)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()
    await click('first-run-wizard-close')
    await settle(4)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('re-checks the runner from the result gate and offers the sandbox step once it reports ready', async () => {
    let runnerReadiness: Record<string, unknown> = {
      state: 'unknown',
      runner: null,
      reason: null,
      fix: null,
      required_for_first_run: false,
    }
    let firstRunReads = 0
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/first-run') {
        firstRunReads += 1
        return { data: readyReadiness({ runner_readiness: runnerReadiness }), error: undefined }
      }
      if (url === '/api/v1/model-backends/presets') return { data: { items: [], base_url_providers: [] }, error: undefined }
      if (url === '/api/v1/model-backends') return modelBackendsResponse
      return { data: null, error: undefined }
    })
    postMock.mockImplementation(async (url: string) => {
      if (url.includes('/health-check')) {
        return { data: { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }, error: undefined }
      }
      return { data: null, error: undefined }
    })

    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(3)

    expect(el('[data-testid="first-run-wizard-runner-gate-status"]').textContent).toContain('not verified yet')
    expect(maybeEl('[data-testid="first-run-wizard-runner-gate-sandbox-run"]')).toBeNull()

    runnerReadiness = {
      state: 'ready',
      runner: 'bundled-runner',
      reason: null,
      fix: null,
      required_for_first_run: false,
    }
    await click('first-run-wizard-runner-gate-recheck')
    await settle(6)

    expect(firstRunReads).toBe(2)
    expect(el('[data-testid="first-run-wizard-runner-gate-status"]').textContent).toContain('bundled-runner')
    expect(el('[data-testid="first-run-wizard-runner-gate-sandbox-run"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('renders the action screen while readiness is not loaded yet when forced open', async () => {
    let resolveReadiness!: (value: unknown) => void
    const pending = new Promise((resolve) => {
      resolveReadiness = resolve
    })
    const baseGet = getMock.getMockImplementation()
    getMock.mockImplementation(async (url: string, options?: unknown) => {
      if (url === '/api/v1/onboarding/first-run') return pending
      return baseGet ? baseGet(url, options) : { data: null, error: undefined }
    })
    const pinia = createPinia()
    const store = useFirstRunOnboardingStore(pinia)
    store.open = true
    const wrapper = mountShell(pinia)
    await nextTick()
    expect(el('[data-testid="first-run-wizard-runner-fact"]').textContent).toContain('Runner health is unknown')
    resolveReadiness({ data: readyReadiness(), error: undefined })
    await settle(4)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()
    wrapper.unmount()
  })
})

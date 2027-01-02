import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'
const getMock = vi.hoisted(() => vi.fn())
const postMock = vi.hoisted(() => vi.fn())
const getAccessTokenMock = vi.hoisted(() => vi.fn())

vi.mock('../../lib/api/workspaces', () => ({
  resolveDefaultWorkspaceId: vi.fn(async () => 'ws-1'),
}))

vi.mock('../../lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
  },
  getAccessToken: (...args: unknown[]) => getAccessTokenMock(...args),
}))

import FirstRunWizardModal from '../../components/onboarding/FirstRunWizardModal.vue'
import FirstRunWizardResultScreen from '../../components/onboarding/FirstRunWizardResultScreen.vue'
import { useFirstRunOnboardingStore } from '../../stores/onboardingFirstRun'
import { usePlanStore } from '../../stores/planStore'
import { setDemoSession } from '../../lib/api/auth'

const RouterLinkStub = {
  name: 'RouterLink',
  props: ['to'],
  emits: ['click'],
  template: '<a :data-route="String(to && to.name)" @click="$emit(\'click\')"><slot /></a>',
}

function tokenFor(role: string): string {
  return `x.${btoa(JSON.stringify({ sub: 'admin@farna.test', org_role: role, is_system_admin: false }))}.y`
}

const presetsResponse = {
  items: [
    {
      id: 'openai',
      provider: 'openai',
      display_name: 'OpenAI',
      default_model_id: 'gpt-4o',
      description: 'OpenAI preset',
      api_key_docs_url: 'https://platform.openai.com/api-keys',
      default_params: {},
    },
  ],
  base_url_providers: [],
}

const createdBackend = {
  id: 'backend-2',
  name: 'my-backend',
  display_name: 'My Model Backend',
  provider: 'openai',
  model_id: 'gpt-4o',
  has_credentials: true,
  visibility: 'org',
  status: 'active',
  tier: 'native',
  default_params: {},
  base_url: null,
}

const existingBackend = {
  id: 'backend-1',
  name: 'existing-backend',
  display_name: 'Existing Model',
  provider: 'openai',
  model_id: 'gpt-4o',
  has_credentials: true,
  visibility: 'org',
  status: 'active',
  tier: 'native',
  default_params: {},
  base_url: null,
}

const healthyHealth = { status: 'healthy', detail: null, reason_code: null, checked_at: '2026-01-01T00:00:00Z' }

const simplestWorkflow = {
  id: 'lib-simplest',
  primitive_type: 'workflow',
  name: 'Simplest Workflow',
  slug: 'simplest-workflow',
  description: 'One agent, no connectors',
  tags: ['simplest-workflow'],
  visibility: 'org',
}

const materialisedReady = {
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  primitive_id: 'lib-simplest',
  bundle_version: '1.0',
  already_installed: false,
  installed_entities: [{ entity_type: 'pipeline', entity_id: 'pipe-1' }],
  readiness: { runnable: true, unmet: [] },
  connector_checklist: [],
  warnings: [],
}

const completedRun = {
  run_id: 'run-1',
  status: 'complete',
  pipeline_id: 'pipe-1',
  pipeline_name: 'Simplest Workflow',
  langgraph_thread_id: 'thread-1',
  total_cost_usd: '0.0123',
  aggregate_cost_usd: '0.0123',
  child_runs_cost_usd: '0.000000',
  child_runs_count: 0,
  token_consumption: { total_tokens: 150 },
  gate_fired: false,
  guardrail_summary: null,
  execution_origin: null,
  dispatcher: null,
}

const runIo = {
  run_id: 'run-1',
  status: 'complete',
  outputs_json: { 'spec-implementer': { output: 'Done: implemented greet()' } },
  stdout_total_length: 0,
  stderr_total_length: 0,
}

const runLogs = {
  run_id: 'run-1',
  entries: [
    {
      run_id: 'run-1',
      source: 'structured_event',
      provenance: 'attested',
      excerpt: 'run_started',
      recorded_at: '2026-01-01T00:00:00Z',
    },
  ],
}

const runChecks = {
  items: [
    {
      id: 'check-result-1',
      run_id: 'run-1',
      node_id: null,
      check_id: 'check-def-1',
      outcome: 'pass',
      passed: true,
      score: 0.9,
      detail: null,
      error_code: null,
      judge_confidence_kind: null,
      evaluated_at: '2026-01-01T00:00:00Z',
      resolution: 'auto',
      resolution_reason: null,
      resolved_at: null,
      resolved_by: null,
    },
  ],
  total: 1,
  page: 1,
  page_size: 20,
}

function readyReadiness(over: Record<string, unknown> = {}) {
  return {
    model_backend_configured: false,
    pipeline_exists: false,
    successful_terminal_run_exists: false,
    runner_readiness: {
      state: 'ready',
      runner: 'bundled-runner',
      reason: null,
      fix: null,
      required_for_first_run: false,
    },
    actionable_steps: ['model_backend'],
    dismissed: false,
    should_show: true,
    ...over,
  }
}

function mockApis(over: {
  readiness?: Record<string, unknown>
  createBackend?: () => Promise<unknown>
  dismiss?: () => Promise<unknown>
  materialised?: Record<string, unknown>
  runRecord?: Record<string, unknown>
  permissions?: string[]
} = {}) {
  getMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/auth/permissions' && over.permissions) {
      return { data: { permissions: over.permissions }, error: undefined }
    }
    if (url === '/api/v1/onboarding/first-run') {
      return { data: over.readiness ?? readyReadiness(), error: undefined }
    }
    if (url === '/api/v1/model-backends/presets') {
      return { data: presetsResponse, error: undefined }
    }
    if (url === '/api/v1/model-backends') {
      const readiness = (over.readiness ?? readyReadiness()) as Record<string, unknown>
      const items = readiness.model_backend_configured === true ? [existingBackend] : []
      return { data: { total: items.length, items }, error: undefined }
    }
    if (url === '/api/v1/libraries') {
      return { data: { items: [simplestWorkflow] }, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}') {
      return { data: over.runRecord ?? completedRun, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/io') {
      return { data: runIo, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/logs') {
      return { data: runLogs, error: undefined }
    }
    if (url === '/api/v1/runs/{run_id}/checks') {
      return { data: runChecks, error: undefined }
    }
    return { data: null, error: undefined }
  })
  postMock.mockImplementation(async (url: string) => {
    if (url === '/api/v1/model-backends') {
      if (over.createBackend) return over.createBackend()
      return { data: createdBackend, error: undefined }
    }
    if (url.includes('/health-check')) {
      return { data: healthyHealth, error: undefined }
    }
    if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
      return { data: over.materialised ?? materialisedReady, error: undefined }
    }
    if (url === '/api/v1/runs') {
      return { data: { id: 'run-1', run_id: 'run-1' }, error: undefined }
    }
    if (url === '/api/v1/onboarding/dismiss') {
      if (over.dismiss) return over.dismiss()
      return { data: { dismissed: true }, error: undefined }
    }
    return { data: null, error: undefined }
  })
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

async function setInput(testid: string, value: string): Promise<void> {
  const input = el(`[data-testid="${testid}"]`) as HTMLInputElement
  input.value = value
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await nextTick()
}

async function click(testid: string): Promise<void> {
  el(`[data-testid="${testid}"]`).click()
  await nextTick()
}

function mountShell() {
  return mount(FirstRunWizardModal, {
    attachTo: document.body,
    global: {
      plugins: [createPinia()],
      stubs: { RouterLink: RouterLinkStub },
    },
  })
}

let consoleWarnSpy: ReturnType<typeof vi.spyOn>
let consoleErrorSpy: ReturnType<typeof vi.spyOn>
let consoleLogSpy: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  localStorage.clear()
  getMock.mockReset()
  postMock.mockReset()
  getAccessTokenMock.mockReset()
  getAccessTokenMock.mockReturnValue(tokenFor('admin'))
  consoleWarnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
  consoleLogSpy = vi.spyOn(console, 'log').mockImplementation(() => {})
  mockApis()
})

afterEach(() => {
  document.body.querySelectorAll('.p-dialog-mask').forEach((node) => node.remove())
  document.body.innerHTML = ''
  localStorage.clear()
  vi.restoreAllMocks()
})

describe('FirstRunWizardModal - lifecycle', () => {
  it('auto-opens for an operator, runs the first agent end to end, and restores focus on close', async () => {
    const trigger = document.createElement('button')
    trigger.textContent = 'open trigger'
    document.body.appendChild(trigger)
    trigger.focus()

    const pinia = createPinia()
    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: {
        plugins: [pinia],
        stubs: { RouterLink: RouterLinkStub },
      },
    })
    await settle(5)

    const dialog = el('[role="dialog"]')
    expect(dialog.getAttribute('aria-modal')).toBe('true')
    const heading = el('[data-testid="first-run-wizard-heading"]')
    expect(heading.textContent).toContain('Run your first agent')
    expect(heading.getAttribute('tabindex')).toBe('-1')
    expect(dialog.getAttribute('aria-labelledby')).toBe(heading.id)
    expect(document.activeElement).toBe(heading)
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('Step 1')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toBe('')
    expect(el('[data-testid="first-run-wizard-model-state"]').textContent).toBe('Not configured')
    expect(el('[data-testid="first-run-wizard-concept-runner"]').getAttribute('data-runner-state')).toBe('ready')
    expect(el('[data-testid="first-run-wizard-runner-fact"]').textContent).toContain('bundled-runner')
    expect(maybeEl('[data-testid="first-run-wizard-next-steps"]')).toBeNull()

    const specInput = el('[data-testid="first-run-wizard-spec-input"]') as HTMLTextAreaElement
    const defaultSpec = specInput.value
    expect(defaultSpec.length).toBeGreaterThan(0)
    await setInput('first-run-wizard-spec-input', 'Explain this first run.')

    await setInput('first-run-wizard-model-name', 'my-backend')
    await setInput('first-run-wizard-model-display-name', 'My Model Backend')
    await setInput('first-run-wizard-model-model-id', 'gpt-4o')
    await setInput('first-run-wizard-model-api-key', 'sk-super-secret-value')
    await settle(2)

    expect(JSON.stringify(pinia.state.value)).not.toContain('sk-super-secret-value')
    expect(window.location.href).not.toContain('sk-super-secret-value')

    await click('first-run-wizard-model-submit')
    await settle(4)
    await click('first-run-wizard-run')
    await settle(5)

    expect(postMock).toHaveBeenCalledWith('/api/v1/model-backends', expect.objectContaining({
      body: expect.objectContaining({
        name: 'my-backend',
        display_name: 'My Model Backend',
        model_id: 'gpt-4o',
        api_key: 'sk-super-secret-value',
      }),
    }))
    expect(postMock).toHaveBeenCalledWith('/api/v1/libraries/{primitive_id}/onboarding-pipeline', expect.objectContaining({
      body: expect.objectContaining({ model_backend_id: 'backend-2' }),
    }))
    expect(postMock).toHaveBeenCalledWith('/api/v1/runs', expect.objectContaining({
      body: expect.objectContaining({
        pipeline_id: 'pipe-1',
        input_payload: { spec: 'Explain this first run.' },
      }),
    }))

    const resultHeading = el('[data-testid="first-run-wizard-heading"]')
    expect(resultHeading.textContent).toContain('Result')
    expect(document.activeElement).toBe(resultHeading)
    expect(el('[data-testid="first-run-wizard-result-screen"]')).toBeTruthy()
    expect(el('[data-testid="first-run-wizard-status"]').textContent).toContain('complete')
    expect(el('[data-testid="first-run-wizard-note-model"]').textContent).toContain('My Model Backend')
    expect(el('[data-testid="first-run-wizard-note-pipeline"]').textContent).toContain('Simplest Workflow')
    expect(el('[data-testid="first-run-wizard-note-runner"]').textContent).toContain('in-process')
    expect(el('[data-testid="first-run-wizard-receipt-run-id"]').textContent).toContain('run-1')
    expect(el('[data-testid="first-run-wizard-audit"]').textContent).toContain('run_started')
    expect(el('[data-testid="first-run-wizard-check"]').textContent).toContain('Passed')
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('complete')
    expect(el('[data-testid="first-run-wizard-next-steps"]')).toBeTruthy()

    const allConsoleCalls = [
      ...consoleWarnSpy.mock.calls,
      ...consoleErrorSpy.mock.calls,
      ...consoleLogSpy.mock.calls,
    ].flat().join(' ')
    expect(allConsoleCalls).not.toContain('sk-super-secret-value')

    await click('first-run-wizard-close')
    await settle(4)

    expect(maybeEl('[role="dialog"]')).toBeNull()
    expect(document.activeElement).toBe(trigger)
    wrapper.unmount()
    trigger.remove()
  })

  it('shows a failed start as a first-class failure, retries it, and closes on next-step navigation', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    let pipelineAttempts = 0
    const basePost = postMock.getMockImplementation()
    postMock.mockImplementation(async (url: string, options?: unknown) => {
      if (url === '/api/v1/libraries/{primitive_id}/onboarding-pipeline') {
        pipelineAttempts += 1
        if (pipelineAttempts === 1) {
          return { data: undefined, error: { detail: 'pipeline failed' } }
        }
      }
      return basePost ? basePost(url, options) : { data: null, error: undefined }
    })
    const wrapper = mountShell()
    await settle(5)

    expect(el('[data-testid="first-run-wizard-model-state"]').textContent).toBe('Configured')
    await click('first-run-wizard-run')
    await settle(5)
    expect(postMock).toHaveBeenCalledWith('/api/v1/libraries/{primitive_id}/onboarding-pipeline', expect.objectContaining({
      body: expect.objectContaining({ model_backend_id: 'backend-1' }),
    }))

    expect(el('[data-testid="first-run-wizard-failure"]')).toBeTruthy()
    expect(el('[data-testid="first-run-wizard-failure-reason"]').textContent).toContain('pipeline failed')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('pipeline failed')

    await click('first-run-wizard-retry')
    await settle(6)

    expect(maybeEl('[data-testid="first-run-wizard-failure"]')).toBeNull()
    expect(el('[data-testid="first-run-wizard-status"]').textContent).toContain('complete')
    expect(el('[data-testid="first-run-wizard-status-announcer"]').textContent).toContain('complete')

    await click('first-run-wizard-next-pipeline')
    await settle(4)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('closes through the dialog mask when no save is in flight', async () => {
    const wrapper = mountShell()
    await settle(5)
    const mask = document.body.querySelector('.p-dialog-mask')
    expect(mask).not.toBeNull()
    mask!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    mask!.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
    await settle(4)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('announces a terminal failed run reason assertively', async () => {
    mockApis({
      readiness: readyReadiness({ model_backend_configured: true }),
      runRecord: { ...completedRun, status: 'failed', error_detail: 'model exploded' },
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(6)

    expect(el('[data-testid="first-run-wizard-failure-reason"]').textContent).toContain('model exploded')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('model exploded')
    wrapper.unmount()
  })

  it('surfaces unmet readiness requirements when materialisation is not runnable and offers retry', async () => {
    mockApis({
      readiness: readyReadiness({ model_backend_configured: true }),
      materialised: {
        ...materialisedReady,
        readiness: {
          runnable: false,
          unmet: [{ code: 'model_backend.missing', detail: 'No active model backend' }],
        },
      },
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(6)

    expect(el('[data-testid="first-run-wizard-failure"]')).toBeTruthy()
    expect(el('[data-testid="first-run-wizard-failure-reason"]').textContent).toContain(
      'This pipeline cannot run yet: No active model backend',
    )
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain(
      'No active model backend',
    )
    expect(el('[data-testid="first-run-wizard-retry"]')).toBeTruthy()
    expect(postMock).not.toHaveBeenCalledWith('/api/v1/runs', expect.anything())
    wrapper.unmount()
  })

  it('announces a missing Simplest Workflow starter and offers retry', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const baseGet = getMock.getMockImplementation()
    getMock.mockImplementation(async (url: string, options?: unknown) => {
      if (url === '/api/v1/libraries') {
        return { data: { items: [] }, error: undefined }
      }
      return baseGet ? baseGet(url, options) : { data: null, error: undefined }
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(6)

    expect(el('[data-testid="first-run-wizard-failure-reason"]').textContent).toContain('Simplest Workflow starter could not be found')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('Simplest Workflow starter could not be found')
    expect(el('[data-testid="first-run-wizard-retry"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('retries the audit and check reads from the governance receipt', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const baseGet = getMock.getMockImplementation()
    let failReads = true
    getMock.mockImplementation(async (url: string, options?: unknown) => {
      if (failReads && (url === '/api/v1/runs/{run_id}/logs' || url === '/api/v1/runs/{run_id}/checks')) {
        return { data: undefined, error: { detail: 'read failed' } }
      }
      return baseGet ? baseGet(url, options) : { data: null, error: undefined }
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(7)

    expect(el('[data-testid="first-run-wizard-audit"]').textContent).toContain('could not be loaded')
    expect(el('[data-testid="first-run-wizard-check"]').textContent).toContain('could not be loaded')

    failReads = false
    await click('first-run-wizard-audit-retry')
    await click('first-run-wizard-check-retry')
    await settle(5)

    expect(el('[data-testid="first-run-wizard-audit"]').textContent).toContain('run_started')
    expect(el('[data-testid="first-run-wizard-check"]').textContent).toContain('Passed')
    wrapper.unmount()
  })

  it('skips for now by dismissing for the caller, closing the modal and hiding it on reload', async () => {
    const pinia = createPinia()
    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()

    await click('first-run-wizard-skip')
    await settle(4)

    expect(postMock).toHaveBeenCalledWith('/api/v1/onboarding/dismiss')
    expect(maybeEl('[role="dialog"]')).toBeNull()
    const store = useFirstRunOnboardingStore(pinia)
    expect(store.open).toBe(false)
    expect(store.readiness?.dismissed).toBe(true)
    expect(store.readiness?.should_show).toBe(false)
    wrapper.unmount()
  })

  it('keeps the modal open with the error when Dismiss fails', async () => {
    mockApis({ dismiss: () => Promise.resolve({ data: undefined, error: { detail: 'cannot dismiss' } }) })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-skip')
    await settle(4)

    expect(maybeEl('[role="dialog"]')).not.toBeNull()
    expect(el('[data-testid="first-run-wizard-dismiss-error"]')).toBeTruthy()
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('cannot dismiss')
    await click('first-run-wizard-close')
    await settle(3)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('blocks Escape and close while a model backend save is in flight', async () => {
    let resolveCreate!: (value: unknown) => void
    const pendingCreate = new Promise((resolve) => {
      resolveCreate = resolve
    })
    mockApis({ createBackend: () => pendingCreate })
    const wrapper = mountShell()
    await settle(5)

    await setInput('first-run-wizard-model-name', 'my-backend')
    await setInput('first-run-wizard-model-display-name', 'My Model Backend')
    await setInput('first-run-wizard-model-model-id', 'gpt-4o')
    await setInput('first-run-wizard-model-api-key', 'sk-secret')
    await settle(2)
    await click('first-run-wizard-model-submit')
    await settle(3)

    expect(el('[data-testid="first-run-wizard-close"]').hasAttribute('disabled')).toBe(true)
    expect(el('[data-testid="first-run-wizard-skip"]').hasAttribute('disabled')).toBe(true)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }))
    await settle(3)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()

    resolveCreate({ data: undefined, error: { detail: 'bad key' } })
    await settle(4)
    expect(maybeEl('[role="dialog"]')).not.toBeNull()
    expect(el('[data-testid="first-run-wizard-model-error"]').textContent).toContain('bad key')
    expect(el('[data-testid="first-run-wizard-error-announcer"]').textContent).toContain('bad key')
    expect(el('[data-testid="first-run-wizard-close"]').hasAttribute('disabled')).toBe(false)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }))
    await settle(4)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('does not auto-open when the caller is not an operator or admin', async () => {
    getAccessTokenMock.mockReturnValue(tokenFor('viewer'))
    const wrapper = mountShell()
    await settle(5)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })

  it('does not auto-open when readiness says should_show is false', async () => {
    mockApis({ readiness: readyReadiness({ should_show: false }) })
    const wrapper = mountShell()
    await settle(5)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    expect(getMock).toHaveBeenCalledWith('/api/v1/onboarding/first-run')
    wrapper.unmount()
  })

  it('does not auto-open in a demo session', async () => {
    setDemoSession(true)
    const wrapper = mountShell()
    await settle(5)
    expect(maybeEl('[role="dialog"]')).toBeNull()
    wrapper.unmount()
  })
})

describe('FirstRunWizardModal - result next steps wiring', () => {
  it('returns to the action screen when change setup is chosen on a failed result', async () => {
    mockApis({
      readiness: readyReadiness({ model_backend_configured: true }),
      runRecord: { ...completedRun, status: 'failed', error_detail: 'boom' },
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    expect(el('[data-testid="first-run-wizard-failure"]')).toBeTruthy()
    await click('first-run-wizard-change-setup')
    await settle(4)

    expect(maybeEl('[data-testid="first-run-wizard-result-screen"]')).toBeNull()
    expect(el('[data-testid="first-run-wizard-action-screen"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('starts an available onboarding job from next steps and reports the chosen goal', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      props: { runnableGoals: ['find_bug'] },
      global: { plugins: [createPinia()], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    await click('first-run-wizard-next-job-find-bug')
    await settle(4)

    expect(wrapper.emitted('goal-continue')).toEqual([['find_bug']])
    expect(maybeEl('[data-testid="first-run-wizard-action-screen"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('emits a distinct review-fix request carrying the review evidence', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    const review = { id: 'review-1', url: 'https://github.com/acme/repo/pull/9#review', status: 'approved' }
    const result = wrapper.findComponent(FirstRunWizardResultScreen)
    result.vm.$emit('fix-review', review)
    await settle(4)

    expect(wrapper.emitted('fix-review')).toEqual([[
      { intent: 'fix_review', goal: 'deliver_ticket', review },
    ]])
    expect(wrapper.emitted('goal-continue')).toBeUndefined()
    wrapper.unmount()
  })

  it('emits a null review in a review-fix request when no review is supplied', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    const result = wrapper.findComponent(FirstRunWizardResultScreen)
    result.vm.$emit('fix-review', null)
    await settle(4)

    expect(wrapper.emitted('fix-review')).toEqual([[
      { intent: 'fix_review', goal: 'deliver_ticket', review: null },
    ]])
    wrapper.unmount()
  })

  it('keeps a fresh deliver-ticket choice distinct from a review-fix request', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    const result = wrapper.findComponent(FirstRunWizardResultScreen)
    result.vm.$emit('start-job', 'deliver_ticket')
    await settle(4)

    expect(wrapper.emitted('goal-continue')).toEqual([['deliver_ticket']])
    expect(wrapper.emitted('fix-review')).toBeUndefined()
    wrapper.unmount()
  })

  it('offers System Maps only when the feature and route are available and refreshes permissions once', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const pinia = createPinia()
    const planStore = usePlanStore(pinia)
    planStore.loaded = true
    planStore.devMode = true
    planStore.userPermissions = ['system_maps.read']
    vi.spyOn(planStore, 'featureEnabled').mockImplementation((name: string) => name === 'system_maps_read')
    const fetchPermissions = vi.spyOn(planStore, 'fetchPermissions').mockResolvedValue(undefined)

    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    expect(fetchPermissions).toHaveBeenCalledTimes(1)

    await click('first-run-wizard-run')
    await settle(8)

    expect(el('[data-testid="first-run-wizard-next-system-maps"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('fetches permissions once when the nav resolved them before the first plan load', async () => {
    mockApis({
      readiness: readyReadiness({ model_backend_configured: true }),
      permissions: ['system_maps.read'],
    })
    const pinia = createPinia()
    const planStore = usePlanStore(pinia)
    planStore.devMode = true
    vi.spyOn(planStore, 'featureEnabled').mockImplementation((name: string) => name === 'system_maps_read')

    // SidebarNav mounts first via useNavVisibilityContext and settles the list.
    const fetchPermissions = vi.spyOn(planStore, 'fetchPermissions')
    await fetchPermissions()
    expect(planStore.permissionsSource).toBe('server')

    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(3)

    // The first plan load turns the default-enabled system_maps_read flag on.
    planStore.loaded = true
    await settle(3)

    expect(fetchPermissions).toHaveBeenCalledTimes(1)
    const permissionGets = getMock.mock.calls.filter(([url]) => url === '/api/v1/auth/permissions')
    expect(permissionGets).toHaveLength(1)
    wrapper.unmount()
  })

  it('hides System Maps when the shared release rule is closed even if the feature is enabled', async () => {
    mockApis({ readiness: readyReadiness({ model_backend_configured: true }) })
    const pinia = createPinia()
    const planStore = usePlanStore(pinia)
    planStore.loaded = true
    planStore.devMode = false
    planStore.userPermissions = ['system_maps.read']
    vi.spyOn(planStore, 'featureEnabled').mockImplementation((name: string) => name === 'system_maps_read')
    vi.spyOn(planStore, 'fetchPermissions').mockResolvedValue(undefined)

    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    expect(maybeEl('[data-testid="first-run-wizard-next-system-maps"]')).toBeNull()
    wrapper.unmount()
  })

  it('shows the dismissal error on the result surface when leave me to explore fails', async () => {
    mockApis({
      readiness: readyReadiness({ model_backend_configured: true }),
      dismiss: async () => ({ data: undefined, error: { detail: 'dismiss failed' } }),
    })
    const wrapper = mountShell()
    await settle(5)
    await click('first-run-wizard-run')
    await settle(8)

    await click('first-run-wizard-next-explore')
    await settle(4)

    expect(el('[data-testid="first-run-wizard-dismiss-error"]').textContent).toContain('dismiss failed')
    expect(maybeEl('[role="dialog"]')).not.toBeNull()
    wrapper.unmount()
  })
})

describe('FirstRunWizardModal - onboarding source wiring', () => {
  const folderCapability = {
    allowlist_enforced: true,
    local_runner_available: true,
    local_runner_state: 'available',
    default_workspace_exists: true,
    local_supports_read_only: false,
    docker_supports_read_only: true,
    docker_engine_configured: true,
    workspace_selection_field: 'config_json.workspace_folder_id',
    folders: [
      {
        id: '11111111-1111-1111-1111-111111111111',
        name: 'App code',
        read_only: false,
        is_default: true,
        exists_on_disk: true,
      },
    ],
  }

  function mockSourceApis() {
    getMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/first-run') return { data: readyReadiness({ model_backend_configured: true }), error: undefined }
      if (url === '/api/v1/model-backends/presets') return { data: presetsResponse, error: undefined }
      if (url === '/api/v1/model-backends') return { data: { total: 1, items: [existingBackend] }, error: undefined }
      if (url === '/api/v1/connectors') return { data: { items: [], total: 0, page: 1, page_size: 100 }, error: undefined }
      if (url === '/api/v1/runners/workspaces/capability') return { data: folderCapability, error: undefined }
      return { data: null, error: undefined }
    })
    postMock.mockImplementation(async (url: string) => {
      if (url === '/api/v1/onboarding/dismiss') return { data: { dismissed: true }, error: undefined }
      return { data: null, error: undefined }
    })
  }

  async function selectLocalFolder(): Promise<void> {
    const localRadio = el('[data-testid="first-run-wizard-source-kind-local"]') as HTMLInputElement
    localRadio.checked = true
    localRadio.dispatchEvent(new Event('change', { bubbles: true }))
    await settle(3)
    const folderRadio = el('[data-testid="workspace-folder-option"]') as HTMLInputElement
    folderRadio.checked = true
    folderRadio.dispatchEvent(new Event('change', { bubbles: true }))
    await settle(3)
  }

  it('captures the source selection in the store and clears it on close', async () => {
    mockSourceApis()
    const pinia = createPinia()
    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    const store = useFirstRunOnboardingStore(pinia)
    expect(store.selectedSource).toBeNull()

    await selectLocalFolder()
    expect(store.selectedSource).toEqual({
      kind: 'local',
      workspaceFolderId: '11111111-1111-1111-1111-111111111111',
      readOnly: false,
      folderName: 'App code',
    })

    await click('first-run-wizard-close')
    await settle(2)
    expect(store.selectedSource).toBeNull()
    wrapper.unmount()
  })

  it('clears the captured source selection when the wizard is skipped', async () => {
    mockSourceApis()
    const pinia = createPinia()
    const wrapper = mount(FirstRunWizardModal, {
      attachTo: document.body,
      global: { plugins: [pinia], stubs: { RouterLink: RouterLinkStub } },
    })
    await settle(5)
    const store = useFirstRunOnboardingStore(pinia)
    await selectLocalFolder()
    expect(store.selectedSource).not.toBeNull()

    await click('first-run-wizard-skip')
    await settle(3)
    expect(store.selectedSource).toBeNull()
    wrapper.unmount()
  })
})

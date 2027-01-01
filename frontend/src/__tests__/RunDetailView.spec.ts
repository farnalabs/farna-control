import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { createRouter, createWebHistory } from 'vue-router'
import { createPinia, type Pinia } from 'pinia'
import { nextTick, type Plugin } from 'vue'
import { usePlanStore } from '../stores/planStore'
import { resetHitlReviewState } from '../composables/useHitlReviewState'

// Every test mounts the view; tear wrappers down after each test so pending
// stream fallback polls and request timers cannot leak into a later spec.
enableAutoUnmount(afterEach)

// The view starts the run-event stream for non-terminal runs. In jsdom the
// relative fetch URLs cannot be parsed, so provide a transport that refuses the
// ws-token mint (forcing the REST fallback) and returns an empty event batch
// instead of logging a failed fetch on every non-terminal test mount.
function stubRunStreamFetch() {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation((url: string) => {
      if (typeof url === 'string' && url.includes('/events')) {
        return Promise.resolve({ ok: true, status: 200, json: async () => ({ events: [] }) })
      }
      return Promise.resolve({
        ok: false,
        status: 500,
        statusText: 'Server Error',
        json: async () => ({ detail: 'stream transport unavailable in tests' }),
      })
    }),
  )
}

const routerLinkStub = { props: ['to'], template: '<a :href="to"><slot /></a>' }

interface ApiRequestOptions {
  params?: {
    path?: Record<string, string>
    query?: Record<string, unknown>
  }
  body?: Record<string, unknown>
  headers?: HeadersInit
}

interface ApiMockResult {
  data?: unknown
  error?: unknown
  response?: unknown
}

type ApiMockCall = (url: string, options?: ApiRequestOptions) => Promise<ApiMockResult>

const { apiGet, apiPost } = vi.hoisted(() => ({
  apiGet: vi.fn<ApiMockCall>(),
  apiPost: vi.fn<ApiMockCall>(),
}))

let mockRunStatus = 'complete'
let mockErrorCode: string | null = null
let mockOutputsJson: Record<string, unknown> | null = null
let mockModelBackends: { items: Array<{ has_credentials: boolean }> } | null = null
let mockInputPayload: Record<string, unknown> | null = null
let mockTriggerActor: string | null = null
let mockTriggerType: string | null = 'manual'
let mockHeartbeatAt: string | null = null
let mockWorkItemRefs: unknown = null
let mockChildRuns: unknown = null
let mockCapacity: unknown = null
let mockDeadlineTriage: unknown = null
let mockLostRunHistory: unknown = null
let mockPendingGates: Array<Record<string, unknown>> = []
let mockWorkspaceLease: Record<string, unknown> | null = null
let mockNodeLabels: Record<string, string> | null = null
let mockClaimResult: Record<string, unknown> | null = null
let mockClaimError: Record<string, unknown> | undefined
let mockApproveResult: Record<string, unknown> | null = null
let mockApproveError: Record<string, unknown> | undefined
let mockApproveDeferred = false
let mockApproveDeferredResolve: ((value: ApiMockResult) => void) | null = null
let mockRejectResult: Record<string, unknown> | null = null
let mockRejectError: Record<string, unknown> | undefined
let mockEnrichment: { items?: Array<Record<string, unknown>> } | null = null
let mockEnrichmentError: unknown = undefined
let mockEnrichmentThrow = false
let mockEnrichmentDeferred: Promise<{ data: unknown; error: unknown }> | null = null
// FAR-3213: the run-detail evidence-pack export endpoints. A test sets one to
// seed a success body, an error body or a specific HTTP status.
let mockEvidencePackResponse: { data: unknown; error?: unknown; response?: unknown } = { data: null, error: undefined }
let mockEvidenceKeyResponse: { data: unknown; error?: unknown; response?: unknown } = { data: null, error: undefined }
// FAR-3213: the org role the mocked access token carries. The evidence-pack
// export controls are admin-only, so a test flips this to 'admin'.
const sessionRole = vi.hoisted(() => ({ role: 'operator' }))

vi.mock('../lib/api/client', () => {
  apiPost.mockImplementation((url: string) => {
    if (url === '/api/v1/runs/{run_id}/nodes/{node_id}/prompt/reveal') {
      return Promise.resolve({
        data: {
          prompt: '<SYSTEM>\\nYou are a helpful assistant.\\n</SYSTEM>\\n\\n<USER>\\n{"query": "hello"}\\n</USER>',
          messages: [
            { role: 'system', content: 'You are a helpful assistant.' },
            { role: 'user', content: '{"query": "hello"}' }
          ],
          token_count: 25,
          prompt_always_visible: false
        },
        error: undefined
      })
    }
    if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/claim') {
      if (mockClaimError) return Promise.resolve({ data: null, error: mockClaimError })
      return Promise.resolve({ data: mockClaimResult, error: undefined })
    }
    if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/approve') {
      if (mockApproveError) return Promise.resolve({ data: null, error: mockApproveError })
      return Promise.resolve({ data: mockApproveResult, error: undefined })
    }
    if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/reject') {
      if (mockRejectError) return Promise.resolve({ data: null, error: mockRejectError })
      return Promise.resolve({ data: mockRejectResult, error: undefined })
    }
    return Promise.resolve({ data: null, error: undefined })
  })
  apiGet.mockImplementation((url: string) => {
    if (url === '/api/v1/model-backends') {
          return Promise.resolve({ data: mockModelBackends, error: undefined })
        }
        if (url === '/api/v1/runs/{run_id}') {
          return Promise.resolve({
            data: {
              run_id: 'test-run-id',
              pipeline_id: 'test-pipeline',
              status: mockRunStatus,
              queue_priority: 5,
              error_code: mockErrorCode,
              total_cost_usd: 1.23,
              token_consumption: null,
              node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20, total_tokens: 30 } },
              trace_id: null,
              trigger_type: mockTriggerType,
              trigger_actor: mockTriggerActor,
              heartbeat_at: mockHeartbeatAt,
              work_item_refs: mockWorkItemRefs,
              child_runs: mockChildRuns,
              capacity: mockCapacity,
              deadline_triage: mockDeadlineTriage,
              lost_run_history: mockLostRunHistory,
            },
            error: undefined
          })
        }
        if (url === '/api/v1/runs/{run_id}/io') {
          return Promise.resolve({
            data: {
              outputs_json: mockOutputsJson ?? { 'node-a': { input: { q: 'hello' }, output: 'response' } },
              input_payload: mockInputPayload,
              node_labels: mockNodeLabels,
              node_telemetry: {
                'node-a': {
                  status: 'complete',
                  exit_code: 0,
                  wall_clock_time_ms: 12345,
                  cost_estimate_usd: 0.0123,
                  agent_stdout: 'Building widget...\nWidget built.\n',
                  agent_stderr: 'Warning: legacy config detected.\n',
                  stall_reason: 'waiting on upstream',
                  summary: 'telemetry-level summary',
                },
              },
            },
            error: undefined,
          })
        }
        if (url === '/api/v1/runs/{run_id}/hitl/pending') {
          return Promise.resolve({ data: { reviews: mockPendingGates }, error: undefined })
        }
        if (url === '/api/v1/runs/{run_id}/workspace-lease') {
          return Promise.resolve({ data: mockWorkspaceLease, error: undefined })
        }
        if (url === '/api/v1/runs/{run_id}/work-items/enrichment') {
          if (mockEnrichmentThrow) return Promise.reject(new Error('enrichment transport failed'))
          if (mockEnrichmentDeferred) return mockEnrichmentDeferred
          if (mockEnrichmentError) return Promise.resolve({ data: null, error: mockEnrichmentError })
          if (mockEnrichment) return Promise.resolve({ data: mockEnrichment, error: undefined })
          return Promise.resolve({ data: null, error: undefined })
        }
        if (url === '/api/v1/admin/audit/evidence-pack') {
          return Promise.resolve(mockEvidencePackResponse)
        }
        if (url === '/api/v1/admin/audit/verification-key') {
          return Promise.resolve(mockEvidenceKeyResponse)
        }
        return Promise.resolve({ data: null, error: undefined })
  })
  return {
    api: { GET: apiGet, POST: apiPost },
    getAccessToken: vi.fn().mockImplementation(() => `h.${btoa(JSON.stringify({ org_role: sessionRole.role }))}.s`)
  }
})

const testRoute = vi.hoisted(() => ({
  params: { id: 'test-run-id' },
  fullPath: '/runs/test-run-id',
  path: '/runs/test-run-id',
  query: {},
  hash: '',
  matched: [],
  name: 'run-detail',
  redirectedFrom: undefined,
  meta: {},
} as const))

vi.mock('vue-router', () => {
  const mockRouter = {
    push: vi.fn().mockResolvedValue(undefined),
    replace: vi.fn(),
    resolve: vi.fn(),
    go: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    beforeEach: vi.fn(),
    afterEach: vi.fn(),
    onError: vi.fn(),
    currentRoute: { value: testRoute },
    getRoutes: vi.fn(() => []),
    addRoute: vi.fn(),
    removeRoute: vi.fn(),
    hasRoute: vi.fn(() => false),
    isReady: vi.fn().mockResolvedValue(undefined),
    install: vi.fn(),
  }
  return {
    useRoute: vi.fn(() => testRoute),
    useRouter: vi.fn(() => mockRouter),
    createRouter: vi.fn(() => mockRouter),
    createWebHistory: vi.fn(() => ({})),
  }
})

import RunDetailView from '../views/RunDetailView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/runs/:id', name: 'run-detail', component: RunDetailView }
  ]
})

describe('RunDetailView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockRunStatus = 'complete'
    mockErrorCode = null
    mockOutputsJson = null
    mockModelBackends = null
    mockInputPayload = null
    mockTriggerActor = null
    mockTriggerType = 'manual'
    mockHeartbeatAt = null
    mockWorkItemRefs = null
    mockChildRuns = null
    mockCapacity = null
    mockDeadlineTriage = null
    mockLostRunHistory = null
    mockPendingGates = []
    mockWorkspaceLease = null
    mockNodeLabels = null
    mockClaimResult = null
    mockClaimError = undefined
    mockApproveResult = null
    mockApproveError = undefined
    mockRejectResult = null
    mockRejectError = undefined
    mockEnrichment = null
    mockEnrichmentError = undefined
    mockEnrichmentThrow = false
    mockEnrichmentDeferred = null
    mockEvidencePackResponse = { data: null, error: undefined }
    mockEvidenceKeyResponse = { data: null, error: undefined }
    sessionRole.role = 'operator'
    stubRunStreamFetch()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  function createWrapper(...extraPlugins: Plugin[]) {
    const div = document.createElement('div')
    div.id = 'root'
    document.body.appendChild(div)
    // The Analyze action (FAR-1235) reads plan/assistant stores, so every
    // mount gets a Pinia — a caller can pass its own to preset store state.
    const stores: Plugin[] = extraPlugins.length ? extraPlugins : [createPinia()]
    return mount(RunDetailView, {
      global: { plugins: [router, ...stores], stubs: { RouterLink: routerLinkStub } },
      attachTo: div
    })
  }

  it('renders without crashing', async () => {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Run Detail')
    wrapper.unmount()
  })

  it('links to the output diff prefilled with this run id (FAR-3434)', async () => {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const link = wrapper.find('[data-testid="run-detail-compare-output"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/runs/diff?run_a=test-run-id')
    expect(link.text()).toBe('Compare output')
    wrapper.unmount()
  })

  it('shows the compare-output link to a viewer with run read access (FAR-3434)', async () => {
    sessionRole.role = 'viewer'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const link = wrapper.find('[data-testid="run-detail-compare-output"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('/runs/diff?run_a=test-run-id')
    wrapper.unmount()
  })

  it('surfaces the enforced-versus-advisory forge check state (FAR-2916)', async () => {
    mockOutputsJson = {
      'publish-failure': {
        check: { context: 'farna-control/verdict', state: 'failure' },
        enforcement: {
          context: 'farna-control/verdict',
          branch: 'main',
          protected: true,
          status_checks_required: true,
          enforced: false,
          state: 'advisory',
          reason: 'required_by_app_only',
        },
      },
    }
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    const notice = wrapper.find('[data-testid="run-detail-forge-enforcement"]')
    expect(notice.exists()).toBe(true)
    expect(notice.attributes('data-forge-enforcement-state')).toBe('app_pinned')
    expect(wrapper.get('[data-testid="run-detail-forge-enforcement-remediation"]').text()).toContain('farna-control/verdict')
    wrapper.unmount()
  })

  it('renders deadline-kill triage evidence when the run detail carries it (FAR-704)', async () => {
    mockRunStatus = 'failed'
    mockErrorCode = 'node_deadline_exceeded'
    // Three entries exercise every template branch arm: the full entry takes
    // each v-if truthy arm; the node_id-only entry with delivery_done=true
    // takes the falsy arms and the delivery-done badge; the final entry has
    // neither attempt_key nor node_id, so the :key falls through the whole
    // `??` chain to String(entryIndex).
    mockDeadlineTriage = [
      {
        node_id: 'n1',
        attempt_key: 'run:r1:node:n1:1',
        no_output_reason: 'node-deadline watchdog',
        sandbox_log_tail: 'agent.log: e2b endAt reached',
        raw_output_tail: 'partial agent output',
        stdout_length: 20,
        stderr_length: 0,
        delivery_done: false,
      },
      {
        node_id: 'n2',
        delivery_done: true,
      },
      {
        delivery_done: false,
      },
    ]
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const panel = wrapper.find('[data-testid="run-detail-deadline-triage"]')
    expect(panel.exists()).toBe(true)
    expect(panel.text()).toContain('n1')
    expect(panel.text()).toContain('node-deadline watchdog')
    expect(panel.text()).toContain('agent.log: e2b endAt reached')
    const entries = wrapper.findAll('[data-testid="run-detail-deadline-triage-entry"]')
    expect(entries).toHaveLength(3)
    expect(panel.text()).toContain('delivery observed before kill')
    wrapper.unmount()
  })

  it('does not render the triage panel when the run has no triage entries', async () => {
    mockRunStatus = 'failed'
    mockErrorCode = 'node_deadline_exceeded'
    mockDeadlineTriage = null
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    expect(wrapper.find('[data-testid="run-detail-deadline-triage"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the lost-run history panel when the run carries history entries', async () => {
    mockRunStatus = 'failed'
    mockErrorCode = 'harness.worker_lost'
    mockLostRunHistory = [
      {
        event_type: 'run.worker_lost',
        summary: '',
        detail: 'Worker lost: the worker executing this run was lost (heartbeat stale; dispatcher=saq); requeued for re-dispatch.',
        action: 'requeued',
        claim_count: 1,
        created_at: '2026-12-29T10:00:00+00:00',
      },
      {
        event_type: 'run.requeued',
        summary: 'Run requeued after its worker was lost (lost_run_policy=requeue, claim_count=1)',
        detail: null,
        action: 'requeued',
        claim_count: 1,
        created_at: '2026-12-29T10:00:00+00:00',
      },
      {
        event_type: null,
        summary: 'Custom event summary',
        detail: null,
        action: null,
        claim_count: null,
        created_at: null,
      },
    ]
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const panel = wrapper.find('[data-testid="run-detail-lost-run-history"]')
    expect(panel.exists()).toBe(true)
    expect(panel.find('[aria-live="polite"]').exists()).toBe(true)
    expect(panel.text()).toContain('Worker lost')
    expect(panel.text()).toContain('run.worker_lost')
    expect(panel.text()).toContain('Requeued')
    expect(panel.text()).toContain('run.requeued')
    expect(panel.text()).toContain('Run requeued after its worker was lost')
    expect(panel.text()).toContain('claim count 1')
    expect(panel.text()).toContain('requeued for re-dispatch')
    expect(panel.text()).toContain('Custom event summary')
    expect(wrapper.findAll('[data-testid="run-detail-lost-run-history-entry"]')).toHaveLength(3)
    wrapper.unmount()
  })

  it('does not render the lost-run history panel without history entries', async () => {
    mockLostRunHistory = []
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    expect(wrapper.find('[data-testid="run-detail-lost-run-history"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('offers Retry on the page-level load error and re-fetches on click (FAR-1655)', async () => {
    // The run fetcher's inner GETs swallow rejections (`.catch(() => ({ data:
    // null }))`), so a rejected promise never surfaces as `error` — a
    // synchronous throw does (it escapes the per-GET catch into the fetcher's
    // own try/catch). Fail the first load that way, then recover on Retry.
        const originalGet = apiGet.getMockImplementation()
    if (!originalGet) throw new Error('GET mock has no base implementation')
    let failRunFetch = true
    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}' && failRunFetch) {
        throw new Error('run backend down')
      }
      return originalGet(url)
    })

    try {
      router.push('/runs/test-run-id')
      await router.isReady()
      const wrapper = createWrapper()
      await nextTick()
      await flushPromises()

      expect(wrapper.text()).toContain('run backend down')
      const retry = wrapper.find('[data-testid="error-alert-retry"]')
      expect(retry.exists()).toBe(true)

      failRunFetch = false
      await retry.trigger('click')
      await nextTick()
      await flushPromises()

      expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('run backend down')
      expect(wrapper.text()).toContain('Run Detail')
      wrapper.unmount()
    } finally {
      if (originalGet) apiGet.mockImplementation(originalGet)
    }
  })

  it('offers Retry when the run fetch resolves an error envelope', async () => {
    const originalGet = apiGet.getMockImplementation()
    if (!originalGet) throw new Error('GET mock has no base implementation')
    let failRunFetch = true
    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}' && failRunFetch) {
        return Promise.resolve({ data: undefined, error: { detail: 'run not available' }, response: { status: 500 } })
      }
      return originalGet(url)
    })
    try {
      router.push('/runs/test-run-id')
      await router.isReady()
      const wrapper = createWrapper()
      await nextTick()
      await flushPromises()

      expect(wrapper.text()).toContain('run not available')
      const retry = wrapper.find('[data-testid="error-alert-retry"]')
      expect(retry.exists()).toBe(true)

      failRunFetch = false
      await retry.trigger('click')
      await nextTick()
      await flushPromises()

      expect(wrapper.find('[data-testid="error-alert-retry"]').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('run not available')
      expect(wrapper.text()).toContain('Run Detail')
      wrapper.unmount()
    } finally {
      if (originalGet) apiGet.mockImplementation(originalGet)
    }
  })

  it('offers Retry when the run IO fetch resolves an error envelope', async () => {
    const originalGet = apiGet.getMockImplementation()
    if (!originalGet) throw new Error('GET mock has no base implementation')
    let failIoFetch = true
    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}/io' && failIoFetch) {
        return Promise.resolve({ data: undefined, error: { detail: 'io not available' }, response: { status: 500 } })
      }
      return originalGet(url)
    })
    try {
      router.push('/runs/test-run-id')
      await router.isReady()
      const wrapper = createWrapper()
      await nextTick()
      await flushPromises()

      expect(wrapper.text()).toContain('io not available')
      const retry = wrapper.find('[data-testid="error-alert-retry"]')
      expect(retry.exists()).toBe(true)

      failIoFetch = false
      await retry.trigger('click')
      await nextTick()
      await flushPromises()

      expect(wrapper.text()).not.toContain('io not available')
      expect(wrapper.text()).toContain('Run Detail')
      wrapper.unmount()
    } finally {
      if (originalGet) apiGet.mockImplementation(originalGet)
    }
  })

  it('renders the superseded status badge for a coalesced-supersede run', async () => {
    mockRunStatus = 'rejected'
    mockErrorCode = 'hitl.superseded'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const badge = wrapper.find('[data-testid="run-detail-status-superseded"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('Superseded by a newer version')
    wrapper.unmount()
  })

  it('renders its own short label (not the generic superseded copy) for a queue-expired run (FAR-1883)', async () => {
    mockRunStatus = 'rejected'
    mockErrorCode = 'queue.expired'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    const badge = wrapper.find('[data-testid="run-detail-status-superseded"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('Expired while queued')
    expect(badge.text()).not.toContain('Superseded by a newer version')
    expect(badge.text()).not.toBe('rejected')
    // The tooltip/accessible name resolves the queue-expired description, not
    // the generic supersession copy.
    expect(badge.attributes('title')).toContain('capacity queue')
    wrapper.unmount()
  })

  it('renders the plain rejected status badge for a human rejection', async () => {
    mockRunStatus = 'rejected'
    mockErrorCode = 'hitl.rejected'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    expect(wrapper.find('[data-testid="run-detail-status-superseded"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('rejected')
    wrapper.unmount()
  })

  it('shows a single view-prompt button for each node', async () => {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    const promptBtns = wrapper.findAll('[data-testid="run-detail-show-prompt"]')
    expect(promptBtns.length).toBeGreaterThanOrEqual(1)
    expect(promptBtns[0].text()).toContain('View prompt')
    wrapper.unmount()
  })

  it('reveals the prompt and opens the dialog on a single click', async () => {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const promptBtn = wrapper.find('[data-testid="run-detail-show-prompt"]')
    expect(promptBtn.exists()).toBe(true)
    await promptBtn.trigger('click')
    await nextTick()
    await flushPromises()

    expect(document.body.textContent).toContain('helpful assistant')
    expect(document.body.textContent).toContain('25')
    wrapper.unmount()
  })

  it('copies prompt text from dialog', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const promptBtn = wrapper.find('[data-testid="run-detail-show-prompt"]')
    await promptBtn.trigger('click')
    await nextTick()
    await flushPromises()

    const copyBtn = document.querySelector('[data-testid="run-detail-copy-prompt"]')
    expect(copyBtn).not.toBeNull()
    ;(copyBtn as HTMLElement).click()
    expect(writeText).toHaveBeenCalled()
    expect(writeText.mock.calls[0][0]).toContain('helpful assistant')
    wrapper.unmount()
  })

  it('shows node input and output values from normalized outputs_json', async () => {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    // Complete runs auto-expand the last node's IO row.
    expect(wrapper.text()).toContain('hello')
    expect(wrapper.text()).toContain('response')
    wrapper.unmount()
  })

  it('shows empty-state messages instead of the string null for a node with no input/output', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: { ...baseDetail(), node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20, total_tokens: 30 } } }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: { 'node-a': {} } }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const noInput = wrapper.find('[data-testid="run-detail-no-input"]')
    const noOutput = wrapper.find('[data-testid="run-detail-no-output"]')
    expect(noInput.exists()).toBe(true)
    expect(noOutput.exists()).toBe(true)
    expect(noInput.text()).toContain('No input data')
    expect(noOutput.text()).toContain('No output data')
    expect(noInput.text()).not.toContain('null')
    wrapper.unmount()
  })

  it('shows waiting-for-capacity banner for pending capacity-blocked runs', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: 'pending',
            queue_priority: 5,
            error_code: 'capacity.org',
            error_detail: 'Org sandbox concurrency limit reached: 3 active, cap 2',
            total_cost_usd: null,
            token_consumption: null,
            node_token_usage: null,
            trace_id: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const banner = wrapper.find('[data-testid="run-detail-waiting-for-capacity"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Waiting for capacity')
    expect(banner.text()).toContain('Org sandbox concurrency limit reached: 3 active, cap 2')
    wrapper.unmount()
  })

  it('shows the waiting-for-capacity banner without a detail line when error_detail is absent', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: 'pending',
            queue_priority: 5,
            error_code: 'capacity.pipeline',
            error_detail: null,
            total_cost_usd: null,
            token_consumption: null,
            node_token_usage: null,
            trace_id: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const banner = wrapper.find('[data-testid="run-detail-waiting-for-capacity"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Waiting for capacity')
    expect(banner.findAll('p')).toHaveLength(0)
    wrapper.unmount()
  })

  it('shows an error-code badge on the failed-run diagnostics panel', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: 'failed',
            queue_priority: 5,
            error_code: 'harness.worker_failed',
            error_detail: 'boom: worker crashed',
            total_cost_usd: null,
            token_consumption: null,
            node_token_usage: null,
            trace_id: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Run Error')
    expect(wrapper.text()).toContain('Worker failed')
    expect(wrapper.text()).toContain('boom: worker crashed')
    wrapper.unmount()
  })

  async function mockRunDetail(data: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/work-items/enrichment') {
        if (mockEnrichmentThrow) return Promise.reject(new Error('enrichment transport failed'))
        if (mockEnrichmentDeferred) return mockEnrichmentDeferred
        if (mockEnrichmentError) return Promise.resolve({ data: null, error: mockEnrichmentError })
        if (mockEnrichment) return Promise.resolve({ data: mockEnrichment, error: undefined })
        return Promise.resolve({ data: null, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
  }

  function baseDetail() {
    return {
      run_id: 'test-run-id',
      pipeline_id: 'test-pipeline',
      status: 'complete',
      queue_priority: 5,
      total_cost_usd: 1.23,
      token_consumption: null,
      node_token_usage: null,
      trace_id: null,
    }
  }

  async function mountWithDetail(data: Record<string, unknown>) {
    await mockRunDetail(data)
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  function normalizedIOData() {
    return {
      outputs_json: { 'node-a': { result: 'pure agent return', summary: 'return-level summary' } },
      node_telemetry: {
        'node-a': {
          status: 'complete',
          exit_code: 0,
          wall_clock_time_ms: 12345,
          cost_estimate_usd: 0.0123,
          agent_stdout: 'Building widget...\nWidget built.\n',
          agent_stderr: 'Warning: legacy config detected.\n',
          stall_reason: 'waiting on upstream',
          summary: 'telemetry-level summary',
        },
      },
    }
  }

  async function mountWithNormalizedIO() {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: 'complete',
            queue_priority: 5,
            total_cost_usd: 1.23,
            token_consumption: null,
            node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20, total_tokens: 30 } },
            trace_id: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: normalizedIOData(), error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  it('does not render the configuration provenance block when the run output carries the bootstrapper fields', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: baseDetail(), error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: {
              'docs-node': {
                profile_tree_sha: 'a'.repeat(64),
                presence_probe: { status: 'passed', method: 'http', elapsed_seconds: 2.5 },
              },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    // The bootstrapper fields are exposed through the run output JSON/API, not
    // a dedicated Control UI block, so no provenance testid may render.
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance-sha"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-configuration-provenance-probe"]').exists()).toBe(false)
    // The rest of the run detail still renders, and the bootstrapper node output
    // is still read (the final output card is present for it).
    expect(wrapper.find('[data-testid="run-detail-breadcrumb-runs"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-copy-output"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows aggregate cost line when child runs exist', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      child_runs_cost_usd: '0.25',
      aggregate_cost_usd: '1.48',
    })
    const aggregate = wrapper.find('[data-testid="run-detail-aggregate-cost"]')
    expect(aggregate.exists()).toBe(true)
    expect(aggregate.text()).toContain('1.480000')
    expect(aggregate.text()).toContain('0.250000')
    // Count absent → generic wording, no count interpolation.
    expect(aggregate.text()).toContain('Total including child runs:')
    wrapper.unmount()
  })

  it('shows child run count in the aggregate line when available', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      child_runs_cost_usd: '0.25',
      aggregate_cost_usd: '1.48',
      child_runs_count: 3,
    })
    const aggregate = wrapper.find('[data-testid="run-detail-aggregate-cost"]')
    expect(aggregate.exists()).toBe(true)
    expect(aggregate.text()).toContain('Total including 3 child runs:')
    wrapper.unmount()
  })

  it('falls back to generic aggregate wording when the count is zero', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      child_runs_cost_usd: '0.25',
      aggregate_cost_usd: '1.48',
      child_runs_count: 0,
    })
    const aggregate = wrapper.find('[data-testid="run-detail-aggregate-cost"]')
    expect(aggregate.exists()).toBe(true)
    expect(aggregate.text()).toContain('Total including child runs:')
    wrapper.unmount()
  })

  it('shows no aggregate line when there are no child runs', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      child_runs_cost_usd: '0.000000',
      aggregate_cost_usd: '1.230000',
    })
    expect(wrapper.find('[data-testid="run-detail-aggregate-cost"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows no aggregate line when rollup fields are absent', async () => {
    const wrapper = await mountWithDetail(baseDetail())
    expect(wrapper.find('[data-testid="run-detail-aggregate-cost"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['pending', 'running', 'awaiting_human', 'claimed'])('shows the cancel button for %s runs', async (status) => {
    const wrapper = await mountWithDetail({ ...baseDetail(), status })
    expect(wrapper.find('[data-testid="run-detail-cancel"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it.each(['complete', 'failed', 'cancelled', 'check_failed', 'stalled', 'budget_exceeded'])('hides the cancel button for %s runs', async (status) => {
    const wrapper = await mountWithDetail({ ...baseDetail(), status })
    expect(wrapper.find('[data-testid="run-detail-cancel"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('calls the cancel endpoint on click and flips the run to cancelled', async () => {
    const wrapper = await mountWithDetail({ ...baseDetail(), status: 'running' })
    const cancelBtn = wrapper.find('[data-testid="run-detail-cancel"]')
    await cancelBtn.trigger('click')
    await flushPromises()
    await nextTick()
    expect(apiPost).toHaveBeenCalledWith('/api/v1/runs/{run_id}/cancel', {
      params: { path: { run_id: 'test-run-id' } },
    })
    expect(wrapper.find('[data-testid="run-detail-cancel"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('cancelled')
    wrapper.unmount()
  })

  it('shows an inline error when the detail cancel request fails', async () => {
    ;apiPost.mockResolvedValue({ data: null, error: { detail: 'run_already_terminal' } })
    const wrapper = await mountWithDetail({ ...baseDetail(), status: 'running' })
    await wrapper.find('[data-testid="run-detail-cancel"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.text()).toContain('Failed to cancel:')
    expect(wrapper.text()).toContain('run_already_terminal')
    expect(wrapper.find('[data-testid="run-detail-cancel"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders the PURE agent return in the IO output tree with no telemetry keys', async () => {
    const wrapper = await mountWithNormalizedIO()

    const toggleIo = wrapper.find('[data-testid="run-detail-toggle-io"]')
    expect(toggleIo.exists()).toBe(true)
    await toggleIo.trigger('click')
    await nextTick()

    const ioRow = wrapper.find('[data-testid="run-detail-io-row"]')
    expect(ioRow.exists()).toBe(true)
    // The pure return has no explicit `input` key, so the input panel renders
    // as an empty state and only the output panel gets a JsonViewer.
    expect(wrapper.find('[data-testid="run-detail-no-input"]').exists()).toBe(true)
    const viewers = ioRow.findAll('.json-viewer')
    expect(viewers.length).toBe(1)
    const outputPanel = viewers[0]
    expect(outputPanel.text()).toContain('pure agent return')
    expect(outputPanel.text()).toContain('return-level summary')
    expect(outputPanel.text()).not.toContain('agent_stdout')
    expect(outputPanel.text()).not.toContain('agent_stderr')
    expect(outputPanel.text()).not.toContain('exit_code')
    expect(outputPanel.text()).not.toContain('stall_reason')
    expect(outputPanel.text()).not.toContain('wall_clock_time')
    wrapper.unmount()
  })

  it('renders agent telemetry/logs (stdout, stderr, stall_reason) in the Logs section', async () => {
    const wrapper = await mountWithNormalizedIO()

    const toggleLogs = wrapper.find('[data-testid="run-detail-toggle-logs"]')
    expect(toggleLogs.exists()).toBe(true)
    await toggleLogs.trigger('click')
    await nextTick()

    const logRow = wrapper.find('[data-testid="run-detail-log-row"]')
    expect(logRow.exists()).toBe(true)
    const text = logRow.text()
    expect(text).toContain('Agent Telemetry')
    expect(text).toContain('Building widget...')
    expect(text).toContain('Warning: legacy config detected.')
    expect(text).toContain('Agent stalled: waiting on upstream')
    expect(text).toContain('return-level summary')
    // Exit code 0 (success) does not render an "Exit code" chip.
    expect(text).not.toContain('Exit code')
    wrapper.unmount()
  })

  it('renders the exit-code chip when the telemetry exit code is non-zero', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: baseDetail(), error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: null,
            node_telemetry: {
              'node-a': { status: 'failed', exit_code: 2, agent_stderr: 'boom' },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()

    const logRow = wrapper.find('[data-testid="run-detail-log-row"]')
    expect(logRow.text()).toContain('Exit code: 2')
    wrapper.unmount()
  })

  it('shows the telemetry card for nodes that have telemetry but no stdout/stderr logs', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: baseDetail(), error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: { 'gate-a': { result: 'passed' } },
            node_telemetry: {
              'gate-a': {
                status: 'complete',
                exit_code: 0,
                wall_clock_time_ms: 99,
                cost_estimate_usd: 0.0001,
                summary: 'gate ran cleanly',
              },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const toggleLogs = wrapper.find('[data-testid="run-detail-toggle-logs"]')
    expect(toggleLogs.exists()).toBe(true)
    await toggleLogs.trigger('click')
    await nextTick()

    const telemetry = wrapper.find('[data-testid="run-detail-node-telemetry"]')
    expect(telemetry.exists()).toBe(true)
    expect(telemetry.text()).toContain('Agent Telemetry')
    expect(telemetry.text()).toContain('99')
    expect(telemetry.text()).toContain('gate ran cleanly')
    wrapper.unmount()
  })

  it('prefers the pure return summary over telemetry summary for non-failed nodes', async () => {
    const wrapper = await mountWithNormalizedIO()

    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()

    const summary = wrapper.find('[data-testid="run-detail-node-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('return-level summary')
    expect(summary.text()).not.toContain('telemetry-level summary')
    wrapper.unmount()
  })

  it('falls back to the telemetry summary when the node status is failed', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: baseDetail(), error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: { 'node-a': { result: 'partial return', summary: 'return-level summary' } },
            node_telemetry: {
              'node-a': { status: 'failed', exit_code: 1, agent_stderr: 'boom', summary: 'telemetry-level summary' },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()

    const summary = wrapper.find('[data-testid="run-detail-node-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('telemetry-level summary')
    wrapper.unmount()
  })

  it('legacy envelope outputs_json (no node_telemetry) splits input and output across the IO panels', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: baseDetail(), error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: { 'node-a': { input: { q: 'hello' }, output: { result: 'legacy response', agent_stdout: 'legacy stdout' } } },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const toggleIo = wrapper.find('[data-testid="run-detail-toggle-io"]')
    expect(toggleIo.exists()).toBe(true)
    await toggleIo.trigger('click')
    await nextTick()

    const ioRow = wrapper.find('[data-testid="run-detail-io-row"]')
    const viewers = ioRow.findAll('.json-viewer')
    expect(viewers.length).toBe(2)
    const inputPanel = viewers[0]
    expect(inputPanel.text()).toContain('hello')
    const outputPanel = viewers[1]
    expect(outputPanel.text()).toContain('legacy response')
    expect(outputPanel.text()).toContain('legacy stdout')
    expect(outputPanel.text()).toContain('agent_stdout')

    // No node_telemetry -> no Logs toggle, no telemetry card.
    expect(wrapper.find('[data-testid="run-detail-toggle-logs"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-node-telemetry"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders a View trace link when trace_url is present', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      trace_id: 'abc123',
      trace_url: 'https://otel.example.com/jaeger/ui/trace/abc123',
    })
    const link = wrapper.find('[data-testid="run-detail-view-trace"]')
    expect(link.exists()).toBe(true)
    expect(link.attributes('href')).toBe('https://otel.example.com/jaeger/ui/trace/abc123')
    expect(link.attributes('target')).toBe('_blank')
    expect(link.attributes('rel')).toBe('noopener noreferrer')
    expect(link.text()).toContain('View trace')
    wrapper.unmount()
  })

  it.each([
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    ' javascript:alert(1)',
    ' JaVaScRiPt:alert(1)',
  ])('renders an unsafe trace_url as plain text: %s', async (traceUrl) => {
    const wrapper = await mountWithDetail({ ...baseDetail(), trace_id: 'abc123', trace_url: traceUrl })
    expect(wrapper.find('[data-testid="run-detail-view-trace"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('View trace')
    wrapper.unmount()
  })

  it('renders no View trace link when trace_url is absent', async () => {
    const wrapper = await mountWithDetail({ ...baseDetail(), trace_id: 'abc123' })
    expect(wrapper.find('[data-testid="run-detail-view-trace"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows the per-node span id from node telemetry in the trace column', async () => {
    const originalImpl = apiGet.getMockImplementation()
    try {
      ;apiGet.mockImplementation((url: string) => {
        if (url === '/api/v1/runs/{run_id}') {
          return Promise.resolve({
            data: {
              ...baseDetail(),
              node_token_usage: { 'node-a': { input_tokens: 1, output_tokens: 1, total_tokens: 2 } },
            },
            error: undefined,
          })
        }
        if (url === '/api/v1/runs/{run_id}/io') {
          return Promise.resolve({
            data: {
              outputs_json: { 'node-a': { result: 'ok' } },
              node_telemetry: {
                'node-a': { status: 'complete', otel_span_id: '0123456789abcdef', otel_trace_id: 'zz99' },
              },
            },
            error: undefined,
          })
        }
        return Promise.resolve({ data: null, error: undefined })
      })

      router.push('/runs/test-run-id')
      await router.isReady()
      const wrapper = createWrapper()
      await nextTick()
      await flushPromises()
      await nextTick()

      const nodeTrace = wrapper.find('[data-testid="run-detail-node-trace-id"]')
      expect(nodeTrace.exists()).toBe(true)
      expect(nodeTrace.attributes('aria-label')).toBe('Copy node span ID')
      expect(nodeTrace.text()).toContain('#01234567')
      wrapper.unmount()
    } finally {
      if (originalImpl) apiGet.mockImplementation(originalImpl)
    }
  })

  it('shows the input payload for a running run (parameters provided when scheduled)', async () => {
    mockRunStatus = 'running'
    mockInputPayload = { task: 'fix bug', pr_number: 42 }
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            status: mockRunStatus,
            queue_priority: 5,
            total_cost_usd: 1.23,
            token_consumption: null,
            node_token_usage: null,
            trace_id: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: { outputs_json: null, input_payload: mockInputPayload },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    const section = wrapper.find('[data-testid="run-detail-input-payload"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Run Input')
    expect(section.text()).toContain('fix bug')
    wrapper.unmount()
  })

  it('running run shows the live node progress strip with a running chip', async () => {
    mockRunStatus = 'running'
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            status: 'running',
            node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20, total_tokens: 30 } },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: { 'node-a': { output: 'ok' } },
            node_telemetry: { 'node-a': { status: 'complete' } },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ events: [{ seq: 1, event_type: 'node_started', payload: { node_id: 'node-a' } }] }),
    }))

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    // FAR-3134: the ws-token mint fails against this fetch stub, so the stream
    // falls back to the REST events poll; one 3s tick ingests the event.
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    await nextTick()

    const strip = wrapper.find('[data-testid="run-detail-node-progress"]')
    expect(strip.exists()).toBe(true)
    const runningChip = wrapper.find('[data-testid="run-detail-node-progress-node-a"]')
    expect(runningChip.exists()).toBe(true)
    expect(runningChip.attributes('aria-label')).toContain('running')
    expect(runningChip.text()).toContain('running')
    wrapper.unmount()
  })

  it('resets the live-output cursor and refetches when the server reports an expired cursor', async () => {
    mockRunStatus = 'running'
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: { ...baseDetail(), status: 'running' }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    const eventsUrls: string[] = []
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      const target = String(url)
      if (target.includes('/auth/ws-token')) {
        // The ws-token mint fails here, so the stream drives its REST fallback.
        return Promise.resolve({ ok: false, status: 500, statusText: 'Server Error', json: async () => ({}) })
      }
      if (!target.includes('/events')) {
        // A background request unrelated to this scenario.
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) })
      }
      eventsUrls.push(target)
      if (eventsUrls.length === 1) {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({ events: [{ seq: 5, event_type: 'node_started', payload: { node_id: 'node-a' } }] }),
        })
      }
      if (eventsUrls.length === 2) {
        return Promise.resolve({
          ok: false,
          status: 410,
          statusText: 'Gone',
          json: async () => ({
            title: 'Gone',
            status: 410,
            detail: 'Cursor 5 is older than the retained run-event window (oldest retained seq 12). Refetch the run state.',
            code: 'cursor_expired',
          }),
        })
      }
      return Promise.resolve({ ok: true, status: 200, json: async () => ({ events: [] }) })
    })
    vi.stubGlobal('fetch', fetchMock)

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    // Read 1 advances the cursor to 5; read 2 gets a 410; read 3 resumes from
    // the retained window (oldest 12 -> ask 11) rather than repeating the 410.
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()

    expect(eventsUrls.some((u) => u.includes('since_seq=5'))).toBe(true)
    expect(eventsUrls[eventsUrls.length - 1]).toContain('since_seq=11')
    wrapper.unmount()
  })

  it('running run shows the trigger actor in the metadata row', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      trigger_type: 'manual',
      trigger_actor: 'Duncan (GitHub)',
    })

    const actor = wrapper.find('[data-testid="run-detail-trigger-actor"]')
    expect(actor.exists()).toBe(true)
    expect(actor.text()).toContain('Triggered by')
    expect(actor.text()).toContain('Duncan (GitHub)')
    wrapper.unmount()
  })

  it('shows a human-readable trigger type label when no actor is resolved', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      trigger_type: 'agent_signal',
      trigger_actor: null,
    })
    const row = wrapper.find('[data-testid="run-detail-trigger-actor"]')
    expect(row.text()).toContain('Agent Signal')
    expect(row.text()).not.toContain('agent_signal')
    wrapper.unmount()
  })

  it('running run shows live cost and token totals so far', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20, total_tokens: 30 } },
    })

    const line = wrapper.find('[data-testid="run-detail-live-cost"]')
    expect(line.exists()).toBe(true)
    expect(line.text()).toContain('Cost so far')
    expect(line.text()).toContain('30')
    expect(line.text()).toContain('tokens')
    wrapper.unmount()
  })

  it('pending run with capacity.waiting shows the queue banner', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'pending',
      capacity: { active_runs: 3, concurrency_limit: 5, waiting: true },
    })

    const banner = wrapper.find('[data-testid="run-detail-queue-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Queued')
    expect(banner.text()).toContain('3 active')
    expect(banner.text()).toContain('5 limit')
    wrapper.unmount()
  })

  it('pending run without capacity shows the starting-soon banner', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'pending',
    })

    const banner = wrapper.find('[data-testid="run-detail-queued-starting"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('Queued')
    expect(banner.text()).toContain('starting soon')
    wrapper.unmount()
  })

  it('run with work_item_refs shows the work items section', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      work_item_refs: [
        { kind: 'github_pr', ref: 'acme/repo#42', source: 'derived', status: 'open' },
        { kind: 'linear', ref: 'FAR-123', source: 'derived' },
      ],
    })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Work items')

    const prLink = section.find('[data-testid="run-detail-pr-link-0"]')
    expect(prLink.exists()).toBe(true)
    expect(prLink.attributes('href')).toBe('https://github.com/acme/repo/pull/42')
    expect(prLink.text()).toContain('PR')
    expect(prLink.text()).toContain('#42')
    expect(section.text()).toContain('derived')
    expect(section.text()).toContain('open')

    expect(section.text()).toContain('linear')
    expect(section.text()).toContain('FAR-123')
    wrapper.unmount()
  })

  it('renders a github_pr item without a link when the ref is not URL-derivable', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      work_item_refs: [
        { kind: 'github_pr', ref: '42', source: 'derived' },
      ],
    })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
    expect(section.text()).toContain('PR')
    expect(section.text()).toContain('#42')
    expect(section.findAll('.badge').length).toBe(1)
    wrapper.unmount()
  })

  it('renders a single PR badge linked via the run input payload repository context (FAR-726)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            work_item_refs: [{ kind: 'github_pr', ref: '206', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: null,
            input_payload: {
              repository: { full_name: 'acme/widgets' },
              pull_request: { number: 206, title: 'Fix widget flicker' },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    const prLink = section.find('[data-testid="run-detail-pr-link-0"]')
    expect(prLink.exists()).toBe(true)
    expect(prLink.attributes('href')).toBe('https://github.com/acme/widgets/pull/206')
    expect(prLink.findAll('.badge').length).toBe(1)
    expect(prLink.text()).toBe('PR #206')
    expect(section.text()).toContain('Fix widget flicker')
    expect(section.text()).toContain('derived')
    wrapper.unmount()
  })

  it('does not fabricate a PR link when the ref number conflicts with the payload PR number (FAR-726)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            work_item_refs: [{ kind: 'github_pr', ref: '999', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: null,
            input_payload: {
              repository: { full_name: 'acme/widgets' },
              pull_request: { number: 206, title: 'Fix widget flicker' },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
    expect(section.text()).not.toContain('Fix widget flicker')
    expect(section.text()).toContain('PR #999')
    wrapper.unmount()
  })

  it('renders the linked PR badge for a derived bare "pr" work item kind (FAR-726)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            work_item_refs: [{ kind: 'pr', ref: '206', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: null,
            input_payload: {
              repository: { full_name: 'acme/widget' },
              pull_request: { number: 206 },
            },
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    const prLinks = section.findAll('[data-testid^="run-detail-pr-link-"]')
    expect(prLinks.length).toBe(1)
    expect(prLinks[0].attributes('data-testid')).toBe('run-detail-pr-link-0')
    expect(prLinks[0].attributes('href')).toBe('https://github.com/acme/widget/pull/206')
    expect(prLinks[0].text()).toBe('PR #206')
    expect(section.find('code').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders a single unlinked badge for a bare "pr" kind without payload context (FAR-726)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      work_item_refs: [{ kind: 'pr', ref: '206', source: 'derived' }],
    })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.exists()).toBe(true)
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
    expect(section.findAll('.badge').length).toBe(1)
    expect(section.find('.badge').text()).toBe('PR #206')
    expect(section.find('code').exists()).toBe(false)
    wrapper.unmount()
  })

  // ── FAR-737: live GitHub enrichment for the PR work-item badge ────────────

  const livePrItem = {
    ref: 'acme/repo#42',
    repo: 'acme/repo',
    number: 42,
    title: 'Live PR title',
    state: 'open',
    merged: false,
    html_url: 'https://github.com/acme/repo/pull/42',
  }

  function prRefs() {
    return [{ kind: 'github_pr', ref: 'acme/repo#42', source: 'derived' }]
  }

  it('shows the live state chip and title when enrichment succeeds (FAR-737)', async () => {
    mockEnrichment = { items: [livePrItem] }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('enriched')
    const chip = section.find('[data-testid="run-detail-pr-state-0"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toBe('Open')
    expect(chip.attributes('data-state')).toBe('open')
    // Payload has no PR title — the live title fills the title slot.
    expect(section.text()).toContain('Live PR title')
    wrapper.unmount()
  })

  it('renders the Merged state for a merged PR (FAR-737)', async () => {
    mockEnrichment = {
      items: [{ ...livePrItem, title: 'Shipped', state: 'closed', merged: true }],
    }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const chip = wrapper.find('[data-testid="run-detail-pr-state-0"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toBe('Merged')
    expect(chip.attributes('data-state')).toBe('merged')
    wrapper.unmount()
  })

  it('keeps the plain linked badge when the enrichment request fails (FAR-737)', async () => {
    mockEnrichmentError = { detail: 'connector unconfigured' }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('absent')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').exists()).toBe(false)
    const prLink = section.find('[data-testid="run-detail-pr-link-0"]')
    expect(prLink.exists()).toBe(true)
    expect(prLink.attributes('href')).toBe('https://github.com/acme/repo/pull/42')
    expect(prLink.text()).toBe('PR #42')
    wrapper.unmount()
  })

  it('keeps the plain linked badge when enrichment returns no items (FAR-737)', async () => {
    mockEnrichment = { items: [] }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('absent')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').exists()).toBe(false)
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders the badge immediately and flips to enriched when the lookup lands (FAR-737)', async () => {
    mockWorkItemRefs = prRefs()
    let resolveEnrichment!: (value: { data: unknown; error: unknown }) => void
    mockEnrichmentDeferred = new Promise((resolve) => {
      resolveEnrichment = resolve
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('loading')
    // The plain badge is already rendered while enrichment is in flight —
    // the run view never blocks on the lookup.
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(true)
    expect(section.find('[data-testid="run-detail-pr-state-0"]').exists()).toBe(false)

    resolveEnrichment({ data: { items: [livePrItem] }, error: undefined })
    await flushPromises()
    await nextTick()

    expect(section.attributes('data-enrichment')).toBe('enriched')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').text()).toBe('Open')
    wrapper.unmount()
  })

  it('does not call the enrichment endpoint without a GitHub PR work item (FAR-737)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      work_item_refs: [{ kind: 'linear', ref: 'FAR-1', source: 'derived' }],
    })

    const called = apiGet.mock.calls.some(
      (c: unknown[]) => c[0] === '/api/v1/runs/{run_id}/work-items/enrichment',
    )
    expect(called).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-work-items"]').attributes('data-enrichment')).toBe('idle')
    wrapper.unmount()
  })

  it('enriches a non-numeric PR ref through the payload repo (FAR-737)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            work_item_refs: [{ kind: 'github_pr', ref: 'no-number-here', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: {
            outputs_json: null,
            input_payload: { repository: { full_name: 'acme/widgets' }, pull_request: { number: 206 } },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/work-items/enrichment') {
        return Promise.resolve({
          data: {
            items: [
              {
                ref: 'acme/widgets#206',
                repo: 'acme/widgets',
                number: 206,
                title: 'Live bare-number title',
                state: 'open',
                merged: false,
                html_url: 'https://github.com/acme/widgets/pull/206',
              },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('enriched')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').attributes('data-state')).toBe('open')
    expect(section.text()).toContain('Live bare-number title')
    wrapper.unmount()
  })

  it('leaves a non-numeric PR ref unenriched when the payload has no PR number (FAR-737)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            work_item_refs: [{ kind: 'github_pr', ref: 'no-number-here', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: { outputs_json: null, input_payload: { repository: { full_name: 'acme/widgets' } } },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').exists()).toBe(false)
    expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders the Closed state chip for a closed, unmerged PR (FAR-737)', async () => {
    mockEnrichment = { items: [{ ...livePrItem, title: null, state: 'closed', merged: false }] }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const chip = wrapper.find('[data-testid="run-detail-pr-state-0"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toBe('Closed')
    expect(chip.attributes('data-state')).toBe('closed')
    wrapper.unmount()
  })

  it('renders no state chip when enrichment carries no resolvable state (FAR-737)', async () => {
    mockEnrichment = { items: [{ ...livePrItem, title: null, state: null, merged: false }] }
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    const section = wrapper.find('[data-testid="run-detail-work-items"]')
    expect(section.attributes('data-enrichment')).toBe('enriched')
    expect(section.find('[data-testid="run-detail-pr-state-0"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps the plain linked badge when the enrichment request throws (FAR-737)', async () => {
    mockEnrichmentThrow = true
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    try {
      const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

      const section = wrapper.find('[data-testid="run-detail-work-items"]')
      expect(section.attributes('data-enrichment')).toBe('absent')
      expect(section.find('[data-testid="run-detail-pr-link-0"]').exists()).toBe(true)
      expect(warn).toHaveBeenCalledWith('Failed to load PR work-item enrichment', expect.any(Error))
      wrapper.unmount()
    } finally {
      warn.mockRestore()
    }
  })

  it('handles an enrichment payload with no items field (FAR-737)', async () => {
    mockEnrichment = {}
    const wrapper = await mountWithDetail({ ...baseDetail(), work_item_refs: prRefs() })

    expect(wrapper.find('[data-testid="run-detail-work-items"]').attributes('data-enrichment')).toBe('absent')
    wrapper.unmount()
  })

  it('does not re-request enrichment on run polling (FAR-737)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            status: 'running',
            work_item_refs: [{ kind: 'github_pr', ref: 'acme/repo#42', source: 'derived' }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/work-items/enrichment') {
        return Promise.resolve({ data: { items: [livePrItem] }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({ events: [] }) }),
    )

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const enrichmentCalls = () =>
      apiGet.mock.calls.filter(
        (c: unknown[]) => c[0] === '/api/v1/runs/{run_id}/work-items/enrichment',
      ).length
    expect(enrichmentCalls()).toBe(1)

    // A polling refetch replaces run.value (new work_item_refs reference),
    // re-firing the watcher — the request guard must prevent a second lookup.
    await vi.advanceTimersByTimeAsync(3000)
    await flushPromises()
    await nextTick()

    expect(enrichmentCalls()).toBe(1)
    wrapper.unmount()
  })

  it('copies the run input payload with the copy button', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    mockInputPayload = { task: 'fix bug', pr_number: 42 }
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: { ...baseDetail() }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: { outputs_json: null, input_payload: mockInputPayload },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    const copyBtn = wrapper.find('[data-testid="run-detail-copy-input"]')
    expect(copyBtn.exists()).toBe(true)
    expect(copyBtn.attributes('type')).toBe('button')
    await copyBtn.trigger('click')
    await flushPromises()

    expect(writeText).toHaveBeenCalled()
    expect(writeText.mock.calls[0][0]).toContain('"pr_number": 42')
    expect(wrapper.find('[data-testid="run-detail-copy-input"]').text()).toContain('Copied!')
    wrapper.unmount()
  })

  it('run with child_runs shows the child runs section with links', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      child_runs: [
        { run_id: 'child-run-1', run_number: 7, status: 'complete', pipeline_name: 'Child Pipeline' },
      ],
    })

    const section = wrapper.find('[data-testid="run-detail-child-runs"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Child runs')
    expect(section.text()).toContain('#7')
    expect(section.text()).toContain('complete')
    expect(section.text()).toContain('Child Pipeline')
    const link = wrapper.find('[data-testid="run-detail-child-link-child-run-1"]')
    expect(link.exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders a dash (never a phantom $0.000000) for a missing self-report entry', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          formula_applied: 'reported',
          rate_usd: null,
          basis: 'reported by agent',
          missing_self_report: true,
          missing_self_report_reason: 'agent_not_reported',
        },
      ],
    })

    // The not-reported chip must be present.
    const chip = wrapper.find('[data-testid="run-detail-not-reported"]')
    expect(chip.exists()).toBe(true)

    // The amount cell for the missing-self-report row must render a dash, NEVER
    // a phantom $0.000000 money value. (The string "$0.000000" legitimately
    // appears elsewhere as a static note / sum-of-components, so scope to the row.)
    const rows = wrapper.findAll('tbody tr')
    const targetRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(targetRow.exists()).toBe(true)
    const amountCell = targetRow.findAll('td')[1]
    expect(amountCell.text()).toBe('—')
    wrapper.unmount()
  })

  it('renders distinct text for a REJECTED explicit zero (zero_report_unproven), not "not reported"', async () => {
    // FAR-1305: the agent DID report $0.00 — the trust boundary refused it as
    // unproven. Claiming "not reported" would be a false statement.
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          formula_applied: 'reported',
          rate_usd: null,
          basis: { reported: 0, node_count: 0 },
          missing_self_report: true,
          missing_self_report_reason: 'zero_report_unproven',
        },
      ],
    })

    // Distinct badge — the muted "not reported" chip must NOT appear.
    const zeroRejected = wrapper.find('[data-testid="run-detail-zero-rejected"]')
    expect(zeroRejected.exists()).toBe(true)
    expect(zeroRejected.text()).toBe('$0 rejected')
    expect(wrapper.find('[data-testid="run-detail-not-reported"]').exists()).toBe(false)

    // Distinct basis line — must not repeat the "no cost reported" claim.
    const rows = wrapper.findAll('tbody tr')
    const targetRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(targetRow.exists()).toBe(true)
    const basisCell = targetRow.findAll('td')[3]
    expect(basisCell.text()).toContain('Agent reported $0.00')
    expect(basisCell.text()).not.toContain('No model cost reported by the agent')

    // Still a CLEAR non-billing state: dash, never a phantom $0.000000.
    expect(targetRow.findAll('td')[1].text()).toBe('—')
    wrapper.unmount()
  })

  it('renders distinct text for a SUB-FLOOR rejected report (sub_floor_rejected), not "not reported"', async () => {
    // FAR-1308: the agent DID report a positive model cost below the countable
    // floor — the trust boundary refused it as implausibly small. Claiming
    // "not reported" would be a false statement, exactly as for $0.00.
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          formula_applied: 'reported',
          rate_usd: null,
          basis: { reported: 0, node_count: 0 },
          missing_self_report: true,
          missing_self_report_reason: 'sub_floor_rejected',
        },
      ],
    })

    // Distinct badge — neither the muted "not reported" chip nor the $0 chip.
    const subFloor = wrapper.find('[data-testid="run-detail-sub-floor-rejected"]')
    expect(subFloor.exists()).toBe(true)
    expect(subFloor.text()).toBe('below minimum')
    expect(wrapper.find('[data-testid="run-detail-not-reported"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-zero-rejected"]').exists()).toBe(false)

    // Distinct basis line — must not repeat the "no cost reported" claim.
    const rows = wrapper.findAll('tbody tr')
    const targetRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(targetRow.exists()).toBe(true)
    const basisCell = targetRow.findAll('td')[3]
    expect(basisCell.text()).toContain('below the minimum')
    expect(basisCell.text()).not.toContain('No model cost reported by the agent')
    expect(basisCell.text()).not.toContain('Agent reported $0.00')

    // Still a CLEAR non-billing state: dash, never a phantom $0.000000.
    expect(targetRow.findAll('td')[1].text()).toBe('—')
    wrapper.unmount()
  })

  it('keeps the plain "not reported" text when the reason is agent_not_reported', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'agent_not_reported',
        },
      ],
    })

    const chip = wrapper.find('[data-testid="run-detail-not-reported"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toBe('not reported')
    expect(wrapper.find('[data-testid="run-detail-zero-rejected"]').exists()).toBe(false)

    const targetRow = wrapper.findAll('tbody tr').find((r) => r.text().includes('Model cost'))!
    expect(targetRow.findAll('td')[3].text()).toContain('No model cost reported by the agent')
    wrapper.unmount()
  })

  it('does not render the duplicate bottom #warnings section when the run carries warnings', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      warnings: [
        { code: 'missing_self_report', severity: 'warning', message: 'No model cost was reported by the agent for this run.' },
      ],
    })

    // The bottom warnings section was removed (FAR-682): the top strip is the
    // single warnings surface, so a run with backend warnings must not render
    // the old section or its per-warning items anywhere.
    expect(wrapper.find('[data-testid="run-detail-warnings"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-warning-missing_self_report-0"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('No model cost was reported by the agent for this run.')
    wrapper.unmount()
  })

  it('auto-scrolls to the #warnings strip when arriving with ?warn=1', async () => {
    const originalScroll = Element.prototype.scrollIntoView
    const scrollSpy = vi.fn()
    Element.prototype.scrollIntoView = scrollSpy
    let wrapper: Awaited<ReturnType<typeof mountWithDetail>> | null = null

    Object.assign(testRoute, { query: { warn: '1' } })
    try {
      // The payload still carries the backend warnings array to prove it does
      // not duplicate into a second surface — only the strip (driven by the
      // breakdown's missing_self_report) renders.
      wrapper = await mountWithDetail({
        ...baseDetail(),
        warnings: [
          { code: 'missing_self_report', severity: 'warning', message: 'No model cost was reported by the agent for this run.' },
        ],
        cost_breakdown: [
          {
            component: 'model_cost',
            display_name: 'Model cost',
            source: 'self_reported',
            amount_usd: '0.000000',
            missing_self_report: true,
          },
        ],
      })
      // Let the run load, the warnings strip render, and the async scroll
      // watcher (which awaits its own nextTick) fire.
      await flushPromises()
      await nextTick()
      await flushPromises()
      await nextTick()

      // The strip is the deep-link target and the single warnings surface.
      expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="run-detail-warnings"]').exists()).toBe(false)
      expect(scrollSpy).toHaveBeenCalled()
    } finally {
      wrapper?.unmount()
      Object.assign(testRoute, { query: {} })
      Element.prototype.scrollIntoView = originalScroll
    }
  })

  it('renders no run-level warnings strip when no warning condition exists', async () => {
    const wrapper = await mountWithDetail(baseDetail())

    expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('anchors the per-node execution trace and scrolls to it on the logs deep link', async () => {
    const originalScroll = Element.prototype.scrollIntoView
    const scrollSpy = vi.fn()
    Element.prototype.scrollIntoView = scrollSpy
    let wrapper: Awaited<ReturnType<typeof mountWithDetail>> | null = null
    Object.assign(testRoute, { hash: '#run-detail-logs' })
    try {
      wrapper = await mountWithDetail(baseDetail())
      await flushPromises()
      await nextTick()
      await flushPromises()
      await nextTick()

      expect(wrapper.find('#run-detail-logs').exists()).toBe(true)
      expect(scrollSpy).toHaveBeenCalled()
    } finally {
      wrapper?.unmount()
      Object.assign(testRoute, { hash: '' })
      Element.prototype.scrollIntoView = originalScroll
    }
  })

  it('shows a warnings strip entry for unreported cost components and scrolls to the cost section on click', async () => {
    const originalScroll = Element.prototype.scrollIntoView
    const scrollSpy = vi.fn()
    Element.prototype.scrollIntoView = scrollSpy
    let wrapper: Awaited<ReturnType<typeof mountWithDetail>> | null = null
    try {
      wrapper = await mountWithDetail({
        ...baseDetail(),
        cost_breakdown: [
          {
            component: 'model_cost',
            display_name: 'Model cost',
            source: 'self_reported',
            amount_usd: '0.000000',
            missing_self_report: true,
          },
        ],
      })

      const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
      expect(strip.exists()).toBe(true)
      expect(strip.attributes('aria-live')).toBe('polite')

      const entry = wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]')
      expect(entry.exists()).toBe(true)
      expect(entry.attributes('aria-label')).toBeTruthy()
      // The scroll target must exist in the DOM for the click to anchor.
      expect(document.getElementById('run-detail-cost-section')).not.toBeNull()
      await entry.trigger('click')
      expect(scrollSpy).toHaveBeenCalled()
    } finally {
      wrapper?.unmount()
      Element.prototype.scrollIntoView = originalScroll
    }
  })

  it('shows a distinct warnings strip entry for a rejected explicit zero (zero_report_unproven)', async () => {
    // FAR-1305: the strip is driven by the missing_self_report BOOLEAN, so a
    // rejected explicit $0.00 was still reported as "not reported by the
    // agent". The strip must not repeat that falsehood - it gets its own
    // message, and the "not reported" entry must not appear.
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'zero_report_unproven',
        },
      ],
    })

    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.exists()).toBe(true)

    const rejected = wrapper.find('[data-testid="run-detail-warnings-strip-rejected-zero-cost"]')
    expect(rejected.exists()).toBe(true)
    expect(rejected.text()).toContain('rejected')
    expect(rejected.text()).toContain('$0.00')

    // The false claim must not appear anywhere in the strip.
    expect(strip.text()).not.toContain('were not reported by the agent')
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('still shows the plain "not reported" strip entry when the reason is agent_not_reported', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'agent_not_reported',
        },
      ],
    })

    const entry = wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]')
    expect(entry.exists()).toBe(true)
    expect(entry.text()).toContain('were not reported by the agent')
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-rejected-zero-cost"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows a distinct warnings strip entry for a sub-floor rejected report (sub_floor_rejected)', async () => {
    // FAR-1308: the strip is driven by the missing_self_report BOOLEAN, so a
    // refused sub-floor report was lumped in with "not reported by the agent".
    // It gets its own message and neither of the other two entries appears.
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'sub_floor_rejected',
        },
      ],
    })

    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.exists()).toBe(true)

    const subFloor = wrapper.find('[data-testid="run-detail-warnings-strip-sub-floor-cost"]')
    expect(subFloor.exists()).toBe(true)
    expect(subFloor.text()).toContain('below the minimum')

    // The false claim must not appear anywhere in the strip.
    expect(strip.text()).not.toContain('were not reported by the agent')
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-rejected-zero-cost"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows both strip cost entries when a breakdown carries both missing states', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'zero_report_unproven',
        },
        {
          component: 'other_cost',
          display_name: 'Other cost',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
          missing_self_report_reason: 'agent_not_reported',
        },
      ],
    })

    expect(wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-rejected-zero-cost"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a warnings strip entry for a clamped breakdown total', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        { component: 'model_cost', display_name: 'Model cost', source: 'self_reported', amount_usd: '1.230000' },
        { component: '__total__', total_clamped: true },
      ],
    })

    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-clamped-total"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('hides cost-derived strip entries when the cost section itself does not render (total_cost_usd null)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      total_cost_usd: null,
      cost_breakdown: [
        { component: 'model_cost', display_name: 'Model cost', source: 'self_reported', amount_usd: '0.000000', missing_self_report: true },
      ],
    })

    // No scroll target without the cost section — no dead entries in the strip.
    expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows a warnings strip entry for a guardrail-blocked run', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'check_failed',
      error_code: 'check.blocked',
    })

    expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-guardrail-override"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a warnings strip entry for a stale heartbeat', async () => {
    const staleHeartbeatAt = new Date(Date.now() - 120_000).toISOString() // nosemgrep: new-date-without-guard
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      heartbeat_at: staleHeartbeatAt,
    })

    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-stale-heartbeat"]').exists()).toBe(true)
    // The stale heartbeat must appear in the strip even though it has no
    // dedicated banner of its own.
    expect(strip.text()).toContain('Heartbeat is stale')
    wrapper.unmount()
  })

  it('renders a fresh heartbeat with no strip when the only signal is absent', async () => {
    const freshHeartbeatAt = new Date(Date.now() - 5_000).toISOString() // nosemgrep: new-date-without-guard
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      heartbeat_at: freshHeartbeatAt,
    })

    expect(wrapper.find('[data-testid="run-detail-warnings-strip"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders "Last heartbeat" with a visible label gap and humanized stale age', async () => {
    const staleHeartbeatAt = new Date(Date.now() - 7800_000).toISOString() // nosemgrep: new-date-without-guard
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      heartbeat_at: staleHeartbeatAt,
    })

    const el = wrapper.find('[data-testid="run-detail-heartbeat"]')
    // The label/value whitespace must be an explicit, same-line space: newline
    // separation is stripped by Vue's whitespace condensing (FAR-624). The
    // regex form fails on the glue regression ("Last heartbeat2h 10m ago").
    expect(el.text()).toMatch(/Last heartbeat\s/)
    expect(el.text()).toContain('Last heartbeat')
    expect(el.text()).toContain('Last heartbeat 2h 10m ago')
    expect(el.text()).toContain('(stale)')
    wrapper.unmount()
  })

  it('renders the kept absolute last-heartbeat on a terminal run instead of a dash (FAR-1839)', async () => {
    const heartbeatAt = new Date(Date.now() - 5 * 60_000).toISOString() // nosemgrep: new-date-without-guard
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'complete',
      heartbeat_at: heartbeatAt,
    })

    const el = wrapper.find('[data-testid="run-detail-heartbeat"]')
    // Label gap (FAR-624) preserved, and the value is the heartbeat's own
    // local time — the backend keeps heartbeat_at on a terminal run, so "—"
    // would discard a value the server still holds.
    expect(el.text()).toMatch(/Last heartbeat\s/)
    const absoluteLocalTime = new Date(heartbeatAt).toLocaleString('en-US', { // nosemgrep: new-date-without-guard
      month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    })
    expect(el.text()).toContain(absoluteLocalTime)
    expect(el.text()).not.toContain('—')
    // Staleness is a LIVE-run signal only: a finished run never wears the
    // "(stale)" marker, however old its last heartbeat is...
    expect(el.text()).not.toContain('(stale)')
    // ...and never raises the warnings-strip entry either.
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-stale-heartbeat"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps the label gap and the dash when a terminal run has no heartbeat at all (FAR-726)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'complete',
      heartbeat_at: null,
    })

    const el = wrapper.find('[data-testid="run-detail-heartbeat"]')
    expect(el.text()).toMatch(/Last heartbeat\s+—/)
    wrapper.unmount()
  })

  it('renders the metadata as an aligned definition list with one label column (FAR-1839)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      created_at: '2026-08-01T10:00:00Z',
      started_at: '2026-08-01T10:00:05Z',
      completed_at: '2026-08-01T10:05:00Z',
      trigger_type: 'manual',
      trigger_actor: 'Duncan (GitHub)',
      heartbeat_at: null,
    })

    // Locate OUR list (other components on the page may render their own dl).
    const dl = wrapper
      .findAll('dl')
      .find((candidate) => candidate.find('[data-testid="run-detail-heartbeat"]').exists())
    expect(dl).toBeTruthy()
    const list = dl!
    expect(list.findAll('dt').length).toBe(6)
    expect(list.findAll('dd').length).toBe(6)
    // The two contract testids stay on their label+value row, inside the list.
    expect(list.find('[data-testid="run-detail-trigger-actor"]').text()).toContain('Triggered by')
    expect(list.find('[data-testid="run-detail-trigger-actor"]').text()).toContain('Duncan (GitHub)')
    expect(list.find('[data-testid="run-detail-heartbeat"]').text()).toContain('Last heartbeat')
    expect(list.find('[data-testid="run-detail-queue-priority"]').text()).toContain('Normal')
    // Every label shares ONE column definition — that shared width is what
    // makes "Started" and "Triggered by" line up; the pre-FAR-1839 inline
    // wrapping list had no label column at all.
    const labelClasses = list.findAll('dt').map((dt) => dt.classes().join(' '))
    expect(new Set(labelClasses).size).toBe(1)
    expect(labelClasses[0]).toContain('w-28')
    // Each label/value pair sits in its own row (labels never flow inline).
    expect(list.findAll('div').length).toBe(6)
    expect(list.findAll('div').every((row) => row.classes().includes('flex'))).toBe(true)
    wrapper.unmount()
  })

  it('shows multiple strip entries together when several warning conditions exist', async () => {
    const staleHeartbeatAt = new Date(Date.now() - 120_000).toISOString() // nosemgrep: new-date-without-guard
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      status: 'running',
      heartbeat_at: staleHeartbeatAt,
      cost_breakdown: [
        { component: 'model_cost', display_name: 'Model cost', source: 'self_reported', amount_usd: '0.000000', missing_self_report: true },
        { component: '__total__', total_clamped: true },
      ],
    })

    expect(wrapper.find('[data-testid="run-detail-warnings-strip-unreported-cost"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-clamped-total"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-warnings-strip-stale-heartbeat"]').exists()).toBe(true)
    // The strip renders exactly the warning conditions present — no invented
    // entries (queue/capacity banners are never duplicated into it).
    const strip = wrapper.find('[data-testid="run-detail-warnings-strip"]')
    expect(strip.findAll('button').length).toBe(3)
    wrapper.unmount()
  })

  // ── FAR-849: badge logic prove-the-fix ────────────────────────────────
  it('does NOT show a "reported" source badge when missing_self_report is true (contradictory badges)', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost (self-reported)',
          source: 'self_reported',
          amount_usd: '0.000000',
          missing_self_report: true,
        },
      ],
    })

    // The "not reported" badge must be in the source column.
    const notReportedBadge = wrapper.find('[data-testid="run-detail-not-reported"]')
    expect(notReportedBadge.exists()).toBe(true)
    expect(notReportedBadge.text()).toContain('not reported')

    // The "reported" source badge (bg-primary/10) must NOT appear in this row.
    const rows = wrapper.findAll('tbody tr')
    const targetRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(targetRow.exists()).toBe(true)
    // Should NOT have the primary "reported" badge (only the muted "not reported")
    const reportedBadge = targetRow.find('.bg-primary\\/10')
    expect(reportedBadge.exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows "reported" source badge when missing_self_report is false and source is self_reported', async () => {
    const wrapper = await mountWithDetail({
      ...baseDetail(),
      cost_breakdown: [
        {
          component: 'model_cost',
          display_name: 'Model cost',
          source: 'self_reported',
          amount_usd: '0.500000',
          missing_self_report: false,
          basis: { tokens_total_reported: 1000 },
        },
      ],
    })

    const rows = wrapper.findAll('tbody tr')
    const targetRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(targetRow.exists()).toBe(true)
    // Should have the primary "reported" badge
    const reportedBadge = targetRow.find('.bg-primary\\/10')
    expect(reportedBadge.exists()).toBe(true)
    // Should NOT contain the "not reported" badge
    const notReportedBadge = wrapper.find('[data-testid="run-detail-not-reported"]')
    expect(notReportedBadge.exists()).toBe(false)
    wrapper.unmount()
  })
})

// Module-level helpers for the appended describe blocks below (the original
// describe block declares its own local copies of the same names).
  function baseDetail() {
    return {
      run_id: 'test-run-id',
      pipeline_id: 'test-pipeline',
      status: 'complete',
      queue_priority: 5,
      total_cost_usd: 1.23,
      token_consumption: null,
      node_token_usage: null,
      trace_id: null,
    }
  }

  function createWrapper(...extraPlugins: Plugin[]) {
  const div = document.createElement('div')
  div.id = 'root'
  document.body.appendChild(div)
  // See the first createWrapper: the Analyze action reads plan/assistant
  // stores, so every mount gets a Pinia unless the caller supplies one.
  const stores: Plugin[] = extraPlugins.length ? extraPlugins : [createPinia()]
  return mount(RunDetailView, {
    global: { plugins: [router, ...stores], stubs: { RouterLink: routerLinkStub } },
    attachTo: div
  })
}

// Reset the appended describes' shared mock state before every test in the
// file (the original describe keeps its own equivalent beforeEach).
beforeEach(() => {
  stubRunStreamFetch()
  mockPendingGates = []
  mockWorkspaceLease = null
  mockNodeLabels = null
  mockClaimResult = null
  mockClaimError = undefined
  mockApproveResult = null
  mockApproveError = undefined
  mockApproveDeferred = false
  mockApproveDeferredResolve = null
  mockRejectResult = null
  mockRejectError = undefined
})

describe('RunDetailView HITL gates', () => {
  function gate(overrides: Record<string, unknown> = {}) {
    return {
      review_id: 'gate-1',
      run_id: 'test-run-id',
      label: 'Review the deploy plan',
      claimed_by: null,
      ...overrides,
    }
  }

  async function mountAwaiting(status = 'awaiting_human') {
    resetHitlReviewState()
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({ data: { ...baseDetail(), status }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/hitl/pending') {
        return Promise.resolve({ data: { reviews: mockPendingGates }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    // Re-arm the HITL POST branches: earlier tests in the file replace the
    // apiPost implementation wholesale (e.g. the cancel-error test), which
    // would otherwise leak into these claim/approve/reject flows.
    ;apiPost.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/claim') {
        if (mockClaimError) return Promise.resolve({ data: null, error: mockClaimError })
        return Promise.resolve({ data: mockClaimResult, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/approve') {
        if (mockApproveDeferred) {
          return new Promise<ApiMockResult>((resolve) => {
            mockApproveDeferredResolve = resolve
          })
        }
        if (mockApproveError) return Promise.resolve({ data: null, error: mockApproveError })
        return Promise.resolve({ data: mockApproveResult, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/hitl/{review_id}/reject') {
        if (mockRejectError) return Promise.resolve({ data: null, error: mockRejectError })
        return Promise.resolve({ data: mockRejectResult, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  it('renders the HITL gate section with the gate label and claim button', async () => {
    mockPendingGates = [gate()]
    const wrapper = await mountAwaiting()
    expect(wrapper.text()).toContain('HITL Gate')
    expect(wrapper.text()).toContain('Review the deploy plan')
    const claimBtn = wrapper.find('[data-testid="hitl-gate-claim"]')
    expect(claimBtn.exists()).toBe(true)
    expect(claimBtn.text()).toContain('Claim Gate')
    wrapper.unmount()
  })

  it('claims a gate and reveals the approve/reject actions with notes', async () => {
    mockPendingGates = [gate()]
    mockClaimResult = { claim_token: 'ct-123' }
    const wrapper = await mountAwaiting()

    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    const post = apiPost.mock.calls.find((c: unknown[]) => c[0] === '/api/v1/runs/{run_id}/hitl/{review_id}/claim')
    expect(post).toBeTruthy()
    expect(post?.[1]).toEqual({
      params: { path: { run_id: 'test-run-id', review_id: 'gate-1' } },
      body: { expiry_minutes: 15 },
    })

    expect(wrapper.find('[data-testid="hitl-gate-approve"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="hitl-gate-reject"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="hitl-gate-notes"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a claim failure message', async () => {
    mockPendingGates = [gate()]
    mockClaimError = { detail: 'gate_already_claimed' }
    const wrapper = await mountAwaiting()

    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Claim failed:')
    expect(wrapper.text()).toContain('gate_already_claimed')
    // still claimable
    expect(wrapper.find('[data-testid="hitl-gate-claim"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows the re-claim recovery path when another reviewer holds the gate', async () => {
    mockPendingGates = [gate({ claimed_by: 'ops@team' })]
    const wrapper = await mountAwaiting()
    expect(wrapper.text()).toContain('ops@team')
    // No token in this browser session: no fresh claim, only the re-claim
    // recovery path (same-account re-claim succeeds server-side; a 409 means
    // the gate is held elsewhere).
    expect(wrapper.find('[data-testid="hitl-gate-claim"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="hitl-gate-reclaim"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('approves the gate and resumes the run', async () => {
    mockPendingGates = [gate()]
    mockClaimResult = { claim_token: 'ct-123' }
    const wrapper = await mountAwaiting()
    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="hitl-gate-notes"]').setValue('looks good')
    await wrapper.find('[data-testid="hitl-gate-approve"]').trigger('click')
    await flushPromises()
    await nextTick()

    const post = apiPost.mock.calls.find((c: unknown[]) => c[0] === '/api/v1/runs/{run_id}/hitl/{review_id}/approve')
    expect(post?.[1]).toEqual({
      params: { path: { run_id: 'test-run-id', review_id: 'gate-1' } },
      body: { claim_token: 'ct-123', notes: 'looks good' },
    })
    // the run flips to running and the gate section goes away
    expect(wrapper.text()).toContain('running')
    expect(wrapper.text()).not.toContain('HITL Gate')
    // FAR-631: the success message is hoisted outside the per-gate section,
    // so the reviewer sees positive feedback even after the gate section
    // unmounts (previously it rendered inside the emptied v-for and was lost).
    expect(wrapper.text()).toContain('Gate approved. Pipeline resuming.')
    expect(wrapper.find('[data-testid="run-detail-hitl-message"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps the HITL section mounted while a decision is in flight so the FAR-631 toast survives a poll (FAR-631)', async () => {
    // Staging regression: a slow approve (~7 s) let the 3 s run-status poll
    // flip the run out of the actionable states first. The section unmounted
    // mid-request, so the card's `decided` emit was lost and the hoisted
    // success toast never appeared. The actioning signal now holds the section
    // open until the decision settles.
    mockPendingGates = [gate()]
    mockClaimResult = { claim_token: 'ct-123' }
    mockApproveDeferred = true
    const wrapper = await mountAwaiting()
    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="hitl-gate-approve"]').trigger('click')
    await nextTick()

    // The approve request is still in flight; a poll flips the run to a
    // non-actionable terminal status. The section must stay mounted.
    const run = (wrapper.vm as unknown as { run: { status: string } }).run
    run.status = 'complete'
    await nextTick()
    expect(wrapper.find('[data-testid="hitl-gate-card"]').exists()).toBe(true)

    // Resolve the approve: the card emits `decided` and the toast is hoisted.
    mockApproveDeferredResolve?.({ data: { status: 'approved' }, error: undefined })
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Gate approved. Pipeline resuming.')
    expect(wrapper.find('[data-testid="run-detail-hitl-message"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows an approve failure message and keeps the actions', async () => {
    mockPendingGates = [gate()]
    mockClaimResult = { claim_token: 'ct-123' }
    mockApproveError = { detail: 'claim_expired' }
    const wrapper = await mountAwaiting()
    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="hitl-gate-approve"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Approve failed:')
    expect(wrapper.text()).toContain('claim_expired')
    expect(wrapper.find('[data-testid="hitl-gate-approve"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps a claimed-but-undecided gate actionable while the run is claimed (FAR-612)', async () => {
    // A claim flips the run from awaiting_human to `claimed` (a claim is not a
    // decision). The section must keep rendering the gate so the decision can
    // still be made — the staging journey regressed here: a transient 503 on
    // approve left the run claimed, the section unmounted on the next poll, and
    // the decision could never be re-issued.
    mockPendingGates = [gate({ claimed_by: 'staging@modulo.run', claimed_by_me: true })]
    mockClaimResult = { claim_token: 'ct-claimed' }
    const wrapper = await mountAwaiting('claimed')

    // The gate card (and its decision controls) stay mounted for a claimed run.
    expect(wrapper.find('[data-testid="hitl-gate-card"]').exists()).toBe(true)
    // No in-session token on a fresh page → the FAR-686 re-claim recovery path.
    await wrapper.find('[data-testid="hitl-gate-reclaim"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(wrapper.find('[data-testid="hitl-gate-approve"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="hitl-gate-reject"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('does not resurrect a settled run when a decided event arrives after it left the gate states (FAR-612)', async () => {
    // The shared card emits `decided` after a successful approve/reject. If the
    // run has already left the HITL states by then (a concurrent poll saw it
    // resume, or it was cancelled), the handler must not force it back to
    // `running` — a stale decision would otherwise resurrect a settled run.
    mockPendingGates = [gate({ claimed_by: 'me@example.com', claimed_by_me: true })]
    mockClaimResult = { claim_token: 'ct-1' }
    const wrapper = await mountAwaiting('claimed')
    const HitlReviewCard = (await import('../components/hitl/HitlReviewCard.vue')).default
    const card = wrapper.findComponent(HitlReviewCard)
    expect(card.exists()).toBe(true)

    const run = (wrapper.vm as unknown as { run: { status: string } }).run
    run.status = 'complete'
    // Emit before the next render flush so the card is still mounted; the
    // handler reads the run's already-settled status.
    card.vm.$emit('decided', { type: 'success', text: 'Gate approved. Pipeline resuming.' })
    await flushPromises()
    await nextTick()

    expect(run.status).toBe('complete')
    wrapper.unmount()
  })

  it('hoists an error-type HITL message with the destructive token', async () => {
    mockPendingGates = [gate({ claimed_by: 'me@example.com', claimed_by_me: true })]
    mockClaimResult = { claim_token: 'ct-1' }
    const wrapper = await mountAwaiting('claimed')
    const HitlReviewCard = (await import('../components/hitl/HitlReviewCard.vue')).default
    const card = wrapper.findComponent(HitlReviewCard)
    expect(card.exists()).toBe(true)

    const run = (wrapper.vm as unknown as { run: { status: string } }).run
    run.status = 'complete'
    card.vm.$emit('decided', { type: 'error', text: 'Gate failed.' })
    await flushPromises()
    await nextTick()

    const message = wrapper.find('[data-testid="run-detail-hitl-message"]')
    expect(message.exists()).toBe(true)
    expect(message.classes()).toContain('text-destructive')
    wrapper.unmount()
  })

  it('rejects the gate and routes to the reject target', async () => {
    // The routed copy is only truthful when the gate actually HAS a reject
    // route — the fire-time briefing carries consequences.reject for that case.
    mockPendingGates = [
      gate({ context: { consequences: { reject: { node_id: 'rollback-1', label: 'Roll back deploy' } } } }),
    ]
    mockClaimResult = { claim_token: 'ct-123' }
    const wrapper = await mountAwaiting()
    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="hitl-gate-reject"]').trigger('click')
    await flushPromises()
    await nextTick()

    const post = apiPost.mock.calls.find((c: unknown[]) => c[0] === '/api/v1/runs/{run_id}/hitl/{review_id}/reject')
    expect(post?.[1]).toEqual({
      params: { path: { run_id: 'test-run-id', review_id: 'gate-1' } },
      body: { claim_token: 'ct-123', reason: 'Rejected by reviewer' },
    })
    // FAR-631: same hoist as the approve flow — the reject success message
    // now renders outside the (emptied) gate section.
    expect(wrapper.text()).toContain('Gate rejected. Pipeline routed to Roll back deploy.')
    expect(wrapper.text()).not.toContain('HITL Gate')
    wrapper.unmount()
  })

  it('shows a reject failure message', async () => {
    mockPendingGates = [gate()]
    mockClaimResult = { claim_token: 'ct-123' }
    mockRejectError = { detail: 'reject_target_missing' }
    const wrapper = await mountAwaiting()
    await wrapper.find('[data-testid="hitl-gate-claim"]').trigger('click')
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="hitl-gate-reject"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.text()).toContain('Reject failed:')
    expect(wrapper.text()).toContain('reject_target_missing')
    wrapper.unmount()
  })

  it('shows the decision briefing with the gate description above the controls (FAR-613)', async () => {
    mockPendingGates = [
      gate({
        description: 'Approve only when the generated comments are accurate and safe to post.',
        context: {
          description: 'Approve only when the generated comments are accurate and safe to post.',
          trigger: 'condition',
          condition: "node_id=='550e8400-e29b-41d4-a716-446655440000'",
          source_node_id: '550e8400-e29b-41d4-a716-446655440000',
          source_node_label: 'Comment Generator',
          artifacts: [{ node_id: '550e8400-e29b-41d4-a716-446655440000', summary: '{"ok":true}' }],
          pipeline_name: 'PR Reviewer',
        },
      }),
    ]
    const wrapper = await mountAwaiting()
    const briefing = wrapper.find('[data-testid="hitl-briefing"]')
    expect(briefing.exists()).toBe(true)
    expect(briefing.text()).toContain('Approve only when the generated comments are accurate and safe to post.')
    // The briefing sits ABOVE the claim control in the gate section.
    const section = wrapper.find('section')
    expect(section.text()).toContain('Why this gate needs a decision')
    // FAR-858: details are now open by default.
    const details = wrapper.find('[data-testid="hitl-briefing-details"]')
    expect(details.exists()).toBe(true)
    expect(details.text()).toContain('Comment Generator')
    expect(details.text()).toContain('PR Reviewer')
    wrapper.unmount()
  })

  it('renders the muted no-description fallback for a legacy gate (FAR-613)', async () => {
    mockPendingGates = [gate({ description: null, context: null })]
    const wrapper = await mountAwaiting()
    const fallback = wrapper.find('[data-testid="hitl-briefing-description-fallback"]')
    expect(fallback.exists()).toBe(true)
    expect(fallback.text()).toContain('No description provided for this gate')
    // The gate stays claimable — the legacy briefing never breaks the flow.
    // The claim control is the shared HitlReviewCard's `hitl-gate-claim` button.
    expect(wrapper.find('[data-testid="hitl-gate-claim"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('RunDetailView guardrail override access', () => {
  async function mountBlocked(errorCode: string | null = 'check.blocked', status = 'check_failed') {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            ...baseDetail(),
            status,
            error_code: errorCode,
            guardrail_summary: { evaluated: 4, passed: 3, violated: 1 },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  it('renders the guardrail override panel for the canonical check blocked code', async () => {
    const wrapper = await mountBlocked('check.blocked')
    expect(wrapper.find('[data-testid="run-detail-guardrail-override-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-override-guardrail"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('hides the guardrail override panel for non-blocked runs', async () => {
    const wrongCode = await mountBlocked('harness.worker_failed')
    expect(wrongCode.find('[data-testid="run-detail-guardrail-override-panel"]').exists()).toBe(false)
    wrongCode.unmount()

    const wrongStatus = await mountBlocked('check.blocked', 'failed')
    expect(wrongStatus.find('[data-testid="run-detail-guardrail-override-panel"]').exists()).toBe(false)
    wrongStatus.unmount()

    const noCode = await mountBlocked(null)
    expect(noCode.find('[data-testid="run-detail-guardrail-override-panel"]').exists()).toBe(false)
    noCode.unmount()
  })

  it('shows the operator-required note for a non-operator session', async () => {
    const { getAccessToken } = await import('../lib/api/client')
    const operatorToken = vi.mocked(getAccessToken).getMockImplementation()
    vi.mocked(getAccessToken).mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'runner' }))}.s`)
    const wrapper = await mountBlocked()
    vi.mocked(getAccessToken).mockImplementation(operatorToken!)
    expect(wrapper.find('[data-testid="run-detail-guardrail-override-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-override-guardrail"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-override-role-note"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders guardrail buckets with their class variants', async () => {
    const wrapper = await mountBlocked()
    const buckets = wrapper.findAll('[data-testid="run-detail-guardrail-bucket"]')
    expect(buckets.length).toBe(3)
    const passed = buckets.find((b) => b.text().includes('Passed'))
    expect(passed?.text()).toContain('3')
    wrapper.unmount()
  })
})

describe('RunDetailView rendering extras', () => {
  async function mountWith(data: Record<string, unknown>, io: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data, error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: io, error: undefined })
      if (url === '/api/v1/runs/{run_id}/workspace-lease') {
        return Promise.resolve({ data: mockWorkspaceLease, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  it('does not render a workspace lease section after the lease endpoint was removed', async () => {
    // FAR-587 / ADR 029 dropped the /api/v1/runs/{run_id}/workspace-lease
    // endpoint (now 410) and removed the RunDetailView workspace-lease panel.
    // The detail view must still render cleanly without that section.
    mockWorkspaceLease = { status: 'failed', sandbox_id: 'sbx-123', duration_seconds: 5400, error_message: 'OOM killed' }
    const wrapper = await mountWith(baseDetail(), { outputs_json: null })
    // The /workspace-lease endpoint was dropped by migration 0177, so the UI
    // section must not render. Assert the removed-only content is absent.
    const text = wrapper.text()
    expect(text).not.toContain('sbx-123')
    expect(text).not.toContain('OOM killed')
    expect(text).not.toContain('1h 30m')
    expect(text).not.toContain('Workspace')
    expect(text).toContain('Run Detail')
    wrapper.unmount()
  })

  it('renders the dispatched provenance badge only for a dispatched run (FAR-1141)', async () => {
    const dispatched = await mountWith(
      { ...baseDetail(), execution_origin: 'dispatched' },
      { outputs_json: null },
    )
    expect(dispatched.find('[data-testid="run-detail-dispatched"]').exists()).toBe(true)
    dispatched.unmount()

    const executed = await mountWith(
      { ...baseDetail(), execution_origin: 'executed' },
      { outputs_json: null },
    )
    expect(executed.find('[data-testid="run-detail-dispatched"]').exists()).toBe(false)
    executed.unmount()
  })

  it('renders the stored queue priority band with its numeric title (FAR-3739)', async () => {
    const wrapper = await mountWith(
      { ...baseDetail(), queue_priority: 2 },
      { outputs_json: null },
    )
    const badge = wrapper.find('[data-testid="run-detail-queue-priority"]')
    expect(badge.text()).toBe('High')
    expect(badge.attributes('title')).toContain('Queue priority 2 of 9 (High)')
    expect(badge.attributes('aria-label')).toContain('Queue priority 2 of 9 (High)')
    wrapper.unmount()
  })

  it('still renders the run detail when lease duration data is supplied but the panel is gone', async () => {
    mockWorkspaceLease = { status: 'completed', duration_seconds: 45 }
    const wrapper = await mountWith(baseDetail(), { outputs_json: null })
    expect(wrapper.text()).not.toContain('45s')
    expect(wrapper.text()).toContain('Run Detail')
    wrapper.unmount()

    mockWorkspaceLease = { status: 'running', duration_seconds: 125 }
    const wrapper2 = await mountWith(baseDetail(), { outputs_json: null })
    expect(wrapper2.text()).not.toContain('2m 5s')
    wrapper2.unmount()
  })

  it('copies the trace id to the clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const wrapper = await mountWith({ ...baseDetail(), trace_id: 'trace-abc-123' }, { outputs_json: null })
    const btn = wrapper.find('[data-testid="run-detail-copy-trace-id"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('trace-abc-123')
    expect(wrapper.find('[data-testid="run-detail-copy-trace-id"]').text()).toContain('Copied!')
    wrapper.unmount()
  })

  it('copies a support reference containing the full run id and error code', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const fullRunId = '1f0c0d6e-6a0b-4f1e-9d1a-0c9b8a7f6e5d'
    const wrapper = await mountWith(
      { ...baseDetail(), run_id: fullRunId, status: 'failed', error_code: 'node_deadline_exceeded' },
      { outputs_json: null },
    )
    const btn = wrapper.find('[data-testid="run-detail-share-summary"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    const text = writeText.mock.calls[0][0]
    // A failed run must hand support the WHOLE uuid and the error code — the
    // exact fields the old share summary dropped or truncated.
    expect(text).toContain(fullRunId)
    expect(text).toContain('status failed')
    expect(text).toContain('error node_deadline_exceeded')
    wrapper.unmount()
  })

  it('warns when the support reference cannot be written to the clipboard', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'))
    Object.assign(navigator, { clipboard: { writeText } })
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const wrapper = await mountWith(
      { ...baseDetail(), status: 'failed', error_code: 'node_deadline_exceeded' },
      { outputs_json: null },
    )
    const btn = wrapper.find('[data-testid="run-detail-share-summary"]')
    await btn.trigger('click')
    await flushPromises()

    expect(warn).toHaveBeenCalledWith('Failed to copy support reference', expect.any(Error))
    warn.mockRestore()
    wrapper.unmount()
  })

  it('copies the final output for a complete run', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.assign(navigator, { clipboard: { writeText } })
    const wrapper = await mountWith(baseDetail(), {
      outputs_json: { 'node-a': { output: { result: 'final answer' } } },
    })
    const btn = wrapper.find('[data-testid="run-detail-copy-output"]')
    expect(btn.exists()).toBe(true)
    await btn.trigger('click')
    await flushPromises()
    expect(writeText.mock.calls[0][0]).toContain('final answer')
    wrapper.unmount()
  })

  it('renders the cost clamped banner and the basis line for breakdown rows', async () => {
    const wrapper = await mountWith(
      {
        ...baseDetail(),
        total_cost_usd: '2.000000',
        cost_breakdown: [
          {
            component: 'model_cost',
            display_name: 'Model cost',
            source: 'estimated',
            amount_usd: '1.500000',
            basis: { reported: '1.2', node_count: 3 },
          },
          {
            component: 'check_cost',
            display_name: 'Check cost',
            source: 'estimated',
            amount_usd: '0.000000',
            error: 'check_pricing_unavailable',
          },
        ],
      },
      { outputs_json: null },
    )
    expect(wrapper.find('[data-testid="run-detail-cost-clamped"]').exists()).toBe(false)
    const rows = wrapper.findAll('tbody tr')
    const modelRow = rows.find((r) => r.text().includes('Model cost'))!
    expect(modelRow.text()).toContain('reported=1.2, node_count=3')
    const checkRow = rows.find((r) => r.text().includes('Check cost'))!
    // zero-amount row with an error stays visible with the check error badge
    expect(checkRow.exists()).toBe(true)
    expect(checkRow.text()).toContain('check error')
    expect(checkRow.text()).toContain('—')
    wrapper.unmount()
  })

  it('renders the clamped banner when any entry is total_clamped', async () => {
    const wrapper = await mountWith(
      {
        ...baseDetail(),
        total_cost_usd: '9.000000',
        cost_breakdown: [{ component: 'model_cost', amount_usd: '9.000000', total_clamped: true }],
      },
      { outputs_json: null },
    )
    expect(wrapper.find('[data-testid="run-detail-cost-clamped"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows a dash basis line when the entry carries no basis object', async () => {
    const wrapper = await mountWith(
      {
        ...baseDetail(),
        cost_breakdown: [{ component: 'model_cost', amount_usd: '1.000000', basis: null }],
      },
      { outputs_json: null },
    )
    const row = wrapper.findAll('tbody tr').find((r) => r.text().includes('model_cost'))!
    expect(row.text()).toContain('—')
    wrapper.unmount()
  })

  it('uses human node labels from node_labels when provided', async () => {
    const wrapper = await mountWith(baseDetail(), {
      outputs_json: { 'node-a': { output: 'ok' } },
      node_labels: { 'node-a': 'Analyser' },
    })
    expect(wrapper.text()).toContain('Analyser')
    wrapper.unmount()
  })

  it('notes truncated agent logs past the 20000 character display cap', async () => {
    const bigStdout = 'x'.repeat(20001)
    const wrapper = await mountWith(baseDetail(), {
      outputs_json: null,
      node_telemetry: { 'node-a': { status: 'complete', agent_stdout: bigStdout } },
    })
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await nextTick()
    const logRow = wrapper.find('[data-testid="run-detail-log-row"]')
    expect(logRow.text()).toContain('Showing 20,000 of 20,001')
    expect(logRow.text()).toContain('Full log available')
    wrapper.unmount()
  })

  it('resolves a legacy artifacts envelope to the output key with the run-level input fallback', async () => {
    const wrapper = await mountWith(baseDetail(), {
      outputs_json: { 'node-a': { artifacts: ['a'], output: { answer: 'legacy' } } },
      input_payload: { q: 'hi' },
    })
    const ioRow = wrapper.find('[data-testid="run-detail-io-row"]')
    expect(ioRow.exists()).toBe(true)
    const viewers = ioRow.findAll('.json-viewer')
    expect(viewers.length).toBe(2)
    expect(viewers[0].text()).toContain('hi')
    expect(viewers[1].text()).toContain('legacy')
    wrapper.unmount()
  })

  it('treats a pure scalar node return as the output with the run input as input', async () => {
    const wrapper = await mountWith(baseDetail(), {
      outputs_json: { 'node-a': 'plain string return' },
      input_payload: { q: 'hi' },
    })
    const ioRow = wrapper.find('[data-testid="run-detail-io-row"]')
    const viewers = ioRow.findAll('.json-viewer')
    expect(viewers.length).toBe(2)
    expect(viewers[0].text()).toContain('hi')
    expect(viewers[1].text()).toContain('plain string return')
    wrapper.unmount()
  })

  it('abbreviates token totals with k and M suffixes on the live cost line', async () => {
    const wrapper = await mountWith(
      {
        ...baseDetail(),
        status: 'running',
        node_token_usage: { 'node-a': { input_tokens: 700, output_tokens: 800, total_tokens: 1500 } },
      },
      { outputs_json: null },
    )
    const line = wrapper.find('[data-testid="run-detail-live-cost"]')
    expect(line.exists()).toBe(true)
    expect(line.text()).toContain('1.5k')
    wrapper.unmount()

    const wrapper2 = await mountWith(
      {
        ...baseDetail(),
        status: 'running',
        node_token_usage: { 'node-a': { input_tokens: 1000000, output_tokens: 1000000, total_tokens: 2000000 } },
      },
      { outputs_json: null },
    )
    expect(wrapper2.find('[data-testid="run-detail-live-cost"]').text()).toContain('2M')
    wrapper2.unmount()
  })

  it('renders created/started/completed timestamps and a dash for invalid dates', async () => {
    const wrapper = await mountWith(
      {
        ...baseDetail(),
        created_at: '2026-08-01T10:00:00Z',
        started_at: '2026-08-01T10:00:05Z',
        completed_at: '2026-08-01T10:05:00Z',
      },
      { outputs_json: null },
    )
    const tsRow = wrapper.text()
    expect(tsRow).toContain('Created')
    expect(tsRow).toContain('Started')
    expect(tsRow).toContain('Completed')
    wrapper.unmount()

    const wrapper2 = await mountWith(
      { ...baseDetail(), created_at: 'not-a-date' },
      { outputs_json: null },
    )
    expect(wrapper2.text()).toContain('—')
    wrapper2.unmount()
  })
})

describe('RunDetailView FAR-582 artifact listing', () => {
  let mockArtifactArtifacts: Array<Record<string, unknown>> = []

  async function mountWithArtifacts(data: Record<string, unknown>, io: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data, error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: io, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [] }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/workspace-lease') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/runs/{run_id}/nodes/{node_id}/artifacts') {
        return Promise.resolve({ data: { artifacts: mockArtifactArtifacts }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  beforeEach(() => {
    mockArtifactArtifacts = []
  })

  it('renders artifact download links when artifacts exist', async () => {
    mockArtifactArtifacts = [
      { attempt_key: 'run:test-run-id:node:node-a:0', stream: 'stdout', size_bytes: 1024, sha256: 'aa', compression: 'zstd' },
      { attempt_key: 'run:test-run-id:node:node-a:0', stream: 'stderr', size_bytes: 512, sha256: 'bb', compression: 'zstd' },
    ]
    const wrapper = await mountWithArtifacts(
      { ...baseDetail(), node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20 } } },
      {
        outputs_json: { 'node-a': { input: {}, output: {} } },
        node_telemetry: { 'node-a': { agent_stdout: 'hello', agent_stderr: 'err' } },
      },
    )
    // Open the logs panel
    const logBtn = wrapper.find('[data-testid="run-detail-toggle-logs"]')
    expect(logBtn.exists()).toBe(true)
    await logBtn.trigger('click')
    await flushPromises()
    await nextTick()

    // Artifact section should appear
    const section = wrapper.find('[data-testid="run-detail-node-artifacts"]')
    expect(section.exists()).toBe(true)
    // Both stdout and stderr links
    expect(wrapper.find('[data-testid="run-detail-artifact-stdout"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-artifact-stderr"]').exists()).toBe(true)
    // Download URL contains the correct path
    const stdoutLink = wrapper.find('[data-testid="run-detail-artifact-stdout"]')
    expect(stdoutLink.attributes('href')).toContain('/api/v1/runs/test-run-id/nodes/node-a/attempts/')
    expect(stdoutLink.attributes('href')).toContain('/artifacts/stdout')
    wrapper.unmount()
  })

  it('shows the full-log download hint when an inline log is truncated', async () => {
    mockArtifactArtifacts = [
      { attempt_key: 'run:test-run-id:node:node-a:0', stream: 'stdout', size_bytes: 1024, sha256: 'aa', compression: 'zstd' },
    ]
    const wrapper = await mountWithArtifacts(
      { ...baseDetail(), node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20 } } },
      {
        outputs_json: { 'node-a': { input: {}, output: {} } },
        node_telemetry: { 'node-a': { agent_stdout: 'x'.repeat(20001) } },
      },
    )
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await flushPromises()
    await nextTick()

    const section = wrapper.find('[data-testid="run-detail-node-artifacts"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Download the full log to view the complete output')
    wrapper.unmount()
  })

  it('does not render artifact section when no artifacts exist', async () => {
    mockArtifactArtifacts = []
    const wrapper = await mountWithArtifacts(
      { ...baseDetail(), node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20 } } },
      {
        outputs_json: { 'node-a': { input: {}, output: {} } },
        node_telemetry: { 'node-a': { agent_stdout: 'hello' } },
      },
    )
    const logBtn = wrapper.find('[data-testid="run-detail-toggle-logs"]')
    await logBtn.trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="run-detail-node-artifacts"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-artifact-stdout"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('builds the correct download URL for multi-attempt nodes', async () => {
    mockArtifactArtifacts = [
      { attempt_key: 'run:test-run-id:node:node-a:1', stream: 'stdout', size_bytes: 200, sha256: 'cc', compression: 'none' },
      { attempt_key: 'run:test-run-id:node:node-a:0', stream: 'stdout', size_bytes: 100, sha256: 'dd', compression: 'zstd' },
    ]
    const wrapper = await mountWithArtifacts(
      { ...baseDetail(), node_token_usage: { 'node-a': { input_tokens: 10, output_tokens: 20 } } },
      {
        outputs_json: { 'node-a': { input: {}, output: {} } },
        node_telemetry: { 'node-a': { agent_stdout: 'log' } },
      },
    )
    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await flushPromises()
    await nextTick()

    const link = wrapper.find('[data-testid="run-detail-artifact-stdout"]')
    const href = link.attributes('href')
    // Attempt key should be URL-encoded in the path
    expect(href).toContain('/attempts/')
    expect(href).toContain('/artifacts/stdout')
    wrapper.unmount()
  })

  it('renders no error state when the endpoint returns 404 (no artifacts)', async () => {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseDetail(), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io')
        return Promise.resolve({ data: { outputs_json: { 'node-a': { input: {}, output: {} } }, node_telemetry: { 'node-a': { agent_stdout: 'hello' } } }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [] }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/workspace-lease') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/runs/{run_id}/nodes/{node_id}/artifacts')
        return Promise.resolve({ data: null, error: { status: 404, detail: 'Not Found' } })
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await flushPromises()
    await nextTick()

    // 404 means "no artifacts" — empty, not an error (STATE-2).
    expect(wrapper.find('[data-testid="run-detail-artifact-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-node-artifacts"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('offers a retry affordance on load error and recovers on retry', async () => {
    let calls = 0
    mockArtifactArtifacts = [
      { attempt_key: 'run:test-run-id:node:node-a:0', stream: 'stdout', size_bytes: 1024, sha256: 'aa', compression: 'zstd' },
    ]
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: baseDetail(), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io')
        return Promise.resolve({ data: { outputs_json: { 'node-a': { input: {}, output: {} } }, node_telemetry: { 'node-a': { agent_stdout: 'hello' } } }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [] }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/workspace-lease') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/runs/{run_id}/nodes/{node_id}/artifacts') {
        calls += 1
        if (calls === 1) return Promise.resolve({ data: null, error: { status: 500, detail: 'boom' } })
        return Promise.resolve({ data: { artifacts: mockArtifactArtifacts }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="run-detail-toggle-logs"]').trigger('click')
    await flushPromises()
    await nextTick()

    const errorEl = wrapper.find('[data-testid="run-detail-artifact-error"]')
    expect(errorEl.exists()).toBe(true)
    const retryBtn = wrapper.find('[data-testid="run-detail-artifact-retry"]')
    expect(retryBtn.exists()).toBe(true)

    await retryBtn.trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="run-detail-artifact-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-node-artifacts"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('RunDetailView Analyze action (FAR-1235)', () => {
  function runDetail(status: string) {
    return {
      run_id: 'test-run-id',
      run_number: 7,
      pipeline_id: 'test-pipeline',
      pipeline_name: 'Deploy pipeline',
      status,
      queue_priority: 5,
      error_code: 'harness.worker_failed',
      error_detail: 'node "build" exited with code 1',
      total_cost_usd: '1.23',
      token_consumption: null,
      node_token_usage: null,
      trace_id: null,
    }
  }

  function enableAssistant(pinia: Pinia, { devMode = true }: { devMode?: boolean } = {}) {
    const plan = usePlanStore(pinia)
    plan.features = { assistant: true }
    plan.devMode = devMode
    plan.loaded = true
  }

  async function mountRun(status: string, pinia: Pinia) {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data: runDetail(status), error: undefined })
      if (url === '/api/v1/runs/{run_id}/io')
        return Promise.resolve({ data: { outputs_json: null, input_payload: null, node_telemetry: {} }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [] }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/workspace-lease') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/model-backends') return Promise.resolve({ data: mockModelBackends, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper(pinia)
    await nextTick()
    await flushPromises()
    await nextTick()
    await flushPromises()
    return wrapper
  }

  beforeEach(() => {
    mockRunStatus = 'failed'
    mockModelBackends = { items: [] }
  })

  it('shows a disabled Analyze button with the not-configured tooltip when no backend has credentials', async () => {
    const pinia = createPinia()
    enableAssistant(pinia)
    const wrapper = await mountRun('failed', pinia)

    const button = wrapper.find('[data-testid="run-detail-analyze-button"]')
    expect(button.exists()).toBe(true)
    expect(button.text()).toContain('Analyze')
    expect(button.attributes('aria-disabled')).toBe('true')

    const tooltip = wrapper.find('[data-testid="run-detail-analyze-tooltip"]')
    expect(tooltip.exists()).toBe(true)
    expect(tooltip.text()).toContain('not configured')
    expect(button.attributes('aria-describedby')).toBe(tooltip.attributes('id'))
    wrapper.unmount()
  })

  it('enables the Analyze button when a model backend holds credentials', async () => {
    const pinia = createPinia()
    enableAssistant(pinia)
    mockModelBackends = { items: [{ has_credentials: true }] }
    const wrapper = await mountRun('failed', pinia)

    const button = wrapper.find('[data-testid="run-detail-analyze-button"]')
    expect(button.exists()).toBe(true)
    expect(button.attributes('aria-disabled')).toBeUndefined()
    expect(wrapper.find('[data-testid="run-detail-analyze-tooltip"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hides the Analyze action when the assistant is not reachable (dev mode off)', async () => {
    const pinia = createPinia()
    enableAssistant(pinia, { devMode: false })
    const wrapper = await mountRun('failed', pinia)
    expect(wrapper.find('[data-testid="run-detail-analyze"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('hides the Analyze action for a successful run even with the assistant enabled', async () => {
    const pinia = createPinia()
    enableAssistant(pinia)
    const wrapper = await mountRun('complete', pinia)
    expect(wrapper.find('[data-testid="run-detail-analyze"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

// ---------------------------------------------------------------------------
// FAR-1233 cancellation transparency: a distinct human-readable message per
// cancel-reason code, plus the neutral fallback for runs cancelled before the
// reason columns shipped (cancel_reason = null).
// ---------------------------------------------------------------------------
describe('RunDetailView cancellation reason (FAR-1233)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  function cancelledDetail(cancelReason: string | null, cancelledBy: string | null = 'system') {
    return {
      run_id: 'test-run-id',
      pipeline_id: 'test-pipeline',
      status: 'cancelled',
      queue_priority: 5,
      total_cost_usd: 1.23,
      token_consumption: null,
      node_token_usage: null,
      trace_id: null,
      cancel_reason: cancelReason,
      cancelled_by: cancelledBy,
    }
  }

  async function mountCancelled(data: Record<string, unknown>) {
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data, error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: { outputs_json: null }, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') {
        return Promise.resolve({ data: { reviews: [] }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/work-items/enrichment') {
        return Promise.resolve({ data: null, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  it('renders a distinct message for each cancel reason', async () => {
    const expected: Record<string, string> = {
      user_requested: 'An operator cancelled it on request.',
      agent_requested: 'An agent cancelled it through the API.',
      hitl_review_expired: 'It was cancelled automatically: the human review gate expired without a decision.',
      hitl_review_missing: 'It was cancelled automatically: the human review gate was never created.',
    }
    for (const [reason, message] of Object.entries(expected)) {
      const wrapper = await mountCancelled(cancelledDetail(reason))
      const el = wrapper.find('[data-testid="run-detail-cancel-reason-message"]')
      expect(el.exists()).toBe(true)
      expect(el.text()).toBe(message)
      wrapper.unmount()
    }
  })

  it('falls back to the neutral message when no reason was recorded', async () => {
    const wrapper = await mountCancelled(cancelledDetail(null, null))
    const el = wrapper.find('[data-testid="run-detail-cancel-reason-message"]')
    expect(el.exists()).toBe(true)
    expect(el.text()).toBe('Reason not recorded.')
    wrapper.unmount()
  })

  it('attributes a system-owned cancellation', async () => {
    const wrapper = await mountCancelled(cancelledDetail('hitl_review_expired', 'system'))
    expect(wrapper.find('[data-testid="run-detail-cancelled-by"]').text()).toBe('Cancelled by the system')
    wrapper.unmount()
  })

  it('attributes a cancellation to a named actor by shortened id', async () => {
    const wrapper = await mountCancelled(cancelledDetail('user_requested', 'user-abc-123-def'))
    expect(wrapper.find('[data-testid="run-detail-cancelled-by"]').text()).toBe('Cancelled by #user-abc')
    wrapper.unmount()
  })

  it('hides the cancellation panel for a run that is not cancelled', async () => {
    const wrapper = await mountCancelled({ ...cancelledDetail('user_requested'), status: 'complete' })
    expect(wrapper.find('[data-testid="run-detail-cancel-reason"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

describe('RunDetailView pipeline-version link (FAR-1813)', () => {
  // This file has many tests that REPLACE apiGet's implementation without
  // restoring it (vi.clearAllMocks clears calls, not implementations), so this
  // suite installs its own GET for every test rather than inheriting whatever
  // the preceding test left behind.
  let pipelineName: string | null = null
  let snapshotId: string | null = null
  let snapshotVersion: number | null = null
  let restoreGet: ApiMockCall | undefined

  beforeEach(() => {
    restoreGet = apiGet.getMockImplementation()
    pipelineName = null
    snapshotId = null
    snapshotVersion = null
    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        return Promise.resolve({
          data: {
            run_id: 'test-run-id',
            pipeline_id: 'test-pipeline',
            pipeline_name: pipelineName,
            snapshot_id: snapshotId,
            snapshot_version: snapshotVersion,
            status: 'complete',
            queue_priority: 5,
            total_cost_usd: 1.23,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({
          data: { outputs_json: {}, input_payload: null, node_telemetry: null },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/hitl/pending') {
        return Promise.resolve({ data: { reviews: [] }, error: undefined })
      }
      if (url === '/api/v1/model-backends') {
        return Promise.resolve({ data: null, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
  })

  afterEach(() => {
    if (restoreGet) apiGet.mockImplementation(restoreGet)
  })

  it('links the pipeline name to the version this run executed (?snapshot= from the run payload)', async () => {
    pipelineName = 'Data Sync'
    snapshotId = 'snap-42'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    const link = wrapper.find('a[href="/pipelines/test-pipeline/editor?snapshot=snap-42"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).toContain('Data Sync')
    wrapper.unmount()
  })

  it('a legacy run with no snapshot links to the live editor — never ?snapshot=null', async () => {
    pipelineName = 'Data Sync'
    snapshotId = null
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    const link = wrapper.find('a[href="/pipelines/test-pipeline/editor"]')
    expect(link.exists()).toBe(true)
    expect(wrapper.find('a[href*="snapshot"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders plain text — no dead editor link — when the pipeline is deleted', async () => {
    pipelineName = null
    snapshotId = 'snap-42'
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    expect(wrapper.find('a[href^="/pipelines/"]').exists()).toBe(false)
    // The header still names the run.
    expect(wrapper.text()).toContain('Run #test-run')
    wrapper.unmount()
  })

  it('passes the run snapshot_version through: the header shows the v{n} chip inside the link', async () => {
    // Proves the VIEW forwards RunResponse.snapshot_version — a view-level
    // regression would otherwise leave the chip permanently absent while every
    // component-level test stayed green.
    pipelineName = 'Data Sync'
    snapshotId = 'snap-42'
    snapshotVersion = 3
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    const chip = wrapper.find('[data-testid="run-pipeline-version-chip"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toBe('v3')
    // One tab stop, one accessible name: the chip lives INSIDE the link.
    const link = wrapper.find('[data-testid="run-detail-pipeline-version-link"]')
    expect(link.exists()).toBe(true)
    expect(link.find('[data-testid="run-pipeline-version-chip"]').exists()).toBe(true)
    expect(link.text()).toContain('v3')
    wrapper.unmount()
  })

  it('a legacy run with snapshot_version NULL renders NO chip — never a placeholder', async () => {
    pipelineName = 'Data Sync'
    snapshotId = null
    snapshotVersion = null
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()

    const chip = wrapper.find('[data-testid="run-pipeline-version-chip"]')
    expect(chip.exists()).toBe(false)
    const link = wrapper.find('[data-testid="run-detail-pipeline-version-link"]')
    expect(link.exists()).toBe(true)
    expect(link.text()).not.toContain('v0')
    wrapper.unmount()
  })
})

// ── FAR-1780: agent-reported provenance badges (ADR 059 sink contract) ──
// Every rendered declared figure / envelope value carries the agent-reported
// provenance badge; entries lacking the build-time stamp (pre-change runs)
// render no badge rather than a guessed one.
describe('RunDetailView agent-reported provenance badges', () => {
  async function mountProvenanceDetail(data: Record<string, unknown>, io: Record<string, unknown>) {
    // Fresh imports: sibling appended describes replace apiGet wholesale,
    // so this block re-arms its own mock per mount (same pattern as
    // mountAwaiting above).
    ;apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') return Promise.resolve({ data, error: undefined })
      if (url === '/api/v1/runs/{run_id}/io') return Promise.resolve({ data: io, error: undefined })
      if (url === '/api/v1/runs/{run_id}/hitl/pending') return Promise.resolve({ data: { reviews: [] }, error: undefined })
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  const costBreakdownEntry = (overrides: Record<string, unknown> = {}) => ({
    component: 'model_cost',
    display_name: 'Model cost',
    source: 'self_reported',
    amount_usd: '0.500000',
    missing_self_report: false,
    ...overrides,
  })

  it('shows the badge beside a per-node cost whose usage entry carries the reported provenance map', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        // The union serializes the envelope's provenance as a PER-DATUM MAP
        // (agent-reported datums under the one `provenance` key) — the real
        // wire shape this view receives: cost under model_cost_usd, tokens
        // under the distinct reported_* family (finalize.py fold destinations),
        // never the scalar string and never bare input_tokens/output_tokens
        // keys.
        node_token_usage: {
          'agent-1': {
            input_tokens: 10,
            output_tokens: 20,
            model_cost_display_usd: 0.25,
            provenance: { model_cost_usd: 'reported', reported_input_tokens: 'reported', reported_output_tokens: 'reported' },
          },
        },
      },
      { outputs_json: {} },
    )

    const badge = wrapper.find('[data-testid="run-detail-node-cost-reported"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('reported by agent')
    // The badge sits in the SAME cell as the figure it qualifies.
    expect(badge.element.parentElement!.textContent).toContain('0.25')
    wrapper.unmount()
  })

  it('shows the badge when the cost-breakdown entry carries provenance "reported"', async () => {
    const wrapper = await mountProvenanceDetail(
      { ...baseDetail(), cost_breakdown: [costBreakdownEntry({ provenance: 'reported' })] },
      { outputs_json: {} },
    )

    const badge = wrapper.find('[data-testid="run-detail-cost-reported-badge"]')
    expect(badge.exists()).toBe(true)
    expect(badge.text()).toContain('reported by agent')
    // The badge sits in the SAME cell as the figure it qualifies.
    expect(badge.element.parentElement!.textContent).toContain('0.50')
    wrapper.unmount()
  })

  it('shows the badge when the cost-breakdown entry is excluded from the run total (billable false)', async () => {
    const wrapper = await mountProvenanceDetail(
      { ...baseDetail(), cost_breakdown: [costBreakdownEntry({ billable: false })] },
      { outputs_json: {} },
    )

    expect(wrapper.find('[data-testid="run-detail-cost-reported-badge"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders NO badge when the entry carries neither field (pre-provenance run)', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        node_token_usage: { 'agent-1': { input_tokens: 10, output_tokens: 20, model_cost_display_usd: 0.25 } },
        cost_breakdown: [costBreakdownEntry()],
      },
      { outputs_json: {} },
    )

    expect(wrapper.find('[data-testid="run-detail-node-cost-reported"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-cost-reported-badge"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('the run total caveat wording stays intact for provenance entries with excluded (billable false) figures', async () => {
    const wrapper = await mountProvenanceDetail(
      { ...baseDetail(), cost_breakdown: [costBreakdownEntry({ provenance: 'reported' })] },
      { outputs_json: {} },
    )
    // The badge qualifies the declared figure but must not invert the
    // never-equals-total caveat that frames per-node cost.
    expect(wrapper.text()).toContain('never equals the run total')
    wrapper.unmount()
  })

  it('renders the dash and NO badge for a missing self-report even when stamped reported', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        cost_breakdown: [costBreakdownEntry({ amount_usd: '0.000000', missing_self_report: true, provenance: 'reported' })],
      },
      { outputs_json: {} },
    )

    const badge = wrapper.find('[data-testid="run-detail-cost-reported-badge"]')
    expect(badge.exists()).toBe(false)
    // The row still renders the explicit non-reporting dash, not a figure.
    const rows = wrapper.findAll('tbody tr')
    const row = rows.find((r) => r.text().includes('Model cost'))!
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('—')
    wrapper.unmount()
  })

  it('renders the envelope summary WITHOUT any provenance badge (summary is deliberately unstamped on the union)', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        // The union NEVER carries a summary stamp: finalize.py's
        // `_UNION_PROVENANCE_DATUM_KEYS` deliberately excludes summary/output_json
        // (the union summary can be engine-substituted on failure, so a blanket
        // stamp would over-attest). Even a fully-reported usage-entry map must
        // render no summary badge — no truthful signal exists on this surface.
        node_token_usage: {
          'agent-1': {
            input_tokens: 10,
            output_tokens: 20,
            model_cost_display_usd: 0.25,
            provenance: { model_cost_usd: 'reported', reported_input_tokens: 'reported' },
          },
        },
      },
      { outputs_json: {}, node_telemetry: { 'agent-1': { status: 'complete', exit_code: 0, summary: 'deployed the branch' } } },
    )

    const summary = wrapper.find('[data-testid="run-detail-node-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('deployed the branch')
    expect(wrapper.find('[data-testid="run-detail-node-summary-reported"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders NO badge when the provenance map carries no "reported" values', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        node_token_usage: {
          'agent-1': {
            input_tokens: 10,
            output_tokens: 20,
            model_cost_display_usd: 0.25,
            provenance: { model_cost_usd: 'observed', reported_input_tokens: 'observed' },
          },
        },
      },
      { outputs_json: {}, node_telemetry: { 'agent-1': { status: 'complete', exit_code: 0, summary: 'deployed the branch' } } },
    )

    // A map that reports nothing agent-claimed renders no badge — the node
    // cost figure and the envelope summary line both stay unlabeled.
    expect(wrapper.find('[data-testid="run-detail-node-cost-reported"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-node-summary-reported"]').exists()).toBe(false)
    // The figure itself still renders — only the badge is absent.
    expect(wrapper.text()).toContain('0.25')
    wrapper.unmount()
  })

  it('renders NO cost badge when ONLY token datums are stamped reported (token-only report is not a cost attestation)', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        node_token_usage: {
          'agent-1': {
            input_tokens: 10,
            output_tokens: 20,
            model_cost_display_usd: 0.25,
            // Token-only stamps under the reported_* family — the agent
            // reported tokens but NO model cost. The cost badge must not
            // attest what was never a cost report.
            provenance: { reported_input_tokens: 'reported', reported_output_tokens: 'reported' },
          },
        },
      },
      { outputs_json: {} },
    )

    expect(wrapper.find('[data-testid="run-detail-node-cost-reported"]').exists()).toBe(false)
    // The figure itself still renders — only the badge is absent.
    expect(wrapper.text()).toContain('0.25')
    wrapper.unmount()
  })

  it('keys the cost badge to the raw-cost datum too (model_cost_raw_usd alone)', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        node_token_usage: {
          'agent-1': {
            input_tokens: 10,
            output_tokens: 20,
            model_cost_display_usd: 0.25,
            provenance: { model_cost_raw_usd: 'reported' },
          },
        },
      },
      { outputs_json: {} },
    )

    expect(wrapper.find('[data-testid="run-detail-node-cost-reported"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders NO envelope-summary badge when the node usage lacks the provenance stamp', async () => {
    const wrapper = await mountProvenanceDetail(
      {
        ...baseDetail(),
        node_token_usage: { 'agent-1': { input_tokens: 10, output_tokens: 20, model_cost_display_usd: 0.25 } },
      },
      { outputs_json: {}, node_telemetry: { 'agent-1': { status: 'complete', exit_code: 0, summary: 'deployed the branch' } } },
    )

    expect(wrapper.find('[data-testid="run-detail-node-summary"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-node-summary-reported"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('renders no envelope-summary badge when the run has no node_token_usage at all', async () => {
    const wrapper = await mountProvenanceDetail(
      baseDetail(),
      { outputs_json: {}, node_telemetry: { 'agent-1': { status: 'complete', exit_code: 0, summary: 'deployed the branch' } } },
    )

    expect(wrapper.find('[data-testid="run-detail-node-summary"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="run-detail-node-summary-reported"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

// ─────────────────────────────────────────────────────────────────────
// FAR-3134: the wired live run-event stream. These mount the real view (the
// real composable, no injected seam) with a controllable WebSocket + fetch, so
// the view's own stream callbacks (getRunId / onEvent / refetchRun /
// onTerminal) and the run-refresh interval are executed.
// ─────────────────────────────────────────────────────────────────────
describe('RunDetailView — live run-event stream wiring (FAR-3134)', () => {
  class ViewSocket {
    onopen: ((ev: unknown) => void) | null = null
    onmessage: ((ev: { data: unknown }) => void) | null = null
    onerror: ((ev: unknown) => void) | null = null
    onclose: ((ev: { code?: number }) => void) | null = null
    closed = false
    constructor(public readonly url: string) {}
    close(): void {
      this.closed = true
    }
    open(): void {
      this.onopen?.({})
    }
    deliver(frame: Record<string, unknown>): void {
      this.onmessage?.({ data: JSON.stringify(frame) })
    }
  }

  let sockets: ViewSocket[] = []
  let runGetCount = 0
  let runStatus = 'running'

  async function mountLiveView() {
    router.push('/runs/test-run-id')
    await router.isReady()
    const wrapper = createWrapper()
    await nextTick()
    await flushPromises()
    await nextTick()
    return wrapper
  }

  beforeEach(() => {
    vi.useFakeTimers({
      toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'],
    })
    sockets = []
    runGetCount = 0
    runStatus = 'running'

    vi.stubGlobal('WebSocket', function (url: string) {
      const socket = new ViewSocket(url)
      sockets.push(socket)
      return socket
    })
    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation((url: string) => {
        if (url === '/api/v1/auth/ws-token') {
          return Promise.resolve({ ok: true, status: 200, json: async () => ({ ws_token: 'tok' }) })
        }
        if (typeof url === 'string' && url.includes('/events')) {
          return Promise.resolve({ ok: true, status: 200, json: async () => ({ events: [] }) })
        }
        return Promise.resolve({ ok: true, status: 200, json: async () => ({}) })
      }),
    )

    apiGet.mockImplementation((url: string) => {
      if (url === '/api/v1/runs/{run_id}') {
        runGetCount += 1
        return Promise.resolve({
          data: {
            ...baseDetail(),
            run_id: 'test-run-id',
            status: runStatus,
            node_token_usage: { 'node-a': {} },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/runs/{run_id}/io') {
        return Promise.resolve({ data: { outputs_json: { 'node-a': {} } }, error: undefined })
      }
      if (url === '/api/v1/runs/{run_id}/hitl/pending') {
        return Promise.resolve({ data: { reviews: [] }, error: undefined })
      }
      if (url === '/api/v1/pipelines/{pipeline_id}/graph') {
        return Promise.resolve({ data: { nodes: [], edges: [] }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('applies WebSocket events and refetches the run once on the terminal frame', async () => {
    const wrapper = await mountLiveView()
    expect(sockets).toHaveLength(1)

    sockets[0].open()
    sockets[0].deliver({ seq: 1, type: 'node_started', payload: { node_id: 'node-a' } })
    await nextTick()
    const chip = wrapper.find('[data-testid="run-detail-node-progress-node-a"]')
    expect(chip.exists()).toBe(true)
    expect(chip.text()).toContain('running')

    const before = runGetCount
    sockets[0].deliver({ status: 'terminal', run_status: 'complete' })
    await flushPromises()
    await nextTick()
    expect(runGetCount).toBe(before + 1)
    wrapper.unmount()
  })

  it('refetches the run on cursor_expired through the wired refetchRun', async () => {
    const wrapper = await mountLiveView()
    sockets[0].open()

    const before = runGetCount
    sockets[0].deliver({ status: 'cursor_expired', oldest_seq: 5 })
    await flushPromises()
    expect(runGetCount).toBe(before + 1)
    wrapper.unmount()
  })

  it('covers the getRunId and onTerminal edge arms of the stream wiring', async () => {
    const wrapper = await mountLiveView()
    const vm = wrapper.vm as unknown as Record<string, unknown>
    expect(typeof vm.streamRunId).toBe('function')

    expect((vm.streamRunId as () => string | null)()).toBe('test-run-id')

    const params = testRoute.params as { id: string }
    const originalId = params.id
    params.id = ''
    expect((vm.streamRunId as () => string | null)()).toBeNull()

    // onTerminal with no run id: stop the poller but do not fetch.
    const before = runGetCount
    ;(vm.streamOnTerminal as () => void)()
    await flushPromises()
    expect(runGetCount).toBe(before)
    params.id = originalId

    wrapper.unmount()
  })

  it('keeps a single run-refresh interval and stops it on a terminal tick', async () => {
    const wrapper = await mountLiveView()
    const vm = wrapper.vm as unknown as Record<string, unknown>

    const firstInterval = vm.pollInterval
    expect(firstInterval).not.toBeNull()
    ;(vm.startPolling as (runId: string) => void)('test-run-id')
    expect(vm.pollInterval).toBe(firstInterval)

    runStatus = 'complete'
    ;(vm.run as { status: string }).status = 'complete'
    await vi.advanceTimersByTimeAsync(3000)
    expect(vm.pollInterval).toBeNull()

    // Leaving the interval's terminal branch re-executes stopPolling.
    ;(vm.stopPolling as () => void)()
    wrapper.unmount()
  })

  it('resolves streamRefetchRun without a fetch when no run is loaded', async () => {
    const wrapper = await mountLiveView()
    const vm = wrapper.vm as unknown as Record<string, unknown>
    const before = runGetCount
    const savedRun = vm.run

    vm.run = null
    await (vm.streamRefetchRun as () => Promise<void> | void)()
    expect(runGetCount).toBe(before)
    vm.run = savedRun

    wrapper.unmount()
  })

  it('reads the terminal state from the loaded run (including a null run)', async () => {
    const wrapper = await mountLiveView()
    const vm = wrapper.vm as unknown as Record<string, unknown>
    expect((vm.streamIsTerminal as () => boolean)()).toBe(false)

    const savedRun = vm.run as { status: string }
    vm.run = null
    expect((vm.streamIsTerminal as () => boolean)()).toBe(false)
    vm.run = savedRun

    savedRun.status = 'complete'
    expect((vm.streamIsTerminal as () => boolean)()).toBe(true)

    wrapper.unmount()
  })
})

describe('evidence-pack export (FAR-3213)', () => {
    const PACK = {
      pack_version: '1',
      manifest: { run_ids: ['test-run-id'] },
      signature: { algorithm: 'ed25519', value: 'sig' },
      verification_key: { public_key_pem: 'PEM' },
      files: {},
    }
    const KEY = {
      algorithm: 'ed25519',
      public_key_pem: '-----BEGIN PUBLIC KEY-----\nKEY\n-----END PUBLIC KEY-----\n',
      key_id: 'abc123',
    }

    let clickedDownloads: string[]
    let clickSpy: ReturnType<typeof vi.spyOn>
    let createObjectURLSpy: ReturnType<typeof vi.fn>
    let revokeObjectURLSpy: ReturnType<typeof vi.fn>
    const originalCreate = URL.createObjectURL
    const originalRevoke = URL.revokeObjectURL
    // A later describe (FAR-3134) replaces the module-level apiGet; restore
    // the full mock for this block so the evidence endpoints are served.
    const baseGet = apiGet.getMockImplementation()

    beforeEach(() => {
      if (baseGet) apiGet.mockImplementation(baseGet)
      clickedDownloads = []
      createObjectURLSpy = vi.fn(() => 'blob:mock-url')
      revokeObjectURLSpy = vi.fn()
      URL.createObjectURL = createObjectURLSpy as unknown as typeof URL.createObjectURL
      URL.revokeObjectURL = revokeObjectURLSpy as unknown as typeof URL.revokeObjectURL
      // Record the generated anchor's download name without replacing
      // document.createElement (which Vue itself relies on for real <a> nodes).
      clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
        clickedDownloads.push(this.download)
      })
    })

    afterEach(() => {
      clickSpy.mockRestore()
      URL.createObjectURL = originalCreate
      URL.revokeObjectURL = originalRevoke
    })

    async function mountForRole(role: string) {
      sessionRole.role = role
      router.push('/runs/test-run-id')
      await router.isReady()
      const wrapper = createWrapper()
      await nextTick()
      await flushPromises()
      return wrapper
    }

    it('offers no export controls to a non-admin role', async () => {
      const wrapper = await mountForRole('operator')
      expect(wrapper.find('[data-testid="run-detail-export-evidence-pack"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="run-detail-download-verification-key"]').exists()).toBe(false)
      wrapper.unmount()
    })

    it('offers an admin both controls', async () => {
      const wrapper = await mountForRole('admin')
      expect(wrapper.find('[data-testid="run-detail-export-evidence-pack"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="run-detail-download-verification-key"]').exists()).toBe(true)
      wrapper.unmount()
    })

    it('mounts both live regions empty on first render (WCAG 4.1.3)', async () => {
      // Both regions must already be in the DOM before any action, otherwise a
      // text change would never be announced. The polite region is a native
      // <output> (implicit status role, SonarCloud Web:S6819); the error
      // region is an assertive alert.
      const wrapper = await mountForRole('admin')

      const status = wrapper.find('[data-testid="run-detail-evidence-export-message"]')
      const error = wrapper.find('[data-testid="run-detail-evidence-export-error"]')
      expect(status.exists()).toBe(true)
      expect(error.exists()).toBe(true)
      expect(status.text()).toBe('')
      expect(error.text()).toBe('')

      // <output> carries the status role implicitly, so no explicit role attr.
      expect(status.element.tagName).toBe('OUTPUT')
      expect(status.attributes('role')).toBeUndefined()
      expect(status.attributes('aria-live')).toBe('polite')
      expect(error.attributes('role')).toBe('alert')
      expect(error.attributes('aria-live')).toBe('assertive')
      wrapper.unmount()
    })

    it('disables both controls while either operation is in flight', async () => {
      const wrapper = await mountForRole('admin')
      let resolvePack: (value: ApiMockResult) => void = () => {}
      const deferred = new Promise<ApiMockResult>((resolve) => {
        resolvePack = resolve
      })
      apiGet.mockImplementation((url: string) => {
        if (url === '/api/v1/admin/audit/evidence-pack') return deferred
        return Promise.resolve({ data: null, error: undefined })
      })

      await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
      await nextTick()

      const exportBtn = () => wrapper.find('[data-testid="run-detail-export-evidence-pack"]')
      const keyBtn = () => wrapper.find('[data-testid="run-detail-download-verification-key"]')
      expect(exportBtn().attributes('disabled')).toBeDefined()
      expect(keyBtn().attributes('disabled')).toBeDefined()

      resolvePack({ data: PACK, error: undefined })
      await flushPromises()
      expect(exportBtn().attributes('disabled')).toBeUndefined()
      expect(keyBtn().attributes('disabled')).toBeUndefined()
      wrapper.unmount()
    })

    it('exports the run pack as pack.json with the run id', async () => {
      mockEvidencePackResponse = { data: PACK, error: undefined }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
      await flushPromises()

      const packCall = apiGet.mock.calls.find((call) => call[0] === '/api/v1/admin/audit/evidence-pack')
      expect(packCall).toBeTruthy()
      expect(packCall?.[1]?.params?.query?.run_id).toBe('test-run-id')

      expect(clickedDownloads).toStrictEqual(['pack.json'])
      expect(clickSpy).toHaveBeenCalledTimes(1)
      expect(revokeObjectURLSpy).toHaveBeenCalledWith('blob:mock-url')
      const blob = createObjectURLSpy.mock.calls[0][0] as Blob
      const parsed = JSON.parse(await blob.text())
      expect(parsed.pack_version).toBe('1')
      expect(parsed.manifest.run_ids).toStrictEqual(['test-run-id'])
      expect(wrapper.find('[data-testid="run-detail-evidence-export-message"]').text()).toContain('Evidence pack downloaded')
      expect(wrapper.find('[data-testid="run-detail-evidence-export-error"]').text()).toBe('')
      wrapper.unmount()
    })

    it('downloads the verification key as verification-key.pem', async () => {
      mockEvidenceKeyResponse = { data: KEY, error: undefined }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-download-verification-key"]').trigger('click')
      await flushPromises()

      expect(clickedDownloads).toStrictEqual(['verification-key.pem'])
      expect(clickSpy).toHaveBeenCalledTimes(1)
      const blob = createObjectURLSpy.mock.calls[0][0] as Blob
      expect(await blob.text()).toBe(KEY.public_key_pem)
      expect(wrapper.find('[data-testid="run-detail-evidence-export-message"]').text()).toContain('Verification key downloaded')
      expect(wrapper.find('[data-testid="run-detail-evidence-export-error"]').text()).toBe('')
      wrapper.unmount()
    })

    it('shows the no-signing-key message when the export answers a signing 503', async () => {
      mockEvidencePackResponse = {
        data: null,
        error: { detail: 'No evidence signing key configured — set FARNA_CONTROL_EVIDENCE_SIGNING_KEY.' },
        response: { status: 503 },
      }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
      await flushPromises()

      const message = wrapper.find('[data-testid="run-detail-evidence-export-error"]')
      expect(message.text()).toContain('no evidence signing key configured')
      expect(wrapper.find('[data-testid="run-detail-evidence-export-message"]').text()).toBe('')
      expect(createObjectURLSpy).not.toHaveBeenCalled()
      wrapper.unmount()
    })

    it('shows the unavailable message when the export answers a database 503', async () => {
      mockEvidencePackResponse = {
        data: null,
        error: { detail: 'Database connection failed. Please try again.' },
        response: { status: 503 },
      }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
      await flushPromises()

      const message = wrapper.find('[data-testid="run-detail-evidence-export-error"]')
      expect(message.text()).toContain('temporarily unavailable')
      expect(message.text()).not.toContain('signing key')
      wrapper.unmount()
    })

    it('shows the run-not-found message when the export answers 404', async () => {
      mockEvidencePackResponse = { data: null, error: { detail: 'missing' }, response: { status: 404 } }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-export-evidence-pack"]').trigger('click')
      await flushPromises()

      expect(wrapper.find('[data-testid="run-detail-evidence-export-error"]').text()).toContain('was not found in your organisation')
      wrapper.unmount()
    })

    it('shows the no-signing-key message when the key download answers 404', async () => {
      mockEvidenceKeyResponse = { data: null, error: { detail: 'no key' }, response: { status: 404 } }
      const wrapper = await mountForRole('admin')

      await wrapper.find('[data-testid="run-detail-download-verification-key"]').trigger('click')
      await flushPromises()

      const message = wrapper.find('[data-testid="run-detail-evidence-export-error"]')
      expect(message.text()).toContain('no evidence signing key configured')
      expect(createObjectURLSpy).not.toHaveBeenCalled()
      wrapper.unmount()
    })
  })

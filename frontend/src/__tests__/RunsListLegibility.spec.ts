import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'

const runsResponse: { value: unknown } = { value: null }
const pipelineResponse: { value: unknown } = { value: null }
const pipelineError: { value: unknown } = { value: undefined }

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn((url: string) => {
      if (url === '/api/v1/runs') {
        return Promise.resolve({ data: runsResponse.value, error: undefined })
      }
      if (url === '/api/v1/pipelines') {
        return Promise.resolve({ data: pipelineResponse.value, error: pipelineError.value })
      }
      return Promise.resolve({ data: { items: [], total: 0 }, error: undefined })
    }),
    PUT: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    POST: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    PATCH: vi.fn().mockResolvedValue({ data: null, error: undefined }),
    DELETE: vi.fn().mockResolvedValue({ data: null, error: undefined }),
  },
  getAccessToken: vi.fn().mockReturnValue(`h.${btoa(JSON.stringify({ org_role: 'operator' }))}.s`),
}))

const routerMocks = vi.hoisted(() => ({
  push: vi.fn().mockResolvedValue(undefined),
  replace: vi.fn().mockResolvedValue(undefined),
}))

const routeMocks = vi.hoisted(() => ({
  query: {} as Record<string, unknown>,
}))

vi.mock('vue-router', () => ({
  useRoute: vi.fn(() => ({
    path: '/runs',
    fullPath: '/runs',
    params: {},
    query: routeMocks.query,
    hash: '',
    matched: [],
    name: 'runs-list',
    redirectedFrom: undefined,
    meta: {},
  })),
  useRouter: vi.fn(() => ({
    push: routerMocks.push,
    replace: routerMocks.replace,
    resolve: vi.fn(),
    go: vi.fn(),
    back: vi.fn(),
    forward: vi.fn(),
    beforeEach: vi.fn(),
    afterEach: vi.fn(),
    onError: vi.fn(),
    currentRoute: { value: {} },
    getRoutes: vi.fn(() => []),
    addRoute: vi.fn(),
    removeRoute: vi.fn(),
    hasRoute: vi.fn(() => false),
    isReady: vi.fn().mockResolvedValue(undefined),
    install: vi.fn(),
  })),
  createRouter: vi.fn(),
  createWebHistory: vi.fn(() => ({})),
}))

import RunsListView from '../views/RunsListView.vue'
import FilterBar from '../components/shared/FilterBar.vue'
import AppSelect from '../components/shared/AppSelect.vue'
import { api } from '../lib/api/client'

interface TestRun {
  run_id: string
  pipeline_id: string
  pipeline_name: string | null
  status: string
  trigger_type: string
  queue_priority: number
  capacity?: { active_runs: number; concurrency_limit: number | null; waiting: boolean }
}

function run(overrides: Partial<TestRun> = {}): TestRun {
  return {
    run_id: 'run-1',
    pipeline_id: 'p1',
    pipeline_name: 'Alpha Pipeline',
    status: 'complete',
    trigger_type: 'manual',
    queue_priority: 5,
    ...overrides,
  }
}

function listWith(items: unknown[], opts: { total?: number } = {}) {
  return {
    items,
    total: opts.total ?? items.length,
    page: 1,
    page_size: 20,
    next_cursor: null,
    has_more: false,
  }
}

function setRuns(items: unknown[], opts: { total?: number } = {}) {
  runsResponse.value = listWith(items, opts)
}

function setPipelines(items: Array<{ id: string; name: string }>) {
  pipelineResponse.value = { items, total: items.length }
}

const routerLinkStub = {
  props: ['to'],
  template: '<a :data-to="typeof to === \'string\' ? to : to.path"><slot /></a>',
}

function mountView() {
  return mount(RunsListView, {
    global: {
      stubs: {
        'router-link': routerLinkStub,
      },
    },
  })
}

function runsCalls(): Array<[string, { params: { query: Record<string, unknown> } }]> {
  const mocked = api.GET as unknown as { mock: { calls: Array<[string, { params: { query: Record<string, unknown> } }]> } }
  return mocked.mock.calls.filter((call) => call[0] === '/api/v1/runs')
}

function lastRunsQuery(): Record<string, unknown> {
  const calls = runsCalls()
  return calls[calls.length - 1][1].params.query
}

function groupBySelect(wrapper: ReturnType<typeof mountView>) {
  return wrapper
    .findAllComponents(AppSelect)
    .find((component) => {
      const options = component.props('options') as Array<{ value: string }> | undefined
      return Array.isArray(options) && options.some((option) => option.value === 'none')
    })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  routeMocks.query = {}
  setRuns([])
  setPipelines([])
  pipelineError.value = undefined
})

afterEach(() => {
  vi.useRealTimers()
})

describe('Runs list grouping (FAR-3683)', () => {
  it('groups runs by pipeline by default with per-group active completed and failed counts', async () => {
    setRuns([
      run({ run_id: 'a1', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'running' }),
      run({ run_id: 'a2', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'complete' }),
      run({ run_id: 'a3', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'failed' }),
      run({ run_id: 'b1', pipeline_id: 'p2', pipeline_name: 'Beta', status: 'pending' }),
      run({ run_id: 'b2', pipeline_id: 'p2', pipeline_name: 'Beta', status: 'complete' }),
    ])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const alphaToggle = wrapper.find('[data-testid="runs-list-group-toggle-pipeline:p1"]')
    expect(alphaToggle.exists()).toBe(true)
    expect(alphaToggle.attributes('aria-expanded')).toBe('true')
    expect(alphaToggle.text()).toContain('Alpha')
    expect(wrapper.find('[data-testid="runs-list-group-active-pipeline:p1"]').text()).toContain('1')
    expect(wrapper.find('[data-testid="runs-list-group-completed-pipeline:p1"]').text()).toContain('1')
    expect(wrapper.find('[data-testid="runs-list-group-failed-pipeline:p1"]').text()).toContain('1')
    expect(wrapper.find('[data-testid="runs-list-group-toggle-pipeline:p2"]').text()).toContain('Beta')
    expect(wrapper.find('[data-testid="runs-list-group-active-pipeline:p2"]').text()).toContain('1')
    wrapper.unmount()
  })

  it('collapses and expands a group with aria-expanded and keyboard-activatable button', async () => {
    setRuns([run({ run_id: 'a1', pipeline_id: 'p1', pipeline_name: 'Alpha', status: 'running' })])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const toggle = wrapper.find('[data-testid="runs-list-group-toggle-pipeline:p1"]')
    const panel = wrapper.find('#runs-list-group-panel-pipeline\\:p1')
    expect(panel.exists()).toBe(true)
    expect(toggle.attributes('aria-controls')).toBe('runs-list-group-panel-pipeline:p1')
    expect(panel.attributes('style') ?? '').not.toContain('display: none')

    await toggle.trigger('click')
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(panel.attributes('style') ?? '').toContain('display: none')

    await toggle.trigger('click')
    await nextTick()
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(panel.attributes('style') ?? '').not.toContain('display: none')
    wrapper.unmount()
  })

  it('labels a group for a deleted pipeline instead of rendering a blank header', async () => {
    setRuns([run({ run_id: 'a1', pipeline_id: 'gone', pipeline_name: null, status: 'failed' })])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const toggle = wrapper.find('[data-testid="runs-list-group-toggle-pipeline:gone"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.text()).toContain('(deleted pipeline)')
    wrapper.unmount()
  })

  it('offers grouping by status and by no grouping from the group-by control', async () => {
    setRuns([
      run({ run_id: 'a1', pipeline_id: 'p1', status: 'running' }),
      run({ run_id: 'a2', pipeline_id: 'p2', status: 'failed' }),
      run({ run_id: 'a3', pipeline_id: 'p2', status: 'complete' }),
    ])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const select = groupBySelect(wrapper)
    expect(select).toBeDefined()
    await select!.vm.$emit('update:modelValue', 'status')
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-group-toggle-status:active"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="runs-list-group-toggle-status:completed"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="runs-list-group-toggle-status:failed"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="runs-list-group-toggle-pipeline:p1"]').exists()).toBe(false)
    expect(routerMocks.replace).toHaveBeenCalledWith({ query: { group_by: 'status' } })
    expect(localStorage.getItem('runs-list-filters.group_by')).toBe('status')

    await select!.vm.$emit('update:modelValue', 'none')
    await nextTick()
    expect(wrapper.find('[data-testid="runs-list-group-toggle-status:active"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="runs-list-group-all"]').exists()).toBe(true)
    expect(routerMocks.replace).toHaveBeenLastCalledWith({ query: { group_by: 'none' } })
    wrapper.unmount()
  })
})

describe('Runs list summary header (FAR-3683)', () => {
  it('shows active and total counts plus queue state for the loaded page', async () => {
    setRuns(
      [
        run({ run_id: 'a1', status: 'running' }),
        run({ run_id: 'a2', status: 'pending', capacity: { active_runs: 2, concurrency_limit: 2, waiting: true } }),
        run({ run_id: 'a3', status: 'complete' }),
        run({ run_id: 'a4', status: 'failed' }),
      ],
      { total: 24 },
    )
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const summary = wrapper.find('[data-testid="runs-list-summary"]')
    expect(summary.exists()).toBe(true)
    expect(summary.text()).toContain('On this page:')
    expect(wrapper.find('[data-testid="runs-list-summary-active"]').text()).toBe('2')
    // The total is the loaded page count, labelled against the list-wide total.
    expect(wrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('4')
    expect(summary.text()).toContain('of 24 total')
    expect(wrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('1 waiting for capacity')
    wrapper.unmount()
  })

  it('reports queued runs when none is capacity-blocked and a clear queue otherwise', async () => {
    setRuns([run({ run_id: 'a1', status: 'pending' })])
    const queuedWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(queuedWrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('1 queued')
    // A single-page list shows the plain total label, not "of N total".
    expect(queuedWrapper.find('[data-testid="runs-list-summary"]').text()).not.toContain('of 1 total')
    expect(queuedWrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('1')
    queuedWrapper.unmount()

    setRuns([run({ run_id: 'a1', status: 'complete' })])
    const clearWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(clearWrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('Queue clear')
    clearWrapper.unmount()
  })

  it('scopes active and queue figures to the loaded page while keeping the total list-wide', async () => {
    runsResponse.value = {
      items: [
        run({ run_id: 'p1', status: 'running' }),
        run({ run_id: 'p2', status: 'pending' }),
        run({ run_id: 'p3', status: 'complete' }),
      ],
      total: 24,
      page: 1,
      page_size: 20,
      next_cursor: 'cursor-20',
      has_more: true,
    }
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-summary-active"]').text()).toBe('2')
    expect(wrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('3')
    expect(wrapper.find('[data-testid="runs-list-summary"]').text()).toContain('of 24 total')
    expect(wrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('1 queued')

    // Page 2 carries no active or queued runs, so it reports zero on this page
    // while the total keeps naming the full filtered population honestly.
    runsResponse.value = {
      items: [
        run({ run_id: 'p4', status: 'complete' }),
        run({ run_id: 'p5', status: 'failed' }),
      ],
      total: 24,
      page: 2,
      page_size: 20,
      next_cursor: null,
      has_more: false,
    }
    await wrapper.find('[data-testid="runs-list-next-page"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-summary-active"]').text()).toBe('0')
    expect(wrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('2')
    expect(wrapper.find('[data-testid="runs-list-summary"]').text()).toContain('of 24 total')
    expect(wrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('Queue clear')
    wrapper.unmount()
  })

  it('counts later-page active and capacity-blocked runs when that page is loaded', async () => {
    // Filtered total spans two pages; page 1 is all complete runs.
    runsResponse.value = {
      items: Array.from({ length: 20 }, (_, index) => run({ run_id: `c${index}`, status: 'complete' })),
      total: 24,
      page: 1,
      page_size: 20,
      next_cursor: 'cursor-20',
      has_more: true,
    }
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-summary-active"]').text()).toBe('0')
    expect(wrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('20')
    expect(wrapper.find('[data-testid="runs-list-summary"]').text()).toContain('of 24 total')
    expect(wrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('Queue clear')

    // The active and capacity-blocked runs live on page 2.
    runsResponse.value = {
      items: [
        run({ run_id: 'l1', status: 'running' }),
        run({ run_id: 'l2', status: 'pending', capacity: { active_runs: 2, concurrency_limit: 2, waiting: true } }),
        run({ run_id: 'l3', status: 'complete' }),
        run({ run_id: 'l4', status: 'failed' }),
      ],
      total: 24,
      page: 2,
      page_size: 20,
      next_cursor: null,
      has_more: false,
    }
    await wrapper.find('[data-testid="runs-list-next-page"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-summary-active"]').text()).toBe('2')
    expect(wrapper.find('[data-testid="runs-list-summary-total"]').text()).toBe('4')
    expect(wrapper.find('[data-testid="runs-list-summary"]').text()).toContain('of 24 total')
    expect(wrapper.find('[data-testid="runs-list-summary-queue"]').text()).toContain('1 waiting for capacity')
    wrapper.unmount()
  })
})

describe('Runs list filters and persistence (FAR-3683)', () => {
  it('loads pipeline options and applies the pipeline filter into URL storage and request', async () => {
    setPipelines([
      { id: 'p1', name: 'Alpha Pipeline' },
      { id: 'p2', name: 'Beta Pipeline' },
    ])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const filterBar = wrapper.findComponent(FilterBar)
    const filters = filterBar.props('filters') as Array<{ key: string; options: Array<{ value: string; label: string }> }>
    const pipelineFilter = filters.find((filter) => filter.key === 'pipeline_id')
    expect(pipelineFilter).toBeDefined()
    expect(pipelineFilter!.options).toEqual([
      { value: 'p1', label: 'Alpha Pipeline' },
      { value: 'p2', label: 'Beta Pipeline' },
    ])

    filterBar.vm.$emit('update:filter', 'pipeline_id', 'p2')
    await flushPromises()
    await nextTick()

    expect(lastRunsQuery().pipeline_id).toBe('p2')
    expect(routerMocks.replace).toHaveBeenLastCalledWith({ query: { pipeline_id: 'p2' } })
    expect(localStorage.getItem('runs-list-filters.pipeline_id')).toBe('p2')
    wrapper.unmount()
  })

  it('maps the selected time window to a created_after request param and persists it', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-01-02T12:00:00.000Z')) // nosemgrep: new-date-without-guard
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const filterBar = wrapper.findComponent(FilterBar)
    filterBar.vm.$emit('update:filter', 'time', '24h')
    await flushPromises()
    await nextTick()

    expect(lastRunsQuery().created_after).toBe('2026-01-01T12:00:00.000Z')
    expect(routerMocks.replace).toHaveBeenLastCalledWith({ query: { time: '24h' } })
    expect(localStorage.getItem('runs-list-filters.time')).toBe('24h')
    wrapper.unmount()
  })

  it('restores time pipeline and grouping filters from the URL on mount', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-01-02T12:00:00.000Z')) // nosemgrep: new-date-without-guard
    routeMocks.query = { time: '7d', pipeline_id: 'p9', group_by: 'status' }
    setRuns([run({ run_id: 'a1', status: 'running' })])
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const query = lastRunsQuery()
    expect(query.created_after).toBe('2025-12-26T12:00:00.000Z')
    expect(query.pipeline_id).toBe('p9')
    // URL grouping is applied on mount.
    expect(wrapper.find('[data-testid="runs-list-group-toggle-status:active"]').exists()).toBe(true)
    // The URL filter set is authoritative: no localStorage write is required.
    wrapper.unmount()
  })

  it('restores last-used filters from storage on a bare URL and reflects them in the URL', async () => {
    localStorage.setItem('runs-list-filters.status', 'failed')
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(lastRunsQuery().status).toBe('failed')
    expect(routerMocks.replace).toHaveBeenCalledWith({ query: { status: 'failed' } })
    wrapper.unmount()
  })

  it('lets URL filters win over stored filters', async () => {
    localStorage.setItem('runs-list-filters.status', 'failed')
    routeMocks.query = { status: 'running' }
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(lastRunsQuery().status).toBe('running')
    expect(lastRunsQuery().status).not.toBe('failed')
    wrapper.unmount()
  })

  it('clears every filter from the clear control and reloads the unfiltered list', async () => {
    routeMocks.query = { status: 'failed', time: '24h', pipeline_id: 'p1', search: 'nightly', trigger_type: 'cron' }
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    const clear = wrapper.find('[data-testid="runs-list-clear-filters"]')
    expect(clear.exists()).toBe(true)

    await clear.trigger('click')
    await flushPromises()
    await nextTick()

    const query = lastRunsQuery()
    expect(query.status).toBeUndefined()
    expect(query.created_after).toBeUndefined()
    expect(query.pipeline_id).toBeUndefined()
    expect(query.search).toBeUndefined()
    expect(query.trigger_type).toBeUndefined()
    expect(routerMocks.replace).toHaveBeenLastCalledWith({ query: {} })
    expect(localStorage.getItem('runs-list-filters.status')).toBe('')
    expect(localStorage.getItem('runs-list-filters.time')).toBe('')
    expect(localStorage.getItem('runs-list-filters.pipeline_id')).toBe('')
    wrapper.unmount()
  })

  it('hides the clear control while no filter is active', async () => {
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-clear-filters"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('applies the trigger-type filter into the URL and request', async () => {
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    wrapper.findComponent(FilterBar).vm.$emit('update:filter', 'trigger_type', 'cron')
    await flushPromises()
    await nextTick()

    expect(lastRunsQuery().trigger_type).toBe('cron')
    expect(routerMocks.replace).toHaveBeenLastCalledWith({ query: { trigger_type: 'cron' } })
    wrapper.unmount()
  })

  it('clears a pending debounced search so it cannot refetch the cleared filters', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    await wrapper.find('[data-testid="filter-bar-search"]').setValue('nightly')
    await nextTick()
    const callsBeforeClear = runsCalls().length
    await wrapper.find('[data-testid="runs-list-clear-filters"]').trigger('click')
    await flushPromises()
    await nextTick()
    const callsAfterClear = runsCalls().length

    vi.advanceTimersByTime(400)
    await flushPromises()
    await nextTick()

    expect(wrapper.find('[data-testid="runs-list-clear-filters"]').exists()).toBe(false)
    expect(lastRunsQuery().search).toBeUndefined()
    expect(callsAfterClear).toBeGreaterThan(callsBeforeClear)
    wrapper.unmount()
  })

  it('keeps the runs list usable when the pipeline options read fails or omits items', async () => {
    pipelineError.value = { detail: 'pipelines down' }
    pipelineResponse.value = null
    const errorWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(errorWrapper.find('[data-testid="runs-list-summary"]').exists()).toBe(true)
    errorWrapper.unmount()

    pipelineError.value = undefined
    pipelineResponse.value = null
    const nullDataWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(nullDataWrapper.find('[data-testid="runs-list-summary"]').exists()).toBe(true)
    nullDataWrapper.unmount()

    pipelineResponse.value = { total: 0 }
    routeMocks.query = { pipeline_id: 'p9' }
    const missingItemsWrapper = mountView()
    await flushPromises()
    await nextTick()
    const filterBar = missingItemsWrapper.findComponent(FilterBar)
    const filters = filterBar.props('filters') as Array<{ key: string; options: Array<{ value: string }> }>
    const pipelineFilter = filters.find((filter) => filter.key === 'pipeline_id')
    expect(pipelineFilter!.options).toEqual([{ value: 'p9', label: 'p9' }])
    missingItemsWrapper.unmount()
  })
})

describe('Runs list empty states (FAR-3683)', () => {
  it('distinguishes no runs yet from no runs matching the active filters', async () => {
    const noRunsWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(noRunsWrapper.find('[data-testid="runs-list-empty"]').exists()).toBe(true)
    expect(noRunsWrapper.find('[data-testid="runs-list-no-matches"]').exists()).toBe(false)
    noRunsWrapper.unmount()

    routeMocks.query = { status: 'failed' }
    const noMatchesWrapper = mountView()
    await flushPromises()
    await nextTick()
    expect(noMatchesWrapper.find('[data-testid="runs-list-no-matches"]').exists()).toBe(true)
    expect(noMatchesWrapper.find('[data-testid="runs-list-empty"]').exists()).toBe(false)
    expect(noMatchesWrapper.text()).toContain('No runs match your filters')

    await noMatchesWrapper.find('[data-testid="runs-list-no-matches-clear"]').trigger('click')
    await flushPromises()
    await nextTick()
    expect(noMatchesWrapper.find('[data-testid="runs-list-empty"]').exists()).toBe(true)
    noMatchesWrapper.unmount()
  })
})

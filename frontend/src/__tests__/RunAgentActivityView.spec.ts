import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'

const apiMocks = vi.hoisted(() => ({ get: vi.fn() }))
const routeState = vi.hoisted(() => ({ route: null as null | { params: { id: string } } }))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: apiMocks.get,
  },
}))

vi.mock('vue-router', async () => {
  const { reactive } = await import('vue')
  const route = reactive({ params: { id: 'run-1' } })
  routeState.route = route
  return { useRoute: () => route }
})

import RunAgentActivityView from '../views/RunAgentActivityView.vue'

function section([capture_class, fields, extras]: [string, Record<string, unknown>, Record<string, unknown>?]) {
  return {
    capture_class,
    captured_at: '2026-12-15T09:00:00Z',
    schema_version: '1',
    capture_degraded: false,
    provenance: 'observed',
    fields,
    ...extras,
  }
}

function delta(overrides: Record<string, unknown> = {}) {
  return {
    port: 'tracker',
    adapter_identifier: 'linear',
    adapter_version: '1',
    capability: 'work_item.list',
    requirement: 'optional',
    reason: 'why optional',
    effect: 'what optional means',
    reference: 'binding_snapshot.tracker:linear',
    ...overrides,
  }
}

function activity(overrides: Record<string, unknown> = {}) {
  return {
    run_id: 'run-1',
    capture_scope: 'metadata_and_configuration',
    scope_note: 'Allowlisted metadata and configuration only.',
    capture_degraded: false,
    degraded_capture_count: 0,
    degraded_capture_classes: [],
    configuration_snapshots: [],
    governance_events: [],
    tool_calls: [],
    model_calls: [],
    approvals: [],
    policy_decisions: [],
    capability_deltas: [],
    capability_deltas_unavailable: false,
    ...overrides,
  }
}

const mountedWrappers: VueWrapper[] = []

function mountView() {
  const wrapper = mount(RunAgentActivityView, {
    global: {
      stubs: {
        RouterLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
        'router-link': { props: ['to'], template: '<a :href="to"><slot /></a>' },
      },
    },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length > 0) {
    mountedWrappers.pop()?.unmount()
  }
})

beforeEach(() => {
  vi.clearAllMocks()
  if (routeState.route) {
    routeState.route.params.id = 'run-1'
  }
})

describe('RunAgentActivityView (RUN-02)', () => {
  it('translates every closed provenance class and falls back for unknown values', async () => {
    const provenances = ['observed', 'derived', 'reported', 'attested', 'mystery', null]
    apiMocks.get.mockResolvedValue({
      data: activity({
        governance_events: provenances.map((provenance) => ({
          capture_class: 'governance_event',
          captured_at: '2026-12-15T09:00:00Z',
          schema_version: '1',
          capture_degraded: false,
          provenance,
          fields: {},
        })),
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    const badges = wrapper
      .findAll('[data-testid="agent-activity-record-provenance"]')
      .map((badge) => badge.text())
    expect(badges[0]).toContain('Observed')
    expect(badges[1]).toContain('Derived')
    expect(badges[2]).toContain('Reported')
    expect(badges[3]).toContain('Attested')
    expect(badges[4]).toContain('Unknown provenance')
    expect(badges[4]).not.toContain('mystery')
    expect(badges[5]).toContain('Not recorded')
  })

  it('renders only allowlisted metadata sections with provenance and capture-degraded state', async () => {
    apiMocks.get.mockResolvedValue({
      data: activity({
        capture_degraded: true,
        degraded_capture_count: 1,
        degraded_capture_classes: ['approval'],
        configuration_snapshots: [
          section([
            'configuration_snapshot',
            {
              snapshot_id: 'snap-1',
              node_count: 2,
              execution_origin: 'dispatched',
              detail: { nested: true },
              empty_value: null,
              flag: true,
              missing_value: undefined,
              symbol_value: Symbol('unprintable'),
            },
          ]),
        ],
        governance_events: [
          section(['governance_event', {}]),
          section(['governance_event', { event_id: 'evt-empty' }]),
        ],
        model_calls: [
          {
            capture_class: 'model_call_metadata',
            captured_at: null,
            schema_version: '1',
            capture_degraded: false,
            provenance: 'observed',
          },
        ],
        approvals: [
          section(['approval', {}, { capture_degraded: true, provenance: null, captured_at: null }]),
        ],
        capability_deltas: [
          delta(),
          delta({ port: 'source_host', requirement: 'required', adapter_version: null }),
          delta({ capability: 'ticket.write', requirement: 'unexpected', reference: 'ref-2' }),
          delta({ port: null, adapter_identifier: null, capability: null, requirement: null, reason: null, effect: null, reference: null }),
        ],
      }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    expect(apiMocks.get).toHaveBeenCalledWith('/api/v1/runs/{run_id}/agent-activity', {
      params: { path: { run_id: 'run-1' } },
    })
    expect(wrapper.get('[data-testid="agent-activity-title"]').text()).toContain('Agent activity')
    expect(wrapper.get('[data-testid="agent-activity-title"]').text()).toContain('Check which tools and models this run called, and what it was configured with.')
    expect(wrapper.get('[data-testid="agent-activity-back-to-run"]').attributes('href')).toBe('/runs/run-1')
    expect(wrapper.get('[data-testid="agent-activity-scope"]').text()).toContain('Metadata and configuration only')
    expect(wrapper.get('[data-testid="agent-activity-scope-note"]').text()).toBe('Allowlisted metadata and configuration only.')

    expect(wrapper.get('[data-testid="agent-activity-capture-degraded"]').text()).toContain('Capture degraded')
    expect(wrapper.get('[data-testid="agent-activity-capture-degraded-classes"]').text()).toContain('approval')

    const sections = wrapper.findAll('[data-testid="agent-activity-section"]')
    expect(sections).toHaveLength(6)
    expect(sections[0].text()).toContain('Configuration snapshot')

    const record = sections[0].get('[data-testid="agent-activity-record"]')
    expect(record.text()).toContain('Record 1')
    expect(record.get('[data-testid="agent-activity-record-provenance"]').text()).toContain('Observed')
    expect(record.get('time').attributes('datetime')).toBe('2026-12-15T09:00:00Z')
    const fieldRows = record.findAll('[data-testid="agent-activity-record-field"]')
    expect(fieldRows).toHaveLength(8)
    expect(fieldRows[0].text()).toContain('snapshot_id')
    expect(fieldRows[0].text()).toContain('snap-1')
    expect(fieldRows[1].text()).toContain('2')
    expect(fieldRows[2].text()).toContain('dispatched')
    expect(fieldRows[3].text()).toContain('"nested": true')
    expect(fieldRows[4].text()).toContain('Unavailable')
    expect(fieldRows[5].text()).toContain('true')
    expect(fieldRows[6].text()).toContain('Unavailable')
    expect(fieldRows[7].text()).toContain('Unavailable')

    const governanceRecords = sections[1].findAll('[data-testid="agent-activity-record"]')
    expect(governanceRecords).toHaveLength(2)
    expect(governanceRecords[0].get('[data-testid="agent-activity-record-no-fields"]').text()).toContain('No metadata fields')
    const governanceFields = governanceRecords[1].get('[data-testid="agent-activity-record-fields"]')
    expect(governanceFields.findAll('[data-testid="agent-activity-record-field"]')[0].text()).toContain('evt-empty')

    const modelRecord = sections[3].get('[data-testid="agent-activity-record"]')
    expect(modelRecord.get('[data-testid="agent-activity-record-no-fields"]').text()).toContain('No metadata fields')
    expect(modelRecord.find('time').exists()).toBe(false)

    const approvalRecord = sections[4].get('[data-testid="agent-activity-record"]')
    expect(approvalRecord.get('[data-testid="agent-activity-record-degraded"]').text()).toContain('Capture degraded')
    expect(approvalRecord.get('[data-testid="agent-activity-record-withheld"]').text()).toContain('withheld')
    expect(approvalRecord.get('[data-testid="agent-activity-record-provenance"]').text()).toContain('Not recorded')
    expect(approvalRecord.find('[data-testid="agent-activity-record-fields"]').exists()).toBe(false)
    expect(approvalRecord.find('time').exists()).toBe(false)

    const deltaSection = wrapper.get('[data-testid="agent-activity-capability-deltas"]')
    const deltas = deltaSection.findAll('[data-testid="agent-activity-capability-delta-row"]')
    expect(deltas).toHaveLength(4)
    expect(deltas[0].text()).toContain('Optional')
    expect(deltas[1].text()).toContain('Required')
    expect(deltas[2].text()).toContain('unexpected')
    expect(deltas[3].text()).toContain('—')
    expect(wrapper.text()).not.toContain('See every internals')
  })

  it('uses distinct empty states when no capture records or capability deltas were recorded', async () => {
    const sparse = activity({
      scope_note: '',
      capture_degraded: true,
      configuration_snapshots: undefined,
      capability_deltas: undefined,
      degraded_capture_classes: undefined,
    })
    apiMocks.get.mockResolvedValue({ data: sparse, error: undefined })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="agent-activity-scope-note"]').text()).toContain('Only allowlisted capture records are shown')
    expect(wrapper.get('[data-testid="agent-activity-empty"]').text()).toContain('No allowlisted metadata or configuration records')
    expect(wrapper.get('[data-testid="agent-activity-capture-degraded"]').text()).toContain('Capture degraded')
    expect(wrapper.find('[data-testid="agent-activity-capture-degraded-classes"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="agent-activity-section"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="agent-activity-capability-deltas"]').exists()).toBe(false)
  })

  it('shows an empty capability-deltas note when capture records exist but no deltas were recorded', async () => {
    apiMocks.get.mockResolvedValue({
      data: activity({ configuration_snapshots: [section(['configuration_snapshot', { snapshot_id: 'snap-1' }])] }),
      error: undefined,
    })

    const wrapper = mountView()
    await flushPromises()

    const deltaSection = wrapper.get('[data-testid="agent-activity-capability-deltas"]')
    expect(deltaSection.get('[data-testid="agent-activity-capability-deltas-empty"]').text()).toContain('No capability deltas')
    expect(wrapper.findAll('[data-testid="agent-activity-section-empty"]')).toHaveLength(5)
  })

  it('shows capability deltas as unavailable instead of presenting none recorded', async () => {
    apiMocks.get.mockResolvedValue({ data: activity({ capability_deltas_unavailable: true }), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    const deltaSection = wrapper.get('[data-testid="agent-activity-capability-deltas"]')
    expect(deltaSection.get('[data-testid="agent-activity-capability-deltas-unavailable"]').text()).toContain('unavailable')
    expect(deltaSection.find('[data-testid="agent-activity-capability-deltas-empty"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-activity-empty"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="agent-activity-section"]')).toHaveLength(6)
  })

  it('announces loading through a persistent native output live region', async () => {
    let resolveRequest: (value: unknown) => void = () => {}
    apiMocks.get.mockImplementationOnce(() => new Promise((resolve) => { resolveRequest = resolve }))

    const wrapper = mountView()
    await flushPromises()

    const loading = wrapper.get('[data-testid="agent-activity-loading"]')
    expect(loading.element.tagName).toBe('OUTPUT')
    expect(loading.attributes('role')).toBeUndefined()
    expect(loading.attributes('aria-live')).toBe('polite')
    expect(loading.text()).toContain('Loading agent activity')

    resolveRequest({ data: activity(), error: undefined })
    await flushPromises()

    const afterLoad = wrapper.get('[data-testid="agent-activity-loading"]')
    expect(afterLoad.element.tagName).toBe('OUTPUT')
    expect(afterLoad.text()).toBe('')
    expect(wrapper.find('[data-testid="agent-activity-empty"]').exists()).toBe(true)
  })

  it('renders an unavailable state on an API error and recovers on retry', async () => {
    apiMocks.get
      .mockResolvedValueOnce({ data: null, error: { detail: 'not found' } })
      .mockResolvedValueOnce({ data: activity(), error: undefined })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="agent-activity-error"]').text()).toContain('unavailable')
    await wrapper.get('[data-testid="agent-activity-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-activity-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-activity-empty"]').exists()).toBe(true)
  })

  it('treats a null payload as unavailable and rejects when the request throws', async () => {
    apiMocks.get.mockResolvedValueOnce({ data: null, error: undefined })
    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-activity-error"]').exists()).toBe(true)

    apiMocks.get.mockRejectedValueOnce(new Error('network down'))
    await wrapper.get('[data-testid="agent-activity-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-activity-error"]').exists()).toBe(true)
  })

  it('reports unavailable without fetching when the route carries no run id', async () => {
    if (routeState.route) {
      delete (routeState.route.params as { id?: string }).id
    }

    const wrapper = mountView()
    await flushPromises()

    expect(apiMocks.get).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="agent-activity-error"]').text()).toContain('unavailable')
  })

  it('discards a stale success response when the run changes mid-flight', async () => {
    let resolveFirst: (value: unknown) => void = () => {}
    let resolveSecond: (value: unknown) => void = () => {}
    apiMocks.get
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve }))

    const wrapper = mountView()
    await flushPromises()
    if (routeState.route) routeState.route.params.id = 'run-2'
    await nextTick()
    await flushPromises()

    resolveSecond({
      data: activity({
        configuration_snapshots: [section(['configuration_snapshot', { snapshot_id: 'fresh-snap' }])],
      }),
      error: undefined,
    })
    await flushPromises()
    resolveFirst({
      data: activity({
        configuration_snapshots: [section(['configuration_snapshot', { snapshot_id: 'stale-snap' }])],
      }),
      error: undefined,
    })
    await flushPromises()

    expect(apiMocks.get).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('fresh-snap')
    expect(wrapper.text()).not.toContain('stale-snap')
    expect(wrapper.find('[data-testid="agent-activity-error"]').exists()).toBe(false)
  })

  it('discards a stale rejection when the run changes mid-flight', async () => {
    let rejectFirst: (reason: unknown) => void = () => {}
    apiMocks.get
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFirst = reject }))
      .mockResolvedValueOnce({ data: activity(), error: undefined })

    const wrapper = mountView()
    await flushPromises()
    if (routeState.route) routeState.route.params.id = 'run-2'
    await nextTick()
    await flushPromises()

    rejectFirst(new Error('stale failure'))
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-activity-error"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="agent-activity-loading"]').text()).toBe('')
    expect(wrapper.find('[data-testid="agent-activity-empty"]').exists()).toBe(true)
  })
})

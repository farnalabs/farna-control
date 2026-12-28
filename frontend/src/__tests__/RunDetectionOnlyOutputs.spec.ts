import { describe, it, expect, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import RunDetectionOnlyOutputs from '../components/runs/RunDetectionOnlyOutputs.vue'

const apiMocks = vi.hoisted(() => ({
  detectionOnly: vi.fn(),
}))

vi.mock('@/lib/api/client', () => ({
  api: {
    GET: vi.fn((url: string) => {
      if (url === '/api/v1/runs/{run_id}/detection-only-outputs') return apiMocks.detectionOnly()
      return Promise.resolve({ data: null, error: undefined })
    }),
  },
}))

function output(overrides: Record<string, unknown> = {}) {
  return {
    id: '00000000-0000-0000-0000-0000000000b1',
    run_id: 'run-1',
    source_kind: 'in_harness_hook',
    source_name: 'pre-commit',
    output: { violations: 1 },
    summary: 'Hook reported one finding.',
    author: 'harness-runner',
    provenance_class: 'reported',
    detection_only: true,
    label: 'detection-only',
    recorded_at: '2026-12-19T12:00:00Z',
    ...overrides,
  }
}

function envelope(outputs: Array<Record<string, unknown>>) {
  return {
    run_id: 'run-1',
    detection_only: true,
    label: 'detection-only',
    provenance_class: 'reported',
    disclosure: 'Reported by the runtime or rule projector. Detection-only data; not prevention.',
    outputs,
  }
}

async function mountWith(outputs: Array<Record<string, unknown>>) {
  apiMocks.detectionOnly.mockResolvedValue({ data: envelope(outputs), error: undefined })
  const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  apiMocks.detectionOnly.mockReset()
})

describe('RunDetectionOnlyOutputs (FLOOR-03)', () => {
  it('renders every recorded output with detection-only labels and reported provenance', async () => {
    const wrapper = await mountWith([
      output(),
      output({
        id: '00000000-0000-0000-0000-0000000000b2',
        source_kind: 'projected_rule_file',
        source_name: 'AGENTS.md',
        output: { bytes: 128 },
        summary: 'Projected the repository rules file.',
        author: 'rule-projector',
      }),
    ])

    expect(wrapper.get('[data-testid="run-detection-only-outputs-label"]').text()).toBe('Detection only')
    expect(wrapper.get('[data-testid="run-detection-only-outputs-provenance"]').text()).toBe('Reported')

    const rows = wrapper.findAll('[data-testid="run-detection-only-outputs-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].findAll('td')[0].text()).toBe('In-harness hook')
    expect(rows[0].findAll('td')[1].text()).toBe('pre-commit')
    expect(rows[0].findAll('td')[2].text()).toBe('Detection only')
    expect(rows[0].findAll('td')[3].text()).toBe('Reported')
    expect(rows[0].findAll('td')[4].text()).toBe('harness-runner')
    expect(rows[0].findAll('td')[5].text()).toBe('Hook reported one finding.')
    expect(rows[1].findAll('td')[0].text()).toBe('Projected rule file')
    expect(rows[1].findAll('td')[1].text()).toBe('AGENTS.md')
    expect(rows[1].findAll('td')[2].text()).toBe('Detection only')
    expect(rows[1].findAll('td')[3].text()).toBe('Reported')
    expect(rows[1].findAll('td')[4].text()).toBe('rule-projector')
    expect(wrapper.text()).not.toMatch(/prevents|blocks|enforces/i)
  })

  it('renders the recorded output as summary text when no summary is present', async () => {
    const wrapper = await mountWith([output({ summary: null, output: { violations: 3 } })])

    const row = wrapper.get('[data-testid="run-detection-only-outputs-row"]')
    expect(row.findAll('td')[5].text()).toBe('{"violations":3}')
  })

  it('renders an unknown source kind as the translated unknown label', async () => {
    const wrapper = await mountWith([output({ source_kind: 'policy_hook' })])

    const row = wrapper.get('[data-testid="run-detection-only-outputs-row"]')
    expect(row.findAll('td')[0].text()).toBe('Unknown source')
  })

  it('shows the shared loading skeleton while the fetch is in flight', async () => {
    let resolveRequest: (value: unknown) => void = () => {}
    apiMocks.detectionOnly.mockImplementationOnce(() => new Promise((resolve) => { resolveRequest = resolve }))
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await flushPromises()

    const loading = wrapper.get('[data-testid="run-detection-only-outputs-loading"]')
    expect(loading.find('[aria-busy="true"]').exists()).toBe(true)

    resolveRequest({ data: envelope([output()]), error: undefined })
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-loading"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="run-detection-only-outputs-row"]')).toHaveLength(1)
  })

  it('shows an empty state when no hook or projected rule outputs were recorded', async () => {
    const wrapper = await mountWith([])

    expect(wrapper.get('[data-testid="run-detection-only-outputs-empty"]').text()).toContain('No hook or projected rule outputs')
    expect(wrapper.find('[data-testid="run-detection-only-outputs-table"]').exists()).toBe(false)
  })

  it('tolerates an envelope that omits outputs', async () => {
    apiMocks.detectionOnly.mockResolvedValue({ data: { run_id: 'run-1', label: 'detection-only' }, error: undefined })
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-empty"]').exists()).toBe(true)
  })

  it('renders an unavailable state when the fetch fails and recovers on retry', async () => {
    apiMocks.detectionOnly
      .mockResolvedValueOnce({ data: null, error: { detail: 'not found' } })
      .mockResolvedValueOnce({ data: envelope([output()]), error: undefined })
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-unavailable"]').exists()).toBe(true)
    await wrapper.get('[data-testid="run-detection-only-outputs-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-unavailable"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="run-detection-only-outputs-row"]')).toHaveLength(1)
  })

  it('renders an unavailable state when the request throws', async () => {
    apiMocks.detectionOnly.mockRejectedValue(new Error('network down'))
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-unavailable"]').exists()).toBe(true)
  })

  it('ignores a stale success response when the run changes mid-flight', async () => {
    let resolveFirst: (value: unknown) => void = () => {}
    apiMocks.detectionOnly
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve }))
      .mockResolvedValueOnce({ data: envelope([output({ id: 'row-fresh', source_name: 'fresh-hook' })]), error: undefined })
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await wrapper.setProps({ runId: 'run-2' })
    await flushPromises()

    resolveFirst({ data: envelope([output({ id: 'row-stale', source_name: 'stale-hook' })]), error: undefined })
    await flushPromises()

    const rows = wrapper.findAll('[data-testid="run-detection-only-outputs-row"]')
    expect(rows).toHaveLength(1)
    expect(rows[0].findAll('td')[1].text()).toBe('fresh-hook')
  })

  it('ignores a stale rejection when the run changes mid-flight', async () => {
    let rejectFirst: (reason: unknown) => void = () => {}
    apiMocks.detectionOnly
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFirst = reject }))
      .mockResolvedValueOnce({ data: envelope([output()]), error: undefined })
    const wrapper = mount(RunDetectionOnlyOutputs, { props: { runId: 'run-1' } })
    await wrapper.setProps({ runId: 'run-2' })
    await flushPromises()

    rejectFirst(new Error('stale request failed'))
    await flushPromises()

    expect(wrapper.find('[data-testid="run-detection-only-outputs-unavailable"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detection-only-outputs-loading"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="run-detection-only-outputs-row"]')).toHaveLength(1)
  })
})

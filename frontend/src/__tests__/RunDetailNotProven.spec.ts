import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

describe('RunDetailView - not proven (FAR-2812)', () => {
  it('renders every not proven item the run did not cover or verify', async () => {
    const wrapper = await mountWith(
      baseRun({
        not_proven: [
          'node_output_edge: 1 node-output guardrail bound but none evaluated',
          'run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control',
        ],
      }),
      { outputs_json: null },
    )

    const section = wrapper.find('[data-testid="run-detail-not-proven"]')
    expect(section.exists()).toBe(true)
    expect(section.text()).toContain('Not proven')
    expect(section.text()).toContain('What this run did not cover or verify.')
    const items = section.findAll('[data-testid="run-not-proven-item"]')
    expect(items).toHaveLength(2)
    expect(items[0].text()).toContain('node_output_edge: 1 node-output guardrail bound but none evaluated')
    expect(items[1].text()).toContain(
      'run_classification.delivered_pr_urls: reported by agent; not independently verified by Farna Control',
    )
    expect(section.find('[data-testid="run-not-proven-empty"]').exists()).toBe(false)
  })

  it('renders an explicit empty state when there is nothing to report', async () => {
    const wrapper = await mountWith(baseRun({ not_proven: [] }), { outputs_json: null })

    const section = wrapper.find('[data-testid="run-detail-not-proven"]')
    expect(section.exists()).toBe(true)
    const empty = section.find('[data-testid="run-not-proven-empty"]')
    expect(empty.exists()).toBe(true)
    expect(empty.text()).toContain('Nothing recorded as not proven for this run.')
    expect(section.find('[data-testid="run-not-proven-unavailable"]').exists()).toBe(false)
    expect(section.findAll('[data-testid="run-not-proven-item"]')).toHaveLength(0)
  })

  it('renders an unavailable state when the field is missing rather than claiming nothing', async () => {
    const wrapper = await mountWith(baseRun(), { outputs_json: null })

    const section = wrapper.find('[data-testid="run-detail-not-proven"]')
    expect(section.exists()).toBe(true)
    const unavailable = section.find('[data-testid="run-not-proven-unavailable"]')
    expect(unavailable.exists()).toBe(true)
    expect(unavailable.text()).toContain('Not proven status was not recorded for this run.')
    expect(section.find('[data-testid="run-not-proven-empty"]').exists()).toBe(false)
    expect(section.findAll('[data-testid="run-not-proven-item"]')).toHaveLength(0)
  })
})

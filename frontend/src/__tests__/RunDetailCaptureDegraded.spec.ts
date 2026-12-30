import { describe, it, expect, vi, beforeEach } from 'vitest'

vi.mock('vue-router', async () => (await import('./helpers/runDetailViewApi')).vueRouterMock())
vi.mock('../lib/api/client', async () => (await import('./helpers/runDetailViewApi')).apiClientMock())
vi.mock('../lib/jwt', async () => (await import('./helpers/runDetailViewApi')).jwtMock())

import { baseRun, mountWith, postMock } from './helpers/runDetailViewHarness'

beforeEach(() => {
  vi.clearAllMocks()
  postMock.mockResolvedValue({ data: { run_id: 'test-run-id', status: 'pending' }, error: undefined })
})

describe('RunDetailView - capture degraded (OBS-07)', () => {
  it('shows the capture-degraded marker and never labels the record complete', async () => {
    const wrapper = await mountWith(
      baseRun({
        status: 'complete',
        capture_degraded: true,
        degraded_capture_count: 2,
        degraded_capture_classes: ['approval', 'configuration_snapshot'],
      }),
      { outputs_json: null },
    )

    const marker = wrapper.find('[data-testid="run-detail-capture-degraded"]')
    expect(marker.exists()).toBe(true)
    expect(marker.text()).toContain('Capture degraded')
    expect(marker.text()).toContain('not complete')
    expect(marker.text()).toContain('approval, configuration_snapshot')

    const statusBadge = wrapper.find('[data-testid="run-detail-status-capture-degraded"]')
    expect(statusBadge.exists()).toBe(true)
    expect(statusBadge.text()).toBe('Capture degraded')
    expect(statusBadge.text()).not.toContain('Complete')
    expect(wrapper.find('.badge-status-success').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-status-superseded"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-capture-degraded"]').text()).not.toContain('record is complete')
    wrapper.unmount()
  })

  it('shows the marker without a classes line when no degraded classes are recorded', async () => {
    const wrapper = await mountWith(
      baseRun({ status: 'complete', capture_degraded: true, degraded_capture_classes: [] }),
      { outputs_json: null },
    )

    const marker = wrapper.find('[data-testid="run-detail-capture-degraded"]')
    expect(marker.exists()).toBe(true)
    expect(marker.text()).toContain('not complete')
    expect(wrapper.find('[data-testid="run-detail-capture-degraded-classes"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps the failure status badge visible for a capture-degraded failed run', async () => {
    const wrapper = await mountWith(
      baseRun({ status: 'failed', capture_degraded: true, degraded_capture_classes: ['approval'] }),
      { outputs_json: null },
    )

    const failedBadge = wrapper.find('.badge-status-destructive')
    expect(failedBadge.exists()).toBe(true)
    expect(failedBadge.text()).toContain('failed')
    expect(wrapper.find('[data-testid="run-detail-status-capture-degraded"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('keeps a cancelled status badge visible beside the capture-degraded badge', async () => {
    const wrapper = await mountWith(
      baseRun({ status: 'cancelled', capture_degraded: true }),
      { outputs_json: null },
    )

    const statusBadge = wrapper.find('.badge-status-warning')
    expect(statusBadge.exists()).toBe(true)
    expect(statusBadge.text()).toContain('cancelled')
    expect(wrapper.find('[data-testid="run-detail-status-capture-degraded"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('handles malformed degraded class payloads without rendering a classes line', async () => {
    const nonArray = await mountWith(
      baseRun({ status: 'complete', capture_degraded: true, degraded_capture_classes: 'approval' }),
      { outputs_json: null },
    )
    expect(nonArray.find('[data-testid="run-detail-capture-degraded-classes"]').exists()).toBe(false)
    nonArray.unmount()

    const mixed = await mountWith(
      baseRun({ status: 'complete', capture_degraded: true, degraded_capture_classes: ['approval', 7] }),
      { outputs_json: null },
    )
    const classes = mixed.find('[data-testid="run-detail-capture-degraded-classes"]')
    expect(classes.exists()).toBe(true)
    expect(classes.text()).toContain('approval')
    expect(classes.text()).not.toContain('7')
    mixed.unmount()
  })

  it('marks a capture-degraded complete child run and suppresses its plain complete badge', async () => {
    const wrapper = await mountWith(
      baseRun({
        status: 'complete',
        capture_degraded: false,
        child_runs: [
          { run_id: 'child-degraded', run_number: 3, status: 'complete', pipeline_name: 'Child', capture_degraded: true },
          { run_id: 'child-clean', run_number: 4, status: 'complete', pipeline_name: 'Child', capture_degraded: false },
          { run_id: 'child-failed-degraded', run_number: 5, status: 'failed', pipeline_name: 'Child', capture_degraded: true },
          { run_id: 'child-no-status', run_number: 6, pipeline_name: 'Child' },
        ],
      }),
      { outputs_json: null },
    )

    const childRows = wrapper.find('[data-testid="run-detail-child-runs"]').findAll('div.flex.flex-wrap.items-center.gap-2.text-xs')
    expect(childRows).toHaveLength(4)
    expect(childRows[0].text()).toContain('Capture degraded')
    expect(childRows[0].text()).not.toContain('complete')
    expect(childRows[1].text()).toContain('complete')
    expect(childRows[1].text()).not.toContain('Capture degraded')
    expect(childRows[2].text()).toContain('failed')
    expect(childRows[2].text()).toContain('Capture degraded')
    expect(childRows[3].text()).toContain('—')
    wrapper.unmount()
  })

  it('renders no capture-degraded marker for a clean run', async () => {
    const wrapper = await mountWith(baseRun({ status: 'complete', capture_degraded: false }), { outputs_json: null })

    expect(wrapper.find('[data-testid="run-detail-capture-degraded"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="run-detail-status-capture-degraded"]').exists()).toBe(false)
    wrapper.unmount()
  })
})

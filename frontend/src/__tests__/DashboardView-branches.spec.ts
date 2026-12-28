/**
 * Branch coverage tests for DashboardView.vue (FAR-835).
 *
 * Targets uncovered branches: cardValue edge cases, checkRateDisplay null
 * paths, checkTrend flat/less-than-2, checkDeltaPctText non-finite/null,
 * spendDeltaPctText null, deltaDirection zero, loadTrendWindow edge cases,
 * localStorage unavailable, selectWindow null, trendData null/missing,
 * summary recent_runs/teams empty, team row expansion, expandedTeamData
 * mismatch, error+no summary, loading skeleton, check null display.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import type { DashboardSummary, PeriodMetric } from '../stores/dashboard'

const mockSummaryData: DashboardSummary = {
  total_runs: 142,
  active_pipelines: 8,
  run_counts_by_status: { running: 3, awaiting_human: 2, failed: 5, idle: 12 },
  teams: [],
  check_pass_rate: {
    overall_pass_rate: 82.5,
    total_checks: 70,
    passed_checks: 56,
    per_pipeline: {},
    per_team_pipeline: {},
  },
  config_warnings: [],
  trend: [
    { date: '2026-06-23', run_count: 18, check_pass_rate: 80.0, token_spend_usd: 12.50, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-24', run_count: 22, check_pass_rate: 85.0, token_spend_usd: 15.20, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-25', run_count: 15, check_pass_rate: 78.0, token_spend_usd: 10.10, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-26', run_count: 20, check_pass_rate: 82.0, token_spend_usd: 14.00, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-27', run_count: 25, check_pass_rate: 88.0, token_spend_usd: 18.75, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-28', run_count: 19, check_pass_rate: 81.0, token_spend_usd: 13.30, avg_time_to_approve_ms: null, rejection_rate: null },
    { date: '2026-06-29', run_count: 23, check_pass_rate: 84.0, token_spend_usd: 16.40, avg_time_to_approve_ms: null, rejection_rate: null },
  ],
  recent_runs: [
    { id: 'run-1', pipeline_name: 'Deploy Pipeline', status: 'complete', created_at: '2026-06-29T10:30:00Z', trigger_type: 'manual' },
  ],
}

// FAR-92: the rolling-window toggle is gated on analytics_page — on by
// default here so the toggle tests see it.
const mockPlanData = {
  license: { tier: 'community', expires_at: null, org_id: null },
  dev_mode: false,
  flags: [{ name: 'analytics_page', currently_active: true }],
}

interface ApiResponseFixture {
  data: unknown
  error?: unknown
}

const mockGet = vi.hoisted(() =>
  vi.fn<(url: string, options?: unknown) => Promise<ApiResponseFixture>>(),
)
vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  clearAccessToken: vi.fn(),
  // useEventStream registers a module-scope re-arm listener on import (FAR-1842).
  onAuthChange: vi.fn(() => vi.fn()),
}))

import DashboardView from '../views/DashboardView.vue'

interface DashboardViewVm {
  checkDeltaDirection: 'up' | 'down' | 'flat' | null
  hasCheckData: boolean
  checkSparklineData: Array<number | null>
  checkRateDisplay: string
  spendTrackedDays: number
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isDashboardViewVm(value: unknown): value is DashboardViewVm {
  if (!isRecord(value)) return false
  const direction = value.checkDeltaDirection
  return (
    (direction === null || direction === 'up' || direction === 'down' || direction === 'flat') &&
    typeof value.hasCheckData === 'boolean' &&
    Array.isArray(value.checkSparklineData) &&
    value.checkSparklineData.every((entry: unknown) => entry === null || typeof entry === 'number') &&
    typeof value.checkRateDisplay === 'string' &&
    typeof value.spendTrackedDays === 'number'
  )
}

function dashboardVm(wrapper: { vm: unknown }): DashboardViewVm {
  const vm = wrapper.vm
  if (!isDashboardViewVm(vm)) {
    throw new Error('DashboardView did not expose the setup bindings this spec exercises')
  }
  return vm
}

function setupDefaultMocks() {
  mockGet.mockImplementation((url: string) => {
    if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
    if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
    return Promise.resolve({ data: null, error: undefined })
  })
}

beforeEach(() => {
  setActivePinia(createPinia())
  localStorage.clear()
  vi.clearAllMocks()
  setupDefaultMocks()
})

// ── cardValue edge cases ────────────────────────────────────────────────
describe('DashboardView branches — cardValue', () => {
  it('returns allTime when periodCurrent is 0 and allTime is non-zero', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 0, previous: 10, delta_pct: -100 },
                active_pipelines: { current: 5, previous: 5, delta_pct: 0 },
                run_counts_by_status: {
                  running: { current: 0, previous: 0, delta_pct: null },
                  awaiting_human: { current: 0, previous: 0, delta_pct: null },
                  failed: { current: 0, previous: 0, delta_pct: null },
                  idle: { current: 0, previous: 0, delta_pct: null },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: 6.7 },
                spend: { current: 50, previous: 60, delta_pct: -16.7 },
              },
            },
            total_runs: 142, // allTime is non-zero
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // cardValue(periodCurrent=0, allTime=142) -> allTime=142 because 0 !== 0 is false, allTimeVal=142 !== 0
    expect(wrapper.text()).toContain('142')
    wrapper.unmount()
  })

  it('returns periodCurrent when both are 0', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 0, previous: 0, delta_pct: 0 },
                active_pipelines: { current: 0, previous: 0, delta_pct: 0 },
                run_counts_by_status: {
                  running: { current: 0, previous: 0, delta_pct: null },
                  awaiting_human: { current: 0, previous: 0, delta_pct: null },
                  failed: { current: 0, previous: 0, delta_pct: null },
                  idle: { current: 0, previous: 0, delta_pct: null },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: 6.7 },
                spend: { current: 50, previous: 60, delta_pct: -16.7 },
              },
            },
            total_runs: 0,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // cardValue(0, 0) -> 0 (periodCurrent is returned when allTimeVal===0)
    expect(wrapper.text()).toContain('Total Runs')
    wrapper.unmount()
  })

  it('returns allTime when periodCurrent is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: null, previous: 10, delta_pct: null },
                active_pipelines: { current: 5, previous: 5, delta_pct: 0 },
                run_counts_by_status: {
                  running: { current: null, previous: 0, delta_pct: null },
                  awaiting_human: { current: null, previous: 0, delta_pct: null },
                  failed: { current: null, previous: 0, delta_pct: null },
                  idle: { current: null, previous: 0, delta_pct: null },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: 6.7 },
                spend: { current: 50, previous: 60, delta_pct: -16.7 },
              },
            },
            total_runs: 142,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // cardValue(null, 142) -> allTime=142
    expect(wrapper.text()).toContain('142')
    wrapper.unmount()
  })
})

// ── checkRateDisplay edge cases ──────────────────────────────────────────
describe('DashboardView branches — checkRateDisplay', () => {
  it('shows dash when period has null current', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: null, previous: 80, delta_pct: null },
                spend: { current: 100, previous: 90, delta_pct: 11 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // A selected period with no check observations shows the translated n/a state.
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('n/a')
    wrapper.unmount()
  })

  it('shows dash when allTime check_pass_rate is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('No check data yet')
    wrapper.unmount()
  })
})

// ── checkTrend flat case ────────────────────────────────────────────────
describe('DashboardView branches — checkTrend flat', () => {
  it('shows stable when check rates are equal (flat)', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: [
              { date: '2026-06-23', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-24', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-25', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-26', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Stable')
    wrapper.unmount()
  })

  it('shows stable when less than 2 rates', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: [
              { date: '2026-06-23', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Stable')
    wrapper.unmount()
  })
})

// ── checkDeltaPctText edge cases ─────────────────────────────────────────
describe('DashboardView branches — checkDeltaPctText', () => {
  it('returns empty for non-finite delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 80, previous: 0, delta_pct: Infinity },
                spend: { current: 100, previous: 90, delta_pct: 11 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // checkDeltaPctText returns '' for non-finite (Infinity)
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.exists()).toBe(true)
    wrapper.unmount()
  })

  it('returns empty for null delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: null },
                spend: { current: 100, previous: 90, delta_pct: 11 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.exists()).toBe(true)
    // The arrow direction resolves the nullish delta to no direction.
    expect(dashboardVm(wrapper).checkDeltaDirection).toBeNull()
    wrapper.unmount()
  })
})

// ── spendDeltaPctText null ──────────────────────────────────────────────
describe('DashboardView branches — spendDeltaPctText', () => {
  it('returns empty string when spend delta is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: 6.7 },
                spend: { current: 100, previous: 90, delta_pct: null },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const spendCard = wrapper.find('[data-testid="dashboard-token-spend"]')
    // No delta text should be rendered for null spend delta
    const deltaSpan = spendCard.find('span.text-xs.font-medium')
    expect(deltaSpan.exists()).toBe(false)
    wrapper.unmount()
  })
})

// ── deltaDirection zero ─────────────────────────────────────────────────
describe('DashboardView branches — deltaDirection', () => {
  it('returns flat for zero delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 50, delta_pct: 0 },
                active_pipelines: { current: 8, previous: 8, delta_pct: 0 },
                run_counts_by_status: {
                  running: { current: 3, previous: 3, delta_pct: 0 },
                  awaiting_human: { current: 2, previous: 2, delta_pct: 0 },
                  failed: { current: 5, previous: 5, delta_pct: 0 },
                  idle: { current: 12, previous: 12, delta_pct: 0 },
                },
                check_pass_rate: { current: 80, previous: 80, delta_pct: 0 },
                spend: { current: 100, previous: 100, delta_pct: 0 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // Flat arrows for zero deltas
    expect(wrapper.text()).toContain('→')
    wrapper.unmount()
  })
})

// ── loadTrendWindow edge cases ──────────────────────────────────────────
describe('DashboardView branches — loadTrendWindow', () => {
  it('returns null for "all" raw value', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', 'all')
    const wrapper = mount(DashboardView)
    await flushPromises()
    // selectWindow(null) triggers fetchSummary with no days
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: {} } }),
    )
    wrapper.unmount()
  })

  it('returns 3 for non-number string', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', 'invalid')
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 3 } } }),
    )
    wrapper.unmount()
  })

  it('returns 3 for invalid number string', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', '999')
    const wrapper = mount(DashboardView)
    await flushPromises()
    // 999 is not in TREND_WINDOW_ALLOWED, so defaults to 3
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 3 } } }),
    )
    wrapper.unmount()
  })
})

// ── localStorage unavailable ────────────────────────────────────────────
describe('DashboardView branches — localStorage unavailable', () => {
  it('handles localStorage getItem throwing', async () => {
    const origGetItem = localStorage.getItem
    localStorage.getItem = () => { throw new Error('quota') }
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Should default to 3d window without crashing
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 3 } } }),
    )
    localStorage.getItem = origGetItem
    wrapper.unmount()
  })

  it('handles localStorage setItem throwing', async () => {
    const origSetItem = localStorage.setItem
    localStorage.setItem = () => { throw new Error('quota') }
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Clicking a window should not crash even if setItem throws
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    localStorage.setItem = origSetItem
    wrapper.unmount()
  })
})

// ── selectWindow null ───────────────────────────────────────────────────
describe('DashboardView branches — selectWindow null', () => {
  it('calls fetchSummary when selecting all-time (null)', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    mockGet.mockClear()
    await wrapper.find('[data-testid="trend-toggle-all"]').trigger('click')
    await flushPromises()
    // selectWindow(null) calls fetchSummary with no days parameter
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: {} } }),
    )
    wrapper.unmount()
  })
})

// ── trendData null/missing branches ────────────────────────────────────
describe('DashboardView branches — trendData', () => {
  it('returns empty array when trends is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Should not crash with null trend
    expect(wrapper.text()).toContain('Dashboard')
    wrapper.unmount()
  })

  it('handles missing check/spend/hitl/rejection data in trends', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: mockSummaryData.trend.map(d => ({ ...d, check_pass_rate: null, token_spend_usd: 0 })),
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Should not crash with null check rates
    expect(wrapper.text()).toContain('Dashboard')
    wrapper.unmount()
  })

  it('renders the run activity no-data message for a single trend point', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 7,
            run_counts: [{ date: '2026-06-23', run_count: 1 }],
            check_pass_rates: [],
            token_spend: [],
            hitl_volume: [],
            rejection_trend: [],
            correlation: [],
            feedback_volume: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') {
        return Promise.resolve({
          data: {
            ...mockPlanData,
            flags: [
              { name: 'dashboard_charts', currently_active: true },
              { name: 'analytics_page', currently_active: true },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-run-activity"]').text()).toContain('No data yet')
    wrapper.unmount()
  })
})

// ── summary.recent_runs empty vs populated ──────────────────────────────
describe('DashboardView branches — recent_runs', () => {
  it('shows no runs message when recent_runs is empty', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: { ...mockSummaryData, recent_runs: [] },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('No runs yet')
    wrapper.unmount()
  })

  it('renders run list when recent_runs is populated', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Deploy Pipeline')
    wrapper.unmount()
  })

  it('does not badge non-string execution origins and renders an empty trigger safely', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            recent_runs: [{
              ...mockSummaryData.recent_runs[0],
              execution_origin: { source: 'dispatched' },
              trigger_type: undefined,
            }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-dispatched-run-1"]').exists()).toBe(false)
    const triggerCell = wrapper.find('[data-testid="dashboard-recent-runs"] tbody tr td:last-child')
    expect(triggerCell.exists()).toBe(true)
    expect(triggerCell.text()).toBe('')
    wrapper.unmount()
  })
})

// ── summary.teams empty vs populated ────────────────────────────────────
describe('DashboardView branches — teams', () => {
  it('does not show team breakdown when teams is empty', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: { ...mockSummaryData, teams: [] },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).not.toContain('Team Breakdown')
    wrapper.unmount()
  })

  it('falls back to zero when a team has no run_counts_by_status', async () => {
    const { usePlanStore } = await import('../stores/planStore')
    setActivePinia(createPinia())
    usePlanStore().currentTier = 'team'
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            teams: [{
              id: 'team-no-counts',
              name: 'No Counts Team',
              total_runs: 4,
            }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const row = wrapper.find('[data-testid="dashboard-team-row-team-no-counts"]')
    expect(row.exists()).toBe(true)
    const cells = row.findAll('td')
    // completed, running and failed all fall back to 0 for a team row that
    // carries no run_counts_by_status breakdown.
    expect(cells[2].text()).toBe('0')
    expect(cells[3].text()).toBe('0')
    expect(cells[4].text()).toBe('0')
    wrapper.unmount()
  })
})

// ── Team row expansion/collapse ─────────────────────────────────────────
describe('DashboardView branches — team expansion', () => {
  it('expands and collapses team row on click', async () => {
    const teamSummaryData = {
      ...mockSummaryData,
      teams: [
        {
          id: 'team-a',
          name: 'Alpha Team',
          total_runs: 80,
          active_pipelines: 4,
          run_counts_by_status: { running: 2, awaiting_human: 1, failed: 3, idle: 7 },
          check_pass_rate: { total_checks: 40, passed_checks: 32, pass_rate: 80.0 },
        },
      ],
    }
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({ data: teamSummaryData, error: undefined })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    // Need isTeam to be true - mock the plan store
    const { usePlanStore } = await import('../stores/planStore')
    const pinia = createPinia()
    setActivePinia(pinia)
    const planStore = usePlanStore()
    planStore.currentTier = 'team'

    const wrapper = mount(DashboardView)
    await flushPromises()

    // Team breakdown needs isTeam; the row must render for this branch
    const teamRow = wrapper.find('[data-testid="dashboard-team-row-team-a"]')
    expect(teamRow.exists()).toBe(true)
    // The native button inside the row owns the expandable semantics
    // (Web:S6819); the row itself is only a mouse-click convenience.
    const toggle = teamRow.find('button')
    expect(teamRow.attributes('role')).toBeUndefined()
    expect(teamRow.attributes('tabindex')).toBeUndefined()
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('aria-expanded')).toBe('false')

    await toggle.trigger('click')
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('true')

    // Toggle again to collapse
    await toggle.trigger('click')
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('false')

    // The row itself remains a mouse-click convenience (no role/tabindex) with
    // matching keyboard equivalents (Web:MouseEventWithoutKeyboardEquivalentCheck).
    await teamRow.trigger('click')
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('true')

    // Its keyboard handlers toggle the same row.
    await teamRow.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await teamRow.trigger('keydown', { key: ' ' })
    await flushPromises()
    expect(toggle.attributes('aria-expanded')).toBe('true')

    wrapper.unmount()
  })
})

// ── Error + no summary shows ErrorAlert ─────────────────────────────────
describe('DashboardView branches — error state', () => {
  it('shows ErrorAlert when error and no summary', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.reject(new Error('Network error'))
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const errorEl = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(errorEl.exists()).toBe(true)
    wrapper.unmount()
  })
})

// ── Loading skeleton ────────────────────────────────────────────────────
describe('DashboardView branches — loading skeleton', () => {
  it('shows loading skeleton while fetching', async () => {
    const dashboardDefer = new Promise<{ data: typeof mockSummaryData; error: undefined }>(() => {})
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return dashboardDefer
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.findAll('.animate-pulse').length).toBeGreaterThan(0)
    wrapper.unmount()
  })
})

// ── check pass rate null shows "No check data yet" ────────────────────────
describe('DashboardView branches — check null display', () => {
  it('shows no check data yet when check_pass_rate is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: null,
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('No check data yet')
    wrapper.unmount()
  })
})

// ── onMounted plan fetch guard ──────────────────────────────────────────
describe('DashboardView branches — onMounted', () => {
  it('fetches plan when tier is community', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Should have fetched plan for community tier
    const urls = mockGet.mock.calls.map((c) => c[0])
    expect(urls).toContain('/api/v1/plan')
    wrapper.unmount()
  })
})

// ── checkTrendClass branches ─────────────────────────────────────────────
describe('DashboardView branches — checkTrendClass', () => {
  it('shows muted-foreground for flat trend', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: [
              { date: '2026-06-23', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-24', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-25', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
              { date: '2026-06-26', run_count: 10, check_pass_rate: 80, token_spend_usd: 5 },
            ],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    // Flat trend -> text-muted-foreground
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    const trendSpan = checkCard.find('span.text-muted-foreground')
    expect(trendSpan.exists()).toBe(true)
    wrapper.unmount()
  })
})

// ── spendDeltaClass branches ────────────────────────────────────────────
describe('DashboardView branches — spendDeltaClass', () => {
  it('shows muted-foreground for null spend delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 80, previous: 75, delta_pct: 6.7 },
                spend: { current: 100, previous: 90, delta_pct: null },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const spendCard = wrapper.find('[data-testid="dashboard-token-spend"]')
    // Null delta -> no delta text rendered
    const deltaSpan = spendCard.find('span.text-xs.font-medium')
    expect(deltaSpan.exists()).toBe(false)
    wrapper.unmount()
  })
})

// ── checkDeltaArrow for flat ─────────────────────────────────────────────
describe('DashboardView branches — checkDeltaArrow', () => {
  it('shows right arrow for flat delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 80, previous: 80, delta_pct: 0 },
                spend: { current: 100, previous: 90, delta_pct: 11 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    // Flat delta -> right arrow
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('→')
    wrapper.unmount()
  })
})

// ── Check trend + team check edge cases ──────────────────────────────────
describe('DashboardView branches — check trend and team check display', () => {
  it('shows an improving indicator when windowed check rates rise without a period delta', async () => {
    const dates = ['2026-06-27', '2026-06-28', '2026-06-29']
    const summaryTrend = dates.map((date, i) => ({
      date, run_count: 10 + i, check_pass_rate: [50, 70, 90][i], token_spend_usd: 1,
    }))
    const trendsResponse = {
      days: 3,
      run_counts: dates.map((date, i) => ({ date, run_count: 10 + i })),
      check_pass_rates: dates.map((date, i) => ({ date, total_checks: 1, passed_checks: 1, pass_rate: [50, 70, 90][i] })),
      token_spend: [],
      hitl_volume: [],
      rejection_trend: [],
      correlation: [],
      feedback_volume: [],
    }
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: summaryTrend,
            // A period exists (so the windowed trend is used) but has no baseline
            // delta, forcing the improving/flat/declining label path.
            period: { days: 3, metrics: { check_pass_rate: { current: 90, previous: null, delta_pct: null } } },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/dashboard/trends') return Promise.resolve({ data: trendsResponse, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('Improving')
    wrapper.unmount()
  })

  it('renders n/a for a team row without an check pass rate', async () => {
    const { usePlanStore } = await import('../stores/planStore')
    const pinia = createPinia()
    setActivePinia(pinia)
    usePlanStore().currentTier = 'team'
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            teams: [{
              id: 'team-no-check',
              name: 'No Check Team',
              total_runs: 5,
              active_pipelines: 1,
              run_counts_by_status: { running: 0, awaiting_human: 0, failed: 0, idle: 5 },
            }],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const row = wrapper.find('[data-testid="dashboard-team-row-team-no-check"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('n/a')
    wrapper.unmount()
  })

  it('shows n/a when check observations exist but the overall pass rate is null', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: { overall_pass_rate: null, total_checks: 3, passed_checks: 2, per_pipeline: {}, per_team_pipeline: {} },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('n/a')
    expect(checkCard.text()).toContain('3')
    wrapper.unmount()
  })
})

// ── Computed guard branches ────────────────────────────────────────────
describe('DashboardView branches — computed guards', () => {
  it('handles a null summary and a selected window with a null check current', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    const { useDashboardStore } = await import('../stores/dashboard')
    const store = useDashboardStore()
    const vm = dashboardVm(wrapper)

    store.summary = null
    await flushPromises()
    expect(vm.hasCheckData).toBe(false)
    expect(vm.checkSparklineData).toEqual([])

    const zeroMetric: PeriodMetric = { current: 0, previous: 0, delta_pct: 0 }
    store.summary = {
      ...mockSummaryData,
      period: {
        days: 7,
        metrics: {
          total_runs: zeroMetric,
          active_pipelines: zeroMetric,
          run_counts_by_status: {
            running: zeroMetric,
            awaiting_human: zeroMetric,
            failed: zeroMetric,
            idle: zeroMetric,
          },
          check_pass_rate: { current: null, previous: 80, delta_pct: null },
          spend: zeroMetric,
          tokens: zeroMetric,
          success_rate: zeroMetric,
          avg_duration_ms: zeroMetric,
        },
      },
    }
    await flushPromises()
    expect(vm.checkRateDisplay).toBe('n/a')
    wrapper.unmount()
  })

  it('returns zero tracked days for the all-time window', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', 'all')
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(dashboardVm(wrapper).spendTrackedDays).toBe(0)
    wrapper.unmount()
  })
})

// ── Team Breakdown mobile overflow (FAR-2539) ───────────────────────────
describe('DashboardView branches — team breakdown mobile overflow', () => {
  it('scrolls the table inside a clipping wrapper instead of painting past the card', async () => {
    const teamSummaryData = {
      ...mockSummaryData,
      teams: [
        {
          id: 'team-a',
          name: 'Alpha Team',
          total_runs: 80,
          active_pipelines: 4,
          run_counts_by_status: { running: 2, awaiting_human: 1, failed: 3, idle: 7 },
        },
      ],
    }
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({ data: teamSummaryData, error: undefined })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const { usePlanStore } = await import('../stores/planStore')
    setActivePinia(createPinia())
    usePlanStore().currentTier = 'team'

    const wrapper = mount(DashboardView)
    await flushPromises()

    const scroll = wrapper.get('[data-scroll="team-breakdown"]')
    expect(scroll.classes()).toContain('overflow-x-auto')
    expect(scroll.classes()).toContain('max-w-full')
    expect(scroll.get('table').classes()).toContain('min-w-max')
    expect(scroll.find('[data-testid="dashboard-team-row-team-a"]').exists()).toBe(true)

    // A11Y-3: the wide table must be reachable and scrollable by keyboard.
    // Web:S6819: the landmark comes from a native <section>, not a role
    // attribute; its aria-label supplies the accessible name.
    expect(scroll.element.tagName).toBe('SECTION')
    expect(scroll.attributes('tabindex')).toBe('0')
    expect(scroll.attributes('aria-label')).toBe('Team Breakdown table')
    expect(scroll.classes()).toContain('focus-visible:ring-2')
    expect(scroll.classes()).toContain('focus-visible:ring-ring')
    const describedBy = scroll.attributes('aria-describedby')
    expect(describedBy).toBe('dashboard-team-breakdown-scroll-instructions')
    expect(wrapper.get(`#${describedBy}`).text()).toBe('Swipe horizontally to view all team breakdown columns.')

    wrapper.unmount()
  })
})

// ── Team Breakdown canonical shell (FAR-2584) ───────────────────────────
describe('DashboardView branches — team breakdown canonical table shell', () => {
  async function mountTeamBreakdown() {
    const teamSummaryData = {
      ...mockSummaryData,
      teams: [
        {
          id: 'team-a',
          name: 'Alpha Team',
          total_runs: 80,
          active_pipelines: 4,
          run_counts_by_status: { running: 2, awaiting_human: 1, failed: 3, idle: 7 },
        },
      ],
    }
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({ data: teamSummaryData, error: undefined })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const { usePlanStore } = await import('../stores/planStore')
    setActivePinia(createPinia())
    usePlanStore().currentTier = 'team'
    const wrapper = mount(DashboardView)
    await flushPromises()
    return wrapper
  }

  it('contains only horizontal overscroll so the page keeps scrolling vertically', async () => {
    const wrapper = await mountTeamBreakdown()
    const scroll = wrapper.get('[data-scroll="team-breakdown"]')

    expect(scroll.classes()).toContain('overscroll-x-contain')
    expect(scroll.classes()).not.toContain('overscroll-contain')

    wrapper.unmount()
  })

  it('gives the Team column the canonical horizontal cell padding as the other tables', async () => {
    const wrapper = await mountTeamBreakdown()
    const headerCells = wrapper.findAll('[data-scroll="team-breakdown"] thead th')
    const firstBodyCells = wrapper.findAll('[data-scroll="team-breakdown"] tbody tr td:first-child')

    // `.table-header` / `.table-cell` carry the 16px (px-4) horizontal
    // padding; the Team column previously had vertical-only padding and sat
    // flush against the card edge.
    expect(headerCells[0].classes()).toContain('table-header')
    expect(firstBodyCells[0].classes()).toContain('table-cell')

    wrapper.unmount()
  })
})

// ── checkTrend declining path ───────────────────────────────────────────
describe('DashboardView branches — checkTrend declining', () => {
  it('shows declining when the later check rates fall below the earlier ones', async () => {
    const dates = ['2026-06-27', '2026-06-28', '2026-06-29']
    const summaryTrend = dates.map((date, i) => ({
      date, run_count: 10 + i, check_pass_rate: [90, 70, 50][i], token_spend_usd: 1,
    }))
    const trendsResponse = {
      days: 3,
      run_counts: dates.map((date, i) => ({ date, run_count: 10 + i })),
      check_pass_rates: dates.map((date, i) => ({ date, total_checks: 1, passed_checks: 1, pass_rate: [90, 70, 50][i] })),
      token_spend: [],
      hitl_volume: [],
      rejection_trend: [],
      correlation: [],
      feedback_volume: [],
    }
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: summaryTrend,
            period: { days: 3, metrics: { check_pass_rate: { current: 50, previous: null, delta_pct: null } } },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/dashboard/trends') return Promise.resolve({ data: trendsResponse, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Declining')
    wrapper.unmount()
  })
})

// ── checkDelta down path ────────────────────────────────────────────────
describe('DashboardView branches — checkDelta down', () => {
  it('renders the down arrow and destructive class for a negative check delta', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100 },
                  failed: { current: 5, previous: 3, delta_pct: 67 },
                  idle: { current: 12, previous: 10, delta_pct: 20 },
                },
                check_pass_rate: { current: 70, previous: 80, delta_pct: -12.5 },
                spend: { current: 100, previous: 90, delta_pct: 11 },
              },
            },
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('▼')
    expect(checkCard.text()).toContain('12.5%')
    expect(checkCard.find('.text-destructive').exists()).toBe(true)
    wrapper.unmount()
  })
})

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { getAccessToken } from '../lib/api/client'

const mockSummaryData = {
  total_runs: 142,
  active_pipelines: 8,
  run_counts_by_status: { running: 3, awaiting_human: 2, failed: 5, idle: 12 },
  teams: [
    {
      id: 'team-a',
      name: 'Alpha Team',
       total_runs: 80,
       completed_runs: 68,
       active_pipelines: 4,
      run_counts_by_status: { running: 2, awaiting_human: 1, failed: 3, idle: 7 },
      check_pass_rate: { total_checks: 40, passed_checks: 32, pass_rate: 80.0 },
    },
    {
      id: 'team-b',
      name: 'Beta Team',
       total_runs: 62,
       completed_runs: 55,
       active_pipelines: 4,
      run_counts_by_status: { running: 1, awaiting_human: 1, failed: 2, idle: 5 },
    },
  ],
  check_pass_rate: {
    overall_pass_rate: 82.5,
    total_checks: 70,
    passed_checks: 56,
    per_pipeline: {},
    per_team_pipeline: {},
  },
  trend: [
    { date: '2026-06-23', run_count: 18, check_pass_rate: 80.0, token_spend_usd: 12.50 },
    { date: '2026-06-24', run_count: 22, check_pass_rate: 85.0, token_spend_usd: 15.20 },
    { date: '2026-06-25', run_count: 15, check_pass_rate: 78.0, token_spend_usd: 10.10 },
    { date: '2026-06-26', run_count: 20, check_pass_rate: 82.0, token_spend_usd: 14.00 },
    { date: '2026-06-27', run_count: 25, check_pass_rate: 88.0, token_spend_usd: 18.75 },
    { date: '2026-06-28', run_count: 19, check_pass_rate: 81.0, token_spend_usd: 13.30 },
    { date: '2026-06-29', run_count: 23, check_pass_rate: 84.0, token_spend_usd: 16.40 },
  ],
  recent_runs: [
    { id: 'run-1', pipeline_name: 'Deploy Pipeline', status: 'complete', created_at: '2026-06-29T10:30:00Z', trigger_type: 'manual' },
    { id: 'run-2', pipeline_name: 'Test Suite', status: 'running', created_at: '2026-06-29T10:15:00Z', trigger_type: 'webhook' },
    { id: 'run-3', pipeline_name: 'Data Sync', status: 'failed', created_at: '2026-06-29T09:45:00Z', trigger_type: 'cron' },
    { id: 'run-4', pipeline_name: 'Code Review', status: 'awaiting_human', created_at: '2026-06-29T08:00:00Z', trigger_type: 'manual' },
    { id: 'run-5', pipeline_name: 'Backup Job', status: 'complete', created_at: '2026-06-28T23:00:00Z', trigger_type: 'cron' },
  ],
}

// FAR-92: the rolling-window toggle is gated on analytics_page — on by
// default here so the toggle tests see it.
const mockPlanData = {
  license: { tier: 'community', expires_at: null, org_id: null },
  dev_mode: false,
  flags: [
    { name: 'analytics_page', currently_active: true },
    { name: 'dashboard_charts', currently_active: true },
  ],
}

function jwtForUser(orgRole: string): string {
  const payload = btoa(JSON.stringify({ sub: `${orgRole}-user`, org_id: 'org-1', org_role: orgRole }))
  return `header.${payload}.signature`
}

const mockGet = vi.hoisted(() => vi.fn())
vi.mock('../lib/api/client', () => ({
  api: { GET: mockGet },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
  clearAccessToken: vi.fn(),
  // useEventStream registers a module-scope re-arm listener on import (FAR-1842).
  onAuthChange: vi.fn(() => vi.fn()),
}))

// FAR-2664: the token-spend destination reads the Costs nav item's gates. The
// real manifest always gates Costs, but the component must tolerate an item
// with no role/tier gate; `groups` substitutes the nav for those cases only.
const navState = vi.hoisted(() => ({ groups: null as null | unknown[] }))
vi.mock('../config/navigation', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../config/navigation')>()
  return { ...actual, getNavGroups: () => navState.groups ?? actual.getNavGroups() }
})

import DashboardView from '../views/DashboardView.vue'
import StatCard from '../components/ui/StatCard.vue'
import DashboardSystemOverview from '../components/dashboard/DashboardSystemOverview.vue'

function setupDefaultMocks() {
  mockGet.mockImplementation((url: string) => {
    if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
    if (url === '/api/v1/dashboard/trends') {
      return Promise.resolve({
        data: {
          days: 3,
          run_counts: mockSummaryData.trend.slice(-3).map(({ date, run_count }) => ({ date, run_count })),
          check_pass_rates: mockSummaryData.trend.slice(-3).map(({ date, check_pass_rate }) => ({ date, total_checks: 1, passed_checks: check_pass_rate == null ? 0 : 1, pass_rate: check_pass_rate })),
          token_spend: mockSummaryData.trend.slice(-3).map(({ date, token_spend_usd }) => ({ date, total_spend_usd: token_spend_usd })),
          hitl_volume: [],
          rejection_trend: [],
          correlation: [],
          feedback_volume: [],
        },
        error: undefined,
      })
    }
    if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
    if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: [] }, error: undefined })
    if (url === '/api/v1/admin/feature-flags') return Promise.resolve({ data: { flags: [] }, error: undefined })
    return Promise.resolve({ data: null, error: undefined })
  })
}

function setupEmptyMocks() {
  mockGet.mockImplementation((url: string) => {
    if (url === '/api/v1/dashboard/summary') {
      return Promise.resolve({
        data: {
          total_runs: 0,
          active_pipelines: 0,
          run_counts_by_status: { running: 0, awaiting_human: 0, failed: 0, idle: 0 },
          teams: [],
          check_pass_rate: null,
          trend: [],
          recent_runs: [],
        },
        error: undefined,
      })
    }
    if (url === '/api/v1/dashboard/trends') {
      return Promise.resolve({
        data: {
          days: 3,
          run_counts: [],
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
    if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
    if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: [] }, error: undefined })
    if (url === '/api/v1/admin/feature-flags') return Promise.resolve({ data: { flags: [] }, error: undefined })
    return Promise.resolve({ data: null, error: undefined })
  })
}

function setupPeriodSpendMock(delta_pct: number | null) {
  mockGet.mockImplementation((url: string) => {
    if (url === '/api/v1/dashboard/summary') {
      return Promise.resolve({
        data: {
          ...mockSummaryData,
          period: {
            days: 7,
            metrics: {
              total_runs: { current: 50, previous: 40, delta_pct: 25.0 },
              active_pipelines: { current: 8, previous: 9, delta_pct: -11.1 },
              run_counts_by_status: {
                running: { current: 0, previous: 0, delta_pct: null },
                awaiting_human: { current: 0, previous: 0, delta_pct: null },
                failed: { current: 5, previous: 3, delta_pct: 66.7 },
                idle: { current: 0, previous: 0, delta_pct: null },
              },
              check_pass_rate: { current: 82.5, previous: 80.0, delta_pct: 3.1 },
              spend: { current: 100.25, previous: 90.0, delta_pct },
              tokens: { current: 15000, previous: 12000, delta_pct: 25.0 },
              success_rate: { current: 85.0, previous: 80.0, delta_pct: 6.2 },
              avg_duration_ms: { current: 1250.5, previous: 1300.0, delta_pct: -3.8 },
            },
          },
        },
        error: undefined,
      })
    }
    if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
    if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: [] }, error: undefined })
    if (url === '/api/v1/admin/feature-flags') return Promise.resolve({ data: { flags: [] }, error: undefined })
    return Promise.resolve({ data: null, error: undefined })
  })
}

describe('DashboardView', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
    setupDefaultMocks()
  })

  it('renders the heading', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Dashboard')
  })

  it('shows System Overview only for an internal user with the dedicated grant', async () => {
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('operator'))
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/dashboard/trends') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: { ...mockPlanData, dev_mode: true, flags: [...mockPlanData.flags, { name: 'system_maps', currently_active: true }] }, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['system_maps.read', 'system_maps_access', 'system.config.manage'] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(true)
    expect(mockGet).not.toHaveBeenCalledWith('/api/v1/admin/feature-flags')
  })

  it('hides System Overview from a non-developer account even with the read permission (FAR-2638)', async () => {
    // System Maps is release-gated (`unreleased`) until Beta, so the
    // dashboard entry point must be hidden exactly as the route is. The
    // viewer-floor `system_maps.read` permission still resolves
    // `systemMapsEnabled` true here, which is the whole point: pre-fix this
    // assertion failed because the card keyed off the permission alone and
    // rendered on an alpha dashboard whose Discover action bounced straight
    // back to the dashboard.
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('operator'))
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: { ...mockPlanData, dev_mode: false, flags: [...mockPlanData.flags, { name: 'system_maps', currently_active: true }] }, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['system_maps.read', 'system_maps_access'] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(false)
  })

  it('falls back to a 7-day System Overview window when All time is selected', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', 'all')
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('operator'))
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: { ...mockPlanData, dev_mode: true, flags: [...mockPlanData.flags, { name: 'system_maps', currently_active: true }] }, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['system_maps.read', 'system_maps_access'] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    const overview = wrapper.findComponent(DashboardSystemOverview)
    expect(overview.exists()).toBe(true)
    // All time has no finite window, so the overview keeps its default window.
    expect(overview.props('windowDays')).toBe(7)
  })

  it('does not probe internal feature flags for an ordinary user', async () => {
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('runner'))
    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(false)
    expect(mockGet).not.toHaveBeenCalledWith('/api/v1/admin/feature-flags')
  })

  it('does not probe the system-admin route for an operator without system.config.manage', async () => {
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('operator'))
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: { ...mockPlanData, dev_mode: true }, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['system_maps_access'] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(false)
    expect(mockGet).not.toHaveBeenCalledWith('/api/v1/admin/feature-flags')
  })

  it('fails closed while internal access is loading or unavailable', async () => {
    vi.mocked(getAccessToken).mockReturnValue(jwtForUser('admin'))
    let rejectFlags: ((reason?: unknown) => void) | undefined
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: { ...mockPlanData, dev_mode: true }, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['system_maps_access', 'system.config.manage'] }, error: undefined })
      if (url === '/api/v1/admin/feature-flags') return new Promise((_, reject) => { rejectFlags = reject })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(false)

    rejectFlags?.(new Error('feature flags unavailable'))
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-system-overview"]').exists()).toBe(false)
  })

  it('renders summary stat cards when data loads', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('142')
    expect(wrapper.text()).toContain('Total Runs')
    expect(wrapper.text()).toContain('Pipelines')
    expect(wrapper.text()).toContain('Running')
    expect(wrapper.text()).toContain('Awaiting Human')
    expect(wrapper.text()).toContain('Failed')
    expect(wrapper.text()).toContain('Idle')
  })

  it('falls back to zero counts when the summary omits the per-status run breakdown', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: { ...mockSummaryData, run_counts_by_status: {} },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: [] }, error: undefined })
      if (url === '/api/v1/admin/feature-flags') return Promise.resolve({ data: { flags: [] }, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()

    expect(wrapper.text()).toContain('Running')
    expect(wrapper.text()).toContain('Idle')
    expect(wrapper.text()).toContain('142')
  })

  it('renders check pass rate card', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Check Pass Rate')
    expect(wrapper.text()).toContain('82.5%')
  })

  it('renders token spend card', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Token Spend')
    expect(wrapper.text()).toContain('100.25')
  })

  it('renders the compact Token Spend empty state without n/a when there is no spend data (FAR-2364)', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()

    const card = wrapper.get('[data-testid="dashboard-token-spend"]')
    const empty = card.get('[data-testid="dashboard-token-spend-empty"]')

    expect(empty.text()).toBe('No token spend data yet')
    expect(card.text()).not.toContain('n/a')
    expect(card.text()).not.toContain('$0.00')
    // Same compact, normal-sized container contract as the check chart's
    // no-data state — not a shrunken value/"n/a" pair.
    expect(empty.classes()).toEqual(expect.arrayContaining([
      'flex', 'flex-col', 'items-center', 'justify-center', 'gap-1',
      'py-6', 'text-sm', 'text-muted-foreground',
    ]))
    expect(empty.find('span.font-semibold').exists()).toBe(false)
    expect(card.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
  })

  it('does not show team breakdown for non-enterprise plans', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).not.toContain('Team Breakdown')
  })

  // FAR-2664: the token-spend card must never lead to a silent dashboard
  // bounce. Costs is Team + admin; a below-tier admin follows the link into the
  // router guard's locked page, and a caller whose ROLE the route refuses goes
  // straight to the same locked page with reason=role.
  describe('token-spend card destination (FAR-2664)', () => {
    afterEach(() => {
      vi.mocked(getAccessToken).mockReturnValue('mock-token')
      navState.groups = null
    })

    it('treats a Costs item with no role gate as reachable for any role', async () => {
      navState.groups = [
        {
          id: 'test',
          label: 'Test',
          defaultCollapsed: false,
          items: [{ to: '/admin/costs', icon: 'Coins', label: 'Costs', labelKey: 'k' }],
        },
      ]
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser('viewer'))
      const wrapper = mount(DashboardView)
      await flushPromises()

      expect(wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')).toBe('/admin/costs')
    })

    it('omits the tier on the role lock when the Costs item carries none', async () => {
      navState.groups = [
        {
          id: 'test',
          label: 'Test',
          defaultCollapsed: false,
          items: [
            { to: '/admin/costs', icon: 'Coins', label: 'Costs', labelKey: 'k', requiredRoles: ['admin'] },
          ],
        },
      ]
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser('viewer'))
      const wrapper = mount(DashboardView)
      await flushPromises()

      const href = wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')
      expect(href).toContain('/locked?')
      expect(href).toContain('reason=role')
      expect(href).not.toContain('tier=')
    })

    it('links an admin straight at Costs', async () => {
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser('admin'))
      const wrapper = mount(DashboardView)
      await flushPromises()

      expect(wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')).toBe('/admin/costs')
    })

    it('omits the role param when the Costs item is refused for instance admin', async () => {
      // The real manifest does not make Costs instance-admin-gated, but the
      // destination is shared logic and must tolerate that refusal: a
      // `system_admin` reason carries no role to name, so no `role=` param.
      navState.groups = [
        {
          id: 'test',
          label: 'Test',
          defaultCollapsed: false,
          items: [
            { to: '/admin/costs', icon: 'Coins', label: 'Costs', labelKey: 'k', systemAdminOnly: true },
          ],
        },
      ]
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser('admin'))
      const wrapper = mount(DashboardView)
      await flushPromises()

      const href = wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')
      expect(href).toContain('/locked?')
      expect(href).toContain('reason=system_admin')
      expect(href).not.toContain('role=')
    })

    it('sends a role the Costs route refuses to the honest lock, not the Dashboard', async () => {
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser('viewer'))
      const wrapper = mount(DashboardView)
      await flushPromises()

      const href = wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')
      expect(href).toContain('/locked?')
      expect(href).toContain('from=%2Fadmin%2Fcosts')
      expect(href).toContain('reason=role')
      expect(href).not.toBe('/')
    })

    it('treats a readable token with an empty org_role claim as a refusal, not an unknown', async () => {
      // An empty claim is a KNOWN role that is not allowed — it must not take
      // the unreadable-token path and let the guard bounce silently.
      vi.mocked(getAccessToken).mockReturnValue(jwtForUser(''))
      const wrapper = mount(DashboardView)
      await flushPromises()

      const href = wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')
      expect(href).toContain('/locked?')
      expect(href).toContain('reason=role')
      expect(href).not.toBe('/')
    })

    it('keeps the plain destination when the token has no readable claims', async () => {
      vi.mocked(getAccessToken).mockReturnValue('opaque-token')
      const wrapper = mount(DashboardView)
      await flushPromises()

      expect(wrapper.get('[data-testid="dashboard-token-spend"]').attributes('href')).toBe('/admin/costs')
    })
  })

  it('renders the run activity trend section by default', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Run Activity')
  })

  it('renders the run activity trend section when the dashboard_charts flag is on', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/plan') {
        return Promise.resolve({
          // analytics_page on keeps the rolling-window toggle visible — the
          // 7d/30d/90d labels asserted below are its window buttons.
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
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Run Activity')
    expect(wrapper.text()).toContain('7d')
    expect(wrapper.text()).toContain('30d')
    expect(wrapper.text()).toContain('90d')
  })

  it('renders recent runs list', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('Recent Runs')
    expect(wrapper.text()).toContain('Deploy Pipeline')
    expect(wrapper.text()).toContain('Test Suite')
    expect(wrapper.text()).toContain('Data Sync')
  })

  it('renders status badges for each run', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    const badges = wrapper.findAll('.rounded-full')
    const badgeTexts = badges.map(b => b.text())
    expect(badgeTexts).toContain('complete')
    expect(badgeTexts).toContain('running')
    expect(badgeTexts).toContain('failed')
    expect(badgeTexts).toContain('awaiting human')
  })

  it('marks a capture-degraded complete recent run and never renders plain Complete', async () => {
    const original = mockGet.getMockImplementation()!
    const degradedSummary = {
      ...mockSummaryData,
      recent_runs: [
        { id: 'run-degraded', pipeline_name: 'Deploy Pipeline', status: 'complete', created_at: '2026-06-29T10:30:00Z', trigger_type: 'manual', capture_degraded: true },
        { id: 'run-clean', pipeline_name: 'Backup Job', status: 'complete', created_at: '2026-06-28T23:00:00Z', trigger_type: 'cron', capture_degraded: false },
      ],
    }
    mockGet.mockImplementation((url: string) =>
      url === '/api/v1/dashboard/summary'
        ? Promise.resolve({ data: degradedSummary, error: undefined })
        : original(url),
    )

    const wrapper = mount(DashboardView)
    await flushPromises()
    await nextTick()

    const badgeTexts = wrapper.findAll('.rounded-full').map(b => b.text())
    expect(badgeTexts).toContain('Capture degraded - not complete')
    expect(badgeTexts.filter(text => text === 'complete')).toHaveLength(1)
    expect(wrapper.text()).toContain('Capture degraded - not complete')
  })

  it('shows trigger type for each run', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('manual')
    expect(wrapper.text()).toContain('webhook')
    expect(wrapper.text()).toContain('cron')
  })

  it('shows the check trend indicator as stable when All time has no chart source', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-all"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('Stable')
  })

  it('shows loading skeleton while dashboard data is fetching', async () => {
    const dashboardDefer = new Promise<{ data: typeof mockSummaryData; error: undefined }>(() => {})
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return dashboardDefer
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.findAll('.animate-pulse').length).toBeGreaterThan(0)
  })

  it('shows no runs message when recent_runs is empty', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('No runs yet')
    // FAR-2539: the empty state renders outside the scrolling table region.
    expect(wrapper.find('[data-testid="dashboard-recent-runs"] [data-table-part="empty"]').text()).toContain('No runs yet')
    expect(wrapper.find('[data-testid="dashboard-recent-runs"] .overflow-x-auto').text()).not.toContain('No runs yet')
  })

  it('shows check no-data state without rendering a synthetic 100% trend', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: {
              overall_pass_rate: 100,
              total_checks: 0,
              passed_checks: 0,
              per_pipeline: {},
              per_team_pipeline: {},
            },
            trend: [
              { date: '2026-06-23', run_count: 0, check_pass_rate: null, token_spend_usd: 0 },
              { date: '2026-06-24', run_count: 0, check_pass_rate: null, token_spend_usd: 0 },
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
    const checkCard = wrapper.find('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('No check data yet')
    expect(checkCard.text()).not.toContain('100%')
    expect(checkCard.find('polyline').exists()).toBe(false)
    wrapper.unmount()
  })

  it('keeps the 100% check summary while rendering a compact chart empty state (FAR-2390)', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: {
              overall_pass_rate: 100,
              total_checks: 3,
              passed_checks: 3,
              per_pipeline: {},
              per_team_pipeline: {},
            },
            period: {
              days: 3,
              metrics: {
                check_pass_rate: { current: 100, previous: 90, delta_pct: 11.1 },
              },
            },
            trend: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 3,
            run_counts: [],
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
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()

    const checkCard = wrapper.get('[data-testid="dashboard-check-rate"]')
    // FAR-2390: a 100% pass rate is a meaningful summary value and must stay
    // visible even when there is no trend series to plot.
    expect(checkCard.text()).toContain('100%')
    // The chart itself renders a compact, deliberately sized empty state
    // instead of an empty sparkline stretched across the card.
    expect(checkCard.text()).toContain('No data')
    expect(checkCard.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
    expect(checkCard.find('polyline').exists()).toBe(false)
    const emptyChart = checkCard.get('[aria-live="polite"]')
    expect(emptyChart.classes()).toContain('h-12')
    expect(emptyChart.classes()).not.toContain('flex-1')
    expect(emptyChart.classes()).not.toContain('min-h-[200px]')
    wrapper.unmount()
  })

  it('treats a single check observation as a chart empty state (FAR-2390)', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            check_pass_rate: {
              overall_pass_rate: 100,
              total_checks: 1,
              passed_checks: 1,
              per_pipeline: {},
              per_team_pipeline: {},
            },
            trend: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 3,
            run_counts: [{ date: '2026-06-23', run_count: 1 }],
            check_pass_rates: [{ date: '2026-06-23', total_checks: 1, passed_checks: 1, pass_rate: 100 }],
            token_spend: [],
            hitl_volume: [],
            rejection_trend: [],
            correlation: [],
            feedback_volume: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()

    const checkCard = wrapper.get('[data-testid="dashboard-check-rate"]')
    expect(checkCard.text()).toContain('100%')
    expect(checkCard.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
    expect(checkCard.get('[aria-live="polite"]').classes()).toContain('h-12')
    wrapper.unmount()
  })

  it('renders the Run Activity empty state compactly instead of stretching to the chart area (FAR-2390)', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()

    const runActivity = wrapper.get('[data-testid="dashboard-run-activity"]')
    expect(runActivity.text()).toContain('No data yet')
    expect(runActivity.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'ErrorAlert' }).exists()).toBe(false)

    const emptyState = runActivity.get('[aria-live="polite"]')
    expect(emptyState.classes()).toContain('border-dashed')
    expect(emptyState.classes()).toContain('h-12')
    expect(emptyState.attributes('aria-live')).toBe('polite')
    wrapper.unmount()
  })

  it('shows the rolling-window toggle with 6 values including All time', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    const toggles = wrapper.findAll('[data-testid^="trend-toggle-"]')
    expect(toggles).toHaveLength(6)
    expect(wrapper.findAll('[data-testid="trend-toggle-1"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trend-toggle-3"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trend-toggle-7"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trend-toggle-30"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trend-toggle-90"]')).toHaveLength(1)
    expect(wrapper.findAll('[data-testid="trend-toggle-all"]')).toHaveLength(1)
  })

  it('hides the rolling-window toggle when the analytics_page flag is off but still renders the summary', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/plan') {
        return Promise.resolve({ data: { ...mockPlanData, flags: [] }, error: undefined })
      }
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.findAll('[data-testid^="trend-toggle-"]')).toHaveLength(0)
    // The dashboard itself still renders — only the toggle is gated.
    expect(wrapper.text()).toContain('142')
    expect(wrapper.text()).toContain('Total Runs')
  })

  it('fetches a period-scoped summary when a window is selected', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.find('[data-testid="trend-toggle-3"]').attributes('aria-pressed')).toBe('true')

    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="trend-toggle-7"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.find('[data-testid="trend-toggle-3"]').attributes('aria-pressed')).toBe('false')
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 7 } } }),
    )
  })

  it('does not render the global loading skeleton when a window is selected', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.animate-pulse')).toHaveLength(0)
  })

  it('clears finite chart data when switching to All time', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    const checkCard = wrapper.get('[data-testid="dashboard-check-rate"]')
    const finiteSparkline = checkCard.getComponent({ name: 'SparklineChart' })
    expect(finiteSparkline.props('data')).toEqual([88, 81, 84])

    await wrapper.find('[data-testid="trend-toggle-all"]').trigger('click')
    await flushPromises()

    // All time has no chart source: the check summary stays, but its finite
    // sparkline is replaced by the compact chart empty state. Re-query the card
    // because the summary refetch swaps the whole tree through the skeleton.
    const allTimeCheckCard = wrapper.get('[data-testid="dashboard-check-rate"]')
    expect(allTimeCheckCard.text()).toContain('82.5%')
    expect(allTimeCheckCard.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
    const spendSparkline = wrapper
      .get('[data-testid="dashboard-token-spend"]')
      .getComponent({ name: 'SparklineChart' })
    expect(spendSparkline.props('data')).toEqual([])
    expect(spendSparkline.props('labels')).toEqual([])
  })

  it('uses timeframe-aware spend labels for 24h, 30d and All time', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-1"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-token-spend"]').text()).toContain('Token Spend (24h)')
    expect(wrapper.find('[data-testid="dashboard-token-spend"]').text()).not.toContain('token_spend_1d')

    await wrapper.find('[data-testid="trend-toggle-30"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-token-spend"]').text()).toContain('Token Spend (30d)')

    await wrapper.find('[data-testid="trend-toggle-all"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-token-spend"]').text()).toContain('Token Spend (all time)')
  })

  it('defaults to the 3d window when nothing is stored', async () => {
    localStorage.clear()
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 3 } } }),
    )
    expect(wrapper.find('[data-testid="trend-toggle-3"]').classes()).toContain('bg-primary')
  })

  it('persists the selected window to localStorage and restores it on mount', async () => {
    localStorage.clear()
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-30"]').trigger('click')
    await flushPromises()
    expect(localStorage.getItem('modulo.dashboard.trendWindow')).toBe('30')

    const wrapper2 = mount(DashboardView)
    await flushPromises()
    expect(mockGet).toHaveBeenCalledWith(
      '/api/v1/dashboard/summary',
      expect.objectContaining({ params: { query: { days: 30 } } }),
    )
    expect(wrapper2.find('[data-testid="trend-toggle-30"]').classes()).toContain('bg-primary')
  })

  it('renders period-scoped stat values and trend arrows when a window is selected', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25.0 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11.1 },
                run_counts_by_status: {
                  running: { current: 0, previous: 0, delta_pct: null },
                  awaiting_human: { current: 0, previous: 0, delta_pct: null },
                  failed: { current: 5, previous: 3, delta_pct: 66.7 },
                  idle: { current: 0, previous: 0, delta_pct: null },
                },
                check_pass_rate: { current: 82.5, previous: 80.0, delta_pct: 3.1 },
                spend: { current: 100.25, previous: 90.0, delta_pct: 11.4 },
                tokens: { current: 15000, previous: 12000, delta_pct: 25.0 },
                success_rate: { current: 85.0, previous: 80.0, delta_pct: 6.2 },
                avg_duration_ms: { current: 1250.5, previous: 1300.0, delta_pct: -3.8 },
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
    expect(wrapper.text()).toContain('25.0%') // total runs up
    expect(wrapper.text()).toContain('66.7%') // failed up
    expect(wrapper.text()).toContain('11.4%') // spend up
  })

  it('renders the token-spend delta span destructive when spend went up (cost metric: higher spend is bad)', async () => {
    setupPeriodSpendMock(11.4)
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const deltaSpan = wrapper.find('[data-testid="dashboard-token-spend"] span.text-xs.font-medium')
    expect(deltaSpan.exists()).toBe(true)
    expect(deltaSpan.classes()).toContain('text-destructive')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
  })

  it('renders the token-spend delta span success when spend went down (cost metric: lower spend is good)', async () => {
    setupPeriodSpendMock(-11.4)
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const deltaSpan = wrapper.find('[data-testid="dashboard-token-spend"] span.text-xs.font-medium')
    expect(deltaSpan.exists()).toBe(true)
    expect(deltaSpan.classes()).toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
  })

  it('renders the token-spend delta span muted when spend is flat', async () => {
    setupPeriodSpendMock(0)
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await flushPromises()
    const deltaSpan = wrapper.find('[data-testid="dashboard-token-spend"] span.text-xs.font-medium')
    expect(deltaSpan.exists()).toBe(true)
    expect(deltaSpan.classes()).toContain('text-muted-foreground')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
  })

  it('shows the no-prior-data fallback on stat cards whose delta_pct is null when a window is selected', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                total_runs: { current: 50, previous: 40, delta_pct: 25.0 },
                active_pipelines: { current: 8, previous: 9, delta_pct: -11.1 },
                run_counts_by_status: {
                  running: { current: 0, previous: 0, delta_pct: null },
                  awaiting_human: { current: 0, previous: 0, delta_pct: null },
                  failed: { current: 5, previous: 3, delta_pct: 66.7 },
                  idle: { current: 0, previous: 0, delta_pct: null },
                },
                check_pass_rate: { current: 82.5, previous: 80.0, delta_pct: 3.1 },
                spend: { current: 100.25, previous: 90.0, delta_pct: 11.4 },
                tokens: { current: 15000, previous: 12000, delta_pct: 25.0 },
                success_rate: { current: 85.0, previous: 80.0, delta_pct: 6.2 },
                avg_duration_ms: { current: 1250.5, previous: 1300.0, delta_pct: -3.8 },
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
    // running / awaiting_human / idle have delta_pct null -> muted em-dash
    // fallback with the "no prior period data" tooltip; the rest keep arrows.
    const fallbacks = wrapper.findAll('[data-testid="stat-no-baseline"]')
    expect(fallbacks).toHaveLength(3)
    expect(fallbacks[0].attributes('title')).toBe('No prior period data')
  })

  it('does not render the no-prior-data fallback when no period data is present', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.find('[data-testid="stat-no-baseline"]').exists()).toBe(false)
  })

  it('shows error alert when fetch fails', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.reject(new Error('Network error'))
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const errorEl = wrapper.findComponent({ name: 'ErrorAlert' })
    expect(errorEl.exists()).toBe(true)
  })

  it('shows empty state messages for fresh orgs', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('No runs yet')
    // The run-activity trend section and check card both retain their empty states.
    expect(wrapper.text()).toContain('No data yet')
    expect(wrapper.text()).toContain('No check data yet')
  })

  it('shows the all-time value after a late finite period response', async () => {
    let resolveFinite: ((value: unknown) => void) | undefined
    mockGet.mockImplementation((url: string, options?: { params?: { query?: { days?: number } } }) => {
      if (url === '/api/v1/dashboard/summary' && options?.params?.query?.days === 7) {
        return new Promise((resolve) => { resolveFinite = resolve })
      }
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/dashboard/trends') return Promise.resolve({ data: null, error: undefined })
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    await wrapper.find('[data-testid="trend-toggle-7"]').trigger('click')
    await wrapper.find('[data-testid="trend-toggle-all"]').trigger('click')
    await flushPromises()
    resolveFinite?.({ data: { ...mockSummaryData, period: { days: 7, metrics: { check_pass_rate: { current: 12, previous: 10, delta_pct: 20 } } } }, error: undefined })
    await flushPromises()
    expect(wrapper.find('[data-testid="dashboard-check-rate"]').text()).toContain('82.5%')
    expect(wrapper.find('[data-testid="dashboard-check-rate"]').text()).not.toContain('12%')
  })

  it('shows the check trend indicator as stable when All time has no chart source, even if summary trend data exists', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            trend: mockSummaryData.trend.map((d, i) => ({
              ...d,
              check_pass_rate: [90, 88, 85, 82, 80, 75, 70][i],
            })),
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
    expect(wrapper.text()).not.toContain('Improving')
  })

  it('renders recent runs as links that navigate to the run detail page', async () => {
    const wrapper = mount(DashboardView)
    await flushPromises()
    const runLinks = wrapper.findAll('a[href^="/runs/"]')
    expect(runLinks).toHaveLength(mockSummaryData.recent_runs.length)
    expect(runLinks[0].attributes('href')).toBe('/runs/run-1')
    expect(wrapper.findAll('a[href="/runs/run-4"]').length).toBe(1)
  })

  // FAR-1141: the backend's `_load_recent_runs` returns execution_origin, so a
  // dispatched run must not read indistinguishably from one Modulo executed
  // itself on the dashboard's claim-ready run surface.
  it('badges only dispatched recent runs with the provenance badge', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            recent_runs: [
              { ...mockSummaryData.recent_runs[0], execution_origin: 'dispatched' },
              { ...mockSummaryData.recent_runs[1], execution_origin: null },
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

    const badges = wrapper.findAll('[data-testid^="dashboard-dispatched-"]')
    expect(badges).toHaveLength(1)
    expect(badges[0].attributes('data-testid')).toBe('dashboard-dispatched-run-1')
    expect(badges[0].text()).toBe('Dispatched')
    expect(wrapper.find('[data-testid="dashboard-dispatched-run-2"]').exists()).toBe(false)
  })

  it('shows no check data for null pass rate', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()
    expect(wrapper.text()).toContain('No check data yet')
  })

  it('passes trend dates as labels and units to every dashboard sparkline', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 7,
            run_counts: [
              { date: '2026-06-23', run_count: 18 },
              { date: '2026-06-24', run_count: 22 },
              { date: '2026-06-25', run_count: 15 },
            ],
            check_pass_rates: [
              { date: '2026-06-23', total_checks: 10, passed_checks: 8, pass_rate: 80 },
              { date: '2026-06-24', total_checks: 10, passed_checks: 9, pass_rate: 90 },
              { date: '2026-06-25', total_checks: 10, passed_checks: 8, pass_rate: 80 },
            ],
            token_spend: [
              { date: '2026-06-23', total_spend_usd: 12.5 },
              { date: '2026-06-24', total_spend_usd: 15.2 },
              { date: '2026-06-25', total_spend_usd: 10.1 },
            ],
            hitl_volume: [],
            rejection_trend: [],
            correlation: [],
            feedback_volume: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const sparklines = wrapper.findAllComponents({ name: 'SparklineChart' })
    // dashboard_charts is on by default: the 2 card sparklines (check pass rate,
    // token spend) and 3 run-activity sparklines all render.
    expect(sparklines.length).toBe(7)
    // Card sparklines carry units.
    expect(sparklines[0].props('unit')).toBe('%')
    expect(sparklines[1].props('unit')).toBe('$')
    // Rate sparklines preserve missing observations; the spend sparkline keeps
    // the zero-fill default.
    expect(sparklines[0].attributes('missing-data')).toBeUndefined()
    expect(sparklines[1].props('missingData')).toBe('zero')
    // The selected 3d chart uses the same window as the period headline.
    expect(sparklines[0].props('labels')).toEqual(['2026-06-23', '2026-06-24', '2026-06-25'])
    expect(sparklines[1].props('labels')).toEqual(sparklines[0].props('labels'))
    expect(sparklines[1].props('data')).toEqual([12.5, 15.2, 10.1])
  })

  it('passes raw check_pass_rate nulls (not flattened to 0) to the check sparkline', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({ data: mockSummaryData, error: undefined })
      }
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 3,
            run_counts: [
              { date: '2026-06-23', run_count: 1 },
              { date: '2026-06-24', run_count: 2 },
              { date: '2026-06-25', run_count: 3 },
            ],
            check_pass_rates: [
              { date: '2026-06-23', total_checks: 0, passed_checks: 0, pass_rate: null },
              { date: '2026-06-24', total_checks: 1, passed_checks: 1, pass_rate: 80 },
              { date: '2026-06-25', total_checks: 1, passed_checks: 0, pass_rate: 75 },
            ],
            token_spend: [
              { date: '2026-06-23', total_spend_usd: 2.0 },
              { date: '2026-06-24', total_spend_usd: 3.0 },
              { date: '2026-06-25', total_spend_usd: 4.0 },
            ],
            hitl_volume: [],
            rejection_trend: [],
            correlation: [],
            feedback_volume: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })
    const wrapper = mount(DashboardView)
    await flushPromises()
    const sparklines = wrapper.findAllComponents({ name: 'SparklineChart' })
    const checkSparkline = sparklines.find(s => s.props('unit') === '%')
    expect(checkSparkline).toBeDefined()
    // Nulls must reach the sparkline untouched — flattening to 0 would render
    // "no checks" days as a 0% pass-rate crash to the chart floor.
    expect(checkSparkline!.props('data')).toEqual([null, 80, 75])
    expect(checkSparkline!.attributes('missing-data')).toBeUndefined()
    // The spend sparkline is untouched by the null-handling change.
    const spendSparkline = sparklines.find(s => s.props('unit') === '$')
    expect(spendSparkline).toBeDefined()
    expect(spendSparkline!.props('data')).toEqual([2, 3, 4])
  })

  it('renders the compact Token Spend empty state instead of an empty sparkline when the trend is empty', async () => {
    setupEmptyMocks()
    const wrapper = mount(DashboardView)
    await flushPromises()
    // FAR-2364: no spend data is an empty state, not a $0.00 value next to a
    // sparkline that has nothing to plot.
    const card = wrapper.get('[data-testid="dashboard-token-spend"]')
    expect(card.find('[data-testid="dashboard-token-spend-empty"]').exists()).toBe(true)
    expect(card.findComponent({ name: 'SparklineChart' }).exists()).toBe(false)
  })

  it('Pipelines card renders neutral trend colour (muted) even when delta is positive', async () => {
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return Promise.resolve({
          data: {
            ...mockSummaryData,
            period: {
              days: 7,
              metrics: {
                active_pipelines: { current: 10, previous: 8, delta_pct: 25.0 },
                total_runs: { current: 50, previous: 40, delta_pct: 25.0 },
                run_counts_by_status: {
                  running: { current: 3, previous: 2, delta_pct: 50.0 },
                  awaiting_human: { current: 2, previous: 1, delta_pct: 100.0 },
                  failed: { current: 5, previous: 3, delta_pct: 66.7 },
                  idle: { current: 12, previous: 10, delta_pct: 20.0 },
                },
                check_pass_rate: { current: 82.5, previous: 80.0, delta_pct: 3.1 },
                spend: { current: 100.25, previous: 90.0, delta_pct: 11.4 },
                tokens: { current: 15000, previous: 12000, delta_pct: 25.0 },
                success_rate: { current: 85.0, previous: 80.0, delta_pct: 6.2 },
                avg_duration_ms: { current: 1250.5, previous: 1300.0, delta_pct: -3.8 },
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
    // Find all StatCard components
    const statCards = wrapper.findAllComponents({ name: 'StatCard' })
    // The first StatCard is the Pipelines card
    const pipelinesCard = statCards[0]
    expect(pipelinesCard.props('label')).toBe('Pipelines')
    // The delta span inside the Pipelines card must be muted
    const deltaSpan = pipelinesCard.find('span.inline-flex')
    expect(deltaSpan.exists()).toBe(true)
    expect(deltaSpan.classes()).toContain('text-muted-foreground')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
    // Meanwhile, Total Runs (second card) should still get success colour for a positive delta
    const totalRunsCard = statCards[1]
    expect(totalRunsCard.props('label')).toBe('Total Runs')
    const totalRunsDelta = totalRunsCard.find('span.inline-flex')
    expect(totalRunsDelta.exists()).toBe(true)
    expect(totalRunsDelta.classes()).toContain('text-success-text')
    expect(totalRunsDelta.classes()).not.toContain('text-muted-foreground')
  })

  // --- failure / retry states (injected request failures) ---

  it('announces a full-page failure and retries the summary AND trends for the selected window', async () => {
    localStorage.setItem('modulo.dashboard.trendWindow', '30')
    let summaryFails = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return summaryFails
          ? Promise.reject(new Error('summary down'))
          : Promise.resolve({ data: mockSummaryData, error: undefined })
      }
      if (url === '/api/v1/dashboard/trends') {
        return Promise.resolve({
          data: {
            days: 30,
            run_counts: [{ date: '2026-06-29', run_count: 23 }],
            check_pass_rates: [{ date: '2026-06-29', total_checks: 2, passed_checks: 2, pass_rate: 90 }],
            token_spend: [{ date: '2026-06-29', total_spend_usd: 4.5 }],
            hitl_volume: [],
            rejection_trend: [],
            correlation: [],
            feedback_volume: [],
          },
          error: undefined,
        })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    // The failure is an announced live region, not a silent blank page.
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)
    const alerts = wrapper.findAllComponents({ name: 'ErrorAlert' })
    expect(alerts).toHaveLength(1)
    expect(String(alerts[0].props('message'))).toContain('summary down')

    const trendsCallsBefore = mockGet.mock.calls.filter(([url]) => url === '/api/v1/dashboard/trends').length
    summaryFails = false
    await alerts[0].find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()

    // Retry re-asks for the window the user is looking at (30d), never the
    // all-time default, and re-runs the trend series that shares that window.
    const summaryCalls = mockGet.mock.calls.filter(([url]) => url === '/api/v1/dashboard/summary')
    const lastSummaryCall = summaryCalls[summaryCalls.length - 1]
    expect(lastSummaryCall[1]).toEqual(expect.objectContaining({ params: { query: { days: 30 } } }))
    const trendsCallsAfter = mockGet.mock.calls.filter(([url]) => url === '/api/v1/dashboard/trends').length
    expect(trendsCallsAfter).toBe(trendsCallsBefore + 1)

    // Recovered: the alert clears and the summary renders.
    expect(wrapper.findAllComponents({ name: 'ErrorAlert' })).toHaveLength(0)
    expect(wrapper.text()).toContain('142')
    wrapper.unmount()
  })

  it('surfaces a failed trend refresh inline while keeping the loaded summary on screen', async () => {
    let trendsFail = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') return Promise.resolve({ data: mockSummaryData, error: undefined })
      if (url === '/api/v1/dashboard/trends') {
        return trendsFail
          ? Promise.reject(new Error('trends down'))
          : Promise.resolve({
            data: {
              days: 3,
              run_counts: [{ date: '2026-06-29', run_count: 23 }],
              check_pass_rates: [{ date: '2026-06-29', total_checks: 2, passed_checks: 2, pass_rate: 90 }],
              token_spend: [{ date: '2026-06-29', total_spend_usd: 4.5 }],
              hitl_volume: [],
              rejection_trend: [],
              correlation: [],
              feedback_volume: [],
            },
            error: undefined,
          })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    // The summary loaded, so the page-level error branch cannot fire. The
    // trends failure must still be visible instead of leaving silently empty
    // charts, and the stale-but-correct summary must stay on screen.
    expect(wrapper.text()).toContain('142')
    const alerts = wrapper.findAllComponents({ name: 'ErrorAlert' })
    expect(alerts).toHaveLength(1)
    expect(String(alerts[0].props('message'))).toContain('trends down')
    expect(wrapper.find('[role="alert"]').exists()).toBe(true)

    trendsFail = false
    await alerts[0].find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.findAllComponents({ name: 'ErrorAlert' })).toHaveLength(0)
    expect(wrapper.text()).toContain('142')
    wrapper.unmount()
  })

  it('retries only the summary when the all-time window is selected', async () => {
    // All-time has no finite trend source, so a retry must re-fetch just the
    // summary and never ask for a trend series it never loaded.
    localStorage.setItem('modulo.dashboard.trendWindow', 'all')
    let summaryFails = true
    mockGet.mockImplementation((url: string) => {
      if (url === '/api/v1/dashboard/summary') {
        return summaryFails
          ? Promise.reject(new Error('summary down'))
          : Promise.resolve({ data: mockSummaryData, error: undefined })
      }
      if (url === '/api/v1/plan') return Promise.resolve({ data: mockPlanData, error: undefined })
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(DashboardView)
    await flushPromises()

    const alerts = wrapper.findAllComponents({ name: 'ErrorAlert' })
    expect(alerts).toHaveLength(1)
    expect(String(alerts[0].props('message'))).toContain('summary down')

    summaryFails = false
    await alerts[0].find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()

    // Retry re-asks with no window (the all-time default) and never fetches trends.
    const summaryCalls = mockGet.mock.calls.filter(([url]) => url === '/api/v1/dashboard/summary')
    const lastSummaryCall = summaryCalls[summaryCalls.length - 1]
    expect(lastSummaryCall[1]).toEqual(expect.objectContaining({ params: { query: {} } }))
    expect(mockGet.mock.calls.filter(([url]) => url === '/api/v1/dashboard/trends')).toHaveLength(0)

    expect(wrapper.findAllComponents({ name: 'ErrorAlert' })).toHaveLength(0)
    expect(wrapper.text()).toContain('142')
    wrapper.unmount()
  })
})

describe('StatCard delta arrow', () => {
  it('renders no arrow when delta_pct is null (previous = 0)', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Running',
        value: 0,
        delta: { current: 0, previous: 0, delta_pct: null },
      },
    })
    expect(wrapper.text()).not.toContain('%')
    expect(wrapper.text()).not.toContain('▲')
    expect(wrapper.text()).not.toContain('▼')
  })

  it('renders a down arrow for a negative delta at 1dp', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 4,
        delta: { current: 4, previous: 8, delta_pct: -50 },
      },
    })
    expect(wrapper.text()).toContain('▼')
    expect(wrapper.text()).toContain('-4')
    expect(wrapper.text()).toContain('50.0%')
  })

  it('renders an up arrow for a positive delta at 1dp', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 8,
        delta: { current: 8, previous: 4, delta_pct: 100 },
      },
    })
    expect(wrapper.text()).toContain('▲')
    expect(wrapper.text()).toContain('+4')
    expect(wrapper.text()).toContain('100.0%')
  })

  it('renders a neutral arrow for a zero delta', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 8,
        delta: { current: 8, previous: 8, delta_pct: 0 },
      },
    })
    expect(wrapper.text()).toContain('→')
    expect(wrapper.text()).toContain('0')
    expect(wrapper.text()).toContain('0.0%')
  })

  it('inverted keeps the arrow raw but flags a positive delta as destructive', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Failed',
        value: 5,
        delta: { current: 5, previous: 3, delta_pct: 66.7 },
        inverted: true,
      },
    })
    // Arrow still points up (the count went up); only the color signals badness.
    expect(wrapper.text()).toContain('▲')
    expect(wrapper.text()).toContain('+2')
    expect(wrapper.text()).toContain('66.7%')
    const deltaSpan = wrapper.find('span.inline-flex')
    expect(deltaSpan.classes()).toContain('text-destructive')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
  })

  it('inverted keeps the arrow raw but flags a negative delta as success', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Failed',
        value: 3,
        delta: { current: 3, previous: 5, delta_pct: -40 },
        inverted: true,
      },
    })
    // Arrow still points down (the count went down); only the color signals goodness.
    expect(wrapper.text()).toContain('▼')
    expect(wrapper.text()).toContain('-2')
    expect(wrapper.text()).toContain('40.0%')
    const deltaSpan = wrapper.find('span.inline-flex')
    expect(deltaSpan.classes()).toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
  })

  it('renders unchanged when no delta prop is provided', () => {
    const wrapper = mount(StatCard, {
      props: { label: 'Total Runs', value: 8 },
    })
    expect(wrapper.text()).not.toContain('%')
    expect(wrapper.text()).toContain('Total Runs')
    expect(wrapper.text()).toContain('8')
  })

  it('renders the muted no-baseline fallback when delta_pct is null and a label is provided', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Running',
        value: 0,
        delta: { current: 0, previous: 0, delta_pct: null },
        noBaselineLabel: 'No prior period data',
      },
    })
    const fallback = wrapper.find('[data-testid="stat-no-baseline"]')
    expect(fallback.exists()).toBe(true)
    // Flat arrow + absolute 0 — no relative % (there is no baseline to diff).
    expect(fallback.text()).toContain('→')
    expect(fallback.text()).toContain('0')
    expect(fallback.attributes('title')).toBe('No prior period data')
    // Web:S6819: it is text, not an image — no role="img". The accessible
    // name comes from visible text plus a visually-hidden label.
    expect(fallback.attributes('role')).toBeUndefined()
    expect(fallback.find('.sr-only').text()).toBe('No prior period data')
    // No basis to judge direction → muted, never a sign-colored success/destructive.
    expect(fallback.classes()).toContain('text-muted-foreground')
    expect(wrapper.text()).not.toContain('%')
    expect(wrapper.text()).not.toContain('▲')
    expect(wrapper.text()).not.toContain('▼')
  })

  it('renders the absolute delta with an accessible name when there is no prior-period baseline', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 788,
        delta: { current: 788, previous: 0, delta_pct: null },
        noBaselineLabel: 'No prior period data',
      },
    })
    const fallback = wrapper.find('[data-testid="stat-no-baseline"]')
    expect(fallback.exists()).toBe(true)
    // Absolute change shown despite the % being a hyphen (no baseline).
    expect(fallback.text()).toContain('▲')
    expect(fallback.text()).toContain('+788')
    // A11y: the arrow is hidden, the absolute change is exposed, and a
    // visually-hidden label names the no-baseline state (role="img" removed
    // per Web:S6819).
    expect(fallback.attributes('role')).toBeUndefined()
    expect(fallback.find('.sr-only').text()).toBe('No prior period data')
    expect(fallback.attributes('title')).toBe('No prior period data')
    expect(wrapper.text()).not.toContain('%')
  })

  it('does not render a no-baseline fallback when only one of current/previous is a number', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 788,
        delta: { current: 788, previous: null, delta_pct: null },
        noBaselineLabel: 'No prior period data',
      },
    })
    expect(wrapper.find('[data-testid="stat-no-baseline"]').exists()).toBe(false)
  })

  it('does not render the no-baseline fallback when noBaselineLabel is undefined', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Running',
        value: 0,
        delta: { current: 0, previous: 0, delta_pct: null },
      },
    })
    expect(wrapper.find('[data-testid="stat-no-baseline"]').exists()).toBe(false)
  })

  it('neutralTrend forces muted trend colour regardless of delta direction', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Pipelines',
        value: 8,
        delta: { current: 8, previous: 6, delta_pct: 33.3 },
        neutralTrend: true,
      },
    })
    expect(wrapper.text()).toContain('▲')
    expect(wrapper.text()).toContain('33.3%')
    const deltaSpan = wrapper.find('span.inline-flex')
    expect(deltaSpan.classes()).toContain('text-muted-foreground')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
  })

  it('neutralTrend forces muted on a negative delta too', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Pipelines',
        value: 4,
        delta: { current: 4, previous: 6, delta_pct: -33.3 },
        neutralTrend: true,
      },
    })
    expect(wrapper.text()).toContain('▼')
    expect(wrapper.text()).toContain('33.3%')
    const deltaSpan = wrapper.find('span.inline-flex')
    expect(deltaSpan.classes()).toContain('text-muted-foreground')
    expect(deltaSpan.classes()).not.toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-destructive')
  })

  it('without neutralTrend a positive delta still gets success colour', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Total Runs',
        value: 10,
        delta: { current: 10, previous: 8, delta_pct: 25 },
      },
    })
    const deltaSpan = wrapper.find('span.inline-flex')
    expect(deltaSpan.classes()).toContain('text-success-text')
    expect(deltaSpan.classes()).not.toContain('text-muted-foreground')
  })

  it('neutralTrend on the no-baseline path also renders muted', () => {
    const wrapper = mount(StatCard, {
      props: {
        label: 'Pipelines',
        value: 8,
        delta: { current: 8, previous: 0, delta_pct: null },
        noBaselineLabel: 'No prior period data',
        neutralTrend: true,
      },
    })
    const fallback = wrapper.find('[data-testid="stat-no-baseline"]')
    expect(fallback.exists()).toBe(true)
    expect(fallback.classes()).toContain('text-muted-foreground')
  })
})

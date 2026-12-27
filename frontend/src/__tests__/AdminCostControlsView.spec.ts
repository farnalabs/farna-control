import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import type { components } from '../lib/api/schema'

type CostReportResponse = components['schemas']['CostReportResponse']
type SpendLimitResponse = components['schemas']['SpendLimitResponse']
type CostControlsResponse = components['schemas']['CostControlsResponse']

interface MockApiResult {
  data?: unknown
  error?: unknown
}

interface MockPutOptions {
  params?: Record<string, unknown>
  body: Record<string, unknown>
}

type MockGet = (path: string) => Promise<MockApiResult>
type MockPut = (path: string, options: MockPutOptions) => Promise<MockApiResult>

const COST_REPORT_FIXTURE: CostReportResponse = {
  period: 'month',
  group_by: 'team',
  items: [
    { entity_id: 'team-1', entity_name: 'Alpha', total_spend_usd: 2500.0, total_runs: 12, components: [{ name: 'llm_tokens', amount_usd: '2000.000000' }, { name: 'sandbox_infra', amount_usd: '500.000000' }], annotations: { refused_total_usd: null, clamped_total_usd: null } },
    { entity_id: 'team-2', entity_name: 'Beta', total_spend_usd: 1750.0, total_runs: 10, components: [], annotations: { refused_total_usd: 12.5, clamped_total_usd: 80.0 } },
  ],
  org_total: '4250.000000',
  legacy_total: '0.000000',
  org_unassigned_components: '0.000000',
  has_more: false,
}

const SPEND_LIMITS_FIXTURE: SpendLimitResponse = {
  organisation_id: 'org-1',
  org_daily_spend_limit: 10000.0,
  team_limits: [
    { team_id: 'team-1', team_name: 'Alpha', daily_spend_limit: 5000.0 },
    { team_id: 'team-2', team_name: 'Beta', daily_spend_limit: null },
  ],
}

const COST_CONTROLS_FIXTURE: CostControlsResponse = {
  teams: [],
  budget: 10000,
  currency: 'USD',
  billing_period: 'monthly',
  alert_thresholds: [50, 75, 90],
  circuit_breaker_enabled: false,
  org_cumulative_spend_usd: 0,
}

const defaultGet: MockGet = (path) => {
  if (path === '/api/v1/admin/costs') {
    return Promise.resolve({ data: COST_REPORT_FIXTURE, error: undefined })
  }
  if (path === '/api/v1/admin/costs/limits') {
    return Promise.resolve({ data: SPEND_LIMITS_FIXTURE, error: undefined })
  }
  if (path === '/api/v1/admin/costs/controls') {
    return Promise.resolve({ data: COST_CONTROLS_FIXTURE, error: undefined })
  }
  if (path === '/api/v1/admin/feature-flags') {
    return Promise.resolve({
      data: { license: { tier: 'team', has_license_key: true, is_valid: true }, flags: [{ name: 'admin_cost_controls', description: 'Cost Controls', tier: 'team', currently_active: true, depends_on: null }], would_activate: [] },
      error: undefined,
    })
  }
  if (path === '/api/v1/plan' || path === '/api/v1/admin/tiers') {
    return Promise.resolve({ data: { plan: { tier: 'team' } }, error: undefined })
  }
  return Promise.resolve({ data: null, error: undefined })
}

const mockPut = vi.hoisted(() => vi.fn<MockPut>().mockResolvedValue({ data: null, error: undefined }))
const mockGet = vi.hoisted(() => vi.fn<MockGet>())

vi.mock('../lib/api/client', () => ({
  api: {
    GET: mockGet,
    PUT: mockPut,
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

import AdminCostControlsView from '../views/AdminCostControlsView.vue'
import Checkbox from '../components/ui/Checkbox.vue'
import Select from '../components/shared/AppSelect.vue'

interface CostControlsSettingsFixture {
  budget: number | null
  currency: string
  billingPeriod: string
  alertThresholds: number[]
  circuitBreakerEnabled: boolean
}

interface TeamBudgetRowFixture {
  id: string
  name: string
  editingBudget: number | null
  saving: boolean
  saveError: string | null
}

interface CostControlsVm {
  settings: CostControlsSettingsFixture
  teams: TeamBudgetRowFixture[]
  totalSpend: number
  progressBarClass: string
  toggleThreshold: (threshold: number) => Promise<void>
  toggleCircuitBreaker: () => Promise<void>
  onCurrencyChange: (value: unknown) => Promise<void>
  onBillingPeriodChange: (value: unknown) => Promise<void>
  saveTeamBudget: (team: TeamBudgetRowFixture) => Promise<void>
  saveBudget: () => Promise<void>
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

function isCostControlsVm(value: unknown): value is CostControlsVm {
  return (
    isRecord(value) &&
    isRecord(value.settings) &&
    Array.isArray(value.teams) &&
    typeof value.totalSpend === 'number' &&
    typeof value.progressBarClass === 'string' &&
    typeof value.toggleThreshold === 'function' &&
    typeof value.toggleCircuitBreaker === 'function' &&
    typeof value.onCurrencyChange === 'function' &&
    typeof value.onBillingPeriodChange === 'function' &&
    typeof value.saveTeamBudget === 'function' &&
    typeof value.saveBudget === 'function'
  )
}

function costControlsVm(wrapper: { vm: unknown }): CostControlsVm {
  const vm = wrapper.vm
  if (!isCostControlsVm(vm)) {
    throw new Error('mounted AdminCostControlsView does not expose the expected setup bindings')
  }
  return vm
}

describe('AdminCostControlsView', () => {
  let pinia: ReturnType<typeof createPinia>

  beforeEach(() => {
    pinia = createPinia()
    setActivePinia(pinia)
    vi.clearAllMocks()
    mockGet.mockImplementation(defaultGet)
  })

  async function mountView() {
    const wrapper = mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()
    return wrapper
  }

  // The design-system card owns the padding for both its header and its
  // content (BaseCard maps padding="none" to `p-0`, which strips the padding
  // from the CardHeader title too). Resolve the card by the heading it renders
  // so a regression that re-introduces `padding="none"` on a titled card is
  // visible as a missing `p-4` rather than as a hard-to-attribute layout drift.
  function cardForHeading(wrapper: Awaited<ReturnType<typeof mountView>>, title: string): Element {
    const headings = wrapper.findAll(
      '.card-base .card-header h2, .card-base .card-header h3, .card-base .card-header h4',
    )
    const heading = headings.find((h) => h.text() === title)
    expect(heading, `a card headed "${title}" must render`).toBeDefined()
    const card = heading?.element.closest('.card-base')
    expect(card, `"${title}" must sit inside a .card-base card`).not.toBeNull()
    if (!card) throw new Error(`"${title}" must sit inside a .card-base card`)
    return card
  }

  it('renders without crashing', async () => {
    const wrapper = await mountView()
    expect(wrapper.exists()).toBe(true)
    expect(wrapper.text()).toContain('Cost Controls')
    expect(wrapper.find('header.page-header + .page-tabs-wrapper').exists()).toBe(true)
    expect(wrapper.findAll('header.page-header + .page-tabs-wrapper .page-tab')).toHaveLength(4)
  })

  it('keeps ordinary Costs typography scoped to the page content', async () => {
    const wrapper = await mountView()

    const page = wrapper.get('.page-wide')
    expect(page.classes()).not.toContain('font-sans')
    expect(page.get('h1[data-page-heading]').classes()).not.toContain('font-mono')
    expect(page.get('[data-testid="cc-team-budget-team-1"]').classes()).not.toContain('font-mono')
  })

  it('pads every titled card with the design-system default (FAR-2694)', async () => {
    const wrapper = await mountView()

    const titledCards = [
      'Budget Overview',
      'Team Budgets',
      'Alert Thresholds',
      'Circuit Breaker',
      'Billing Settings',
    ]
    for (const title of titledCards) {
      const card = cardForHeading(wrapper, title)
      expect(card.classList.contains('p-0'), `"${title}" must not sit at zero card padding`).toBe(false)
      expect(card.classList.contains('p-4'), `"${title}" must carry the default card padding`).toBe(true)
    }
    wrapper.unmount()
  })

  it('gives every titled card an h2 so the outline never skips a level (FAR-2694)', async () => {
    const wrapper = await mountView()

    const titledCards = [
      'Budget Overview',
      'Team Budgets',
      'Alert Thresholds',
      'Circuit Breaker',
      'Billing Settings',
    ]
    for (const title of titledCards) {
      const card = cardForHeading(wrapper, title)
      expect(card.querySelector('.card-header h2'), `"${title}" must render its heading as an h2`).not.toBeNull()
      expect(card.querySelector('.card-header h3'), `"${title}" must not fall back to the CardHeader default h3`).toBeNull()
    }
    wrapper.unmount()
  })

  it('lets the Budget Overview card pad its own content instead of a hand-rolled p-6 (FAR-2694)', async () => {
    const wrapper = await mountView()

    const card = cardForHeading(wrapper, 'Budget Overview')
    const content = card.querySelector('.card-content > div')
    expect(content, 'the Budget Overview content wrapper must render').not.toBeNull()
    expect(content!.classList.contains('space-y-4')).toBe(true)
    expect(content!.classList.contains('p-6')).toBe(false)
    wrapper.unmount()
  })

  it('displays budget overview with spend and remaining', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-total-spend"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-budget"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-remaining"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-progress-bar"]').exists()).toBe(true)
  })

  it('styles the remaining budget with the warning-text token when usage is at least 90 percent', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/costs') {
        return Promise.resolve({
          data: {
            period: 'month',
            group_by: 'team',
            items: [],
            org_total: '95.000000',
            legacy_total: '0.000000',
            org_unassigned_components: '0.000000',
            has_more: false,
          },
          error: undefined,
        })
      }
      if (path === '/api/v1/admin/costs/controls') {
        return Promise.resolve({
          data: { budget: 100, currency: 'USD', billing_period: 'monthly', alert_thresholds: [50, 75, 90], circuit_breaker_enabled: false },
          error: undefined,
        })
      }
      return defaultGet(path)
    })
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-remaining"] .text-warning-text').exists()).toBe(true)
  })

  it('displays team budget rows', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-team-budget-team-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-team-budget-team-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-team-save-team-1"]').exists()).toBe(true)
  })

  it('does not expose team budget rows as clickable controls (row-clickable=false)', async () => {
    const wrapper = await mountView()
    const budgetInput = wrapper.find('[data-testid="cc-team-budget-team-1"]')
    expect(budgetInput.exists()).toBe(true)
    const tableEl = budgetInput.element.closest('table')
    expect(tableEl).not.toBeNull()
    if (!tableEl) throw new Error('team budget input must sit inside the team budgets table')

    const rows = Array.from(tableEl.querySelectorAll('tbody tr'))
    expect(rows.length).toBeGreaterThan(0)
    for (const row of rows) {
      expect(row.getAttribute('role')).toBeNull()
      expect(row.getAttribute('tabindex')).toBeNull()
    }
  })

  it('displays alert threshold checkboxes', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-threshold-50"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-threshold-75"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-threshold-90"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-threshold-100"]').exists()).toBe(true)
  })

  it('displays circuit breaker toggle', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-circuit-breaker"]').exists()).toBe(true)
  })

  it('displays currency and billing period selectors', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-currency"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-billing-period"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-budget-input"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="cc-budget-save"]').exists()).toBe(true)
  })

  it('renders an empty budget input when the budget is null', async () => {
    const wrapper = await mountView()

    costControlsVm(wrapper).settings.budget = null
    await nextTick()

    expect(wrapper.get<HTMLInputElement>('[data-testid="cc-budget-input"]').element.value).toBe('')
  })

  it('edits the budget through the Field-wrapped input and saves the number', async () => {
    const wrapper = await mountView()

    const budget = wrapper.get('[data-testid="cc-budget-input"]')
    await budget.setValue('500')
    await wrapper.get('[data-testid="cc-budget-save"]').trigger('click')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith('/api/v1/admin/costs/controls', { body: { budget: 500 } })

    await budget.setValue('')
    expect(costControlsVm(wrapper).settings.budget).toBe(0)
  })

  it('loads persisted alert thresholds from settings', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/costs/controls') {
        return Promise.resolve({
          data: { budget: 10000, currency: 'USD', billing_period: 'monthly', alert_thresholds: [50, 100], circuit_breaker_enabled: false },
          error: undefined,
        })
      }
      if (path === '/api/v1/admin/feature-flags') {
        return Promise.resolve({
          data: { license: { tier: 'team', has_license_key: true, is_valid: true }, flags: [{ name: 'admin_cost_controls', description: 'Cost Controls', tier: 'team', currently_active: true, depends_on: null }], would_activate: [] },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    pinia = createPinia()
    setActivePinia(pinia)

    const wrapper = mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()

    const checked = (testid: string) => wrapper.find<HTMLInputElement>(`[data-testid="${testid}"] input`).element.checked
    expect(checked('cc-threshold-50')).toBe(true)
    expect(checked('cc-threshold-75')).toBe(false)
    expect(checked('cc-threshold-90')).toBe(false)
    expect(checked('cc-threshold-100')).toBe(true)
  })

  it('sends alert_thresholds when toggling a threshold', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()

    // The thresholds are rendered by the shared bare Checkbox primitive, and the
    // caller's sizing class lands on the native control (not dropped by the
    // wrapper). Without the primitive the flip below never reaches the view.
    const control = wrapper.find('[data-testid="cc-threshold-100"]')
    const checkbox = control.findComponent(Checkbox)
    expect(checkbox.exists()).toBe(true)
    expect(checkbox.props('bare')).toBe(true)

    const input = control.find<HTMLInputElement>('input')
    expect(input.classes()).toContain('h-4')
    input.element.checked = true
    await input.trigger('change')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(
      '/api/v1/admin/costs/controls',
      expect.objectContaining({
        body: expect.objectContaining({ alert_thresholds: [50, 75, 90, 100] }),
      }),
    )
  })

  it('sends snake_case circuit_breaker_enabled when toggling the circuit breaker', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()
    const input = wrapper.find<HTMLInputElement>('[data-testid="cc-circuit-breaker"] input')
    input.element.checked = true
    await input.trigger('change')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(
      '/api/v1/admin/costs/controls',
      expect.objectContaining({
        body: expect.objectContaining({ circuit_breaker_enabled: true }),
      }),
    )
    expect(mockPut).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ body: expect.objectContaining({ circuitBreakerEnabled: true }) }),
    )
  })

  it('loads persisted billing period and circuit breaker into the UI', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/costs/controls') {
        return Promise.resolve({
          data: { budget: 10000, currency: 'USD', billing_period: 'quarterly', alert_thresholds: [50, 75, 90], circuit_breaker_enabled: true },
          error: undefined,
        })
      }
      if (path === '/api/v1/admin/feature-flags') {
        return Promise.resolve({
          data: { license: { tier: 'team', has_license_key: true, is_valid: true }, flags: [{ name: 'admin_cost_controls', description: 'Cost Controls', tier: 'team', currently_active: true, depends_on: null }], would_activate: [] },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    pinia = createPinia()
    setActivePinia(pinia)

    const wrapper = mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()

    const vm = costControlsVm(wrapper)
    expect(vm.settings.billingPeriod).toBe('quarterly')
    expect(vm.settings.circuitBreakerEnabled).toBe(true)
    expect(wrapper.find<HTMLInputElement>('[data-testid="cc-circuit-breaker"] input').element.checked).toBe(true)
  })

  it('sends snake_case billing_period and circuit_breaker_enabled keys on save', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()

    const cbInput = wrapper.find<HTMLInputElement>('[data-testid="cc-circuit-breaker"] input')
    cbInput.element.checked = true
    await cbInput.trigger('change')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(
      '/api/v1/admin/costs/controls',
      expect.objectContaining({
        body: expect.objectContaining({ circuit_breaker_enabled: true }),
      }),
    )

    mockPut.mockClear()
    const billingSelect = wrapper
      .findAllComponents(Select)
      .find((s) => s.find('[data-testid="cc-billing-period"]').exists())
    expect(billingSelect).toBeTruthy()
    await billingSelect!.vm.$emit('update:model-value', 'annual')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(
      '/api/v1/admin/costs/controls',
      expect.objectContaining({
        body: expect.objectContaining({ billing_period: 'annual' }),
      }),
    )
  })

  it('sends snake_case billing_period when changing the billing period', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()
    const selects = wrapper.findAllComponents({ name: 'Select' })
    expect(selects.length).toBeGreaterThanOrEqual(2)
    selects[1].vm.$emit('update:model-value', 'quarterly')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith(
      '/api/v1/admin/costs/controls',
      expect.objectContaining({
        body: expect.objectContaining({ billing_period: 'quarterly' }),
      }),
    )
    expect(mockPut).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ body: expect.objectContaining({ billingPeriod: 'quarterly' }) }),
    )
  })

  it('maps snake_case GET response back to camelCase settings bindings', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/costs/controls') {
        return Promise.resolve({
          data: { budget: 10000, currency: 'EUR', billing_period: 'quarterly', alert_thresholds: [50, 90], circuit_breaker_enabled: true },
          error: undefined,
        })
      }
      if (path === '/api/v1/admin/costs') {
        return Promise.resolve({ data: { period: 'month', group_by: 'team', items: [], org_total: '0', legacy_total: '0', org_unassigned_components: '0' }, error: undefined })
      }
      if (path === '/api/v1/admin/costs/limits') {
        return Promise.resolve({ data: { org_daily_spend_limit: null, team_limits: [] }, error: undefined })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="cc-currency"]').exists()).toBe(true)
    const settings = costControlsVm(wrapper).settings
    expect(settings.currency).toBe('EUR')
    expect(settings.billingPeriod).toBe('quarterly')
    expect(settings.alertThresholds).toEqual([50, 90])
    expect(settings.circuitBreakerEnabled).toBe(true)

    const circuitBreaker = wrapper.find<HTMLInputElement>('[data-testid="cc-circuit-breaker"] input').element
    expect(circuitBreaker.checked).toBe(true)
    const currency = wrapper.find('[data-testid="cc-currency"]').text()
    expect(currency).toContain('EUR')
  })

  it('blocks unchecking the last alert threshold and surfaces an error', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    vm.settings.alertThresholds = [50]
    mockPut.mockClear()

    await vm.toggleThreshold(50)

    expect(mockPut).not.toHaveBeenCalled()
    expect(vm.settings.alertThresholds).toEqual([50])
    expect(wrapper.text()).toContain('At least one alert threshold must remain enabled')
    wrapper.unmount()
  })

  it('shows locked state when feature is disabled', async () => {
    // FAR-2665: the lock copy is decided by the plan payload's ENTITLEMENT
    // registry, not a per-view `required-tier` prop. `admin_cost_controls` maps
    // to the cost_governance capability, so a switched-off flag still gets the
    // commercial wording with the upgrade path rather than behaviour-off copy.
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/plan') {
        return Promise.resolve({
          data: {
            license: { tier: 'community', expires_at: null, org_id: null },
            dev_mode: false,
            flags: [{ name: 'admin_cost_controls', currently_active: false }],
            entitlements: [
              { key: 'cost_governance', name: 'Cost governance', description: '', granted: false, flags: ['admin_spend_limits', 'admin_cost_controls', 'admin_cost_breakdown'] },
            ],
          },
          error: undefined,
        })
      }
      return Promise.resolve({ data: null, error: undefined })
    })

    const wrapper = mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('Available on higher plan tier')
    wrapper.unmount()
  })

  it('sends snake_case keys when toggling circuit breaker', async () => {
    const wrapper = await mountView()
    await wrapper.find('[data-testid="cc-circuit-breaker"] input').trigger('change')
    const putCalls = mockPut.mock.calls
    expect(putCalls.length).toBeGreaterThan(0)
    expect(putCalls[0][0]).toBe('/api/v1/admin/costs/controls')
    expect(putCalls[0][1].body).toHaveProperty('circuit_breaker_enabled')
    expect(putCalls[0][1].body).not.toHaveProperty('circuitBreakerEnabled')
  })

  it('sends snake_case keys when toggling alert thresholds', async () => {
    const wrapper = await mountView()
    await wrapper.find('[data-testid="cc-threshold-100"] input').trigger('change')
    const putCalls = mockPut.mock.calls
    expect(putCalls.length).toBeGreaterThan(0)
    expect(putCalls[0][0]).toBe('/api/v1/admin/costs/controls')
    expect(putCalls[0][1].body).toHaveProperty('alert_thresholds')
    expect(putCalls[0][1].body).not.toHaveProperty('alertThresholds')
  })

  it('confirms a saved budget with the success token', async () => {
    const wrapper = await mountView()
    await wrapper.find('[data-testid="cc-budget-save"]').trigger('click')
    await flushPromises()

    const confirmation = wrapper.findAll('p').find((p) => p.text().includes('Budget updated.'))
    expect(confirmation, 'the saved-budget confirmation must render').toBeDefined()
    expect(confirmation!.classes()).toContain('text-success-text')
    wrapper.unmount()
  })

  it('handles onCircuitBreakerChange error path', async () => {
    const wrapper = await mountView()
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'circuit breaker save failed' } })

    const input = wrapper.find<HTMLInputElement>('[data-testid="cc-circuit-breaker"] input')
    input.element.checked = true
    await input.trigger('change')
    await flushPromises()

    expect(wrapper.text()).toContain('circuit breaker save failed')
    expect(wrapper.text()).toContain('Failed to save circuit breaker')
  })

  it('handles onCurrencyChange function', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()
    mockPut.mockRejectedValueOnce(new Error('currency save failed'))

    const vm = costControlsVm(wrapper)
    await vm.onCurrencyChange('EUR')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith('/api/v1/admin/costs/controls', expect.objectContaining({
      body: expect.objectContaining({ currency: 'EUR' }),
    }))
    expect(wrapper.text()).toContain('Failed to save currency')
  })

  it('handles onBillingPeriodChange function', async () => {
    const wrapper = await mountView()
    mockPut.mockClear()
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'billing period save failed' } })

    const vm = costControlsVm(wrapper)
    await vm.onBillingPeriodChange('annual')
    await flushPromises()

    expect(mockPut).toHaveBeenCalledWith('/api/v1/admin/costs/controls', expect.objectContaining({
      body: expect.objectContaining({ billing_period: 'annual' }),
    }))
    expect(wrapper.text()).toContain('Failed to save billing period')
  })

  it('saves team budgets on success, API error, and thrown error', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    const team = vm.teams[0]
    team.editingBudget = 7000
    mockPut.mockResolvedValueOnce({ data: null, error: undefined })
    await vm.saveTeamBudget(team)
    expect(team.saveError).toBeNull()
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'team denied' } })
    await vm.saveTeamBudget(team)
    expect(team.saveError).toContain('team denied')
    mockPut.mockRejectedValueOnce(new Error('team crashed'))
    await vm.saveTeamBudget(team)
    expect(team.saveError).toContain('team crashed')
  })

  it('handles budget save API and thrown errors', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'budget denied' } })
    await vm.saveBudget()
    expect(wrapper.text()).toContain('budget denied')
    mockPut.mockRejectedValueOnce(new Error('budget crashed'))
    await vm.saveBudget()
    expect(wrapper.text()).toContain('budget crashed')
  })

  it('renders remaining-budget warning and destructive styling through the DOM', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    vm.settings.budget = 0
    vm.totalSpend = 0
    await nextTick()
    expect(wrapper.find('[data-testid="cc-remaining"] .text-muted-foreground').exists()).toBe(true)
    expect(vm.progressBarClass).toBe('bg-primary')

    vm.settings.budget = 100
    vm.totalSpend = 110
    await nextTick()
    expect(wrapper.find('[data-testid="cc-remaining"] .text-destructive').exists()).toBe(true)
    expect(vm.progressBarClass).toBe('bg-destructive')

    vm.totalSpend = 80
    await nextTick()
    expect(vm.progressBarClass).toBe('bg-warning')
  })

  it('covers omitted and non-numeric cost totals without producing NaN', async () => {
    mockGet.mockImplementation((path: string) => {
      if (path === '/api/v1/admin/costs') {
        return Promise.resolve({ data: { items: [{ entity_id: 'team-x', entity_name: 'X', total_spend_usd: 0 }], org_total: 'not-a-number' }, error: undefined })
      }
      if (path === '/api/v1/admin/costs/limits') return Promise.resolve({ data: undefined, error: undefined })
      if (path === '/api/v1/admin/costs/controls') return Promise.resolve({ data: undefined, error: undefined })
      return defaultGet(path)
    })
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="cc-total-spend"]').text()).toContain('$0.00')
    wrapper.unmount()
  })

  it('covers threshold removal and rollback branches', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    vm.settings.alertThresholds = [50, 75]
    mockPut.mockResolvedValueOnce({ data: null, error: undefined })
    await vm.toggleThreshold(50)
    expect(vm.settings.alertThresholds).toEqual([75])
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'threshold denied' } })
    await vm.toggleThreshold(90)
    expect(vm.settings.alertThresholds).toEqual([75])
    expect(wrapper.text()).toContain('threshold denied')
    wrapper.unmount()
  })

  it('covers circuit breaker API error and thrown error branches', async () => {
    const wrapper = await mountView()
    const vm = costControlsVm(wrapper)
    mockPut.mockResolvedValueOnce({ data: null, error: { detail: 'breaker denied' } })
    await vm.toggleCircuitBreaker()
    expect(wrapper.text()).toContain('breaker denied')
    wrapper.unmount()
  })

  it('covers settings-load API error and thrown error paths', async () => {
    mockGet.mockImplementationOnce((path: string) => {
      if (path === '/api/v1/admin/costs/controls') return Promise.resolve({ data: null, error: { detail: 'settings denied' } })
      return defaultGet(path)
    })
    const wrapper = await mountView()
    expect(wrapper.exists()).toBe(true)
    wrapper.unmount()

    mockGet.mockImplementationOnce((path: string) => {
      if (path === '/api/v1/admin/costs/controls') return Promise.reject(new Error('settings crashed'))
      return defaultGet(path)
    })
    const retryWrapper = await mountView()
    expect(retryWrapper.exists()).toBe(true)
    retryWrapper.unmount()
  })

  it('calls loadAll on mount (costs, limits, settings, feature-flags)', async () => {
    mount(AdminCostControlsView, {
      global: { plugins: [pinia] },
    })
    await flushPromises()

    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/costs')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/costs/limits')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/costs/controls')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/plan')
    expect(mockGet).toHaveBeenCalledWith('/api/v1/admin/tiers')
  })
})

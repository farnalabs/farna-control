import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'

const authState = vi.hoisted(() => ({ isSystemAdmin: false }))

vi.mock('../composables/useCurrentUser', async () => {
  const { ref } = await import('vue')
  return {
    useCurrentUser: () => ({ isSystemAdmin: ref(authState.isSystemAdmin) }),
  }
})

import AdminFeaturesView from '../views/AdminFeaturesView.vue'

const planPayload = {
  license: { tier: 'community', expires_at: null, org_id: null },
  dev_mode: false,
  entitlements: [
    { key: 'identity', name: 'Identity', description: 'Identity', granted: false, flags: ['sso'] },
  ],
  flags: [
    {
      name: 'webhook_notification_log',
      description: 'Webhook notification delivery log',
      tier: 'community',
      currently_active: true,
      source: 'default',
      organisation_position: 'on',
    },
    {
      name: 'dashboard_charts',
      description: 'Dashboard trend charts',
      tier: 'community',
      currently_active: true,
      source: 'default',
      organisation_position: 'available',
    },
    {
      name: 'system_maps',
      description: 'Beta preview: System Maps authoring',
      tier: 'community',
      currently_active: false,
      source: 'default',
      organisation_position: null,
    },
    {
      name: 'instance_off_flag',
      description: 'Disabled on this instance',
      tier: 'community',
      currently_active: false,
      source: 'instance',
      organisation_position: 'on',
    },
    {
      name: 'sso',
      description: 'Single sign-on via OIDC / SAML 2.0 providers',
      tier: 'team',
      currently_active: false,
      source: 'default',
      organisation_position: null,
    },
  ],
}

const orgFlagsPayload = {
  flags: [
    {
      name: 'webhook_notification_log',
      description: 'Webhook notification delivery log',
      enabled: true,
      overridden: true,
      default: true,
      position: 'on',
    },
    {
      name: 'dashboard_charts',
      description: 'Dashboard trend charts',
      enabled: true,
      overridden: true,
      default: false,
      position: 'available',
    },
    {
      name: 'system_maps',
      description: 'Beta preview: System Maps authoring',
      enabled: false,
      overridden: false,
      default: false,
      position: null,
    },
    {
      name: 'instance_off_flag',
      description: 'Disabled on this instance',
      enabled: false,
      overridden: true,
      default: true,
      position: 'on',
    },
  ],
}

function mockApi(overrides: {
  plan?: { data?: unknown; error?: unknown }
  org?: { data?: unknown; error?: unknown }
  put?: { data?: unknown; error?: unknown }
  planReject?: unknown
  orgReject?: unknown
  planNever?: boolean
  planAfterInstancePut?: unknown
} = {}) {
  let plan = overrides.plan ?? { data: planPayload, error: undefined }
  const org = overrides.org ?? { data: orgFlagsPayload, error: undefined }
  api.GET = vi.fn((path: string) => {
    if (path === '/api/v1/plan') {
      if (overrides.planNever) return new Promise(() => {})
      if (overrides.planReject !== undefined) return Promise.reject(overrides.planReject)
      return Promise.resolve(plan)
    }
    if (path === '/api/v1/admin/org/feature-flags') {
      if (overrides.orgReject !== undefined) return Promise.reject(overrides.orgReject)
      return Promise.resolve(org)
    }
    return Promise.resolve({ data: null, error: 'Unknown route' })
  }) as unknown as typeof api.GET
  api.PUT = vi.fn((path: string) => {
    if (path.includes('instance-availability') && overrides.planAfterInstancePut !== undefined) {
      plan = { data: overrides.planAfterInstancePut, error: undefined }
    }
    return Promise.resolve(overrides.put ?? { data: undefined, error: undefined })
  }) as unknown as typeof api.PUT
}

async function mountView(overrides: Parameters<typeof mockApi>[0] = {}) {
  mockApi(overrides)
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
  for (let i = 0; i < 10; i++) await flushPromises()
  return wrapper
}

describe('AdminFeaturesView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    authState.isSystemAdmin = false
    mockApi()
  })

  it('renders the header, one row per feature, state chips and the default adoption line', async () => {
    const wrapper = await mountView()

    expect(wrapper.find('h1').text()).toBe('Features')
    expect(wrapper.text()).toContain("Decide what your organisation can use, and what starts in everyone's sidebar.")
    const rows = wrapper.findAll('[data-testid="feature-row"]')
    expect(rows).toHaveLength(5)
    expect(rows[0].text()).toContain('webhook_notification_log')
    expect(rows[0].text()).toContain('Webhook notification delivery log')
    const chips = wrapper.findAll('[data-testid="feature-state-chip"]').map((node) => node.text())
    expect(chips).toEqual(['On', 'Available', 'Off', 'Not on this instance', 'Not licensed'])
    expect(rows[0].find('[data-testid="feature-meta"]').text()).toContain('Your organisation has set an override')
    expect(rows[0].find('[data-testid="feature-meta"]').text()).not.toContain('Everyone is using the default')
    expect(rows[2].find('[data-testid="feature-meta"]').text()).toContain('Everyone is using the default')
    expect(rows[4].find('[data-testid="feature-meta"]').text()).toContain('Everyone is using the default')
    expect(rows[0].find('[data-testid="feature-meta"]').text()).toContain('Reveals Webhook Deliveries')
    expect(wrapper.find('[data-testid="features-advanced-toggle"]').exists()).toBe(false)
  })

  it('filters rows by search query and by state', async () => {
    const wrapper = await mountView()
    const search = wrapper.find('[data-testid="features-search"]')
    await search.setValue('charts')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('dashboard_charts')

    await search.setValue('')
    await flushPromises()
    await wrapper.find('[data-testid="features-state-filter"]').setValue('not_available')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('instance_off_flag')

    await wrapper.find('[data-testid="features-state-filter"]').setValue('not_licensed')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('sso')

    await search.setValue('no-match')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-empty"]').exists()).toBe(true)
  })

  it('renders a native three-option organisation select only where the control can take effect', async () => {
    const wrapper = await mountView()

    const control = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    expect(control.exists()).toBe(true)
    expect(control.element.tagName).toBe('SELECT')
    const options = control.findAll('option').map((option) => [option.attributes('value'), option.text()])
    expect(options).toEqual([
      ['off', 'Off'],
      ['available', 'Available'],
      ['on', 'On'],
    ])
    expect((control.element as HTMLSelectElement).value).toBe('on')
    expect(wrapper.text()).toContain('For your organisation')

    const charts = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    expect((charts.element as HTMLSelectElement).value).toBe('available')
    const systemMaps = wrapper.find('[data-testid="feature-position-system_maps"]')
    expect((systemMaps.element as HTMLSelectElement).value).toBe('off')

    // Not licensed, disabled on the instance, or not org-settable: no control.
    expect(wrapper.find('[data-testid="feature-position-sso"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-position-instance_off_flag"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="feature-row"]')[4].find('select').exists()).toBe(false)
  })

  it('reads the organisation position from the admin list when the plan omits it', async () => {
    const planWithoutPosition = {
      ...planPayload,
      flags: planPayload.flags.map((flag) => {
        if (flag.name !== 'dashboard_charts') return flag
        return { ...flag, organisation_position: null }
      }),
    }
    const wrapper = await mountView({ plan: { data: planWithoutPosition, error: undefined } })
    const select = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    expect((select.element as HTMLSelectElement).value).toBe('available')
  })

  it('writes the three-position organisation override and updates the row state', async () => {
    const wrapper = await mountView({
      put: {
        data: {
          name: 'dashboard_charts',
          description: 'Dashboard trend charts',
          enabled: true,
          overridden: true,
          default: false,
          position: 'on',
        },
        error: undefined,
      },
    })

    await wrapper.find('[data-testid="feature-position-dashboard_charts"]').setValue('on')
    await flushPromises()

    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith(
      '/api/v1/admin/org/feature-flags/{flag_name}',
      expect.objectContaining({
        params: { path: { flag_name: 'dashboard_charts' } },
        body: { position: 'on' },
      }),
    )
    const row = wrapper.findAll('[data-testid="feature-row"]')[1]
    expect(row.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved dashboard_charts.')
  })

  it('keeps the previous position and reports an error when the save fails', async () => {
    const wrapper = await mountView({
      put: { data: null, error: 'Server exploded' },
    })

    const select = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    await select.setValue('off')
    await flushPromises()

    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('Server exploded')
    expect((select.element as HTMLSelectElement).value).toBe('on')
    const row = wrapper.findAll('[data-testid="feature-row"]')[0]
    expect(row.find('[data-testid="feature-state-chip"]').text()).toBe('On')
  })

  it('shows a retryable error when the plan cannot be loaded', async () => {
    const wrapper = await mountView({ plan: { data: null, error: 'plan unavailable' } })
    expect(wrapper.find('[data-testid="features-load-error"]').text()).toContain('plan unavailable')
    expect(wrapper.find('[data-testid="features-load-error"]').find('[data-testid="error-alert-retry"]').exists()).toBe(true)
  })

  it('still renders rows but hides every control when the admin list fails', async () => {
    const wrapper = await mountView({ org: { data: null, error: 'org list down' } })
    expect(wrapper.find('[data-testid="features-org-load-error"]').text()).toContain('org list down')
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(5)
    expect(wrapper.findAll('select')).toHaveLength(1)
    expect(wrapper.find('[data-testid="features-state-filter"]').exists()).toBe(true)
  })

  it('renders an em dash for a missing description and derives state from off and active defaults', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'flag_off',
          description: '',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: 'off',
        },
        {
          name: 'flag_active',
          description: 'Active default',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: null,
        },
      ],
    }
    const wrapper = await mountView({
      plan: { data: plan, error: undefined },
      org: { data: {}, error: undefined },
    })
    const rows = wrapper.findAll('[data-testid="feature-row"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].findAll('p')[0].text()).toBe('—')
    expect(rows[0].find('[data-testid="feature-state-chip"]').text()).toBe('Off')
    expect(rows[1].find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect((wrapper.find('[data-testid="feature-position-flag_off"]').element as HTMLSelectElement).value).toBe('off')
    expect((wrapper.find('[data-testid="feature-position-flag_active"]').element as HTMLSelectElement).value).toBe('on')
  })

  it('resolves overridden org items when the plan omits an explicit position', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        { name: 'over_on', description: 'On override', tier: 'community', currently_active: false, source: 'default', organisation_position: null },
        { name: 'over_off', description: 'Off override', tier: 'community', currently_active: true, source: 'default', organisation_position: null },
        { name: 'over_nonbool', description: 'Non-boolean enabled', tier: 'community', currently_active: false, source: 'default', organisation_position: null },
      ],
    }
    const org = {
      flags: [
        { name: 'over_on', overridden: true, enabled: true, position: null },
        { name: 'over_off', overridden: true, enabled: false, position: null },
        { name: 'over_nonbool', overridden: true, enabled: 'yes', position: null },
        {},
        null,
      ],
    }
    const wrapper = await mountView({
      plan: { data: plan, error: undefined },
      org: { data: org, error: undefined },
    })
    const rows = wrapper.findAll('[data-testid="feature-row"]')
    expect(rows).toHaveLength(3)
    expect((wrapper.find('[data-testid="feature-position-over_on"]').element as HTMLSelectElement).value).toBe('on')
    expect((wrapper.find('[data-testid="feature-position-over_off"]').element as HTMLSelectElement).value).toBe('off')
    expect((wrapper.find('[data-testid="feature-position-over_nonbool"]').element as HTMLSelectElement).value).toBe('off')
    expect(rows.map((row) => row.find('[data-testid="feature-state-chip"]').text())).toEqual(['On', 'Off', 'Off'])
  })

  it('surfaces a rejected admin feature list request as an org load error', async () => {
    const wrapper = await mountView({ orgReject: new Error('org down') })
    expect(wrapper.find('[data-testid="features-org-load-error"]').text()).toContain('org down')
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(5)
    expect(wrapper.findAll('select')).toHaveLength(1)
  })

  it('reports a load error when the plan request rejects', async () => {
    const wrapper = await mountView({ planReject: new Error('plan exploded') })
    expect(wrapper.find('[data-testid="features-load-error"]').text()).toContain('plan exploded')
  })

  it('renders the empty state when the plan response carries no body', async () => {
    const wrapper = await mountView({ plan: { data: null, error: undefined } })
    expect(wrapper.find('[data-testid="features-empty"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(0)
  })

  it('ignores an invalid select value and a second change while a save is in flight', async () => {
    const wrapper = await mountView()
    const webhook = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    const webhookElement = webhook.element as HTMLSelectElement
    webhookElement.value = 'bogus'
    await webhook.trigger('change')
    expect(webhookElement.value).toBe('on')
    expect(vi.mocked(api.PUT)).not.toHaveBeenCalled()

    let resolvePut: (value: { data: unknown; error: undefined }) => void = () => {}
    const pending = new Promise<{ data: unknown; error: undefined }>((resolve) => {
      resolvePut = resolve
    })
    api.PUT = vi.fn(() => pending) as unknown as typeof api.PUT

    const charts = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    await charts.setValue('off')
    await webhook.setValue('off')
    expect(webhookElement.value).toBe('on')
    expect(vi.mocked(api.PUT)).toHaveBeenCalledTimes(1)

    resolvePut({ data: { name: 'dashboard_charts', position: 'off', enabled: false }, error: undefined })
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved dashboard_charts.')
  })

  it('applies the requested position when the save response carries no body and reports a thrown save', async () => {
    const wrapper = await mountView()
    vi.mocked(api.PUT).mockResolvedValueOnce({ data: undefined, error: undefined } as never)
    const select = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    await select.setValue('off')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-state-chip"]')[1].text()).toBe('Off')
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved dashboard_charts.')

    vi.mocked(api.PUT).mockRejectedValueOnce(new Error('network down'))
    await select.setValue('on')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('network down')
    expect((wrapper.find('[data-testid="feature-position-dashboard_charts"]').element as HTMLSelectElement).value).toBe('off')
  })

  it('renders an aggregate override summary when present and reserves the default line for no overrides', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'aggregate_flag',
          description: 'Aggregate',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: null,
          override_summary: '3 people turned this off, 1 turned it on',
        },
        {
          name: 'org_override_flag',
          description: 'Org override',
          tier: 'community',
          currently_active: false,
          source: 'default',
          organisation_position: 'off',
        },
        {
          name: 'default_flag',
          description: 'Default',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: null,
        },
      ],
    }
    const wrapper = await mountView({ plan: { data: plan, error: undefined }, org: { data: { flags: [] }, error: undefined } })
    const metas = wrapper.findAll('[data-testid="feature-meta"]').map((node) => node.text())
    expect(metas[0]).toContain('3 people turned this off, 1 turned it on')
    expect(metas[0]).not.toContain('Everyone is using the default')
    expect(metas[1]).toContain('Your organisation has set an override')
    expect(metas[2]).toContain('Everyone is using the default')
  })

  it('honours explicit instance_available flags over the derived source state', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'killed_explicit',
          description: 'Killed explicitly',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: null,
          instance_available: false,
        },
        {
          name: 'restored_explicit',
          description: 'Restored explicitly',
          tier: 'community',
          currently_active: false,
          source: 'instance',
          organisation_position: 'on',
          instance_available: true,
        },
      ],
    }
    const wrapper = await mountView({ plan: { data: plan, error: undefined }, org: { data: { flags: [] }, error: undefined } })
    const chips = wrapper.findAll('[data-testid="feature-state-chip"]').map((node) => node.text())
    expect(chips).toEqual(['Not on this instance', 'On'])
  })

  it('shows the Advanced settings instance kill switch and the Advanced set marker for system admins', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView()

    expect(wrapper.find('[data-testid="features-advanced-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="features-advanced-toggle"]').text()).toContain('Advanced settings')
    expect(wrapper.find('[data-testid="features-advanced-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-advanced-set"]').exists()).toBe(true)

    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    expect(wrapper.find('[data-testid="features-advanced-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="feature-advanced-set"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('Available on this instance')
    const toggle = wrapper.find('[data-testid="feature-instance-toggle-instance_off_flag"]')
    expect(toggle.exists()).toBe(true)
    expect(toggle.attributes('aria-checked')).toBe('false')
  })

  it('writes the instance availability kill switch and reloads the feature rows', async () => {
    authState.isSystemAdmin = true
    const restoredPlan = {
      ...planPayload,
      flags: planPayload.flags.map((flag) => {
        if (flag.name !== 'instance_off_flag') return flag
        return {
          ...flag,
          instance_available: true,
          source: 'organisation',
          currently_active: true,
        }
      }),
    }
    const wrapper = await mountView({
      put: { data: { name: 'instance_off_flag', available: true }, error: undefined },
      planAfterInstancePut: restoredPlan,
    })

    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    await wrapper.find('[data-testid="feature-instance-toggle-instance_off_flag"]').trigger('click')
    await flushPromises()

    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith(
      '/api/v1/admin/feature-flags/{flag_name}/instance-availability',
      expect.objectContaining({
        params: { path: { flag_name: 'instance_off_flag' } },
        body: { available: true },
      }),
    )
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved availability for instance_off_flag.')
    const row = wrapper.findAll('[data-testid="feature-row"]')[3]
    expect(row.find('[data-testid="feature-state-chip"]').text()).toBe('On')
  })

  it('reports an error and a thrown failure from the instance availability write', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView({ put: { data: null, error: 'cannot kill' } })
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    await wrapper.find('[data-testid="feature-instance-toggle-instance_off_flag"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('cannot kill')
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('Failed to update availability')

    vi.mocked(api.PUT).mockRejectedValueOnce(new Error('instance network down'))
    await wrapper.find('[data-testid="feature-instance-toggle-instance_off_flag"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('instance network down')
  })

  it('ignores a second instance toggle while the first write is in flight', async () => {
    authState.isSystemAdmin = true
    let resolvePut: (value: { data: unknown; error: undefined }) => void = () => {}
    const pending = new Promise<{ data: unknown; error: undefined }>((resolve) => {
      resolvePut = resolve
    })
    const wrapper = await mountView()
    vi.mocked(api.PUT).mockReturnValueOnce(pending as never)
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    const first = wrapper.find('[data-testid="feature-instance-toggle-instance_off_flag"]')
    const second = wrapper.find('[data-testid="feature-instance-toggle-webhook_notification_log"]')
    await first.trigger('click')
    expect(second.attributes('disabled')).toBeDefined()
    await second.trigger('click')
    expect(vi.mocked(api.PUT)).toHaveBeenCalledTimes(1)

    resolvePut({ data: { name: 'instance_off_flag', available: true }, error: undefined })
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved availability for instance_off_flag.')
  })

  it('toggles developer mode from the Advanced settings disclosure', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView()
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    vi.mocked(api.PUT).mockResolvedValueOnce({ data: { enabled: true }, error: undefined } as never)
    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith('/api/v1/admin/dev-mode', { body: { enabled: true } })
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('true')

    vi.mocked(api.PUT).mockResolvedValueOnce({ data: undefined, error: undefined } as never)
    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('false')

    vi.mocked(api.PUT).mockResolvedValueOnce({ data: null, error: 'nope' } as never)
    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="developer-mode-error"]').text()).toContain('nope')
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('false')

    vi.mocked(api.PUT).mockRejectedValueOnce(new Error('dev network down'))
    await wrapper.find('[data-testid="developer-mode-error"] [data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="developer-mode-error"]').text()).toContain('dev network down')
  })

  it('renders pulse skeleton placeholders and reports a timeout when the load stalls', async () => {
    vi.useFakeTimers()
    try {
      mockApi({ planNever: true })
      const pinia = createPinia()
      setActivePinia(pinia)
      const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
      await flushPromises()

      expect(wrapper.find('[data-testid="features-loading"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="features-loading"] .animate-pulse').exists()).toBe(true)
      expect(wrapper.text()).toContain('Loading features...')

      await vi.advanceTimersByTimeAsync(15000)
      await flushPromises()
      expect(wrapper.find('[data-testid="features-load-error"]').text()).toContain('Request timed out after 15000ms')
    } finally {
      vi.useRealTimers()
    }
  })
})

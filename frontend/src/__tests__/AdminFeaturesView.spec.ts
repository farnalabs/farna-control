import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'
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
} = {}) {
  const plan = overrides.plan ?? { data: planPayload, error: undefined }
  const org = overrides.org ?? { data: orgFlagsPayload, error: undefined }
  api.GET = vi.fn((path: string) => {
    if (path === '/api/v1/plan') return Promise.resolve(plan)
    if (path === '/api/v1/admin/org/feature-flags') return Promise.resolve(org)
    return Promise.resolve({ data: null, error: 'Unknown route' })
  }) as unknown as typeof api.GET
  api.PUT = vi.fn().mockResolvedValue(overrides.put ?? { data: undefined, error: undefined }) as unknown as typeof api.PUT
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
    expect(wrapper.findAll('[data-testid="feature-meta"]').every((node) => node.text().includes('Everyone is using the default'))).toBe(true)
    expect(rows[0].find('[data-testid="feature-meta"]').text()).toContain('Reveals Webhook Deliveries')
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
})

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { mount, flushPromises, enableAutoUnmount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { api } from '../lib/api/client'
import { isNavItemVisible, type NavItem } from '../config/navigation'
import { useNavVisibilityContext } from '../composables/useNavVisibilityContext'
import { usePlanStore } from '../stores/planStore'
import AdminFeaturesView from '../views/AdminFeaturesView.vue'

// Every test mounts the view; unmount after each test so pending plan and
// capability requests cannot settle into a later spec's shared API mock.
enableAutoUnmount(afterEach)

const authState = vi.hoisted(() => ({ isSystemAdmin: false }))

vi.mock('../composables/useCurrentUser', async () => {
  const { ref } = await import('vue')
  return {
    useCurrentUser: () => ({ isSystemAdmin: ref(authState.isSystemAdmin), jwtPayload: ref(null) }),
  }
})

const planPayload = {
  license: { tier: 'community', expires_at: null, org_id: null },
  dev_mode: false,
  entitlements: [
    { key: 'identity', name: 'Identity', description: 'Identity', granted: false, flags: ['sso'] },
  ],
  flags: [
    {
      name: 'webhook_notification_log',
      display_name: 'Webhook notification log',
      description: 'Webhook notification delivery log',
      tier: 'community',
      currently_active: true,
      category: 'core',
      non_configurable_reason: null,
      source: 'default',
      organisation_position: 'on',
    },
    {
      name: 'dashboard_charts',
      display_name: 'Dashboard charts',
      description: 'Dashboard trend charts',
      tier: 'community',
      currently_active: true,
      category: 'core',
      non_configurable_reason: null,
      source: 'default',
      organisation_position: 'available',
    },
    {
      name: 'system_maps',
      display_name: 'System Maps',
      description: 'Beta preview: System Maps authoring',
      tier: 'community',
      currently_active: false,
      category: 'optional',
      non_configurable_reason: null,
      source: 'default',
      organisation_position: null,
    },
    {
      name: 'instance_off_flag',
      display_name: 'Instance off flag',
      description: 'Disabled on this instance',
      tier: 'community',
      currently_active: false,
      category: 'not_configurable',
      non_configurable_reason: 'unclassified',
      source: 'instance',
      organisation_position: 'on',
    },
    {
      name: 'sso',
      display_name: 'Single sign-on (SSO)',
      description: 'Single sign-on via OIDC / SAML 2.0 providers',
      tier: 'team',
      currently_active: false,
      category: 'not_configurable',
      non_configurable_reason: 'team_entitlement',
      source: 'default',
      organisation_position: null,
    },
  ],
}

const orgFlagsPayload = {
  flags: [
    {
      name: 'webhook_notification_log',
      display_name: 'Webhook notification log',
      description: 'Webhook notification delivery log',
      category: 'core',
      non_configurable_reason: null,
      enabled: true,
      overridden: true,
      default: true,
      position: 'on',
    },
    {
      name: 'dashboard_charts',
      display_name: 'Dashboard charts',
      description: 'Dashboard trend charts',
      category: 'core',
      non_configurable_reason: null,
      enabled: true,
      overridden: true,
      default: false,
      position: 'available',
    },
    {
      name: 'system_maps',
      display_name: 'System Maps',
      description: 'Beta preview: System Maps authoring',
      category: 'optional',
      non_configurable_reason: null,
      enabled: false,
      overridden: false,
      default: false,
      position: null,
    },
    {
      name: 'instance_off_flag',
      display_name: 'Instance off flag',
      description: 'Disabled on this instance',
      category: 'not_configurable',
      non_configurable_reason: 'unclassified',
      enabled: false,
      overridden: true,
      default: true,
      position: 'on',
    },
  ],
}

interface ApiResult {
  data?: unknown
  error?: unknown
}

const assistantCapabilityPayload = {
  stored_tier: 'disabled',
  effective_tier: 'disabled',
  hard_disabled: true,
  capabilities: [],
  tiers: [
    { value: 'disabled', capabilities: [] },
    { value: 'chat_only', capabilities: ['chat'] },
    { value: 'ui_read', capabilities: ['chat', 'ui_read'] },
    { value: 'full', capabilities: ['chat', 'ui_read', 'edit'] },
  ],
}

interface MockApiOptions {
  plan?: ApiResult
  org?: ApiResult
  planReject?: unknown
  orgReject?: unknown
  assistantCapability?: ApiResult
  assistantCapabilityReject?: unknown
  assistantCapabilityHang?: boolean
  put?: ApiResult | ((path: string, request: unknown) => ApiResult | Promise<ApiResult>)
}

function cloneResult(result: ApiResult): ApiResult {
  return { ...result, data: result.data === undefined ? undefined : structuredClone(result.data) }
}

function mockApi(overrides: MockApiOptions = {}) {
  const plan = overrides.plan ? cloneResult(overrides.plan) : { data: structuredClone(planPayload), error: undefined }
  const org = overrides.org ? cloneResult(overrides.org) : { data: structuredClone(orgFlagsPayload), error: undefined }
  const assistantCapability = overrides.assistantCapability
    ? cloneResult(overrides.assistantCapability)
    : { data: structuredClone(assistantCapabilityPayload), error: undefined }
  api.GET = vi.fn((path: string) => {
    if (path === '/api/v1/plan') {
      if (overrides.planReject) return Promise.reject(overrides.planReject)
      return Promise.resolve(cloneResult(plan))
    }
    if (path === '/api/v1/auth/permissions') {
      return Promise.resolve({ data: { permissions: [] }, error: undefined })
    }
    if (path === '/api/v1/admin/org/feature-flags') {
      if (overrides.orgReject) return Promise.reject(overrides.orgReject)
      return Promise.resolve(cloneResult(org))
    }
    if (path === '/api/v1/admin/feature-flags/assistant-capability') {
      if (overrides.assistantCapabilityHang) return new Promise<ApiResult>(() => {})
      if (overrides.assistantCapabilityReject) return Promise.reject(overrides.assistantCapabilityReject)
      return Promise.resolve(cloneResult(assistantCapability))
    }
    return Promise.resolve({ data: null, error: 'Unknown route' })
  }) as unknown as typeof api.GET
  const put = overrides.put
  api.PUT = vi.fn((path: string, request?: unknown) => {
    if (typeof put === 'function') {
      try {
        return Promise.resolve(put(path, request))
      } catch (err) {
        return Promise.reject(err)
      }
    }
    return Promise.resolve(put ?? { data: undefined, error: undefined })
  }) as unknown as typeof api.PUT
}

async function expandAllGroups(wrapper: ReturnType<typeof mount>) {
  for (const group of ['core', 'not_configurable']) {
    const toggle = wrapper.find(`[data-testid="features-group-toggle-${group}"]`)
    if (toggle.exists() && toggle.attributes('aria-expanded') === 'false') {
      await toggle.trigger('click')
      await flushPromises()
    }
  }
}

async function mountView(overrides: MockApiOptions = {}, options: { expandAll?: boolean } = {}) {
  mockApi(overrides)
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
  for (let i = 0; i < 10; i++) await flushPromises()
  if (options.expandAll !== false) await expandAllGroups(wrapper)
  return wrapper
}

function rowByName(wrapper: ReturnType<typeof mount>, name: string) {
  return wrapper
    .findAll('[data-testid="feature-row"]')
    .find((row) => row.attributes('data-flag-name') === name)
}

describe('AdminFeaturesView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    authState.isSystemAdmin = false
    mockApi()
  })

  it('renders the header and one row per feature with the adoption line per organisation override', async () => {
    const wrapper = await mountView()

    expect(wrapper.find('h1').text()).toBe('Features')
    expect(wrapper.text()).toContain("Decide what your organisation can use, and what starts in everyone's sidebar.")
    const rows = wrapper.findAll('[data-testid="feature-row"]')
    expect(rows).toHaveLength(5)
    expect(rows.map((row) => row.find('h2').text())).toEqual([
      'System Maps',
      'Webhook notification log',
      'Dashboard charts',
      'Instance off flag',
      'Single sign-on (SSO)',
    ])
    const webhookRow = rowByName(wrapper, 'webhook_notification_log')
    expect(webhookRow?.find('h2').text()).toBe('Webhook notification log')
    expect(webhookRow?.text()).toContain('Webhook notification delivery log')
    expect(webhookRow?.text()).not.toContain('webhook_notification_log')
    expect(rowByName(wrapper, 'sso')?.find('h2').text()).toBe('Single sign-on (SSO)')
    const chips = wrapper.findAll('[data-testid="feature-state-chip"]').map((node) => node.text())
    expect(chips).toEqual(['Off', 'On', 'Available', 'Not on this instance', 'Not licensed'])

    const metaByName = (name: string) => rowByName(wrapper, name)?.find('[data-testid="feature-meta"]').text() ?? ''
    expect(metaByName('webhook_notification_log')).toContain('Reveals Webhook Deliveries')
    expect(metaByName('webhook_notification_log')).toContain('Overridden for your organisation: On')
    expect(metaByName('webhook_notification_log')).not.toContain('Everyone is using the default')
    expect(metaByName('dashboard_charts')).toContain('Overridden for your organisation: Available')
    expect(metaByName('system_maps')).toContain('Everyone is using the default')
    expect(metaByName('instance_off_flag')).toContain('Overridden for your organisation: On')
    expect(metaByName('sso')).toContain('Everyone is using the default')
  })

  it('renders an em dash for a flag with no description', async () => {
    const wrapper = await mountView({
      plan: {
        data: {
          ...planPayload,
          flags: [{ ...planPayload.flags[0], description: '', organisation_position: null }],
        },
        error: undefined,
      },
      org: { data: { flags: [] }, error: undefined },
    })
    expect(wrapper.find('[data-testid="feature-row"]').text()).toContain('—')
  })

  it('filters rows by search query and by state', async () => {
    const wrapper = await mountView()
    const search = wrapper.find('[data-testid="features-search"]')
    await search.setValue('charts')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('Dashboard charts')

    await search.setValue('')
    await flushPromises()
    await wrapper.find('[data-testid="features-state-filter"]').setValue('not_available')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('Instance off flag')

    await wrapper.find('[data-testid="features-state-filter"]').setValue('not_licensed')
    await flushPromises()
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('Single sign-on (SSO)')

    await search.setValue('no-match')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="features-empty"]').text()).toContain('No feature matches the current search and state filter.')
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

    expect(wrapper.find('[data-testid="feature-position-sso"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-position-instance_off_flag"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'sso')?.find('select').exists()).toBe(false)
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

  it('falls back to the org item overridden and enabled flags when positions are absent', async () => {
    const plan = {
      ...planPayload,
      flags: planPayload.flags.map((flag) => ({ ...flag, organisation_position: null })),
    }
    const org = {
      flags: [
        { name: 'webhook_notification_log', enabled: true, overridden: true, position: null },
        { name: 'dashboard_charts', enabled: false, overridden: true, position: null },
        { name: 'system_maps', enabled: false, overridden: false, position: null },
      ],
    }
    const wrapper = await mountView({
      plan: { data: plan, error: undefined },
      org: { data: org, error: undefined },
    })
    expect((wrapper.find('[data-testid="feature-position-webhook_notification_log"]').element as HTMLSelectElement).value).toBe('on')
    expect((wrapper.find('[data-testid="feature-position-dashboard_charts"]').element as HTMLSelectElement).value).toBe('off')
    expect(rowByName(wrapper, 'dashboard_charts')?.find('[data-testid="feature-state-chip"]').text()).toBe('Off')
    expect(rowByName(wrapper, 'system_maps')?.find('[data-testid="feature-meta"]').text()).toContain('Everyone is using the default')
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
    const row = rowByName(wrapper, 'dashboard_charts')!
    expect(row.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect(row.find('[data-testid="feature-meta"]').text()).toContain('Overridden for your organisation: On')
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved Dashboard charts.')
  })

  it('falls back to the requested position when the PUT response omits it and tolerates an unknown org list body', async () => {
    const wrapper = await mountView({
      org: { data: { items: [], total: 0 }, error: undefined },
      put: { data: undefined, error: undefined },
    })
    const select = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    await select.setValue('on')
    await flushPromises()
    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith(
      '/api/v1/admin/org/feature-flags/{flag_name}',
      expect.objectContaining({ body: { position: 'on' } }),
    )
    expect(rowByName(wrapper, 'dashboard_charts')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
  })

  it('ignores an invalid position and restores the select without calling the API', async () => {
    const wrapper = await mountView()
    const select = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    ;(select.element as HTMLSelectElement).value = 'bogus'
    await select.trigger('change')
    await flushPromises()
    expect(vi.mocked(api.PUT)).not.toHaveBeenCalled()
    expect((select.element as HTMLSelectElement).value).toBe('on')
  })

  it('ignores a second position change while a save is in flight', async () => {
    let resolvePut: (value: ApiResult) => void = () => {}
    const putMock = vi.fn(
      () =>
        new Promise<ApiResult>((resolve) => {
          resolvePut = resolve
        }),
    )
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)

    const first = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    const second = wrapper.find('[data-testid="feature-position-dashboard_charts"]')
    await first.setValue('off')
    await second.setValue('on')
    await flushPromises()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect((second.element as HTMLSelectElement).value).toBe('available')

    resolvePut({ data: { position: 'off', enabled: false }, error: undefined })
    await flushPromises()
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('Off')
  })

  it('ignores an instance toggle while another save is in flight', async () => {
    authState.isSystemAdmin = true
    let resolvePut: (value: ApiResult) => void = () => {}
    const putMock = vi.fn(
      () =>
        new Promise<ApiResult>((resolve) => {
          resolvePut = resolve
        }),
    )
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    await wrapper.find('[data-testid="feature-position-webhook_notification_log"]').setValue('off')
    await wrapper.find('[data-testid="feature-instance-dashboard_charts"]').trigger('click')
    await flushPromises()
    expect(putMock).toHaveBeenCalledTimes(1)

    resolvePut({ data: { position: 'off', enabled: false }, error: undefined })
    await flushPromises()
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
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
  })

  it('reports an error when the save request throws and restores the select', async () => {
    const wrapper = await mountView({
      put: () => Promise.reject(new Error('network down')),
    })

    const select = wrapper.find('[data-testid="feature-position-webhook_notification_log"]')
    await select.setValue('off')
    await flushPromises()

    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('network down')
    expect((select.element as HTMLSelectElement).value).toBe('on')
  })

  it('renders a skeleton placeholder loading state without a spinner', async () => {
    api.GET = vi.fn(() => new Promise<never>(() => {})) as unknown as typeof api.GET
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    await flushPromises()
    const loading = wrapper.find('[data-testid="features-loading"]')
    expect(loading.exists()).toBe(true)
    expect(loading.attributes('aria-busy')).toBe('true')
    expect(loading.findAll('.animate-pulse').length).toBeGreaterThan(0)
    expect(loading.find('.animate-spin').exists()).toBe(false)
    expect(loading.text()).toContain('Loading features...')
    wrapper.unmount()
  })

  it('shows a retryable error when the plan cannot be loaded and when the request rejects', async () => {
    const resolvedError = await mountView({ plan: { data: null, error: 'plan unavailable' } })
    expect(resolvedError.find('[data-testid="features-load-error"]').text()).toContain('plan unavailable')
    expect(resolvedError.find('[data-testid="features-load-error"]').find('[data-testid="error-alert-retry"]').exists()).toBe(true)

    const rejected = await mountView({ planReject: new Error('plan offline') })
    expect(rejected.find('[data-testid="features-load-error"]').text()).toContain('plan offline')
  })

  it('renders the empty state with a description when the plan has no flags', async () => {
    const wrapper = await mountView({
      plan: { data: { license: { tier: 'community' } }, error: undefined },
      org: { data: { items: [], total: 0 }, error: undefined },
    })
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="features-empty"]').text()).toContain('No features match your search.')
    expect(wrapper.find('[data-testid="features-empty"]').text()).toContain('No feature matches the current search and state filter.')
  })

  it('still renders rows but hides every control when the admin list fails', async () => {
    const wrapper = await mountView({ org: { data: null, error: 'org list down' } })
    expect(wrapper.find('[data-testid="features-org-load-error"]').text()).toContain('org list down')
    expect(wrapper.findAll('[data-testid="feature-row"]')).toHaveLength(5)
    expect(wrapper.findAll('select')).toHaveLength(1)

    const rejected = await mountView({ orgReject: new Error('org list unreachable') })
    expect(rejected.find('[data-testid="features-org-load-error"]').text()).toContain('org list unreachable')
    expect(rejected.findAll('[data-testid="feature-row"]')).toHaveLength(5)
  })

  it('hides every advanced control from a caller who is not a system administrator', async () => {
    authState.isSystemAdmin = false
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="features-advanced-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="features-advanced-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-instance-control"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-instance-webhook_notification_log"]').exists()).toBe(false)
    const offRow = rowByName(wrapper, 'instance_off_flag')
    expect(offRow?.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
    expect(offRow?.find('[data-testid="feature-advanced-marker"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-advanced-marker"]').exists()).toBe(false)
  })

  it('renders the Advanced settings disclosure for a system administrator with hidden controls and facts still visible', async () => {
    authState.isSystemAdmin = true
    mockApi()
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] }, attachTo: document.body })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)
    const trigger = wrapper.find('[data-testid="features-advanced-toggle"]')
    expect(trigger.exists()).toBe(true)
    expect(trigger.text()).toContain('Advanced settings')
    expect(trigger.text()).toContain('Developer mode and instance availability')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    const controlsId = trigger.attributes('aria-controls')
    expect(controlsId).toBeTruthy()
    expect(wrapper.find('[data-testid="features-advanced-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-instance-control"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'instance_off_flag')?.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
    expect(rowByName(wrapper, 'instance_off_flag')?.find('[data-testid="feature-advanced-marker"]').exists()).toBe(true)

    ;(trigger.element as HTMLElement).focus()
    await trigger.trigger('click')
    expect(trigger.attributes('aria-expanded')).toBe('true')
    expect(document.activeElement).toBe(trigger.element)
    const panel = wrapper.find('[data-testid="features-advanced-panel"]')
    expect(panel.exists()).toBe(true)
    const region = wrapper.find(`#${controlsId}`)
    expect(region.exists()).toBe(true)
    expect(region.find('[data-testid="features-advanced-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="feature-instance-control"]')).toHaveLength(5)
    expect(rowByName(wrapper, 'instance_off_flag')?.find('[data-testid="feature-advanced-marker"]').exists()).toBe(false)

    await trigger.trigger('click')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="features-advanced-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="feature-instance-control"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows an Advanced set marker on the trigger while developer mode is non-default and collapsed', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView({
      plan: { data: { ...planPayload, dev_mode: true }, error: undefined },
    })
    const trigger = wrapper.find('[data-testid="features-advanced-toggle"]')
    expect(wrapper.find('[data-testid="features-dev-mode-marker"]').text()).toContain('Advanced set')
    await trigger.trigger('click')
    expect(wrapper.find('[data-testid="features-dev-mode-marker"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('true')
  })

  it('writes the developer-mode toggle and falls back to the requested value when the response omits enabled', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView({ put: { data: undefined, error: undefined } })
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    const toggle = wrapper.find('[data-testid="developer-mode-toggle"]')
    expect(toggle.attributes('aria-checked')).toBe('false')
    await toggle.trigger('click')
    await flushPromises()
    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith('/api/v1/admin/dev-mode', { body: { enabled: true } })
    expect(toggle.attributes('aria-checked')).toBe('true')
  })

  it('syncs planStore devMode so nav visibility reflects a successful developer-mode toggle', async () => {
    authState.isSystemAdmin = true
    const putMock = vi.fn(async (path: string) =>
      path === '/api/v1/admin/dev-mode'
        ? { data: { enabled: true, source: 'db' }, error: undefined }
        : { data: undefined, error: undefined },
    )
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    const store = usePlanStore()
    const navContext = useNavVisibilityContext()
    const unreleasedItem: NavItem = {
      to: '/preview-only',
      icon: 'File',
      label: 'Preview',
      labelKey: 'preview',
      visibility: 'unreleased',
    }
    expect(store.devMode).toBe(false)
    expect(navContext.value.devMode).toBe(false)
    expect(isNavItemVisible(unreleasedItem, navContext.value)).toBe(false)

    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()

    expect(putMock).toHaveBeenCalledWith('/api/v1/admin/dev-mode', { body: { enabled: true } })
    expect(store.devMode).toBe(true)
    expect(navContext.value.devMode).toBe(true)
    expect(isNavItemVisible(unreleasedItem, navContext.value)).toBe(true)
  })

  it('disables the developer-mode toggle while saving and ignores overlapping clicks', async () => {
    authState.isSystemAdmin = true
    let resolvePut: (value: ApiResult) => void = () => {}
    const putMock = vi.fn(
      () =>
        new Promise<ApiResult>((resolve) => {
          resolvePut = resolve
        }),
    )
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    const toggle = wrapper.find('[data-testid="developer-mode-toggle"]')
    expect(toggle.attributes('disabled')).toBeUndefined()
    const button = toggle.element as HTMLButtonElement
    button.click()
    button.click()
    await flushPromises()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect(toggle.attributes('disabled')).toBeDefined()
    expect(toggle.attributes('aria-disabled')).toBe('true')

    resolvePut({ data: { enabled: true, source: 'db' }, error: undefined })
    await flushPromises()
    expect(toggle.attributes('disabled')).toBeUndefined()
    expect(toggle.attributes('aria-checked')).toBe('true')
  })

  it('updates developer mode from the response and reports failure with a retry for the requested value', async () => {
    authState.isSystemAdmin = true
    let calls = 0
    const putMock = vi.fn(async (path: string, request: unknown) => {
      if (path !== '/api/v1/admin/dev-mode') return { data: undefined, error: undefined }
      calls += 1
      void request
      if (calls === 1) return { data: null, error: 'not allowed' }
      return { data: { enabled: true, source: 'db' }, error: undefined }
    })
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-dev-mode-error"]').text()).toContain('Failed to update developer mode:')
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('false')

    await wrapper.find('[data-testid="features-dev-mode-error"] [data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(putMock).toHaveBeenCalledTimes(2)
    expect(putMock).toHaveBeenLastCalledWith('/api/v1/admin/dev-mode', { body: { enabled: true } })
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('true')
    expect(wrapper.find('[data-testid="features-dev-mode-error"]').exists()).toBe(false)
  })

  it('reports a thrown developer-mode rejection with a retry for the requested value', async () => {
    authState.isSystemAdmin = true
    let calls = 0
    const putMock = vi.fn(async (path: string) => {
      if (path !== '/api/v1/admin/dev-mode') return { data: undefined, error: undefined }
      calls += 1
      if (calls === 1) throw new Error('network down')
      return { data: { enabled: true }, error: undefined }
    })
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    await wrapper.find('[data-testid="developer-mode-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-dev-mode-error"]').text()).toContain('network down')
    await wrapper.find('[data-testid="features-dev-mode-error"] [data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="developer-mode-toggle"]').attributes('aria-checked')).toBe('true')
  })

  it('toggles instance availability off and restores it using the organisation position', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView({
      put: { data: { name: 'instance_off_flag', available: true }, error: undefined },
    })
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    const row = rowByName(wrapper, 'instance_off_flag')!
    const toggle = row.find('[data-testid="feature-instance-instance_off_flag"]')
    expect(toggle.attributes('aria-checked')).toBe('false')
    await toggle.trigger('click')
    await flushPromises()
    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith(
      '/api/v1/admin/feature-flags/{flag_name}/instance-availability',
      expect.objectContaining({
        params: { path: { flag_name: 'instance_off_flag' } },
        body: { available: true },
      }),
    )
    expect(rowByName(wrapper, 'instance_off_flag')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect(wrapper.find('[data-testid="features-save-status"]').text()).toContain('Saved Instance off flag.')
  })

  it('kills instance availability and shows the collapsed Advanced set marker', async () => {
    authState.isSystemAdmin = true
    const wrapper = await mountView({
      put: { data: { name: 'webhook_notification_log', available: false }, error: undefined },
    })
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    await wrapper.find('[data-testid="feature-instance-webhook_notification_log"]').trigger('click')
    await flushPromises()
    const row = rowByName(wrapper, 'webhook_notification_log')!
    expect(row.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
    expect(row.find('[data-testid="feature-position-webhook_notification_log"]').exists()).toBe(false)

    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-advanced-marker"]').text()).toBe('Advanced set')
  })

  it('restores an instance-disabled flag with no organisation position back to the default layer', async () => {
    authState.isSystemAdmin = true
    let call = 0
    const putMock = vi.fn(async () => {
      call += 1
      return { data: { available: call === 1 ? false : true }, error: undefined }
    })
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    const toggle = () => rowByName(wrapper, 'system_maps')?.find('[data-testid="feature-instance-system_maps"]')
    await toggle()?.trigger('click')
    await flushPromises()
    expect(rowByName(wrapper, 'system_maps')?.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
    await toggle()?.trigger('click')
    for (let i = 0; i < 10; i++) await flushPromises()
    expect(rowByName(wrapper, 'system_maps')?.find('[data-testid="feature-state-chip"]').text()).toBe('Off')
    expect((wrapper.find('[data-testid="feature-position-system_maps"]').element as HTMLSelectElement).value).toBe('off')
  })

  it('restores an instance-disabled default-ON flag with no organisation position back to On', async () => {
    authState.isSystemAdmin = true
    const plan = {
      ...planPayload,
      flags: planPayload.flags.map((flag) =>
        flag.name === 'webhook_notification_log' ? { ...flag, organisation_position: null } : flag,
      ),
    }
    const org = {
      ...orgFlagsPayload,
      flags: orgFlagsPayload.flags.map((item) =>
        item.name === 'webhook_notification_log'
          ? { ...item, enabled: true, overridden: false, default: true, position: null }
          : item,
      ),
    }
    let call = 0
    const putMock = vi.fn(async () => {
      call += 1
      return { data: { available: call === 1 ? false : true }, error: undefined }
    })
    mockApi({ plan: { data: plan, error: undefined }, org: { data: org, error: undefined }, put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')

    const toggle = () => rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-instance-webhook_notification_log"]')
    await toggle()?.trigger('click')
    await flushPromises()
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
    await toggle()?.trigger('click')
    for (let i = 0; i < 10; i++) await flushPromises()
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect((wrapper.find('[data-testid="feature-position-webhook_notification_log"]').element as HTMLSelectElement).value).toBe('on')
  })

  it('reports instance availability errors and falls back when the response omits available', async () => {
    authState.isSystemAdmin = true
    let call = 0
    const putMock = vi.fn(async () => {
      call += 1
      if (call === 1) return { data: null, error: 'instance denied' }
      if (call === 2) throw new Error('instance network down')
      return { data: { name: 'webhook_notification_log' }, error: undefined }
    })
    mockApi({ put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult> })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()
    await expandAllGroups(wrapper)
    await wrapper.find('[data-testid="features-advanced-toggle"]').trigger('click')
    const toggle = () => wrapper.find('[data-testid="feature-instance-webhook_notification_log"]')

    await toggle().trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('instance denied')
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')

    await toggle().trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-save-error"]').text()).toContain('instance network down')

    await toggle().trigger('click')
    await flushPromises()
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-state-chip"]').text()).toBe('Not on this instance')
  })

  it('groups features by backend category with optional open and both warning groups collapsed', async () => {
    const wrapper = await mountView({}, { expandAll: false })

    const groupSections = wrapper.findAll('section[data-testid^="features-group-"]')
    expect(groupSections.map((section) => section.attributes('data-testid'))).toEqual([
      'features-group-optional',
      'features-group-core',
      'features-group-not_configurable',
    ])

    const optionalToggle = wrapper.find('[data-testid="features-group-toggle-optional"]')
    const coreToggle = wrapper.find('[data-testid="features-group-toggle-core"]')
    const notConfigurableToggle = wrapper.find('[data-testid="features-group-toggle-not_configurable"]')
    expect(optionalToggle.element.tagName).toBe('BUTTON')
    expect(optionalToggle.attributes('aria-expanded')).toBe('true')
    expect(coreToggle.attributes('aria-expanded')).toBe('false')
    expect(notConfigurableToggle.attributes('aria-expanded')).toBe('false')
    expect(optionalToggle.text()).toContain('Optional')
    expect(optionalToggle.text()).toContain('1 feature')
    expect(coreToggle.text()).toContain('Core')
    expect(coreToggle.text()).toContain('2 features')
    expect(notConfigurableToggle.text()).toContain('Not configurable')
    expect(notConfigurableToggle.text()).toContain('2 features')

    expect(rowByName(wrapper, 'system_maps')).toBeDefined()
    expect(rowByName(wrapper, 'system_maps')?.find('[data-testid="feature-non-configurable-reason"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'webhook_notification_log')).toBeUndefined()
    expect(rowByName(wrapper, 'dashboard_charts')).toBeUndefined()
    expect(rowByName(wrapper, 'instance_off_flag')).toBeUndefined()
    expect(rowByName(wrapper, 'sso')).toBeUndefined()

    const coreWarning = wrapper.find('[data-testid="features-core-warning"]')
    expect(coreWarning.exists()).toBe(true)
    expect(coreWarning.text()).toContain('These functions support standard product behaviour.')
    expect(coreWarning.attributes('role')).toBeUndefined()
    expect(coreWarning.attributes('aria-live')).toBeUndefined()
    expect(wrapper.find('[data-testid="features-group-not_configurable"] [data-testid="features-core-warning"]').exists()).toBe(false)

    const controlsId = coreToggle.attributes('aria-controls')
    expect(controlsId).toBeTruthy()
    await coreToggle.trigger('click')
    expect(coreToggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.find(`#${controlsId}`).exists()).toBe(true)
    expect(rowByName(wrapper, 'webhook_notification_log')).toBeDefined()
    expect(rowByName(wrapper, 'dashboard_charts')).toBeDefined()

    await notConfigurableToggle.trigger('click')
    expect(notConfigurableToggle.attributes('aria-expanded')).toBe('true')
    const ssoRow = rowByName(wrapper, 'sso')
    expect(ssoRow).toBeDefined()
    expect(ssoRow?.find('[data-testid="feature-non-configurable-reason"]').text()).toBe(
      'Included with a Team licence. It cannot be changed for your organisation here.',
    )
    expect(ssoRow?.find('select').exists()).toBe(false)
    const instanceRow = rowByName(wrapper, 'instance_off_flag')
    expect(instanceRow?.find('[data-testid="feature-non-configurable-reason"]').text()).toBe(
      'This feature is not classified for organisation-level control.',
    )

    await optionalToggle.trigger('click')
    expect(optionalToggle.attributes('aria-expanded')).toBe('false')
    expect(rowByName(wrapper, 'system_maps')).toBeUndefined()
  })

  it('derives group membership strictly from the backend category rather than runtime state or tier', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'inactive_core',
          display_name: 'Inactive core',
          description: 'Core feature that is off',
          tier: 'team',
          currently_active: false,
          category: 'core',
          non_configurable_reason: null,
          source: 'default',
          organisation_position: 'off',
        },
        {
          name: 'active_not_configurable',
          display_name: 'Active not configurable',
          description: 'Active community feature that cannot be configured',
          tier: 'community',
          currently_active: true,
          category: 'not_configurable',
          non_configurable_reason: 'system_admin_only',
          source: 'default',
          organisation_position: 'on',
        },
        {
          name: 'active_optional',
          display_name: 'Active optional',
          description: 'Optional feature',
          tier: 'community',
          currently_active: true,
          category: 'optional',
          non_configurable_reason: null,
          source: 'default',
          organisation_position: 'on',
        },
      ],
    }
    const wrapper = await mountView({ plan: { data: plan, error: undefined }, org: { data: { flags: [] }, error: undefined } })

    expect(wrapper.find('[data-testid="features-group-optional"] [data-flag-name="active_optional"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="features-group-core"] [data-flag-name="inactive_core"]').exists()).toBe(true)
    expect(
      wrapper.find('[data-testid="features-group-not_configurable"] [data-flag-name="active_not_configurable"]').exists(),
    ).toBe(true)
    expect(wrapper.find('[data-testid="features-group-optional"] [data-flag-name="inactive_core"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="features-group-core"] [data-flag-name="active_not_configurable"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'active_not_configurable')?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
  })

  it('auto-expands matching groups while filtering and hides groups with no matching rows', async () => {
    const wrapper = await mountView({}, { expandAll: false })

    const search = wrapper.find('[data-testid="features-search"]')
    await search.setValue('dashboard')
    await flushPromises()
    expect(wrapper.findAll('section[data-testid^="features-group-"]').map((section) => section.attributes('data-testid'))).toEqual([
      'features-group-core',
    ])
    const coreToggle = wrapper.find('[data-testid="features-group-toggle-core"]')
    expect(coreToggle.attributes('aria-expanded')).toBe('true')
    expect(coreToggle.text()).toContain('1 feature')
    expect(rowByName(wrapper, 'dashboard_charts')).toBeDefined()

    await coreToggle.trigger('click')
    expect(coreToggle.attributes('aria-expanded')).toBe('false')
    expect(rowByName(wrapper, 'dashboard_charts')).toBeUndefined()

    await search.setValue('webhook')
    await flushPromises()
    expect(coreToggle.attributes('aria-expanded')).toBe('true')
    expect(rowByName(wrapper, 'webhook_notification_log')).toBeDefined()

    await search.setValue('SSO')
    await flushPromises()
    expect(wrapper.findAll('section[data-testid^="features-group-"]').map((section) => section.attributes('data-testid'))).toEqual([
      'features-group-not_configurable',
    ])
    expect(wrapper.find('[data-testid="features-group-toggle-not_configurable"]').attributes('aria-expanded')).toBe('true')
    expect(wrapper.text()).toContain('Single sign-on (SSO)')

    await search.setValue('')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-group-toggle-core"]').attributes('aria-expanded')).toBe('false')
    expect(rowByName(wrapper, 'webhook_notification_log')).toBeUndefined()

    await wrapper.find('[data-testid="features-state-filter"]').setValue('not_licensed')
    await flushPromises()
    expect(wrapper.findAll('section[data-testid^="features-group-"]').map((section) => section.attributes('data-testid'))).toEqual([
      'features-group-not_configurable',
    ])
    expect(wrapper.find('[data-testid="features-group-toggle-not_configurable"]').attributes('aria-expanded')).toBe('true')
    expect(rowByName(wrapper, 'sso')).toBeDefined()

    await search.setValue('no-match')
    await flushPromises()
    expect(wrapper.findAll('section[data-testid^="features-group-"]')).toHaveLength(0)
    expect(wrapper.find('[data-testid="features-empty"]').exists()).toBe(true)
  })

  it('shows a specific warning for user-scoped MCP keys while keeping the core warning generic', async () => {
    const mcpFlag = {
      name: 'user_scoped_mcp_keys',
      display_name: 'User-scoped MCP keys',
      description: 'Personal MCP keys',
      tier: 'community',
      currently_active: true,
      category: 'core',
      non_configurable_reason: null,
      source: 'default',
      organisation_position: 'on',
    }
    const wrapper = await mountView({
      plan: { data: { ...planPayload, flags: [...planPayload.flags, mcpFlag] }, error: undefined },
    })

    const mcpRow = rowByName(wrapper, 'user_scoped_mcp_keys')
    expect(mcpRow).toBeDefined()
    expect(mcpRow?.find('h2').text()).toBe('User-scoped MCP keys')
    const specificWarning = mcpRow?.find('[data-testid="feature-user-scoped-mcp-warning"]')
    expect(specificWarning?.exists()).toBe(true)
    expect(specificWarning?.text()).toBe('Disabling this stops existing user-scoped MCP keys from authenticating.')
    const coreWarning = wrapper.find('[data-testid="features-core-warning"]')
    expect(coreWarning.text()).not.toContain('user-scoped MCP keys')
    expect(coreWarning.text()).not.toContain('MCP')
    expect(rowByName(wrapper, 'webhook_notification_log')?.find('[data-testid="feature-user-scoped-mcp-warning"]').exists()).toBe(false)
  })

  it('renders backend display names with true acronym casing and never derives a label from the raw name', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'mcp_server',
          display_name: 'MCP server',
          description: 'MCP server feature',
          tier: 'community',
          currently_active: false,
          category: 'not_configurable',
          non_configurable_reason: 'system_admin_only',
          source: 'default',
          organisation_position: null,
        },
        {
          name: 'scim',
          display_name: 'SCIM provisioning',
          description: 'SCIM feature',
          tier: 'community',
          currently_active: false,
          category: 'not_configurable',
          non_configurable_reason: 'team_entitlement',
          source: 'default',
          organisation_position: null,
        },
        {
          name: 'oidc_saml',
          display_name: 'OIDC / SAML',
          description: 'OIDC and SAML feature',
          tier: 'team',
          currently_active: false,
          category: 'not_configurable',
          non_configurable_reason: 'team_entitlement',
          source: 'default',
          organisation_position: null,
        },
        {
          name: 'missing_name',
          display_name: null,
          description: 'No display name supplied',
          tier: 'community',
          currently_active: false,
          category: 'not_configurable',
          non_configurable_reason: 'unclassified',
          source: 'default',
          organisation_position: null,
        },
      ],
    }
    const wrapper = await mountView({ plan: { data: plan, error: undefined }, org: { data: { flags: [] }, error: undefined } })

    expect(rowByName(wrapper, 'mcp_server')?.find('h2').text()).toBe('MCP server')
    expect(rowByName(wrapper, 'scim')?.find('h2').text()).toBe('SCIM provisioning')
    expect(rowByName(wrapper, 'oidc_saml')?.find('h2').text()).toBe('OIDC / SAML')
    const unnamedRow = rowByName(wrapper, 'missing_name')
    expect(unnamedRow?.find('h2').text()).toBe('Unnamed feature')
    expect(unnamedRow?.text()).not.toContain('missing_name')
    expect(wrapper.text()).not.toContain('oidc_saml')
    expect(rowByName(wrapper, 'scim')?.find('h2').text()).not.toBe('scim')
  })

  it('renders every non-configurable reason explanation and a fallback for an unknown reason', async () => {
    const reasons: [string | null, string][] = [
      ['team_entitlement', 'Included with a Team licence. It cannot be changed for your organisation here.'],
      ['hard_disabled', 'Unavailable in this release.'],
      ['controlled_elsewhere', 'Set on its own dedicated configuration page.'],
      ['system_admin_only', 'Only a system administrator can change this for the whole instance.'],
      ['non_overridable', 'This feature cannot be overridden for your organisation.'],
      ['unclassified', 'This feature is not classified for organisation-level control.'],
      ['mystery_reason', 'This feature cannot be configured for your organisation here.'],
      [null, 'This feature cannot be configured for your organisation here.'],
    ]
    const flags = reasons.map(([reason], index) => ({
      name: `reason_flag_${index}`,
      display_name: `Reason feature ${index}`,
      description: `Reason ${reason ?? 'missing'}`,
      tier: 'community',
      currently_active: false,
      category: 'not_configurable',
      non_configurable_reason: reason,
      source: 'default',
      organisation_position: null,
    }))
    const wrapper = await mountView({
      plan: { data: { ...planPayload, entitlements: [], flags }, error: undefined },
      org: { data: { flags: [] }, error: undefined },
    })

    reasons.forEach(([, expected], index) => {
      const row = rowByName(wrapper, `reason_flag_${index}`)
      expect(row, `row ${index}`).toBeDefined()
      expect(row?.find('[data-testid="feature-non-configurable-reason"]').text()).toBe(expected)
    })
  })

  it('fails loudly and visibly for a missing or unknown category without dropping the row', async () => {
    const plan = {
      license: { tier: 'community', expires_at: null, org_id: null },
      dev_mode: false,
      entitlements: [],
      flags: [
        {
          name: 'missing_category',
          display_name: 'Missing category feature',
          description: 'No category on the payload',
          tier: 'community',
          currently_active: true,
          source: 'default',
          organisation_position: 'on',
        },
        {
          name: 'bogus_category',
          display_name: 'Bogus category feature',
          description: 'Unknown category on the payload',
          tier: 'community',
          currently_active: true,
          category: 'bogus',
          source: 'default',
          organisation_position: 'on',
        },
        {
          name: 'valid_optional',
          display_name: 'Valid optional feature',
          description: 'Correctly categorised feature',
          tier: 'community',
          currently_active: true,
          category: 'optional',
          non_configurable_reason: null,
          source: 'default',
          organisation_position: 'on',
        },
      ],
    }
    const wrapper = await mountView({
      plan: { data: plan, error: undefined },
      org: { data: { flags: [] }, error: undefined },
    }, { expandAll: false })

    const alert = wrapper.find('[data-testid="features-uncategorised"]')
    expect(alert.exists()).toBe(true)
    expect(alert.attributes('role')).toBe('alert')
    expect(alert.text()).toContain('Features with an unrecognised category')
    expect(alert.text()).not.toContain('Valid optional feature')
    expect(wrapper.find('[data-testid="features-group-uncategorised"]').exists()).toBe(true)

    const missingRow = rowByName(wrapper, 'missing_category')
    expect(missingRow).toBeDefined()
    expect(missingRow?.find('h2').text()).toBe('Missing category feature')
    expect(missingRow?.text()).toContain('No category on the payload')
    expect(missingRow?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect(missingRow?.text()).toContain('Overridden for your organisation: On')
    expect(missingRow?.find('[data-testid="feature-category-missing"]').text()).toBe('(no category)')
    expect(missingRow?.text()).not.toContain('missing_category')

    const bogusRow = rowByName(wrapper, 'bogus_category')
    expect(bogusRow).toBeDefined()
    expect(bogusRow?.find('h2').text()).toBe('Bogus category feature')
    expect(bogusRow?.text()).toContain('Unknown category on the payload')
    expect(bogusRow?.find('[data-testid="feature-state-chip"]').text()).toBe('On')
    expect(bogusRow?.text()).toContain('Overridden for your organisation: On')
    expect(bogusRow?.find('[data-testid="feature-category-missing"]').text()).toBe('(bogus)')
    expect(bogusRow?.text()).not.toContain('bogus_category')

    expect(rowByName(wrapper, 'valid_optional')).toBeDefined()

    await wrapper.find('[data-testid="features-search"]').setValue('Valid optional')
    await flushPromises()
    expect(wrapper.find('[data-testid="features-uncategorised"]').exists()).toBe(false)
    expect(rowByName(wrapper, 'valid_optional')).toBeDefined()

    const onlyUncategorised = await mountView({
      plan: { data: { ...planPayload, flags: [plan.flags[1]] }, error: undefined },
      org: { data: { flags: [] }, error: undefined },
    }, { expandAll: false })
    expect(onlyUncategorised.find('[data-testid="features-uncategorised"]').exists()).toBe(true)
    expect(onlyUncategorised.find('[data-testid="features-list"]').exists()).toBe(true)
    expect(rowByName(onlyUncategorised, 'bogus_category')).toBeDefined()
    expect(onlyUncategorised.find('[data-testid="features-empty"]').exists()).toBe(false)
  })
})


describe('AdminFeaturesView assistant capability', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    authState.isSystemAdmin = true
    mockApi()
  })

  it('shows the assistant access card with tiers and a hard-disabled note for system admins', async () => {
    const wrapper = await mountView()

    const card = wrapper.find('[data-testid="assistant-capability-card"]')
    expect(card.exists()).toBe(true)
    expect(card.text()).toContain('Assistant access')
    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    expect((select.element as HTMLSelectElement).value).toBe('disabled')
    expect(select.attributes('disabled')).toBeDefined()
    const options = select.findAll('option').map((option) => [option.attributes('value'), option.text()])
    expect(options).toEqual([
      ['disabled', 'Disabled: The assistant is off system-wide'],
      ['chat_only', 'Chat only: No UI reading, no edits'],
      ['ui_read', 'Read UI: Reads the UI, no edits'],
      ['full', 'Full: Reads the UI and can make edits'],
    ])
    const note = wrapper.find('[data-testid="assistant-capability-hard-disabled-note"]')
    expect(note.text()).toContain('Unavailable in this release')
    wrapper.unmount()
  })

  it('hides the assistant access card from non-system-admins', async () => {
    authState.isSystemAdmin = false
    const wrapper = await mountView()

    expect(wrapper.find('[data-testid="assistant-capability-card"]').exists()).toBe(false)
    expect(vi.mocked(api.GET)).not.toHaveBeenCalledWith('/api/v1/admin/feature-flags/assistant-capability')
    wrapper.unmount()
  })

  it('shows a loading state while the assistant capability request is pending', async () => {
    mockApi({ assistantCapabilityHang: true })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    expect(wrapper.find('[data-testid="assistant-capability-loading"]').text()).toContain('Loading assistant access...')
    wrapper.unmount()
  })

  it('saves the chosen capability tier and applies the response', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: {
          ...assistantCapabilityPayload,
          stored_tier: 'ui_read',
          effective_tier: 'ui_read',
          hard_disabled: false,
          capabilities: ['chat', 'ui_read'],
        },
        error: undefined,
      },
      put: (path) =>
        path === '/api/v1/admin/feature-flags/assistant-capability'
          ? {
              data: {
                ...assistantCapabilityPayload,
                stored_tier: 'ui_read',
                effective_tier: 'ui_read',
                hard_disabled: false,
                capabilities: ['chat', 'ui_read'],
              },
              error: undefined,
            }
          : { data: undefined, error: undefined },
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    expect((select.element as HTMLSelectElement).value).toBe('ui_read')
    expect(select.attributes('disabled')).toBeUndefined()
    await select.setValue('full')
    await flushPromises()

    expect(vi.mocked(api.PUT)).toHaveBeenCalledWith('/api/v1/admin/feature-flags/assistant-capability', {
      body: { tier: 'full' },
    })
    expect((select.element as HTMLSelectElement).value).toBe('ui_read')
    expect(wrapper.find('[data-testid="assistant-capability-save-status"]').text()).toContain(
      'Assistant access saved.',
    )
    wrapper.unmount()
  })

  it('keeps the previous tier and reports an API error when saving fails', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: { ...assistantCapabilityPayload, hard_disabled: false },
        error: undefined,
      },
      put: { data: null, error: 'tier denied' },
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    await select.setValue('full')
    await flushPromises()

    expect(wrapper.find('[data-testid="assistant-capability-save-error"]').text()).toContain('tier denied')
    expect((select.element as HTMLSelectElement).value).toBe('disabled')
    wrapper.unmount()
  })

  it('reports a thrown save failure and restores the previous tier', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: { ...assistantCapabilityPayload, hard_disabled: false },
        error: undefined,
      },
      put: () => Promise.reject(new Error('network down')),
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    await select.setValue('chat_only')
    await flushPromises()

    expect(wrapper.find('[data-testid="assistant-capability-save-error"]').text()).toContain('network down')
    expect((select.element as HTMLSelectElement).value).toBe('disabled')
    wrapper.unmount()
  })

  it('ignores an invalid tier value and restores the select without calling the API', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: { ...assistantCapabilityPayload, hard_disabled: false },
        error: undefined,
      },
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    ;(select.element as HTMLSelectElement).value = 'bogus'
    await select.trigger('change')
    await flushPromises()

    expect(vi.mocked(api.PUT)).not.toHaveBeenCalled()
    expect((select.element as HTMLSelectElement).value).toBe('disabled')
    wrapper.unmount()
  })

  it('ignores a second capability change while a save is in flight', async () => {
    let resolvePut: (value: ApiResult) => void = () => {}
    const putMock = vi.fn(
      () =>
        new Promise<ApiResult>((resolve) => {
          resolvePut = resolve
        }),
    )
    mockApi({
      assistantCapability: {
        data: { ...assistantCapabilityPayload, hard_disabled: false },
        error: undefined,
      },
      put: putMock as unknown as (path: string, request: unknown) => Promise<ApiResult>,
    })
    const pinia = createPinia()
    setActivePinia(pinia)
    const wrapper = mount(AdminFeaturesView, { global: { plugins: [pinia] } })
    for (let i = 0; i < 10; i++) await flushPromises()

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    await select.setValue('ui_read')
    await flushPromises()
    ;(select.element as HTMLSelectElement).value = 'full'
    select.element.dispatchEvent(new Event('change'))
    await flushPromises()
    expect(putMock).toHaveBeenCalledTimes(1)
    expect((select.element as HTMLSelectElement).value).toBe('disabled')

    resolvePut({ data: { ...assistantCapabilityPayload, stored_tier: 'ui_read', effective_tier: 'ui_read', hard_disabled: false }, error: undefined })
    await flushPromises()
    expect(wrapper.find('[data-testid="assistant-capability-save-status"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('reports a load error with a retry control', async () => {
    const wrapper = await mountView({ assistantCapability: { data: null, error: 'capability offline' } })

    expect(wrapper.find('[data-testid="assistant-capability-load-error"]').text()).toContain('capability offline')
    expect(wrapper.find('[data-testid="assistant-capability-load-error"] [data-testid="error-alert-retry"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('reports a rejected load request', async () => {
    const wrapper = await mountView({ assistantCapabilityReject: new Error('capability unreachable') })

    expect(wrapper.find('[data-testid="assistant-capability-load-error"]').text()).toContain('capability unreachable')
    expect(wrapper.find('[data-testid="assistant-capability-select"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('treats a missing capability response as no tiers and stays on disabled', async () => {
    const wrapper = await mountView({ assistantCapability: { data: null, error: undefined } })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    expect(select.exists()).toBe(true)
    expect(select.findAll('option')).toHaveLength(0)
    expect((select.element as HTMLSelectElement).value).toBe('')
    wrapper.unmount()
  })

  it('normalises a malformed capability payload to disabled defaults', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: { stored_tier: 7, effective_tier: 9, hard_disabled: false, capabilities: [], tiers: 'nope' },
        error: undefined,
      },
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    expect(select.findAll('option')).toHaveLength(0)
    expect((select.element as HTMLSelectElement).value).toBe('')
    wrapper.unmount()
  })

  it('renders unknown tier values with their raw value as the label', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: {
          ...assistantCapabilityPayload,
          hard_disabled: false,
          tiers: [{ value: 'mystery', capabilities: [] }, { value: 'disabled', capabilities: [] }],
        },
        error: undefined,
      },
    })

    const options = wrapper.find('[data-testid="assistant-capability-select"]').findAll('option')
    expect(options.map((option) => [option.attributes('value'), option.text()])).toEqual([
      ['mystery', 'mystery'],
      ['disabled', 'Disabled: The assistant is off system-wide'],
    ])
    wrapper.unmount()
  })

  it('keeps the saved message when the save response carries no body', async () => {
    const wrapper = await mountView({
      assistantCapability: {
        data: { ...assistantCapabilityPayload, hard_disabled: false },
        error: undefined,
      },
      put: { data: undefined, error: undefined },
    })

    const select = wrapper.find('[data-testid="assistant-capability-select"]')
    await select.setValue('full')
    await flushPromises()

    expect(wrapper.find('[data-testid="assistant-capability-save-status"]').text()).toContain('Assistant access saved.')
    expect((select.element as HTMLSelectElement).value).toBe('disabled')
    wrapper.unmount()
  })
})

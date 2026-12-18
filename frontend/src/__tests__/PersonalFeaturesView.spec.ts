import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import PersonalFeaturesView from '../views/PersonalFeaturesView.vue'
import { useFeatureVisibilityStore } from '../stores/featureVisibility'
import { usePlanStore } from '../stores/planStore'

const apiGet = vi.hoisted(() => vi.fn())
const apiPut = vi.hoisted(() => vi.fn())
const demoSession = vi.hoisted(() => ({ value: false }))
const revealFixtures = vi.hoisted(() => ({
  featureRevealMap: {
    pipelines_feature: [{ groupId: 'pipelines', groupKey: 'components.SidebarNav.group_pipelines', groupLabel: 'PIPELINES', itemLabel: 'Pipelines', isSidebarItem: true, groupOrder: 1, sidebarOrder: 10 }],
    plain_feature: [{ groupId: 'plain', groupLabel: 'Plain label', itemLabel: 'Plain feature', isSidebarItem: true, groupOrder: 2, sidebarOrder: 10 }],
    bare_feature: [{ groupId: 'bare', itemLabel: 'Bare group feature', isSidebarItem: true, groupOrder: 4, sidebarOrder: 10 }],
    runs_feature: [{ groupId: 'runs', groupKey: 'components.SidebarNav.group_runs', groupLabel: 'RUNS', itemLabel: 'Runs', isSidebarItem: true, groupOrder: 3, sidebarOrder: 10 }],
    orphan_feature: [
      { groupId: 'orphan-group', groupLabel: 'Mixed label', itemLabel: 'Mixed item', isSidebarItem: false, groupOrder: 0, sidebarOrder: 0 },
      { itemLabel: 'Bare item', isSidebarItem: false, groupOrder: 0, sidebarOrder: 0 },
    ],
  },
}))

vi.mock('../composables/featureReveal', () => revealFixtures)

vi.mock('../lib/api/client', () => ({
  api: { GET: apiGet, PUT: apiPut },
  isDemoSession: () => demoSession.value,
  getAccessToken: () => null,
}))

vi.mock('../lib/api/auth', () => ({
  onAuthChange: () => () => {},
}))

const planPayload = {
  license: { tier: 'community', expires_at: null, org_id: 'org-1' },
  dev_mode: false,
  entitlements: [
    { key: 'licensed', name: 'Licensed capability', description: 'Paid', granted: false, flags: ['licensed_feature'] },
  ],
  flags: [
    { name: 'pipelines_feature', description: 'Build and deliver pipelines.', currently_active: true, source: 'default', organisation_position: 'on' },
    { name: 'runs_feature', description: 'Watch and inspect pipeline runs.', currently_active: true, source: 'default', organisation_position: 'available' },
    { name: 'plain_feature', description: 'Plain group feature description.', currently_active: true, source: 'default', organisation_position: 'on' },
    { name: 'bare_feature', description: 'Bare group feature description.', currently_active: true, source: 'default', organisation_position: 'on' },
    { name: 'off_feature', description: 'Turned off feature description.', currently_active: false, source: 'organisation', organisation_position: 'off' },
    { name: 'instance_feature', description: 'Instance disabled feature description.', currently_active: false, source: 'instance', organisation_position: 'on' },
    { name: 'licensed_feature', description: 'Licensed feature description.', currently_active: false, source: 'default', organisation_position: null },
    { name: 'orphan_feature', description: 'Mixed item description.', currently_active: true, source: 'default', organisation_position: 'on' },
  ],
}

type LoadFailure = 'reject' | 'error' | 'preferences' | null

function resetApi(preferences: Record<string, string> = {}, loadFailure: LoadFailure = null) {
  apiGet.mockImplementation((path: string) => {
    if (path === '/api/v1/plan') {
      if (loadFailure === 'error') return Promise.resolve({ data: undefined, error: { detail: 'plan unavailable' } })
      return Promise.resolve({ data: planPayload, error: undefined })
    }
    if (path === '/api/v1/me/feature-visibility') {
      if (loadFailure === 'preferences') return Promise.resolve({ data: undefined, error: { detail: 'visibility unavailable' } })
      return Promise.resolve({ data: { preferences }, error: undefined })
    }
    return Promise.resolve({ data: undefined, error: undefined })
  })
  apiPut.mockImplementation((_path: string, options: { body: { value: string }; params: { path: { flag_name: string } } }) => {
    const next = { ...preferences, [options.params.path.flag_name]: options.body.value }
    if (options.body.value === 'inherit') delete next[options.params.path.flag_name]
    preferences = next
    return Promise.resolve({ data: { preferences: next }, error: undefined })
  })
}

async function mountView(preferences: Record<string, string> = {}, loadFailure: LoadFailure = null) {
  resetApi(preferences, loadFailure)
  const pinia = createPinia()
  setActivePinia(pinia)
  if (loadFailure === 'reject') {
    vi.spyOn(usePlanStore(), 'fetchPlan').mockRejectedValueOnce(new Error('plan load failed'))
  }
  const wrapper = mount(PersonalFeaturesView, { global: { plugins: [pinia] } })
  for (let i = 0; i < 8; i += 1) await flushPromises()
  return wrapper
}

function groupLabels(wrapper: ReturnType<typeof mount>): string[] {
  return wrapper.findAll('[data-testid^="personal-features-group-"] h2').map((node) => node.text())
}

function row(wrapper: ReturnType<typeof mount>, label: string) {
  return wrapper.findAll('[data-testid="personal-feature-row"]').find((candidate) => candidate.get('h3').text() === label)!
}

function rowLabels(wrapper: ReturnType<typeof mount>): string[] {
  return wrapper.findAll('[data-testid="personal-feature-row"] h3').map((node) => node.text())
}

describe('PersonalFeaturesView', () => {
  beforeEach(() => {
    demoSession.value = false
    vi.clearAllMocks()
    localStorage.clear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('keeps feature groups in sidebar order and puts non-sidebar features last', async () => {
    const wrapper = await mountView()
    expect(groupLabels(wrapper)).toEqual(['Pipelines', 'Plain label', 'Runs', 'Bare', 'Does not add a sidebar item'])
    expect(rowLabels(wrapper)).toEqual([
      'Pipelines',
      'Plain feature',
      'Runs',
      'Bare group feature',
      'Off feature',
      'Instance feature',
      'Licensed feature',
      'Mixed item',
    ])
    expect(wrapper.text()).toContain('Build and deliver pipelines.')
    expect(wrapper.text()).not.toContain('pipelines_feature')
  })

  it('filters rows without changing the order of the remaining groups', async () => {
    const wrapper = await mountView()
    await wrapper.get('[data-testid="personal-features-search"]').setValue('runs')
    await flushPromises()
    expect(groupLabels(wrapper)).toEqual(['Runs'])
    expect(rowLabels(wrapper)).toEqual(['Runs'])
  })

  it('gives the search field an accessible name', async () => {
    const wrapper = await mountView()
    const search = wrapper.get('[data-testid="personal-features-search"]')
    expect(search.attributes('aria-label')).toBe('Search features')
    expect(search.attributes('label')).toBeUndefined()
  })

  it('renders every design-note caption and inert-state reason', async () => {
    const wrapper = await mountView({ pipelines_feature: 'hide', off_feature: 'hide', instance_feature: 'show', licensed_feature: 'show' })
    expect(row(wrapper, 'Pipelines').text()).toContain('Hidden from your sidebar. Reset to have it back.')
    expect(row(wrapper, 'Runs').text()).toContain('Not in your sidebar. Turn it on to add it.')
    expect(wrapper.text()).toContain('On. This is the default for your organisation.')
    const shownWrapper = await mountView({ runs_feature: 'show' })
    expect(row(shownWrapper, 'Runs').text()).toContain('On. Your organisation leaves this off by default.')
    expect(wrapper.text()).toContain('Turned off for your organisation.')
    expect(wrapper.text()).toContain('Not available on this instance.')
    expect(wrapper.text()).toContain("Not included in your organisation's licence.")
    expect(wrapper.text()).toContain('Your preference is remembered.')
  })

  it('reflects effective sidebar visibility using the shared enablement rule', async () => {
    const wrapper = await mountView({ pipelines_feature: 'hide', runs_feature: 'show' })
    expect(wrapper.get('[data-testid="personal-feature-toggle-pipelines_feature"]').attributes('aria-checked')).toBe('false')
    expect(wrapper.get('[data-testid="personal-feature-toggle-runs_feature"]').attributes('aria-checked')).toBe('true')
  })

  it('shows reset only for explicit preferences and sends inherit without navigation', async () => {
    const wrapper = await mountView({ pipelines_feature: 'hide' })
    expect(wrapper.find('[data-testid="personal-feature-reset-pipelines_feature"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-feature-reset-runs_feature"]').exists()).toBe(false)
    await wrapper.get('[data-testid="personal-feature-reset-pipelines_feature"]').trigger('click')
    await flushPromises()
    expect(apiPut).toHaveBeenCalledWith('/api/v1/me/feature-visibility/{flag_name}', expect.objectContaining({
      params: { path: { flag_name: 'pipelines_feature' } },
      body: { value: 'inherit' },
    }))
    expect(wrapper.find('[data-testid="personal-feature-reset-pipelines_feature"]').exists()).toBe(false)
  })

  it('renders demo catalogue without controls and uses demo-specific disabled wording', async () => {
    demoSession.value = true
    const wrapper = await mountView()
    expect(wrapper.text()).toContain('In your own instance, you choose which of these are in your sidebar.')
    expect(wrapper.text()).toContain('Turned off in this demo')
    expect(wrapper.text()).not.toContain('Turned off for your organisation.')
    expect(wrapper.text()).not.toContain('Your organisation turned this off')
    expect(wrapper.text()).not.toContain('Turn it on to add it.')
    expect(wrapper.text()).not.toContain('Reset to have it back.')
    expect(wrapper.find('[data-testid^="personal-feature-toggle-"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid^="personal-feature-reset-"]').exists()).toBe(false)
  })

  it('suppresses control-referencing demo captions while keeping safe captions', async () => {
    demoSession.value = true
    const wrapper = await mountView({ pipelines_feature: 'hide', runs_feature: 'show' })
    expect(row(wrapper, 'Runs').text()).toContain('On. Your organisation leaves this off by default.')
    expect(row(wrapper, 'Pipelines').text()).not.toContain('Reset to have it back.')
    expect(wrapper.text()).not.toContain('Turn it on to add it.')
    expect(wrapper.find('[data-testid="personal-feature-status-pipelines_feature"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="personal-feature-status-runs_feature"]').exists()).toBe(false)
  })

  it('shows toggles only for allowed rows', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('[data-testid="personal-feature-toggle-pipelines_feature"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-feature-toggle-runs_feature"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-feature-status-off_feature"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-feature-status-instance_feature"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-feature-status-licensed_feature"]').exists()).toBe(true)
  })

  it('updates show, hide and reset through the real visibility store', async () => {
    const wrapper = await mountView()
    await wrapper.get('[data-testid="personal-feature-toggle-runs_feature"]').trigger('click')
    await flushPromises()
    expect(useFeatureVisibilityStore().preferenceFor('runs_feature')).toBe('show')
    await wrapper.get('[data-testid="personal-feature-toggle-pipelines_feature"]').trigger('click')
    await flushPromises()
    expect(useFeatureVisibilityStore().preferenceFor('pipelines_feature')).toBe('hide')
    await wrapper.get('[data-testid="personal-feature-reset-runs_feature"]').trigger('click')
    await flushPromises()
    expect(useFeatureVisibilityStore().preferenceFor('runs_feature')).toBe('none')
  })

  it('keeps the previous state and displays an error when a writer fails', async () => {
    const wrapper = await mountView()
    apiPut.mockRejectedValueOnce(new Error('write failed'))
    await wrapper.get('[data-testid="personal-feature-toggle-pipelines_feature"]').trigger('click')
    await flushPromises()
    expect(useFeatureVisibilityStore().preferenceFor('pipelines_feature')).toBe('none')
    expect(wrapper.text()).toContain('Could not save your preference for Pipelines.')
  })

  it('keeps the explicit preference and displays an error when reset fails', async () => {
    const wrapper = await mountView({ pipelines_feature: 'hide' })
    apiPut.mockRejectedValueOnce(new Error('reset failed'))
    await wrapper.get('[data-testid="personal-feature-reset-pipelines_feature"]').trigger('click')
    await flushPromises()
    expect(useFeatureVisibilityStore().preferenceFor('pipelines_feature')).toBe('hide')
    expect(wrapper.find('[data-testid="personal-feature-reset-pipelines_feature"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Could not save your preference for Pipelines.')
  })

  it('shows the shared empty state when the search matches no feature', async () => {
    const wrapper = await mountView()
    await wrapper.get('[data-testid="personal-features-search"]').setValue('no-such-feature')
    await flushPromises()
    expect(wrapper.find('[data-testid="personal-features-empty"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('No features found')
    expect(wrapper.find('[data-testid="personal-features-groups"]').exists()).toBe(false)
  })

  it('renders the shared error alert with retry and no empty state when the plan request rejects', async () => {
    const wrapper = await mountView({}, 'reject')
    expect(wrapper.find('[data-testid="personal-features-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-features-empty"]').exists()).toBe(false)
    expect(wrapper.get('[role="alert"]').text()).toContain('plan load failed')
    expect(wrapper.find('[data-testid="personal-features-retry"]').exists()).toBe(true)
  })

  it('renders the shared error alert when the plan store reports a load error', async () => {
    const wrapper = await mountView({}, 'error')
    expect(wrapper.find('[data-testid="personal-features-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-features-empty"]').exists()).toBe(false)
    expect(wrapper.get('[role="alert"]').text()).toContain('plan unavailable')
  })

  it('surfaces a failed preferences read and retries it through refetchPreferences', async () => {
    const wrapper = await mountView({}, 'preferences')
    expect(wrapper.find('[data-testid="personal-features-load-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="personal-features-empty"]').exists()).toBe(false)
    expect(wrapper.get('[role="alert"]').text()).toContain('Could not load your feature preferences.')
    expect(useFeatureVisibilityStore().source).toBe('unavailable')

    resetApi({ pipelines_feature: 'hide' })
    const refetchSpy = vi.spyOn(useFeatureVisibilityStore(), 'refetchPreferences')
    await wrapper.get('[data-testid="personal-features-retry"]').trigger('click')
    for (let i = 0; i < 8; i += 1) await flushPromises()
    expect(refetchSpy).toHaveBeenCalled()
    expect(wrapper.find('[data-testid="personal-features-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="personal-feature-reset-pipelines_feature"]').exists()).toBe(true)
    expect(useFeatureVisibilityStore().preferenceFor('pipelines_feature')).toBe('hide')
  })

  it('retries both the plan and preferences fetches from the load error', async () => {
    const wrapper = await mountView({}, 'reject')
    const planSpy = vi.spyOn(usePlanStore(), 'fetchPlan')
    const visibilitySpy = vi.spyOn(useFeatureVisibilityStore(), 'fetchPreferences')
    await wrapper.get('[data-testid="personal-features-retry"]').trigger('click')
    for (let i = 0; i < 8; i += 1) await flushPromises()
    expect(planSpy).toHaveBeenCalled()
    expect(visibilitySpy).toHaveBeenCalled()
    expect(wrapper.find('[data-testid="personal-features-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="personal-features-groups"]').exists()).toBe(true)
  })

  it('uses the identity-block entry point route', async () => {
    const wrapper = await mountView()
    expect(wrapper.find('h1').text()).toBe('Features')
    expect(wrapper.find('[data-testid="personal-features-page"]').exists()).toBe(true)
  })
})

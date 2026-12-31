import { mount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'
import { computed, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import { useRouter } from 'vue-router'
import { readFileSync } from 'node:fs'
import { resolve as resolvePath } from 'node:path'
import yaml from 'js-yaml'
import CommandPalette from '../components/CommandPalette.vue'
import { getNavGroups } from '../config/navigation'
import { api } from '../lib/api/client'
import { setDemoSession } from '../lib/api/auth'
import { usePlanStore } from '../stores/planStore'
import { useFeatureVisibilityStore } from '../stores/featureVisibility'
import enUS from '../locales/en-US.js'

const NEW_AGENT_LABEL = (enUS as { components: { CommandPalette: { new_agent: string } } }).components
  .CommandPalette.new_agent

// The palette gates its results with the nav visibility context, which reads
// the decoded access token. Mock that one seam so the system-admin gate and the
// permission-gated agent entries can be exercised with a claim present and
// absent; the defaults reproduce an unauthenticated session, so every other
// test is unaffected.
const authState = vi.hoisted(() => ({
  isSystemAdmin: false,
  orgRole: null as string | null,
  permissions: [] as string[],
}))

vi.mock('../composables/useCurrentUser', () => ({
  useCurrentUser: () => ({
    jwtPayload: computed(() => ({
      is_system_admin: authState.isSystemAdmin,
      org_role: authState.orgRole,
      permissions: authState.permissions,
    })),
  }),
}))

/**
 * FAR-2616: the curated extras must point at routes the app actually serves.
 * Two entries (/settings, /admin/system) were not routes, so picking them fell
 * through to the router's catch-all redirect to "/". The manifest is the
 * declaration the router hydrates route gates from, so membership in its
 * `routes` map is the proof a path is real.
 */
const DECLARED_ROUTES = new Set(
  Object.keys(
    (
      yaml.load(readFileSync(resolvePath(__dirname, '../manifest.yaml'), 'utf-8')) as {
        routes: Record<string, unknown>
      }
    ).routes,
  ),
)

interface ExposedPaletteExtra {
  label: string
  path: string
  section: string
}

// Track mounted wrappers so afterEach can unmount them. CommandPalette is
// mounted with attachTo: document.body, so each wrapper must be explicitly
// unmounted to detach its document-level keydown listener between tests.
const mounted: VueWrapper[] = []

beforeEach(() => {
  // CommandPalette uses useNavVisibilityContext, which depends on the plan
  // Pinia store, so a Pinia instance must be active during mount.
  setActivePinia(createPinia())
  // jsdom does not implement scrollIntoView; the selectedIndex watcher calls
  // it whenever the selection changes.
  Element.prototype.scrollIntoView = vi.fn()
})

async function openPalette() {
  const wrapper = mount(CommandPalette, { attachTo: document.body })
  mounted.push(wrapper)
  await (wrapper.vm as unknown as { open: () => Promise<void> }).open()
  await nextTick()
  await nextTick()
  return wrapper
}

interface ApiGetResult {
  data: unknown
  error: unknown
}

type ApiGetTarget = {
  GET: (path: string) => Promise<ApiGetResult>
}

function spyOnApiGet(): MockInstance<(path: string) => Promise<ApiGetResult>> {
  return vi.spyOn(api as unknown as ApiGetTarget, 'GET')
}

function paletteInput(): HTMLInputElement {
  const input = document.querySelector<HTMLInputElement>('input[placeholder="Search pages..."]')
  expect(input).not.toBeNull()
  return input!
}

function resultOptions(): HTMLElement[] {
  return Array.from(
    document.querySelectorAll('[data-cmdk-container] [role="option"]'),
  ) as HTMLElement[]
}

function highlightedOption(): HTMLElement | null {
  return resultOptions().find(option => option.classList.contains('bg-accent')) ?? null
}

/** The visible label of each rendered result (the first span in the option). */
function resultLabels(): string[] {
  return resultOptions().map(
    option => option.querySelector('span.flex-1')?.textContent?.trim() ?? '',
  )
}

/**
 * The extras the mounted palette actually curates. `paletteExtras` is exposed
 * via `defineExpose` (FAR-2605), so the spec reads the component's own list
 * rather than a hand-copied mirror that could drift.
 */
function exposedExtras(wrapper: VueWrapper): ExposedPaletteExtra[] {
  return (wrapper.vm as unknown as { paletteExtras: ExposedPaletteExtra[] }).paletteExtras
}

async function typeQuery(value: string) {
  const input = paletteInput()
  input.value = value
  input.dispatchEvent(new Event('input', { bubbles: true }))
  await nextTick()
  await nextTick()
}

describe('CommandPalette', () => {
  afterEach(() => {
    while (mounted.length) mounted.pop()?.unmount()
    document.body.innerHTML = ''
    authState.isSystemAdmin = false
    authState.orgRole = null
    authState.permissions = []
    setDemoSession(false)
    vi.restoreAllMocks()
  })

  it('points every curated palette path at a declared route', async () => {
    const wrapper = await openPalette()
    const extras = exposedExtras(wrapper)

    // A vacuous pass must not be possible if the curated set is ever emptied.
    expect(extras.length).toBeGreaterThan(0)

    for (const extra of extras) {
      // The message names the offending path so a regression is diagnosable
      // straight from the failure.
      expect(
        DECLARED_ROUTES.has(extra.path),
        `palette extra "${extra.label}" points at "${extra.path}", which is not a route declared in manifest.yaml`,
      ).toBe(true)
    }
  })

  it('hides the system page from users without the system-admin claim', async () => {
    authState.isSystemAdmin = false
    // Developer mode on so the system-admin claim is the ONLY gate that can
    // hide the row: an unreleased route would otherwise be hidden regardless.
    usePlanStore().$patch({ devMode: true })
    await openPalette()

    // FAR-2619 gave /admin/system/config a home in the SYSTEM-group sidebar
    // (label comes from the manifest breadcrumb). Both the group and the route
    // are system-admin gated, so the nav gate (not a curated extra) hides it.
    expect(resultLabels()).not.toContain('System Config')
  })

  it('hides the system page from a system admin while developer mode is off', async () => {
    authState.isSystemAdmin = true
    await openPalette()

    // FAR-3582: /admin/system/config is `visibility: unreleased`, so even a
    // system admin does not see it in the palette (or the sidebar) until
    // developer mode is on.
    expect(resultLabels()).not.toContain('System Config')
  })

  it('offers the system page to a system admin in developer mode and navigates to it', async () => {
    authState.isSystemAdmin = true
    usePlanStore().$patch({ devMode: true })
    await openPalette()

    // FAR-2619 moved the page into the SYSTEM sidebar group, so the palette
    // surfaces it from the nav with the route's breadcrumb label once FAR-3582's
    // unreleased gate is satisfied by developer mode.
    const labels = resultLabels()
    const system = resultOptions()[labels.indexOf('System Config')]
    expect(system).toBeDefined()

    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    system.click()
    await nextTick()

    expect(push).toHaveBeenCalledWith('/admin/system/config')
  })

  it('offers New Agent to a caller holding agent.create and navigates to it', async () => {
    authState.permissions = ['agent.create']
    await openPalette()

    expect(NEW_AGENT_LABEL).toBe('New Agent')
    const labels = resultLabels()
    const create = resultOptions()[labels.indexOf(NEW_AGENT_LABEL)]
    expect(create, 'a caller with agent.create should see the New Agent entry').toBeDefined()

    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    create.click()
    await nextTick()

    expect(push).toHaveBeenCalledWith('/agents/new')
  })

  it('hides New Agent from a caller without agent.create', async () => {
    await openPalette()

    // The /agents/new route requires agent.create, so the palette must not
    // offer a link the router guard would bounce.
    expect(resultLabels()).not.toContain(NEW_AGENT_LABEL)
  })

  it('offers Agent definitions and Snippets entries to a caller with their list permissions and dev mode on and navigates to them', async () => {
    authState.orgRole = 'viewer'
    authState.permissions = ['agent.list', 'snippet.list']
    usePlanStore().$patch({ devMode: true })
    await openPalette()

    const labels = resultLabels()
    const agents = resultOptions()[labels.indexOf('Agents')]
    const snippets = resultOptions()[labels.indexOf('Snippets')]
    expect(agents, 'a caller with agent.list should see Agents').toBeDefined()
    expect(snippets, 'a caller with snippet.list should see Snippets').toBeDefined()

    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    agents.click()
    await nextTick()
    expect(push).toHaveBeenCalledWith('/agents')

    push.mockClear()
    await (mounted[mounted.length - 1].vm as unknown as { open: () => Promise<void> }).open()
    await nextTick()
    const reopenedLabels = resultLabels()
    const reopenedSnippets = resultOptions()[reopenedLabels.indexOf('Snippets')]
    expect(reopenedSnippets).toBeDefined()
    reopenedSnippets.click()
    await nextTick()
    expect(push).toHaveBeenCalledWith('/agents/snippets')
  })

  it('hides Agents and Snippets without their list permissions', async () => {
    authState.orgRole = 'viewer'
    await openPalette()

    const labels = resultLabels()
    expect(labels).not.toContain('Agents')
    expect(labels).not.toContain('Snippets')
    // The ungated Agent Catalogue route must not borrow the Agents label,
    // which would surface an "Agents" entry to a caller without agent.list.
    expect(labels).toContain('Agents catalogue')
    expect(labels.filter((label) => label === 'Agents catalogue')).toHaveLength(1)
  })

  it('hides the placeholder Agents and Snippets routes while dev mode is off', async () => {
    authState.orgRole = 'viewer'
    authState.permissions = ['agent.list', 'snippet.list']
    await openPalette()

    const labels = resultLabels()
    expect(labels).not.toContain('Agents')
    expect(labels).not.toContain('Snippets')
  })

  it('keeps a route removed from the sidebar searchable when the guards allow it', async () => {
    // /notifications has sidebar_group: null, so it is not a sidebar row any
    // more — but the manifest still routes it and its guards allow this caller.
    expect(getNavGroups().flatMap((group) => group.items).some((item) => item.to === '/notifications')).toBe(false)

    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Notifications')]
    expect(option, 'a route removed from the sidebar should stay searchable').toBeDefined()

    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    option.click()
    await nextTick()
    expect(push).toHaveBeenCalledWith('/notifications')
  })

  it('falls back to the breadcrumb when a manifest route has no labelKey or icon', async () => {
    // /admin/my-profile has no routeConfigMap entry (no labelKey, no icon).
    await openPalette()
    const labels = resultLabels()
    expect(labels).toContain('My Profile')
    const option = resultOptions()[labels.indexOf('My Profile')]
    expect(option?.textContent?.trim()).toBeTruthy()
  })

  it('excludes a route its role guard refuses', async () => {
    authState.orgRole = null
    await openPalette()
    // /admin/users requires the admin role.
    expect(resultLabels()).not.toContain('Users')
  })

  it('includes an admin-only route for a principal with the role', async () => {
    authState.orgRole = 'admin'
    await openPalette()
    expect(resultLabels()).toContain('Users')
  })

  it('excludes a route whose permission the caller does not hold', async () => {
    await openPalette()
    // /settings/license requires org.license.manage.
    expect(resultLabels()).not.toContain('License')
  })

  it('includes a permission-gated route when the caller holds the permission', async () => {
    authState.permissions = ['org.license.manage']
    await openPalette()
    expect(resultLabels()).toContain('License')
  })

  it('excludes an entitlement-gated route while the plan is unresolved', async () => {
    authState.orgRole = 'admin'
    // A failed plan fetch settles without a payload (`loaded` stays false):
    // the sidebar hides paid items until the licence answer is known, and the
    // palette is a nav surface so it must not flash Costs either.
    usePlanStore().$patch({ flagsSource: 'unavailable' })

    await openPalette()
    expect(resultLabels()).not.toContain('Costs')
  })

  it('excludes an entitlement-gated route until the licence grants it', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.$patch({ loaded: true })

    await openPalette()
    // /admin/costs needs cost_governance; the plan is known and does not grant it.
    expect(resultLabels()).not.toContain('Costs')
  })

  it('includes an entitlement-gated route once the licence grants it', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.$patch({
      loaded: true,
      entitlements: [
        { key: 'cost_governance', name: 'Cost governance', description: '', granted: true, flags: [] },
      ],
    })

    await openPalette()
    expect(resultLabels()).toContain('Costs')
  })

  it('excludes an unreleased route while dev mode is off', async () => {
    await openPalette()
    // /risk-assessment is visibility: unreleased.
    expect(resultLabels()).not.toContain('Risk Assessment')
  })

  it('includes an unreleased route while dev mode is on', async () => {
    usePlanStore().$patch({ devMode: true })
    await openPalette()
    expect(resultLabels()).toContain('Risk Assessment')
  })

  it('excludes an unreleased route in a demo session even while dev mode is on', async () => {
    usePlanStore().$patch({ devMode: true })
    setDemoSession(true)
    await openPalette()
    expect(resultLabels()).not.toContain('Risk Assessment')
    // The rest of the palette still renders: the demo session only loses the
    // unreleased surface.
    expect(resultLabels()).toContain('Pipelines')
  })

  it('shows a flag-disabled route with the organisation-disabled reason', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.orgOverrides.webhook_notification_log = false

    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option, 'a flag-disabled route should stay searchable, not disappear').toBeDefined()
    expect(option.textContent).toContain('Disabled for your organization')
    expect(option.querySelector('[data-locked-reason]')?.getAttribute('data-locked-reason')).toBe(
      'feature_organisation',
    )
  })

  it('shows a flag-disabled route with the instance-disabled reason', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.$patch({
      loaded: true,
      flagsSource: 'server',
      features: { webhook_notification_log: false },
    })

    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option).toBeDefined()
    expect(option.textContent).toContain('Disabled')
    expect(option.querySelector('[data-locked-reason]')?.getAttribute('data-locked-reason')).toBe(
      'feature_instance',
    )
  })

  it('shows a flag-disabled route with the unknown reason when the plan never resolved', async () => {
    authState.orgRole = 'admin'
    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option).toBeDefined()
    expect(option.textContent).toContain('Availability unknown')
    expect(option.querySelector('[data-locked-reason]')?.getAttribute('data-locked-reason')).toBe(
      'feature_unknown',
    )
  })

  it('maps an inconsistent entitled-but-disabled flag resolution to the unknown reason', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    vi.spyOn(planStore, 'resolveFeatureFlag').mockReturnValue({
      name: 'webhook_notification_log',
      enabled: false,
      reason: 'entitled',
    })

    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option).toBeDefined()
    expect(option.textContent).toContain('Availability unknown')
    expect(option.querySelector('[data-locked-reason]')?.getAttribute('data-locked-reason')).toBe(
      'feature_unknown',
    )
  })

  it('shows a flag-enabled route without a lock reason', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.orgOverrides.webhook_notification_log = true

    await openPalette()
    const labels = resultLabels()
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option).toBeDefined()
    expect(option.querySelector('[data-locked-reason]')).toBeNull()
  })

  it('keeps a flagged route in the palette when the person hid its feature from the sidebar (FAR-3450)', async () => {
    authState.orgRole = 'admin'
    const planStore = usePlanStore()
    planStore.orgOverrides.webhook_notification_log = true
    useFeatureVisibilityStore().preferences = { webhook_notification_log: 'hide' }

    await openPalette()
    const labels = resultLabels()
    expect(labels).toContain('Webhook Deliveries')
    const option = resultOptions()[labels.indexOf('Webhook Deliveries')]
    expect(option.querySelector('[data-locked-reason]')).toBeNull()
  })

  it('lists every editable agent with agent.update and navigates to its editor', async () => {
    authState.permissions = ['agent.update']
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') {
        return Promise.resolve({
          data: { items: [{ id: 'agent-1', name: 'Code Reviewer' }] },
          error: undefined,
        })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: [] }, error: undefined })
      }
      return Promise.resolve({ data: {}, error: undefined })
    })

    await openPalette()
    await flushPromises()
    await nextTick()

    const labels = resultLabels()
    const edit = resultOptions()[labels.indexOf('Edit Code Reviewer')]
    expect(edit, 'an agent with agent.update should be editable from the palette').toBeDefined()

    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    edit.click()
    await nextTick()

    expect(push).toHaveBeenCalledWith('/agents/agent-1/edit')
    get.mockRestore()
  })

  it('refetches editable agents on reopen so created or updated agents appear in the same session', async () => {
    authState.permissions = ['agent.update']
    let items = [{ id: 'agent-1', name: 'Code Reviewer' }]
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') {
        return Promise.resolve({ data: { items }, error: undefined })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: [] }, error: undefined })
      }
      return Promise.resolve({ data: {}, error: undefined })
    })

    const wrapper = await openPalette()
    await flushPromises()
    await nextTick()
    expect(resultLabels()).toContain('Edit Code Reviewer')
    const callsAfterFirstOpen = get.mock.calls.filter((call) => call[0] === '/api/v1/agents').length

    items = [{ id: 'agent-1', name: 'Code Reviewer' }, { id: 'agent-2', name: 'New Agent' }]
    await (wrapper.vm as unknown as { open: () => Promise<void> }).open()
    await flushPromises()
    await nextTick()

    expect(resultLabels()).toContain('Edit New Agent')
    expect(get.mock.calls.filter((call) => call[0] === '/api/v1/agents').length).toBeGreaterThan(
      callsAfterFirstOpen,
    )
    get.mockRestore()
  })

  it('fails closed when the agent catalog returns an API error', async () => {
    authState.permissions = ['agent.update']
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') {
        return Promise.resolve({ data: undefined, error: { detail: 'forbidden' } })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: [] }, error: undefined })
      }
      return Promise.resolve({ data: {}, error: undefined })
    })

    await openPalette()
    await flushPromises()
    await nextTick()

    expect(document.querySelector('input[placeholder="Search pages..."]')).not.toBeNull()
    expect(resultLabels().some((label) => label.startsWith('Edit '))).toBe(false)
    get.mockRestore()
  })

  it('ignores an older agent catalog response that resolves after a newer open', async () => {
    authState.permissions = ['agent.update']
    const pending: Array<(value: { data: unknown; error: undefined }) => void> = []
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') {
        return new Promise<ApiGetResult>((resolve) => {
          pending.push(resolve as (value: { data: unknown; error: undefined }) => void)
        })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: [] }, error: undefined })
      }
      return Promise.resolve({ data: {}, error: undefined })
    })

    const wrapper = await openPalette()
    await (wrapper.vm as unknown as { open: () => Promise<void> }).open()
    expect(pending.length).toBeGreaterThanOrEqual(2)

    pending[pending.length - 1]({ data: { items: [{ id: 'agent-2', name: 'Newer' }] }, error: undefined })
    await flushPromises()
    await nextTick()
    expect(resultLabels()).toContain('Edit Newer')

    pending[0]({ data: { items: [{ id: 'agent-1', name: 'Stale' }] }, error: undefined })
    await flushPromises()
    await nextTick()
    expect(resultLabels()).toContain('Edit Newer')
    expect(resultLabels()).not.toContain('Edit Stale')
    get.mockRestore()
  })

  it('ignores an older agent catalog rejection that arrives after a newer open', async () => {
    authState.permissions = ['agent.update']
    const pending: Array<{
      resolve: (value: { data: unknown; error: undefined }) => void
      reject: (reason: Error) => void
    }> = []
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') {
        return new Promise<ApiGetResult>((resolve, reject) => {
          pending.push({
            resolve: resolve as (value: { data: unknown; error: undefined }) => void,
            reject,
          })
        })
      }
      if (path === '/api/v1/auth/permissions') {
        return Promise.resolve({ data: { permissions: [] }, error: undefined })
      }
      return Promise.resolve({ data: {}, error: undefined })
    })

    const wrapper = await openPalette()
    await (wrapper.vm as unknown as { open: () => Promise<void> }).open()
    expect(pending.length).toBeGreaterThanOrEqual(2)

    pending[pending.length - 1].resolve({ data: { items: [{ id: 'agent-2', name: 'Newer' }] }, error: undefined })
    await flushPromises()
    await nextTick()
    expect(resultLabels()).toContain('Edit Newer')

    pending[0].reject(new Error('stale failure'))
    await flushPromises()
    await nextTick()
    expect(resultLabels()).toContain('Edit Newer')
    get.mockRestore()
  })

  it('does not surface agent edit entries without agent.update', async () => {
    const get = spyOnApiGet().mockResolvedValue({ data: { items: [] }, error: undefined })

    await openPalette()
    await flushPromises()

    expect(get.mock.calls.some((call) => call[0] === '/api/v1/agents')).toBe(false)
    expect(resultLabels().some((l) => l.startsWith('Edit '))).toBe(false)
    get.mockRestore()
  })

  it('fails closed when the agent catalog cannot be read', async () => {
    authState.permissions = ['agent.update']
    const get = spyOnApiGet().mockImplementation((path: string) => {
      if (path === '/api/v1/agents') return Promise.reject(new Error('catalog down'))
      return Promise.resolve({ data: { permissions: [] }, error: undefined })
    })

    // A failed read must not throw out of the palette and must contribute no
    // edit entries (there is no agent list to edit).
    await openPalette()
    await flushPromises()
    await nextTick()

    expect(document.querySelector('input[placeholder="Search pages..."]')).not.toBeNull()
    expect(resultLabels().some((l) => l.startsWith('Edit '))).toBe(false)
    get.mockRestore()
  })

  it('clamps selectedIndex when the query shrinks the result list', async () => {
    await openPalette()
    const allItems = resultOptions()
    expect(allItems.length).toBeGreaterThan(3)

    // Move the selection into the middle of the full list.
    const input = paletteInput()
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()
    const beforeShrink = highlightedOption()
    expect(beforeShrink).not.toBeNull()

    // Shrink the list to a single result far above the current selection.
    // The query must not collide with a sidebar-group label: a section label
    // is searchable too, so "pipelines" now matches every item in that group.
    // "Governance" is a unique page label, so it narrows to 1 hit.
    await typeQuery('governance')
    const shrunk = resultOptions()
    expect(shrunk).toHaveLength(1)
    const highlighted = highlightedOption()
    // Regression: without the clamping watcher the selection stays out of
    // range (index 2 of a 1-item list) and nothing is highlighted.
    expect(highlighted).not.toBeNull()
  })

  it('resets selection to 0 when the filtered list empties', async () => {
    await openPalette()
    const input = paletteInput()
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()

    // Empty the list.
    await typeQuery('zzzz-no-such-page')
    expect(resultOptions()).toHaveLength(0)

    // Clearing the query restores the full list; selection must be back at 0
    // (before the fix it stayed at index 2 and highlighted the 3rd item).
    await typeQuery('')
    const highlighted = highlightedOption()
    expect(highlighted).not.toBeNull()
    expect(resultOptions().indexOf(highlighted!)).toBe(0)
  })

  it('labels every curated extra with a current sidebar-group label', async () => {
    const wrapper = await openPalette()
    const extras = (wrapper.vm as unknown as { paletteExtras: { section: string }[] }).paletteExtras

    // FAR-2605 reshaped the sidebar into these groups. A curated extra whose
    // section is not one of them shows a user a group the sidebar does not
    // have (the extras used to say BUILD / MONITOR / CONFIGURE / ADMIN).
    const groupLabels = getNavGroups().map(g => g.label)
    expect(groupLabels).toEqual([
      'PIPELINES',
      'CONTROLS',
      'RUNS',
      'CONFIGURATION',
      'ADMINISTRATION',
      'SYSTEM',
    ])

    expect(extras.length).toBeGreaterThan(0)
    for (const extra of extras) {
      expect(groupLabels).toContain(extra.section)
    }
  })

  it('closes on Escape via the document-level keydown handler', async () => {
    await openPalette()
    expect(paletteInput()).not.toBeNull()

    // The new Escape branch in handleKeydown must close the palette.
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()

    // With isOpen cleared the dialog (and its search input) is unmounted.
    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()
  })

  it('opens on the document-level Cmd/Ctrl+K shortcut when closed', async () => {
    const wrapper = mount(CommandPalette, { attachTo: document.body })
    mounted.push(wrapper)
    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()

    // The closed-palette branch of the shortcut opens it.
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'k', metaKey: true, bubbles: true }))
    await nextTick()
    await nextTick()

    expect(document.querySelector('input[placeholder="Search pages..."]')).not.toBeNull()
  })

  it('drives the active option through aria-activedescendant and marks it aria-selected', async () => {
    await openPalette()
    const input = paletteInput()

    // The primitive owns the listbox id; the focused input points at it and at
    // the active option, so assistive tech follows the selection without focus
    // ever leaving the field.
    const listbox = document.querySelector('[role="listbox"]') as HTMLElement
    expect(listbox).not.toBeNull()
    expect(listbox.getAttribute('aria-label')).toBe('Command palette')
    expect(input.getAttribute('aria-controls')).toBe(listbox.id)

    const assertActive = (index: number) => {
      const options = resultOptions()
      expect(input.getAttribute('aria-activedescendant')).toBe(options[index].id)
      expect(options[index].getAttribute('aria-selected')).toBe('true')
      for (const [i, option] of options.entries()) {
        if (i !== index) expect(option.getAttribute('aria-selected')).toBe('false')
      }
    }
    assertActive(0)

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()
    assertActive(1)
    expect(document.activeElement).toBe(input)

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))
    await nextTick()
    assertActive(0)

    // Enter activates the active option through the primitive: the palette's
    // own selection handler runs (it navigates and closes the dialog).
    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await nextTick()
    expect(push).toHaveBeenCalledTimes(1)
    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()
  })

  it('moves the selection with ArrowUp and clamps at the first item', async () => {
    await openPalette()
    const input = paletteInput()
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))
    await nextTick()
    expect(resultOptions().indexOf(highlightedOption()!)).toBe(2)

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))
    await nextTick()
    expect(resultOptions().indexOf(highlightedOption()!)).toBe(1)

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))
    await nextTick()
    expect(resultOptions().indexOf(highlightedOption()!)).toBe(0)
  })

  it('highlights the hovered result and navigates on click without moving focus', async () => {
    const wrapper = await openPalette()
    const push = useRouter().push as unknown as ReturnType<typeof vi.fn>
    push.mockClear()

    const options = resultOptions()
    const input = paletteInput()
    options[2].dispatchEvent(new MouseEvent('mouseenter'))
    await nextTick()
    expect(highlightedOption()).toBe(options[2])

    // The rows are not focusable: the input keeps focus throughout. A pointer
    // press on a row is prevented from moving focus, and the active row is
    // still the one hovered.
    input.focus()
    options[1].dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }))
    await nextTick()
    expect(document.activeElement).toBe(input)

    await typeQuery('pipelines')
    const only = resultOptions()[0]
    only.click()
    await nextTick()

    expect(push).toHaveBeenCalledWith('/pipelines')
    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()
    wrapper.unmount()
    mounted.pop()
  })

  it('is a genuinely modal dialog (opened with showModal, focus inside)', async () => {
    const showModal = vi.spyOn(HTMLDialogElement.prototype, 'showModal')
    await openPalette()

    const dialog = document.querySelector('dialog') as HTMLDialogElement | null
    expect(dialog).not.toBeNull()
    // showModal() is the whole point: the opaque sheet is modal, not merely
    // painted over the page while Tab can still reach it.
    expect(showModal).toHaveBeenCalledTimes(1)
    expect(dialog!.open).toBe(true)
    expect(dialog!.contains(document.activeElement)).toBe(true)

    // Re-opening an already-open palette is guarded: a second showModal() on
    // an open dialog throws InvalidStateError.
    await (mounted[mounted.length - 1].vm as unknown as { open: () => Promise<void> }).open()
    await nextTick()
    expect(showModal).toHaveBeenCalledTimes(1)
    showModal.mockRestore()
  })

  it('closes on a backdrop click', async () => {
    await openPalette()
    expect(paletteInput()).not.toBeNull()

    // A click whose target is the dialog itself is a ::backdrop click. The
    // second dispatch lands while the (still-rendered) dialog is already
    // closed, exercising the guarded no-op path.
    const dialog = document.querySelector('dialog') as HTMLDialogElement
    dialog.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    dialog.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()

    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()
  })

  it('syncs its open state when the native dialog fires close', async () => {
    await openPalette()
    const dialog = document.querySelector('dialog') as HTMLDialogElement
    expect(dialog).not.toBeNull()

    // A browser closes a modal dialog itself (native Escape, a method="dialog"
    // form) and then fires `close`. The binding must clear isOpen so the
    // palette unmounts instead of leaving a rendered-but-closed dialog behind.
    dialog.dispatchEvent(new Event('close'))
    await nextTick()

    expect(document.querySelector('dialog')).toBeNull()
  })

  it('does not close when the click originates inside the dialog', async () => {
    await openPalette()
    const input = paletteInput()
    input.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()

    expect(paletteInput()).not.toBeNull()
  })

  it('closes safely when Escape arrives before the dialog has mounted', async () => {
    const wrapper = mount(CommandPalette, { attachTo: document.body })
    mounted.push(wrapper)
    const opening = (wrapper.vm as unknown as { open: () => Promise<void> }).open()
    // open() has set isOpen but has not awaited its nextTick, so the dialog
    // does not exist yet when Escape closes it.
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await opening
    await nextTick()

    expect(document.querySelector('input[placeholder="Search pages..."]')).toBeNull()
  })

  it('returns focus to the previously focused trigger when it closes', async () => {
    const trigger = document.createElement('button')
    trigger.textContent = 'Open palette'
    document.body.appendChild(trigger)
    trigger.focus()

    await openPalette()
    expect(document.activeElement).not.toBe(trigger)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()

    expect(document.activeElement).toBe(trigger)
    trigger.remove()
  })

  it('unmounts safely while the modal is open and a fresh mount still works', async () => {
    const wrapper = await openPalette()
    expect((document.querySelector('dialog') as HTMLDialogElement).open).toBe(true)
    expect(() => wrapper.unmount()).not.toThrow()
    mounted.pop()

    // A subsequent mount must be fully functional: neither the modal state nor
    // the document-level keydown listener may leak from the unmounted instance.
    const reopened = await openPalette()
    const dialog = document.querySelector('dialog') as HTMLDialogElement
    expect(dialog.open).toBe(true)
    expect(dialog.contains(document.activeElement)).toBe(true)

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(document.querySelector('dialog')).toBeNull()
    reopened.unmount()
    mounted.pop()
  })
})

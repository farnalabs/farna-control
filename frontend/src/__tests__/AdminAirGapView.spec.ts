import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

vi.mock('../lib/api/client', () => ({
  api: {
    GET: vi.fn(),
  },
  getAccessToken: vi.fn().mockReturnValue('mock-token'),
}))

import AdminAirGapView from '../views/AdminAirGapView.vue'
import { api } from '../lib/api/client'

type GetMock = ReturnType<typeof vi.fn>

function getMock(): GetMock {
  return api.GET as unknown as GetMock
}

const readinessPayload = {
  enabled: true,
  categories: [
    { category: 'forge', available: ['gitea', 'gitlab'], gap: null },
    { category: 'ci', available: ['jenkins', 'teamcity', 'woodpecker'], gap: null },
    { category: 'issues', available: ['jira', 'plane', 'youtrack'], gap: null },
    { category: 'quality', available: ['sonarqube'], gap: null },
    {
      category: 'secrets',
      available: [],
      gap: 'No standalone in-perimeter secrets connector type exists yet.',
    },
    { category: 'observability', available: ['grafana'], gap: null },
    { category: 'models', available: ['ollama', 'vllm'], gap: null },
    {
      category: 'notifications',
      available: [],
      gap: 'No in-perimeter notification connector type exists in this registry.',
    },
  ],
  known_gaps: {
    secrets: 'No standalone in-perimeter secrets connector type exists yet.',
    notifications: 'No in-perimeter notification connector type exists in this registry.',
  },
  incompatible_configured: {
    connectors: 2,
    model_backends: 3,
    environment_profiles: 1,
  },
}

function mountView() {
  return mount(AdminAirGapView)
}

function resolveGet(payload: unknown): void {
  getMock().mockResolvedValue({ data: payload, error: undefined })
}

describe('AdminAirGapView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders a loading region before the read resolves and announces it', async () => {
    getMock().mockReturnValue(new Promise(() => {}))

    const wrapper = mountView()
    await flushPromises()

    const loading = wrapper.get('[data-testid="air-gap-loading"]')
    expect(loading.attributes('aria-live')).toBe('polite')
    expect(loading.text()).toContain('Loading air-gap readiness')
    expect(wrapper.find('[data-testid="air-gap-table"]').exists()).toBe(false)
  })

  it('reports the enabled state and every category with its available ids', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-state"]').text()).toContain('Air-gap mode is enabled')

    const expectedCategories = [
      { label: 'Forge', available: ['gitea', 'gitlab'], gap: null },
      { label: 'Continuous integration', available: ['jenkins', 'teamcity', 'woodpecker'], gap: null },
      { label: 'Issue tracking', available: ['jira', 'plane', 'youtrack'], gap: null },
      { label: 'Code quality', available: ['sonarqube'], gap: null },
      {
        label: 'Secrets',
        available: [],
        gap: 'No standalone in-perimeter secrets connector type exists yet.',
      },
      { label: 'Observability', available: ['grafana'], gap: null },
      { label: 'Model providers', available: ['ollama', 'vllm'], gap: null },
      {
        label: 'Notifications',
        available: [],
        gap: 'No in-perimeter notification connector type exists in this registry.',
      },
    ]

    const rows = wrapper.findAll('[data-testid="air-gap-row"]')
    expect(rows).toHaveLength(expectedCategories.length)
    expect(rows.map((row) => row.get('[data-testid="air-gap-category"]').text())).toEqual(
      expectedCategories.map(({ label }) => label),
    )

    for (const [index, expected] of expectedCategories.entries()) {
      const row = rows[index]
      const available = row.get('[data-testid="air-gap-available"]')
      if (expected.available.length > 0) {
        expect(available.findAll('li').map((entry) => entry.text())).toEqual(expected.available)
      } else {
        expect(available.text()).toBe('None available')
      }
      const statusText = row.get('[data-testid="air-gap-status"]').text()
      if (expected.gap) {
        expect(statusText).toContain('Known gap')
        expect(statusText).toContain(expected.gap)
      } else {
        expect(statusText).toBe('Available')
      }
    }
  })

  it('shows an explicit gap reason for a category with no in-perimeter entry', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    const rows = wrapper.findAll('[data-testid="air-gap-row"]')
    const secretsRow = rows.find((row) => row.get('[data-testid="air-gap-category"]').text() === 'Secrets')

    expect(secretsRow).toBeTruthy()
    const statusText = secretsRow!.get('[data-testid="air-gap-status"]').text()
    expect(statusText).toContain('Known gap')
    expect(statusText).toContain('No standalone in-perimeter secrets connector type exists yet.')
    expect(secretsRow!.get('[data-testid="air-gap-available"]').text()).toContain('None available')
  })

  it("falls back to known_gaps when a category's own gap is absent", async () => {
    resolveGet({
      enabled: true,
      categories: [{ category: 'notifications', available: [], gap: null }],
      known_gaps: { notifications: 'Fallback reason sourced from known_gaps.' },
    })

    const wrapper = mountView()
    await flushPromises()

    const statusText = wrapper.get('[data-testid="air-gap-status"]').text()
    expect(statusText).toContain('Known gap')
    expect(statusText).toContain('Fallback reason sourced from known_gaps.')
  })

  it('renders an unknown category id unchanged', async () => {
    resolveGet({
      enabled: true,
      categories: [{ category: 'mystery-category', available: ['mystery-entry'], gap: null }],
      known_gaps: {},
    })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-category"]').text()).toBe('mystery-category')
    expect(wrapper.get('[data-testid="air-gap-available"] li').text()).toBe('mystery-entry')
    expect(wrapper.get('[data-testid="air-gap-status"]').text()).toBe('Available')
  })

  it('reports the disabled state from the readiness payload', async () => {
    resolveGet({ ...readinessPayload, enabled: false })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-state"]').text()).toContain('Air-gap mode is disabled')
  })

  it('shows a retry that reloads after a failed read', async () => {
    getMock().mockResolvedValueOnce({ data: undefined, error: { detail: 'readiness unavailable' } })
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="air-gap-load-error"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Could not load air-gap readiness')

    await wrapper.get('[data-testid="air-gap-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="air-gap-load-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="air-gap-table"]').exists()).toBe(true)
    expect(getMock()).toHaveBeenCalledTimes(2)
  })

  it('announces the mode through a persistent live region that exists before the read resolves', async () => {
    let resolveReadiness: ((value: unknown) => void) | undefined
    getMock().mockReturnValue(
      new Promise((resolve) => {
        resolveReadiness = resolve
      }),
    )

    const wrapper = mountView()
    await flushPromises()

    // The region must already be in the DOM (and empty) while the read is in
    // flight, so the first resolve is an update rather than an insertion.
    const live = wrapper.get('[data-testid="air-gap-mode-live"]')
    expect(live.attributes('aria-live')).toBe('polite')
    expect(live.text()).toBe('')

    resolveReadiness?.({ data: readinessPayload, error: undefined })
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-mode-live"]').text()).toContain('Air-gap mode is enabled')
  })

  it('makes the scrollable table wrapper a keyboard-reachable named region', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    const region = wrapper.get('.table-wrapper')
    expect(region.attributes('tabindex')).toBe('0')
    expect(region.attributes('role')).toBe('region')
    expect(region.attributes('aria-label')).toBe('Air-gap readiness by registration category')
  })

  it('exposes table caption and scoped column and row headers', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-table"] caption').text()).toBe(
      'Air-gap readiness by registration category',
    )

    const columnHeaders = wrapper.findAll('[data-testid="air-gap-table"] thead th')
    expect(columnHeaders).toHaveLength(3)
    for (const header of columnHeaders) {
      expect(header.element.tagName).toBe('TH')
      expect(header.attributes('scope')).toBe('col')
    }

    const rowHeaders = wrapper.findAll('[data-testid="air-gap-category"]')
    expect(rowHeaders.length).toBeGreaterThan(0)
    for (const header of rowHeaders) {
      expect(header.element.tagName).toBe('TH')
      expect(header.attributes('scope')).toBe('row')
    }
  })

  it('names the FARNA_CONTROL_AIR_GAP_MODE setting and offers no link to a restricted route', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    const note = wrapper.get('[data-testid="air-gap-runtime-config-note"]')
    expect(note.text()).toContain('FARNA_CONTROL_AIR_GAP_MODE')
    expect(note.text()).toContain('system administrator')
    expect(note.text()).toContain('Runtime Config')

    // No dead /admin/runtime-config route and no link an ordinary org admin
    // cannot open (Runtime Config is system-admin + private-preview).
    expect(wrapper.find('[data-testid="air-gap-runtime-config-link"]').exists()).toBe(false)
    expect(wrapper.findAll('a[href="/admin/runtime-config"]')).toHaveLength(0)
    expect(wrapper.findAll('a[href="/settings/runtime-config"]')).toHaveLength(0)

    const readOnly = wrapper.get('[data-testid="air-gap-read-only-note"]')
    expect(readOnly.text()).toContain('read-only')
    expect(readOnly.text()).toContain('Stored connector instances and model backends')
  })

  it('renders the incompatible configured counts and the retention policy', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    const section = wrapper.get('#air-gap-incompatible-section')
    expect(section.text()).toContain('Configured instances that cannot run air-gapped')
    expect(wrapper.get('#air-gap-incompatible-connectors').text()).toBe('2')
    expect(wrapper.get('#air-gap-incompatible-model-backends').text()).toBe('3')
    expect(wrapper.get('#air-gap-incompatible-environment-profiles').text()).toBe('1')

    const policy = wrapper.get('#air-gap-incompatible-policy').text()
    expect(policy).toContain('visible for audit')
    expect(policy).toContain('not deleted')
    expect(policy).toContain('blocked while air-gap mode is on')

    expect(wrapper.find('#air-gap-incompatible-empty').exists()).toBe(false)
  })

  it('renders the counts unchanged while air-gap mode is off', async () => {
    resolveGet({ ...readinessPayload, enabled: false })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-state"]').text()).toContain('Air-gap mode is disabled')
    expect(wrapper.get('#air-gap-incompatible-connectors').text()).toBe('2')
    expect(wrapper.get('#air-gap-incompatible-model-backends').text()).toBe('3')
    expect(wrapper.get('#air-gap-incompatible-environment-profiles').text()).toBe('1')
  })

  it('renders an empty state when every configured instance is compatible', async () => {
    resolveGet({
      ...readinessPayload,
      incompatible_configured: { connectors: 0, model_backends: 0, environment_profiles: 0 },
    })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('#air-gap-incompatible-empty').exists()).toBe(true)
    expect(wrapper.text()).toContain('No incompatible configured instances')
    expect(wrapper.find('#air-gap-incompatible-connectors').exists()).toBe(false)
  })

  it('renders zero counts when the payload omits incompatible_configured', async () => {
    const legacyPayload = { ...readinessPayload }
    delete (legacyPayload as Partial<typeof readinessPayload>).incompatible_configured
    resolveGet(legacyPayload)

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('#air-gap-incompatible-section').exists()).toBe(true)
    expect(wrapper.find('#air-gap-incompatible-empty').exists()).toBe(true)
  })

  it('renders an empty state when no categories are reported', async () => {
    resolveGet({ enabled: false, categories: [], known_gaps: {} })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="air-gap-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="air-gap-table"]').exists()).toBe(false)
  })
})

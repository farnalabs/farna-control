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
}

/** RouterLink is globally registered in the app, so it is stubbed here (the
 *  house pattern) and exposes the destination through `href`. */
function mountView() {
  return mount(AdminAirGapView, {
    global: {
      stubs: {
        RouterLink: {
          props: ['to'],
          template: '<a :href="to"><slot /></a>',
        },
      },
    },
  })
}

function resolveGet(payload: unknown): void {
  getMock().mockResolvedValue({ data: payload, error: undefined })
}

describe('AdminAirGapView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders a loading region before the read resolves', async () => {
    getMock().mockReturnValue(new Promise(() => {}))

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="air-gap-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="air-gap-table"]').exists()).toBe(false)
  })

  it('reports the enabled state and every category with its available ids', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="air-gap-state"]').text()).toContain('Air-gap mode is enabled')
    expect(wrapper.findAll('[data-testid="air-gap-row"]')).toHaveLength(8)
    expect(wrapper.text()).toContain('Forge')
    expect(wrapper.text()).toContain('Continuous integration')
    expect(wrapper.text()).toContain('gitea')
    expect(wrapper.text()).toContain('sonarqube')
    expect(wrapper.text()).toContain('ollama')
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

  it('links to Runtime Config and states the view is read-only', async () => {
    resolveGet(readinessPayload)

    const wrapper = mountView()
    await flushPromises()

    const link = wrapper.get('[data-testid="air-gap-runtime-config-link"]')
    expect(link.attributes('href')).toBe('/admin/runtime-config')
    expect(wrapper.get('[data-testid="air-gap-runtime-config-note"]').text()).toContain('Runtime Config')
    expect(wrapper.get('[data-testid="air-gap-read-only-note"]').text()).toContain('read-only')
  })

  it('renders an empty state when no categories are reported', async () => {
    resolveGet({ enabled: false, categories: [], known_gaps: {} })

    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="air-gap-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="air-gap-table"]').exists()).toBe(false)
  })
})

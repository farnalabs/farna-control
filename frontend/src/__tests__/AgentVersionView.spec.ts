import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { reactive } from 'vue'
import { useRoute } from 'vue-router'

vi.mock('../lib/api/client', () => ({
  api: { GET: vi.fn() },
}))

import AgentVersionView from '../views/AgentVersionView.vue'
import { api } from '../lib/api/client'

const AGENT_ID = '22222222-2222-4222-8222-222222222222'
const VERSION_ID = '33333333-3333-4333-8333-333333333333'

const versionPayload = {
  id: VERSION_ID,
  organisation_id: AGENT_ID,
  agent_id: AGENT_ID,
  version_no: 3,
  status: 'published',
  kind: 'harness',
  parent_version_id: '44444444-4444-4444-8444-444444444444',
  harness: 'opencodev1',
  model_class: 'builder',
  resolved_digest: 'a'.repeat(64),
  bundle_digest: 'b'.repeat(64),
  source: 'authored',
  required_environment_capabilities: ['harness:opencodev1'],
  published_at: '2026-12-01T10:00:00Z',
  created_at: '2026-12-01T09:00:00Z',
  updated_at: '2026-12-01T09:00:00Z',
}

const useRouteMock = useRoute as unknown as { mockReturnValue: (value: unknown) => void }
const getMock = api.GET as unknown as ReturnType<typeof vi.fn>

function setRoute(params: Record<string, string>, query: Record<string, unknown>) {
  useRouteMock.mockReturnValue({ params, query })
}

function mountView() {
  return mount(AgentVersionView)
}

beforeEach(() => {
  vi.clearAllMocks()
  setRoute({ id: AGENT_ID }, { version: VERSION_ID })
})

describe('AgentVersionView', () => {
  it('renders an exact agent version read-only view', async () => {
    getMock.mockResolvedValue({ data: versionPayload, error: undefined })
    const wrapper = mountView()
    await flushPromises()

    expect(getMock).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: AGENT_ID, version_id: VERSION_ID } },
    })
    expect(wrapper.get('[data-testid="agent-version-view-agent"]').text()).toContain(AGENT_ID)
    expect(wrapper.get('[data-testid="agent-version-view-version"]').text()).toContain('v3')
    expect(wrapper.get('[data-testid="agent-version-view-version-id"]').text()).toContain(VERSION_ID)
    expect(wrapper.get('[data-testid="agent-version-view-status"]').text()).toContain('published')
    expect(wrapper.get('[data-testid="agent-version-view-harness"]').text()).toContain('opencodev1')
    expect(wrapper.get('[data-testid="agent-version-view-model"]').text()).toContain('builder')
    expect(wrapper.get('[data-testid="agent-version-view-resolved-digest"]').text()).toContain('a'.repeat(64))
    expect(wrapper.get('[data-testid="agent-version-view-bundle-digest"]').text()).toContain('b'.repeat(64))
    expect(wrapper.get('[data-testid="agent-version-view-capabilities"]').text()).toContain('harness:opencodev1')
    const published = wrapper.get('[data-testid="agent-version-view-published"]').text()
    expect(published).toContain('Dec 1, 2026')
    expect(published).not.toContain('2026-12-01T10:00:00Z')
  })

  it('shows a loading status until the version resolves', async () => {
    getMock.mockReturnValue(new Promise(() => {}))
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="agent-version-view-loading"]').attributes('aria-live')).toBe('polite')
    expect(wrapper.find('[data-testid="agent-version-view"]').exists()).toBe(false)
  })

  it('explains when no version id is present and does not fetch', async () => {
    setRoute({ id: AGENT_ID }, {})
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-version-view-no-version"]').exists()).toBe(true)
    expect(getMock).not.toHaveBeenCalled()
  })

  it('accepts an array query version and tolerates a missing route id', async () => {
    setRoute({}, { version: [VERSION_ID] })
    getMock.mockResolvedValue({ data: versionPayload, error: undefined })
    const wrapper = mountView()
    await flushPromises()

    expect(getMock).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: '', version_id: VERSION_ID } },
    })
    expect(wrapper.get('[data-testid="agent-version-view-version-id"]').text()).toContain(VERSION_ID)
  })

  it('treats a non-string array query version as absent', async () => {
    setRoute({ id: AGENT_ID }, { version: [123] })
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-testid="agent-version-view-no-version"]').exists()).toBe(true)
    expect(getMock).not.toHaveBeenCalled()
  })

  it('shows an assertive error and retries to the version view', async () => {
    getMock.mockResolvedValueOnce({ data: null, error: { detail: 'version backend down' } })
    const wrapper = mountView()
    await flushPromises()

    const error = wrapper.get('[data-testid="agent-version-view-error"]')
    expect(error.attributes('role')).toBe('alert')
    expect(error.text()).toContain('version backend down')

    getMock.mockResolvedValueOnce({ data: versionPayload, error: undefined })
    await wrapper.get('[data-testid="agent-version-view-retry"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="agent-version-view-version-id"]').text()).toContain(VERSION_ID)
  })

  it('reports a thrown request failure and an empty payload distinctly', async () => {
    getMock.mockRejectedValueOnce(new Error('socket down'))
    const thrown = mountView()
    await flushPromises()
    expect(thrown.get('[data-testid="agent-version-view-error"]').text()).toContain('Could not load agent version.')

    getMock.mockResolvedValueOnce({ data: null, error: undefined })
    const empty = mountView()
    await flushPromises()
    expect(empty.find('[data-testid="agent-version-view-empty"]').exists()).toBe(true)
  })

  it('renders a version whose optional fields are absent', async () => {
    getMock.mockResolvedValue({
      data: {
        id: VERSION_ID,
        agent_id: AGENT_ID,
        version_no: 1,
        status: 'draft',
        kind: 'inline_llm',
        source: 'authored',
        required_environment_capabilities: [],
      },
      error: undefined,
    })
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-testid="agent-version-view-agent"]').text()).toContain(AGENT_ID)
    expect(wrapper.find('[data-testid="agent-version-view-harness"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-version-view-model"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-version-view-parent"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-version-view-capabilities"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-version-view-published"]').exists()).toBe(false)
  })

  it('refetches when the route query version changes while mounted', async () => {
    const route = reactive({ params: { id: AGENT_ID }, query: { version: VERSION_ID } })
    useRouteMock.mockReturnValue(route)
    const nextVersionId = '55555555-5555-4555-8555-555555555555'
    getMock.mockResolvedValueOnce({ data: versionPayload, error: undefined })

    const wrapper = mountView()
    await flushPromises()
    expect(wrapper.get('[data-testid="agent-version-view-version"]').text()).toContain('v3')

    getMock.mockResolvedValueOnce({
      data: { ...versionPayload, id: nextVersionId, version_no: 4 },
      error: undefined,
    })
    route.query.version = nextVersionId
    await flushPromises()
    await flushPromises()

    expect(getMock).toHaveBeenLastCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: AGENT_ID, version_id: nextVersionId } },
    })
    expect(wrapper.get('[data-testid="agent-version-view-version-id"]').text()).toContain(nextVersionId)
    expect(wrapper.get('[data-testid="agent-version-view-version"]').text()).toContain('v4')

    getMock.mockClear()
    route.query.version = ''
    await flushPromises()

    expect(getMock).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="agent-version-view-no-version"]').exists()).toBe(true)
  })

  it('accepts an array query version and ignores a non-string first entry', async () => {
    getMock.mockResolvedValue({ data: versionPayload, error: undefined })
    setRoute({ id: AGENT_ID }, { version: [VERSION_ID] })
    mountView()
    await flushPromises()
    expect(getMock).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: AGENT_ID, version_id: VERSION_ID } },
    })

    getMock.mockClear()
    setRoute({ id: AGENT_ID }, { version: [] })
    const emptyArray = mountView()
    await flushPromises()
    expect(getMock).not.toHaveBeenCalled()
    expect(emptyArray.find('[data-testid="agent-version-view-no-version"]').exists()).toBe(true)
  })

  it('falls back to an empty agent id when the route param is absent', async () => {
    getMock.mockResolvedValue({ data: versionPayload, error: undefined })
    setRoute({}, { version: VERSION_ID })
    const wrapper = mountView()
    await flushPromises()
    expect(getMock).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: '', version_id: VERSION_ID } },
    })
    expect(wrapper.find('[data-testid="agent-version-view"]').exists()).toBe(true)
  })
})

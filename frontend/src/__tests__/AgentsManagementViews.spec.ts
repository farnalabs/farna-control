import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import enUS from '../locales/en-US.js'

const { apiGET, apiPOST } = vi.hoisted(() => ({ apiGET: vi.fn(), apiPOST: vi.fn() }))
vi.mock('../lib/api/client', () => ({
  api: { GET: apiGET, POST: apiPOST },
  getAccessToken: vi.fn().mockReturnValue('token'),
}))
const { push } = vi.hoisted(() => ({ push: vi.fn() }))
vi.mock('vue-router', () => ({
  useRouter: () => ({ push }),
  useRoute: () => ({ params: { id: 'agent-1' } }),
}))

import AgentsListView from '../views/agents/AgentsListView.vue'
import AgentDetailView from '../views/agents/AgentDetailView.vue'
import AgentVersionsView from '../views/agents/AgentVersionsView.vue'

const global = { plugins: [createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': enUS } })] }

beforeEach(() => {
  vi.clearAllMocks()
  apiGET.mockImplementation((url: string) => {
    if (url === '/api/v1/agents') return Promise.resolve({ data: { items: [{ id: 'agent-1', name: 'Review bot', description: 'Reviews diffs', kind: 'inline_llm', current_version_id: 'version-1', slug: 'review-bot' }] } })
    if (url.includes('/versions')) return Promise.resolve({ data: { items: [{ id: 'version-1', version_no: 1, status: 'draft', kind: 'inline_llm', source: 'authored', harness: 'opencode', bundle_digest: 'sha256:abc', parent_version_id: null, prompt_template: 'Review {{ diff }}' }] } })
    return Promise.resolve({ data: { id: 'agent-1', name: 'Review bot', description: 'Reviews diffs', kind: 'inline_llm', current_version_id: 'version-1', prompt_template: 'Review {{ diff }}' } })
  })
  apiPOST.mockResolvedValue({ data: { id: 'version-1', status: 'published' } })
})

describe('agent management views', () => {
  it('lists agents and filters by search text', async () => {
    const wrapper = mount(AgentsListView, { global })
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-row-agent-1"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-search"]').setValue('missing')
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders a safe detail preview and links to edit and versions', async () => {
    const wrapper = mount(AgentDetailView, { global })
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-detail-preview"]').text()).toContain('Review {{ diff }}')
    await wrapper.find('[data-testid="agent-detail-edit"]').trigger('click')
    await wrapper.find('[data-testid="agent-detail-versions"]').trigger('click')
    expect(push).toHaveBeenNthCalledWith(1, { name: 'agent-edit', params: { id: 'agent-1' } })
    expect(push).toHaveBeenNthCalledWith(2, { name: 'agent-versions', params: { id: 'agent-1' } })
    wrapper.unmount()
  })

  it('publishes a draft version and reloads the history', async () => {
    const wrapper = mount(AgentVersionsView, { global })
    await flushPromises()
    await wrapper.find('[data-testid="agent-version-publish"]').trigger('click')
    await flushPromises()
    expect(apiPOST).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}/publish', { params: { path: { agent_id: 'agent-1', version_id: 'version-1' } } })
    expect(wrapper.find('[data-testid="agent-versions-notice"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { nextTick } from 'vue'

const { apiGET, apiPOST } = vi.hoisted(() => ({ apiGET: vi.fn(), apiPOST: vi.fn() }))
vi.mock('../lib/api/client', () => ({
  api: { GET: apiGET, POST: apiPOST },
  getAccessToken: vi.fn().mockReturnValue('token'),
}))
const { push, routeQuery } = vi.hoisted(() => ({ push: vi.fn(), routeQuery: {} as Record<string, string> }))
vi.mock('vue-router', () => ({
  useRouter: () => ({ push }),
  useRoute: () => ({ params: { id: 'agent-1' }, query: routeQuery }),
}))

import AgentsListView from '../views/agents/AgentsListView.vue'
import AgentDetailView from '../views/agents/AgentDetailView.vue'
import AgentVersionsView from '../views/agents/AgentVersionsView.vue'
import AppSelect from '../components/shared/AppSelect.vue'

let permissions: string[] = ['agent.list', 'agent.create', 'agent.update', 'agent.publish']
let agents: Array<Record<string, unknown>> = []


function selectByTestId(wrapper: VueWrapper, testid: string) {
  const target = wrapper.find(`[data-testid="${testid}"]`)
  expect(target.exists(), `${testid} must render`).toBe(true)
  const matches = wrapper.findAllComponents(AppSelect).filter((candidate) => {
    const el = candidate.element as HTMLElement
    return el === target.element || el.contains(target.element) || target.element.contains(el)
  })
  expect(matches.length, `${testid} must be one AppSelect`).toBe(1)
  return matches[0]
}

async function choose(wrapper: VueWrapper, testid: string, value: string) {
  selectByTestId(wrapper, testid).vm.$emit('update:modelValue', value)
  await nextTick()
}

function mountWithPinia(component: object) {
  const pinia = createPinia()
  return mount(component, {
    global: {
      plugins: [pinia],
    },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  for (const key of Object.keys(routeQuery)) delete routeQuery[key]
  permissions = ['agent.list', 'agent.create', 'agent.update', 'agent.publish']
  agents = [
    {
      id: 'agent-1',
      name: 'Review bot',
      description: 'Reviews diffs',
      kind: 'harness',
      slug: 'review-bot',
      current_version_id: 'version-1',
      current_version_no: 2,
      current_version_status: 'published',
      current_version_parent_no: 1,
      current_version_harness: 'opencodev1',
      used_by_count: 3,
    },
  ]
  apiGET.mockImplementation((url: string) => {
    if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
    if (url === '/api/v1/agents') return Promise.resolve({ data: { items: agents } })
    if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
      return Promise.resolve({
        data: {
          id: 'version-1',
          version_no: 2,
          status: 'published',
          kind: 'harness',
          parent_version_id: 'version-0',
          parent_version_no: 1,
          harness: 'opencodev1',
          bundle_digest: 'sha256:version-digest',
          prompt_template: 'Version prompt preview',
        },
      })
    }
    if (url.includes('/versions')) {
      return Promise.resolve({
        data: {
          items: [
            {
              id: 'version-1',
              version_no: 1,
              status: 'draft',
              kind: 'harness',
              source: 'authored',
              harness: 'opencodev1',
              bundle_digest: 'sha256:abc',
              parent_version_id: null,
              parent_version_no: null,
              prompt_template: 'Review {{ diff }}',
            },
          ],
        },
      })
    }
    return Promise.resolve({
      data: {
        id: 'agent-1',
        name: 'Review bot',
        description: 'Reviews diffs',
        kind: 'harness',
        slug: 'review-bot',
        current_version_id: 'version-1',
        current_version_no: 2,
        current_version_status: 'published',
        current_version_parent_no: 1,
        current_version_digest: 'sha256:version-digest',
        current_version_harness: 'opencodev1',
        used_by_count: 3,
        prompt_template: 'Agent prompt',
      },
    })
  })
  apiPOST.mockResolvedValue({
    data: { id: 'version-1', version_no: 1, status: 'published', bundle_digest: 'sha256:newdigest' },
  })
})

describe('agent management views', () => {
  it('lists agents with version metadata and filters by search text', async () => {
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-row-agent-1"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Review bot')
    expect(wrapper.text()).toContain('v2')
    expect(wrapper.text()).toContain('v1')
    expect(wrapper.text()).toContain('3 in use')
    expect(wrapper.text()).toContain('opencodev1')
    expect(wrapper.find('[data-testid="agents-list-kind-filter"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-search"]').setValue('missing')
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('offers the start-from affordance from the empty state and routes the chosen mode', async () => {
    agents = []
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-start-existing"]').trigger('click')
    await wrapper.find('[data-testid="agents-list-start-blank"]').trigger('click')
    expect(push).toHaveBeenNthCalledWith(1, { name: 'agent-create', query: { start_from: 'existing' } })
    expect(push).toHaveBeenNthCalledWith(2, { name: 'agent-create', query: { start_from: 'blank' } })
    wrapper.unmount()
  })

  it('hides create affordances and explains read-only access without agent.create', async () => {
    permissions = ['agent.list']
    agents = []
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-new"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agents-list-start-existing"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agents-list-read-only"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('shows the read-only notice when the caller has create but not update', async () => {
    permissions = ['agent.list', 'agent.create']
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-new"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agents-list-read-only"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('renders the current version prompt preview and summary on the detail page', async () => {
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(apiGET).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', {
      params: { path: { agent_id: 'agent-1', version_id: 'version-1' } },
    })
    const summary = wrapper.find('[data-testid="agent-detail-summary"]')
    const preview = wrapper.find('[data-testid="agent-detail-preview"]')
    expect(summary.text()).toContain('sha256:version-digest')
    expect(summary.text()).toContain('v2')
    expect(summary.text()).toContain('3 in use')
    expect(summary.classes()).toContain('card-base')
    expect(summary.element.tagName).toBe('SECTION')
    expect(summary.find('.card-header').exists()).toBe(true)
    expect(preview.text()).toContain('Version prompt preview')
    expect(preview.classes()).toContain('card-base')
    expect(preview.find('.card-header').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-detail-edit"]').trigger('click')
    await wrapper.find('[data-testid="agent-detail-versions"]').trigger('click')
    expect(push).toHaveBeenNthCalledWith(1, { name: 'agent-edit', params: { id: 'agent-1' } })
    expect(push).toHaveBeenNthCalledWith(2, { name: 'agent-versions', params: { id: 'agent-1' } })
    wrapper.unmount()
  })

  it('shows a read-only explanation on the detail page without agent.update', async () => {
    permissions = ['agent.list']
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-detail-edit"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-detail-read-only"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('publishes a draft version and announces the digest', async () => {
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.text()).toContain('Draft')
    expect(wrapper.text()).toContain('Authored')
    const versionCard = wrapper.find('[data-testid="agent-version-version-1"]')
    expect(versionCard.classes()).toContain('card-base')
    expect(versionCard.element.tagName).toBe('ARTICLE')
    expect(versionCard.find('.card-header').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-version-publish"]').trigger('click')
    await flushPromises()
    expect(apiPOST).toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}/publish', {
      params: { path: { agent_id: 'agent-1', version_id: 'version-1' } },
    })
    expect(wrapper.find('[data-testid="agent-versions-notice"]').text()).toContain('Published version 1')
    expect(wrapper.find('[data-testid="agent-versions-notice"]').text()).toContain('sha256:newdigest')
    wrapper.unmount()
  })

  it('announces the publish notice carried from the create route query', async () => {
    routeQuery.published = '4'
    routeQuery.digest = 'sha256:fromquery'
    const withDigest = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(withDigest.find('[data-testid="agent-versions-notice"]').text()).toContain('Published version 4')
    expect(withDigest.find('[data-testid="agent-versions-notice"]').text()).toContain('sha256:fromquery')
    withDigest.unmount()

    delete routeQuery.digest
    const withoutDigest = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(withoutDigest.find('[data-testid="agent-versions-notice"]').text()).toContain('Published version 4')
    expect(withoutDigest.find('[data-testid="agent-versions-notice"]').text()).toContain('Not available')
    withoutDigest.unmount()
  })

  it('surfaces a publish validation error without showing a success notice', async () => {
    apiPOST.mockResolvedValue({ data: undefined, error: { detail: 'agent_harness_missing: harness target missing' } })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    await wrapper.find('[data-testid="agent-version-publish"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-action-error"]').text()).toContain('agent_harness_missing')
    expect(wrapper.find('[data-testid="agent-versions-notice"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('shows a read-only hint for drafts without agent.publish', async () => {
    permissions = ['agent.list']
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-publish"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-version-read-only"]').exists()).toBe(true)
    wrapper.unmount()
  })
  it('renders inline agents without optional metadata and opens rows from the keyboard', async () => {
    agents = [
      {
        id: 'agent-2',
        name: 'Inline bot',
        description: null,
        kind: 'inline_llm',
        slug: null,
        current_version_no: null,
        current_version_parent_no: null,
        used_by_count: null,
        current_version_harness: null,
      },
      {
        id: 'agent-3',
        name: 'Bare harness',
        description: 'No harness yet',
        kind: 'harness',
        slug: 'bare-harness',
        current_version_no: 1,
        current_version_parent_no: 1,
        used_by_count: 0,
        current_version_harness: null,
      },
    ]
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.text()).toContain('No published version')
    expect(wrapper.text()).toContain('Inline LLM')
    expect(wrapper.find('[data-testid="agents-list-row-agent-2"]').text()).toContain('Not available')
    expect(wrapper.find('[data-testid="agents-list-row-agent-3"]').text()).toContain('0 in use')
    await wrapper.find('[data-testid="agents-list-row-agent-2"]').trigger('keydown.space')
    expect(push).toHaveBeenLastCalledWith({ name: 'agent-detail', params: { id: 'agent-2' } })
    await wrapper.find('[data-testid="agents-list-row-agent-2"]').trigger('keydown.enter')
    expect(push).toHaveBeenLastCalledWith({ name: 'agent-detail', params: { id: 'agent-2' } })
    await wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'harness')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-row-agent-2"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agents-list-row-agent-3"]').exists()).toBe(true)
    await wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'all')
    await wrapper.find('[data-testid="agents-list-search"]').setValue('No harness')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-row-agent-3"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-row-agent-3"]').trigger('click')
    expect(push).toHaveBeenLastCalledWith({ name: 'agent-detail', params: { id: 'agent-3' } })
    wrapper.unmount()
  })

  it('clears active filters and recovers from a list load error', async () => {
    let fail = true
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents') {
        if (fail) return Promise.resolve({ data: undefined, error: { detail: 'agents down' } })
        return Promise.resolve({ data: undefined })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-error"]').text()).toContain('agents down')
    fail = false
    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('clears search and kind filters from the empty filtered state', async () => {
    agents = []
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    await wrapper.find('[data-testid="agents-list-search"]').setValue('none')
    expect(wrapper.find('[data-testid="agents-list-clear-filters"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-clear-filters"]').trigger('click')
    await flushPromises()
    expect((wrapper.find('[data-testid="agents-list-search"]').element as HTMLInputElement).value).toBe('')
    wrapper.unmount()
  })

  it('renders an inline agent without a published version and falls back to its own prompt', async () => {
    permissions = ['agent.list']
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Inline agent',
          description: '',
          kind: 'inline_llm',
          current_version_id: null,
          current_version_no: null,
          current_version_status: null,
          current_version_parent_no: null,
          current_version_digest: null,
          current_version_harness: null,
          used_by_count: null,
          prompt_template: 'Inline prompt',
        },
      })
    })
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(apiGET).not.toHaveBeenCalledWith('/api/v1/agents/{agent_id}/versions/{version_id}', expect.anything())
    expect(wrapper.text()).toContain('Inline prompt')
    expect(wrapper.text()).toContain('Inline LLM')
    expect(wrapper.find('[data-testid="agent-detail-summary"]').text()).toContain('No published version')
    expect(wrapper.find('[data-testid="agent-detail-summary"]').text()).toContain('Not available')
    wrapper.unmount()
  })

  it('surfaces a detail load error and a version fetch error', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      return Promise.resolve({ data: undefined, error: { detail: 'agent unavailable' } })
    })
    const first = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(first.find('[data-testid="agent-detail-error"]').text()).toContain('agent unavailable')
    first.unmount()

    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
        return Promise.resolve({ data: undefined, error: { detail: 'version unavailable' } })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 1,
          current_version_status: 'published',
          prompt_template: 'Agent prompt',
        },
      })
    })
    const second = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(second.find('[data-testid="agent-detail-error"]').text()).toContain('version unavailable')
    second.unmount()
  })

  it('falls back when the current version carries no harness, digest or prompt', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
        return Promise.resolve({
          data: { id: 'version-1', version_no: 1, status: 'mystery', kind: 'harness', bundle_digest: null, resolved_digest: null, prompt_template: null },
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 1,
          current_version_status: 'mystery',
          current_version_parent_no: 2,
          current_version_digest: null,
          current_version_harness: null,
          used_by_count: 1,
          prompt_template: 'Fallback prompt',
        },
      })
    })
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-detail-preview"]').text()).toContain('Fallback prompt')
    expect(wrapper.find('[data-testid="agent-detail-summary"]').text()).toContain('mystery')
    expect(wrapper.find('[data-testid="agent-detail-summary"]').text()).toContain('Not available')
    wrapper.unmount()
  })

  it('renders versions with unknown labels and missing optional fields', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      return Promise.resolve({
        data: {
          items: [
            {
              id: 'version-2',
              version_no: 2,
              status: 'mystery',
              kind: 'harness',
              source: 'unknown-source',
              harness: null,
              bundle_digest: null,
              resolved_digest: null,
              parent_version_no: 1,
              prompt_template: null,
            },
          ],
        },
      })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.text()).toContain('mystery')
    expect(wrapper.text()).toContain('unknown-source')
    expect(wrapper.text()).toContain('Version 1')
    expect(wrapper.text()).toContain('Not available')
    wrapper.unmount()
  })

  it('surfaces a versions load error and recovers on retry', async () => {
    let fail = true
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (fail) return Promise.resolve({ data: undefined, error: { detail: 'versions down' } })
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-error"]').text()).toContain('versions down')
    fail = false
    await wrapper.find('[data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-empty"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('falls back to the draft version number and resolved digest in the publish notice', async () => {
    apiPOST.mockResolvedValue({ data: { id: 'version-1', resolved_digest: 'sha256:resolved' } })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    await wrapper.find('[data-testid="agent-version-publish"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-notice"]').text()).toContain('Published version 1')
    expect(wrapper.find('[data-testid="agent-versions-notice"]').text()).toContain('sha256:resolved')
    wrapper.unmount()
  })

  it('uses the not-available fallback when a publish response carries no digest', async () => {
    apiPOST.mockResolvedValue({ data: undefined })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    await wrapper.find('[data-testid="agent-version-publish"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-notice"]').text()).toContain('Not available')
    wrapper.unmount()
  })

  it('handles a null agent payload, a null version payload and a null prompt', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      return Promise.resolve({ data: undefined })
    })
    const empty = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(empty.find('[data-testid="agent-detail-summary"]').exists()).toBe(false)
    empty.unmount()

    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') return Promise.resolve({ data: undefined })
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 1,
          current_version_status: 'published',
          current_version_digest: 'sha256:agent-digest',
          current_version_harness: 'opencodev1',
          prompt_template: null,
        },
      })
    })
    const nullVersion = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(nullVersion.find('[data-testid="agent-detail-summary"]').text()).toContain('sha256:agent-digest')
    expect(nullVersion.find('[data-testid="agent-detail-summary"]').text()).toContain('opencodev1')
    expect(nullVersion.find('[data-testid="agent-detail-preview"] pre').text()).toBe('')
    nullVersion.unmount()
  })

  it('loads further agent pages, keeps load more reachable when filtered empty, and recovers from a page error', async () => {
    let pageTwoFails = true
    let pageTwoGate: (() => void) | null = null
    apiGET.mockImplementation((url: string, init?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url === '/api/v1/agents') {
        const requestedPage = init?.params?.query?.page ?? 1
        if (requestedPage === 2) {
          if (pageTwoFails) return Promise.resolve({ data: undefined, error: { detail: 'page two down' } })
          if (pageTwoGate) {
            return new Promise((resolve) => {
              pageTwoGate = () => resolve({ data: { items: [{ id: 'agent-2', name: 'Second bot', description: 'Inline', kind: 'inline_llm' }], total: 2, page: 2, page_size: 100 } })
            })
          }
          return Promise.resolve({ data: { items: [{ id: 'agent-2', name: 'Second bot', description: 'Inline', kind: 'inline_llm' }], total: 2, page: 2, page_size: 100 } })
        }
        return Promise.resolve({ data: { items: [agents[0]], total: 2, page: 1, page_size: 100 } })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentsListView)
    await flushPromises()
    await wrapper.findComponent(AppSelect).vm.$emit('update:modelValue', 'inline_llm')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-empty"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agents-list-load-more"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agents-list-load-more"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-load-more-error"]').text()).toContain('page two down')
    pageTwoFails = false
    await wrapper.find('[data-testid="agents-list-load-more-error"] [data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agents-list-row-agent-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agents-list-load-more"]').exists()).toBe(false)
    const vm = wrapper.vm as unknown as { loadMore: () => Promise<void> }
    await vm.loadMore()

    apiGET.mockImplementation((url: string, init?: { params?: { query?: { page?: number } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url === '/api/v1/agents') {
        const requestedPage = init?.params?.query?.page ?? 1
        if (requestedPage === 2) {
          return new Promise((resolve) => {
            pageTwoGate = () => resolve({ data: { items: [{ id: 'agent-2', name: 'Second bot', description: 'Inline', kind: 'inline_llm' }], total: 2, page: 2, page_size: 100 } })
          })
        }
        return Promise.resolve({ data: { items: [agents[0]], total: 2, page: 1, page_size: 100 } })
      }
      return Promise.resolve({ data: undefined })
    })
    const concurrent = mountWithPinia(AgentsListView)
    await flushPromises()
    await concurrent.find('[data-testid="agents-list-load-more"]').trigger('click')
    await vmLoadMore(concurrent)
    expect(pageTwoGate).not.toBeNull()
    pageTwoGate!()
    await flushPromises()
    concurrent.unmount()
    wrapper.unmount()
  })

  it('loads further version pages and recovers from a page error', async () => {
    let pageTwoFails = true
    apiGET.mockImplementation((url: string, init?: { params?: { query?: { cursor?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions } })
      if (url.includes('/versions')) {
        if (init?.params?.query?.cursor === 'cursor-1') {
          if (pageTwoFails) return Promise.resolve({ data: undefined, error: { detail: 'versions page down' } })
          return Promise.resolve({
            data: {
              items: [{ id: 'version-2', version_no: 2, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'sha256:v2', parent_version_no: 1, prompt_template: 'Second version' }],
              total: 2,
              next_cursor: null,
              has_more: false,
            },
          })
        }
        return Promise.resolve({
          data: {
            items: [{ id: 'version-1', version_no: 1, status: 'draft', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'sha256:v1', parent_version_no: null, prompt_template: 'First version' }],
            total: 2,
            next_cursor: 'cursor-1',
            has_more: true,
          },
        })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-load-more"]').exists()).toBe(true)
    await wrapper.find('[data-testid="agent-versions-load-more"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-load-more-error"]').text()).toContain('versions page down')
    pageTwoFails = false
    await wrapper.find('[data-testid="agent-versions-load-more-error"] [data-testid="error-alert-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-version-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-versions-load-more"]').exists()).toBe(false)
    const vm = wrapper.vm as unknown as { loadMore: () => Promise<void> }
    await vm.loadMore()
    wrapper.unmount()
  })

  it('renders inheritance and resolved preview provenance on the detail page', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list', 'agent.update'] } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        return Promise.resolve({
          data: {
            resolved_digest: 'resolved-detail-digest',
            bundle_digest: 'bundle-detail-digest',
            resolved_json: {
              harness: 'opencodev1',
              model: { modelClass: 'builder', modelId: 'gpt-test' },
              roleSnippets: [{ targetKey: 'role-base', slug: 'base-role', name: 'Base Role', body: 'Base role body', origin: 'parent' }],
              guidanceSnippets: [{ targetKey: 'guide-new', slug: 'guide-new', name: 'Guide', body: 'Local guide', origin: 'version' }],
              files: [],
              mcpServers: [],
              secretRefs: [],
              permissions: { read: 'ask' },
              requiredEnvironmentCapabilities: ['harness:opencodev1'],
            },
            provenance: {
              version: { versionId: 'version-1', versionNo: 2 },
              parent: { versionId: 'parent-1', chain: ['parent-1'], depth: 1 },
              snippet: [
                { field: 'role', targetKey: 'role-base', origin: 'parent' },
                { field: 'guidance', targetKey: 'guide-new', origin: 'version' },
              ],
              permission: [{ targetKey: 'read', value: 'ask', origin: 'parent' }],
              capability: [{ targetKey: 'harness:opencodev1', origin: 'parent' }],
              override: [],
              removed: [],
            },
          },
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
        return Promise.resolve({
          data: {
            id: 'version-1',
            version_no: 2,
            status: 'published',
            kind: 'harness',
            parent_version_id: 'parent-1',
            parent_version_no: 1,
            harness: 'opencodev1',
            bundle_digest: 'sha256:version-digest',
            prompt_template: 'Version prompt preview',
          },
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 2,
          current_version_status: 'published',
          current_version_parent_no: 1,
          current_version_digest: 'sha256:version-digest',
          current_version_harness: 'opencodev1',
          used_by_count: 1,
        },
      })
    })
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-summary"]').text()).toContain('Based on version 1')
    expect(wrapper.find('[data-testid="agent-inheritance-inherited-list"]').text()).toContain('role-base')
    expect(wrapper.find('[data-testid="agent-inheritance-changed-list"]').text()).toContain('guide-new')
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('resolved-detail-digest')
    expect(wrapper.find('[data-testid="agent-resolved-preview-bundle-digest"]').text()).toBe('bundle-detail-digest')
    expect(wrapper.find('[data-testid="agent-detail-preview"]').text()).toContain('Version prompt preview')
    wrapper.unmount()
  })

  it('renders the parent agent name on the detail page when provided', async () => {
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        return Promise.resolve({ data: { resolved_json: {}, provenance: {} } })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
        return Promise.resolve({
          data: {
            id: 'version-1',
            version_no: 2,
            status: 'published',
            kind: 'harness',
            parent_version_id: 'parent-1',
            parent_version_no: 1,
            parent_agent_id: 'base-agent',
            parent_agent_name: 'Base Reviewer',
            harness: 'opencodev1',
            bundle_digest: 'digest',
          },
        })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'Reviews diffs',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 2,
          current_version_status: 'published',
          current_version_parent_no: 1,
          current_version_parent_agent_id: 'base-agent',
          current_version_parent_agent_name: 'Base Reviewer',
          current_version_harness: 'opencodev1',
        },
      })
    })
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-inheritance-based-on"]').text()).toContain('Based on Base Reviewer v1')
    wrapper.unmount()
  })

  it('compares two agent versions read-only from the versions page', async () => {
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { version_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'version-2', version_no: 2, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'digest-2', parent_version_no: 1, prompt_template: 'V2' },
              { id: 'version-1', version_no: 1, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'digest-1', parent_version_no: null, prompt_template: 'V1' },
            ],
            total: 2,
            has_more: false,
          },
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        const versionId = init?.params?.path?.version_id
        if (versionId === 'version-1') {
          return Promise.resolve({
            data: {
              resolved_digest: 'resolved-1',
              resolved_json: { harness: 'opencodev1', model: { modelClass: 'builder' }, permissions: { read: 'allow' }, roleSnippets: [], guidanceSnippets: [], files: [], mcpServers: [], secretRefs: [], requiredEnvironmentCapabilities: [] },
            },
          })
        }
        return Promise.resolve({
          data: {
            resolved_digest: 'resolved-2',
            resolved_json: { harness: 'opencodev1', model: { modelClass: 'reviewer' }, permissions: { read: 'deny' }, roleSnippets: [{ targetKey: 'role-new', snippetVersionId: 'sv-2', bodySha256: 'h2' }], guidanceSnippets: [], files: [], mcpServers: [], secretRefs: [], requiredEnvironmentCapabilities: [] },
          },
        })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-versions-compare-controls"]').exists()).toBe(true)
    await choose(wrapper, 'agent-versions-compare-base', 'version-1')
    await choose(wrapper, 'agent-versions-compare-target', 'version-2')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-compare"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="agent-version-compare-added"]').text()).toContain('role-new')
    expect(wrapper.find('[data-testid="agent-version-compare-changed"]').text()).toContain('reviewer')
    expect(wrapper.find('[data-testid="agent-version-compare-base"]').text()).toContain('resolved-1')
    expect(wrapper.find('[data-testid="agent-version-compare-target"]').text()).toContain('resolved-2')
    await choose(wrapper, 'agent-versions-compare-target', 'version-1')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-compare-error"]').text()).toContain('Select two different versions')
    wrapper.unmount()
  })

  it('recovers from a detail preview failure and handles a harness without a version', async () => {
    let previewCalls = 0
    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        previewCalls += 1
        if (previewCalls === 1) return Promise.resolve({ data: undefined, error: { detail: 'preview failed' } })
        return Promise.resolve({ data: { resolved_digest: 'detail-preview-digest', resolved_json: {}, provenance: {} } })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}') {
        return Promise.resolve({ data: { id: 'version-1', version_no: 1, status: 'published', kind: 'harness', harness: 'opencodev1', bundle_digest: 'digest' } })
      }
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Review bot',
          description: 'D',
          kind: 'harness',
          current_version_id: 'version-1',
          current_version_no: 1,
          current_version_status: 'published',
          current_version_harness: 'opencodev1',
        },
      })
    })
    const wrapper = mountWithPinia(AgentDetailView)
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-resolved-preview-error"]').text()).toContain('preview failed')
    await wrapper.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-resolved-preview-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="agent-resolved-preview-resolved-digest"]').text()).toBe('detail-preview-digest')
    wrapper.unmount()

    apiGET.mockImplementation((url: string) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      return Promise.resolve({
        data: {
          id: 'agent-1',
          name: 'Bare harness',
          description: 'D',
          kind: 'harness',
          current_version_id: null,
          current_version_no: null,
        },
      })
    })
    const bare = mountWithPinia(AgentDetailView)
    await flushPromises()
    await bare.find('[data-testid="agent-resolved-preview-refresh"]').trigger('click')
    await flushPromises()
    expect(bare.find('[data-testid="agent-resolved-preview-error"]').exists()).toBe(false)
    bare.unmount()
  })

  it('surfaces compare preview errors for base and target requests', async () => {
    let mode = 'base'
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { version_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'version-2', version_no: 2, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'd2', parent_version_no: 1 },
              { id: 'version-1', version_no: 1, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'd1', parent_version_no: null },
            ],
            total: 2,
            has_more: false,
          },
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        const versionId = init?.params?.path?.version_id
        const failedVersion = mode === 'base' ? 'version-1' : 'version-2'
        if (versionId === failedVersion) {
          return Promise.resolve({
            data: undefined,
            error: { detail: mode === 'base' ? 'base preview failed' : 'target preview failed' },
          })
        }
        return Promise.resolve({ data: { resolved_digest: `digest-${versionId}`, resolved_json: {}, provenance: {} } })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    await choose(wrapper, 'agent-versions-compare-base', 'version-1')
    await choose(wrapper, 'agent-versions-compare-target', 'version-2')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-compare-error"]').text()).toContain('base preview failed')
    mode = 'target'
    await wrapper.find('[data-testid="agent-version-compare-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-compare-error"]').text()).toContain('target preview failed')
    wrapper.unmount()
  })

  it('handles a compare version that no longer exists in the loaded list', async () => {
    apiGET.mockImplementation((url: string, init?: { params?: { path?: { version_id?: string } } }) => {
      if (url === '/api/v1/auth/permissions') return Promise.resolve({ data: { permissions: ['agent.list'] } })
      if (url === '/api/v1/agents/{agent_id}/versions') {
        return Promise.resolve({
          data: {
            items: [
              { id: 'version-2', version_no: 2, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'd2', parent_version_no: 1 },
              { id: 'version-1', version_no: 1, status: 'published', kind: 'harness', source: 'authored', harness: 'opencodev1', bundle_digest: 'd1', parent_version_no: null },
            ],
            total: 2,
            has_more: false,
          },
        })
      }
      if (url === '/api/v1/agents/{agent_id}/versions/{version_id}/preview') {
        return Promise.resolve({ data: { resolved_digest: init?.params?.path?.version_id, resolved_json: {}, provenance: {} } })
      }
      return Promise.resolve({ data: undefined })
    })
    const wrapper = mountWithPinia(AgentVersionsView)
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      compareBaseId: string
      compareTargetId: string
      runCompare: () => Promise<void>
      onCompareBaseChange: (value: unknown) => void
      onCompareTargetChange: (value: unknown) => void
    }
    vm.compareBaseId = 'ghost-version'
    vm.compareTargetId = 'version-2'
    await vm.runCompare()
    await flushPromises()
    expect(wrapper.find('[data-testid="agent-version-compare-base"]').text()).toContain('Base:')
    vm.onCompareBaseChange(null)
    vm.onCompareTargetChange(123)
    await flushPromises()
    expect(vm.compareBaseId).toBe('')
    expect(vm.compareTargetId).toBe('')
    wrapper.unmount()
  })
})

async function vmLoadMore(wrapper: ReturnType<typeof mountWithPinia>) {
  const vm = wrapper.vm as unknown as { loadMore: () => Promise<void> }
  await vm.loadMore()
}

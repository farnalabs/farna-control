import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createRouter, createWebHistory } from 'vue-router'
import AgentSnippetsView from '../views/agents/AgentSnippetsView.vue'

const getMock = vi.fn()
const postMock = vi.fn()
const patchMock = vi.fn()
const putMock = vi.fn()
const deleteMock = vi.fn()

vi.mock('../lib/api/client', () => ({
  api: {
    GET: (...args: unknown[]) => getMock(...args),
    POST: (...args: unknown[]) => postMock(...args),
    PATCH: (...args: unknown[]) => patchMock(...args),
    PUT: (...args: unknown[]) => putMock(...args),
    DELETE: (...args: unknown[]) => deleteMock(...args),
  },
}))

const SNIPPET = {
  id: 'snippet-1', organisation_id: 'org-1', folder_id: null, name: 'Review guide', slug: 'review-guide', kind: 'guidance', tags: ['review'],
  latest_version: { id: 'version-1', organisation_id: 'org-1', snippet_id: 'snippet-1', version_no: 1, body: '<b>not html</b>', body_sha256: 'hash', config_json: {}, created_at: '' }, created_at: '', updated_at: '',
}

async function makeWrapper() {
  const router = createRouter({ history: createWebHistory(), routes: [{ path: '/agents/snippets', component: AgentSnippetsView }] })
  await router.push('/agents/snippets')
  await router.isReady()
  const wrapper = mount(AgentSnippetsView, { global: { plugins: [router] } })
  await flushPromises()
  return wrapper
}

describe('AgentSnippetsView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getMock.mockImplementation((path: string) => {
      if (path === '/api/v1/snippet-folders') return Promise.resolve({ data: [], error: undefined })
      return Promise.resolve({ data: { items: [SNIPPET], total: 1, has_more: false }, error: undefined })
    })
    postMock.mockResolvedValue({ data: SNIPPET, error: undefined })
    patchMock.mockResolvedValue({ data: SNIPPET, error: undefined })
    putMock.mockResolvedValue({ data: { snippet_id: SNIPPET.id, tags: [] }, error: undefined })
    deleteMock.mockResolvedValue({ data: undefined, error: undefined })
  })

  it('loads snippets and renders source as escaped plain text', async () => {
    const wrapper = await makeWrapper()
    expect(wrapper.get('[data-testid="snippet-item-snippet-1"]').text()).toContain('Review guide')
    expect(wrapper.get('[data-testid="snippet-source"]').text()).toContain('<b>not html</b>')
    expect(wrapper.find('b').exists()).toBe(false)
  })

  it('supports search query state and creates a snippet from the editor', async () => {
    const wrapper = await makeWrapper()
    await wrapper.get('[data-testid="snippet-new-button"]').trigger('click')
    await flushPromises()
    const editorName = document.querySelector('[data-testid="snippet-editor-name"]') as HTMLInputElement
    const editorSlug = document.querySelector('[data-testid="snippet-editor-slug"]') as HTMLInputElement
    const editorBody = document.querySelector('[data-testid="snippet-editor-body"]') as HTMLTextAreaElement
    editorName.value = 'New guide'
    editorName.dispatchEvent(new Event('input', { bubbles: true }))
    editorSlug.value = 'new-guide'
    editorSlug.dispatchEvent(new Event('input', { bubbles: true }))
    editorBody.value = 'plain text'
    editorBody.dispatchEvent(new Event('input', { bubbles: true }))
    ;(document.querySelector('[data-testid="snippet-editor-save"]') as HTMLButtonElement).click()
    await flushPromises()
    expect(postMock).toHaveBeenCalledWith('/api/v1/snippets', expect.objectContaining({ body: expect.objectContaining({ name: 'New guide', slug: 'new-guide', body: 'plain text' }) }))
  })

  it('shows the no-match state when filters return no snippets', async () => {
    const wrapper = await makeWrapper()
    getMock.mockImplementation((path: string) => path === '/api/v1/snippet-folders'
      ? Promise.resolve({ data: [], error: undefined })
      : Promise.resolve({ data: { items: [], total: 0, has_more: false }, error: undefined }))
    await wrapper.get('[data-testid="snippet-search"]').setValue('missing')
    await wrapper.get('[data-testid="snippet-search"]').trigger('input')
    await flushPromises()
    expect(wrapper.find('[data-testid="snippet-no-matches"]').exists()).toBe(true)
  })
})
